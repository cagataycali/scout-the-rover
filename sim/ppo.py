"""Minimal PPO for sim.nav_env (rsl_rl-style: GAE, clipped surrogate and value loss,
adaptive learning rate from KL, empirical observation normalisation, time-out bootstrap)."""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional

import math
import torch
import torch.nn as nn


@dataclass
class PPOCfg:
    steps_per_env: int = 32
    epochs: int = 5
    minibatches: int = 4
    gamma: float = 0.99
    lam: float = 0.95
    clip: float = 0.2
    lr: float = 3e-4
    kl_target: float = 0.01
    ent_coef: float = 0.001                 # 0.005 let the noise outgrow the policy gradient late in training
    vf_coef: float = 1.0
    max_grad_norm: float = 1.0
    init_std: float = 0.6
    min_std: float = 0.05
    max_std: float = 0.8                    # actions live in [-1, 1]: a wider Gaussian is just clipping noise
    hidden: tuple = (256, 256)


class RunningNorm(nn.Module):
    def __init__(self, dim, clip=5.0):
        super().__init__()
        self.register_buffer("mean", torch.zeros(dim)); self.register_buffer("var", torch.ones(dim))
        self.register_buffer("count", torch.tensor(1e-4)); self.clip = clip

    @torch.no_grad()
    def update(self, x):
        b_mean, b_var, n = x.mean(0), x.var(0, unbiased=False), x.shape[0]
        delta, tot = b_mean - self.mean, self.count + n
        self.mean += delta * n / tot
        self.var = (self.var * self.count + b_var * n + delta ** 2 * self.count * n / tot) / tot
        self.count = tot

    def forward(self, x):
        return torch.clamp((x - self.mean) / torch.sqrt(self.var + 1e-8), -self.clip, self.clip)


def mlp(i, hidden, o):
    layers, d = [], i
    for h in hidden:
        layers += [nn.Linear(d, h), nn.ELU()]; d = h
    layers.append(nn.Linear(d, o))
    return nn.Sequential(*layers)


class ActorCritic(nn.Module):
    def __init__(self, obs_dim, act_dim, cfg: PPOCfg = PPOCfg()):
        super().__init__()
        self.norm = RunningNorm(obs_dim)
        self.actor = mlp(obs_dim, cfg.hidden, act_dim)
        self.critic = mlp(obs_dim, cfg.hidden, 1)
        self.log_std = nn.Parameter(torch.full((act_dim,), float(torch.log(torch.tensor(cfg.init_std)))))
        self.min_std, self.max_std = cfg.min_std, cfg.max_std

    def dist(self, obs_n):
        lo, hi = math.log(self.min_std), math.log(self.max_std)
        ls = self.log_std + (self.log_std.clamp(lo, hi) - self.log_std).detach()   # capped value, gradient passes
        std = ls.exp()
        return torch.distributions.Normal(self.actor(obs_n), std.expand(obs_n.shape[0], -1))

    @torch.no_grad()
    def act_deterministic(self, obs):
        return self.actor(self.norm(obs)).clamp(-1, 1)


def train(env, iters: int, cfg: PPOCfg = PPOCfg(), log: Optional[Callable[[Dict], None]] = None,
          ckpt: Optional[Callable[[ActorCritic, int], None]] = None, ckpt_every: int = 100,
          model: Optional[ActorCritic] = None) -> ActorCritic:
    dev, N, T = env.dev, env.N, cfg.steps_per_env
    ac = (model or ActorCritic(env.obs_dim, env.act_dim, cfg)).to(dev)
    opt = torch.optim.Adam(ac.parameters(), lr=cfg.lr)
    lr = cfg.lr
    obs = env.observe()
    O = torch.zeros(T, N, env.obs_dim, device=dev); A = torch.zeros(T, N, env.act_dim, device=dev)
    LP, V, Rw, Dn = (torch.zeros(T, N, device=dev) for _ in range(4))
    for it in range(1, iters + 1):
        t0 = time.time()
        with torch.no_grad():
            for t in range(T):
                ac.norm.update(obs)
                on = ac.norm(obs)
                d = ac.dist(on)
                a = d.sample()
                v = ac.critic(on).squeeze(1)
                nobs, r, done, timeout = env.step(a)
                O[t], A[t], LP[t], V[t] = on, a, d.log_prob(a).sum(1), v
                Rw[t] = r + cfg.gamma * v * timeout.float()
                Dn[t] = done.float()
                obs = nobs
            last_v = ac.critic(ac.norm(obs)).squeeze(1)
            adv = torch.zeros(T, N, device=dev); gae = torch.zeros(N, device=dev)
            for t in reversed(range(T)):
                nv = last_v if t == T - 1 else V[t + 1]
                delta = Rw[t] + cfg.gamma * nv * (1 - Dn[t]) - V[t]
                gae = delta + cfg.gamma * cfg.lam * (1 - Dn[t]) * gae
                adv[t] = gae
            ret = adv + V
        t1 = time.time()
        bO, bA, bLP, bV = O.reshape(T * N, -1), A.reshape(T * N, -1), LP.reshape(-1), V.reshape(-1)
        bAdv, bRet = adv.reshape(-1), ret.reshape(-1)
        bAdv = (bAdv - bAdv.mean()) / (bAdv.std() + 1e-8)
        mb = T * N // cfg.minibatches
        kls, pls, vls, ents = [], [], [], []
        for _ in range(cfg.epochs):
            perm = torch.randperm(T * N, device=dev)
            for i in range(cfg.minibatches):
                idx = perm[i * mb:(i + 1) * mb]
                d = ac.dist(bO[idx])
                lp = d.log_prob(bA[idx]).sum(1)
                ratio = torch.exp(lp - bLP[idx])
                s1, s2 = ratio * bAdv[idx], torch.clamp(ratio, 1 - cfg.clip, 1 + cfg.clip) * bAdv[idx]
                v = ac.critic(bO[idx]).squeeze(1)
                vc = bV[idx] + torch.clamp(v - bV[idx], -cfg.clip, cfg.clip)
                vl = torch.max((v - bRet[idx]) ** 2, (vc - bRet[idx]) ** 2).mean()
                ent = d.entropy().sum(1).mean()
                loss = -torch.min(s1, s2).mean() + cfg.vf_coef * vl - cfg.ent_coef * ent
                opt.zero_grad(); loss.backward()
                nn.utils.clip_grad_norm_(ac.parameters(), cfg.max_grad_norm); opt.step()
                with torch.no_grad():       # project, not just clamp: a parameter past the bound gets no gradient back
                    ac.log_std.clamp_(math.log(ac.min_std), math.log(ac.max_std))
                with torch.no_grad():
                    kl = (bLP[idx] - lp).mean().abs().item()
                if kl > 2 * cfg.kl_target:
                    lr = max(1e-5, lr / 1.5)
                elif kl < cfg.kl_target / 2:
                    lr = min(1e-3, lr * 1.5)
                for g in opt.param_groups:
                    g["lr"] = lr
                kls.append(kl); pls.append(-torch.min(s1, s2).mean().item()); vls.append(vl.item()); ents.append(ent.item())
        st = env.pop_stats()
        row = {"iter": it, "samples": it * T * N, "fps": int(T * N / max(time.time() - t0, 1e-6)),
               "collect_s": round(t1 - t0, 3), "update_s": round(time.time() - t1, 3), "lr": lr,
               "kl": sum(kls) / len(kls), "policy_loss": sum(pls) / len(pls), "value_loss": sum(vls) / len(vls),
               "entropy": sum(ents) / len(ents), "std": ac.log_std.clamp(math.log(ac.min_std), math.log(ac.max_std)).exp().mean().item(),
               "step_reward": Rw.mean().item(), **{f"ep_{k}": v for k, v in st.items()}}
        if log:
            log(row)
        if ckpt and (it % ckpt_every == 0 or it == iters):
            ckpt(ac, it)
    return ac
