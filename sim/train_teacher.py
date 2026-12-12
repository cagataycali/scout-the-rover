"""Train (or evaluate) the ray-cast RL teacher on scout's rooms.

  python -m sim.train_teacher --rooms sim/rooms --envs 4096 --iters 1500 --out runs/teacher
  python -m sim.train_teacher --rooms sim/rooms --eval runs/teacher/policy.pt --episodes 2000

Writes metrics.jsonl (one row per PPO iteration), ckpt_<iter>.pt and policy.pt
(actor + observation normaliser + env/PPO config), and on --eval a per-room summary.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from dataclasses import asdict
from pathlib import Path

import torch

from sim.nav_env import EnvCfg, NavEnv, load_room
from sim.ppo import ActorCritic, PPOCfg, train


def pick_device(name: str) -> str:
    if name != "auto":
        return name
    return "cuda" if torch.cuda.is_available() else "cpu"


def rooms_from(arg: str, radius: float):
    base = Path(arg)
    dirs = [base] if (base / "occupancy.png").exists() else sorted(p.parent for p in base.glob("*/occupancy.png"))
    if not dirs:
        raise SystemExit(f"no rooms under {arg}")
    return [load_room(d, radius) for d in dirs]


def field_cache(rooms, out: Path, K: int, seed: int, device: str):
    """Build the env once to compute geodesic fields; cache them next to the run."""
    p = out / f"fields_K{K}_s{seed}.pt"
    if p.exists():
        return torch.load(p, map_location="cpu")
    t = time.time()
    env = NavEnv(rooms, 1, device, goals_per_room=K, seed=seed)
    flds = [env.fields[i].reshape(K, env.H, env.W).cpu() for i in range(len(rooms))]
    torch.save(flds, p)
    print(f"geodesic fields for {len(rooms)} rooms x {K} goals in {time.time() - t:.1f}s")
    return flds


def evaluate(env: NavEnv, model: ActorCritic, episodes: int):
    obs = env.reset_all()
    done_n = 0
    per_room = {r.name: {"episodes": 0, "success": 0, "collision": 0, "timeout": 0, "time_s": 0.0}
                for r in env.rooms}
    env.stats = []
    while done_n < episodes:
        room = env.room.clone(); steps = env.steps.clone()
        obs, r, done, timeout = env.step(model.act_deterministic(obs))
        if done.any():
            ids = torch.nonzero(done).squeeze(1)
            succ = (r[ids] > env.cfg.r_success / 2)
            coll = (r[ids] < env.cfg.r_collision / 2)
            for j, i in enumerate(ids.tolist()):
                s = per_room[env.rooms[room[i]].name]
                s["episodes"] += 1; s["success"] += int(succ[j]); s["collision"] += int(coll[j])
                s["timeout"] += int(timeout[i]); s["time_s"] += float(steps[i] + 1) * env.cfg.dt
            done_n += len(ids)
    for s in per_room.values():
        n = max(s["episodes"], 1)
        for k in ("success", "collision", "timeout"):
            s[k] = round(s[k] / n, 3)
        s["time_s"] = round(s["time_s"] / n, 2)
    return per_room


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--rooms", default="sim/rooms")
    ap.add_argument("--envs", type=int, default=4096)
    ap.add_argument("--iters", type=int, default=1500)
    ap.add_argument("--goals", type=int, default=64)
    ap.add_argument("--device", default="auto")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", default="runs/teacher")
    ap.add_argument("--ckpt-every", type=int, default=100)
    ap.add_argument("--resume", default="")
    ap.add_argument("--eval", default="", help="policy.pt to evaluate instead of training")
    ap.add_argument("--episodes", type=int, default=2000)
    ap.add_argument("--eval-delay", default="", help="lo,hi command delay in seconds for --eval (default: the policy's training range)")
    ap.add_argument("--curriculum", default="on", choices=["on", "off"], help="raise the delay ceiling as the policy succeeds")
    ap.add_argument("--reset-std", type=float, default=0.0, help="with --resume: restart exploration noise at this std")
    a = ap.parse_args(argv)
    dev = pick_device(a.device)
    torch.manual_seed(a.seed)
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    ecfg, pcfg = EnvCfg(), PPOCfg()
    ck = torch.load(a.eval, map_location=dev) if a.eval else None
    if ck is not None:                      # evaluate under the env the policy was trained in
        known = set(EnvCfg.__dataclass_fields__)
        ecfg = EnvCfg(**{k: tuple(v) if isinstance(v, list) else v for k, v in ck.get("env", {}).items() if k in known})
        ecfg.delay_max_now = ecfg.delay_steps[1]
        if a.eval_delay:
            lo, hi = (max(1, round(float(x) / ecfg.dt)) for x in a.eval_delay.split(","))
            ecfg.delay_steps, ecfg.delay_max_now = (lo, hi), hi
    elif a.curriculum == "off":
        ecfg.delay_max_now = ecfg.delay_steps[1]
    rooms = rooms_from(a.rooms, ecfg.rover_radius)
    flds = field_cache(rooms, out, a.goals, a.seed, dev)
    env = NavEnv(rooms, a.envs, dev, ecfg, goals_per_room=a.goals, seed=a.seed, fields=flds)
    print(f"{len(rooms)} rooms ({', '.join(r.name for r in rooms)}), {a.envs} envs on {dev}, obs {env.obs_dim}")

    if a.eval:
        pk = set(PPOCfg.__dataclass_fields__)
        model = ActorCritic(env.obs_dim, env.act_dim, PPOCfg(**{k: tuple(v) if isinstance(v, list) else v for k, v in ck["ppo"].items() if k in pk})).to(dev)
        model.load_state_dict(ck["model"])
        res = evaluate(env, model, a.episodes)
        res["_delay_s"] = [round(ecfg.delay_steps[0] * ecfg.dt, 2), round(ecfg.delay_steps[1] * ecfg.dt, 2)]
        name = "eval.json" if not a.eval_delay else f"eval_delay_{a.eval_delay.replace(',', '-')}.json"
        (out / name).write_text(json.dumps(res, indent=2))
        print(json.dumps(res, indent=2))
        return 0

    model = None
    if a.resume:
        ck = torch.load(a.resume, map_location=dev)
        model = ActorCritic(env.obs_dim, env.act_dim, pcfg); model.load_state_dict(ck["model"])
        with torch.no_grad():
            if a.reset_std > 0:
                model.log_std.fill_(math.log(a.reset_std))
            model.log_std.clamp_(math.log(pcfg.min_std), math.log(pcfg.max_std))
    logf = open(out / "metrics.jsonl", "a")

    cur = {"last_raise": 0, "succ": []}

    def curriculum(row):
        """Raise the delay ceiling one step (0.1 s) when the policy copes, or after 120 iterations anyway."""
        if a.curriculum != "on" or ecfg.delay_max_now >= ecfg.delay_steps[1]:
            return
        if "ep_success" in row:
            cur["succ"] = (cur["succ"] + [row["ep_success"]])[-10:]
        since = row["iter"] - cur["last_raise"]
        good = len(cur["succ"]) == 10 and sum(cur["succ"]) / 10 >= 0.72 and since >= 15
        if good or since >= 120:
            ecfg.delay_max_now += 1; cur["last_raise"] = row["iter"]; cur["succ"] = []
            print(f"curriculum: delay ceiling -> {ecfg.delay_max_now * ecfg.dt:.1f} s at iter {row['iter']}" f" ({'success' if good else 'time'})", flush=True)

    def log(row):
        row["delay_max_s"] = round(ecfg.delay_max_now * ecfg.dt, 2)
        curriculum(row)
        logf.write(json.dumps(row) + "\n"); logf.flush()
        if row["iter"] % 10 == 0 or row["iter"] == 1:
            print(f"it {row['iter']:5d}  fps {row['fps']:7d}  succ {row.get('ep_success', float('nan')):.2f}  "
                  f"coll {row.get('ep_collision', float('nan')):.2f}  tout {row.get('ep_timeout', float('nan')):.2f}  "
                  f"speed {row.get('ep_speed', float('nan')):.2f}  jerk {row.get('ep_jerk', float('nan')):.2f}  "
                  f"ret {row.get('ep_return', float('nan')):7.1f}  std {row['std']:.2f}  delay<= {row['delay_max_s']:.1f}s", flush=True)

    def save(m, it):
        blob = {"model": m.state_dict(), "env": asdict(ecfg), "ppo": asdict(pcfg), "obs_dim": env.obs_dim,
                "rooms": [r.name for r in rooms], "iter": it}
        torch.save(blob, out / f"ckpt_{it}.pt"); torch.save(blob, out / "policy.pt")

    train(env, a.iters, pcfg, log=log, ckpt=save, ckpt_every=a.ckpt_every, model=model)
    logf.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
