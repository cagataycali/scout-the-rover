"""Kit-less, GPU-vectorised navigation env for the scout RL *teacher*.

The teacher only needs what a ray-cast sensor sees, so it runs on the room occupancy maps
from `sim.room_prep` with plain PyTorch: thousands of envs on one H200 (no RT cores needed),
hundreds on a laptop CPU. A camera *student* is distilled from it later in Isaac Lab.

Per env and 10 Hz step:
  dynamics   unicycle with first-order velocity lag, acceleration limit and a randomised
             pure command delay, all from scout's measured data (CALIBRATED below)
  sensing    36 rays over 360 deg against the room's walls (obstacles + unscanned space),
             3 m range, with noise and dropout like monocular depth
  goal       a cell 1-6 m away by geodesic (octile) distance; the observation also carries
             the bearing of the point 0.75 m ahead along the geodesic, which is what the
             slow planner's waypoints supply at deployment
  reward     progress along the geodesic, success/collision terms, clearance, action rate,
             time, stall (the report's reward table, scaled for 10 Hz)
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np
import torch

# measured on scout (2026-12-10, 33,493 frames; see tools/nav_ecot.py)
CALIBRATED = {"v_max": 0.67, "w_p99": math.radians(78), "w_max": math.radians(137), "a_p99": 3.6}


@dataclass
class EnvCfg:
    dt: float = 0.1
    max_steps: int = 300                    # 30 s episodes
    rover_radius: float = 0.15
    n_rays: int = 72                       # 5 deg: thin chair legs fall between 10 deg rays
    ray_range: float = 3.0
    ray_step: float = 0.05
    goal_min: float = 1.0                   # geodesic metres
    goal_max: float = 6.0
    goal_tol: float = 0.25
    sub_radius: float = 0.75                # look-ahead point along the geodesic
    # randomised dynamics, per episode (lo, hi)
    v_max: tuple = (0.50, 0.67)
    v_rev: tuple = (0.15, 0.30)
    w_max: tuple = (1.2, 2.2)               # rad/s; measured p99 1.36, max 2.39
    tau: tuple = (0.08, 0.30)               # s, velocity response
    delay_steps: tuple = (1, 20)            # pure command delay, 0.1-2.0 s (rover logs: 0.7-2.0 s)
    delay_max_now: int = 6                  # curriculum ceiling inside delay_steps; the trainer raises it
    a_max: float = 3.6                      # m/s^2
    ray_noise: float = 0.02
    ray_dropout: float = 0.02
    # reward weights
    w_progress: float = 10.0
    r_success: float = 100.0
    r_collision: float = -200.0
    w_clearance: float = -1.0               # times max(0, margin - clearance)/margin
    clear_margin: float = 0.35
    w_stopping: float = -1.0                # obstacle inside the stopping distance (delay-aware)
    brake: float = 2.0                      # m/s^2 assumed for the stopping distance
    spawn_margin_cells: int = 1
    w_action_rate: float = -0.05
    w_time: float = -0.025
    w_stall: float = -0.1
    w_reverse: float = -0.05
    history: int = 20                       # last 2 s of own commands: everything still in flight


@dataclass
class RoomMap:
    name: str
    wall: np.ndarray            # [H, W] bool: obstacle or unscanned (rays stop here)
    drivable: np.ndarray        # [H, W] bool: connected free cells with rover clearance
    origin: tuple               # world (x, y) of cell (0, 0)'s corner
    cell: float


def _inflate(m: np.ndarray, r: int) -> np.ndarray:
    out = m.copy()
    H, W = m.shape
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            if dx * dx + dy * dy > r * r:
                continue
            ys, yd = slice(max(0, -dy), H - max(0, dy)), slice(max(0, dy), H - max(0, -dy))
            xs, xd = slice(max(0, -dx), W - max(0, dx)), slice(max(0, dx), W - max(0, -dx))
            out[yd, xd] |= m[ys, xs]
    return out


def _largest_component(mask: np.ndarray) -> np.ndarray:
    try:
        from scipy import ndimage
        lab, n = ndimage.label(mask)
        if n == 0:
            return np.zeros_like(mask)
        sizes = np.bincount(lab.ravel()); sizes[0] = 0
        return lab == int(np.argmax(sizes))
    except ImportError:
        from collections import deque
        H, W = mask.shape
        lab = np.zeros(mask.shape, np.int32); best, best_n, cur = 0, 0, 0
        for y0, x0 in zip(*np.nonzero(mask)):
            if lab[y0, x0]:
                continue
            cur += 1; n = 0; q = deque([(y0, x0)]); lab[y0, x0] = cur
            while q:
                y, x = q.popleft(); n += 1
                for yy, xx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
                    if 0 <= yy < H and 0 <= xx < W and mask[yy, xx] and not lab[yy, xx]:
                        lab[yy, xx] = cur; q.append((yy, xx))
            if n > best_n:
                best, best_n = cur, n
        return lab == best if best else np.zeros_like(mask)


def room_from_grid(name: str, wall: np.ndarray, origin=(0.0, 0.0), cell=0.05,
                   rover_radius=0.15) -> RoomMap:
    blocked = _inflate(wall.astype(bool), int(math.ceil(rover_radius / cell)))
    return RoomMap(name, wall.astype(bool), _largest_component(~blocked), tuple(origin), cell)


def load_room(d: Path, rover_radius=0.15) -> RoomMap:
    from PIL import Image
    d = Path(d)
    img = np.array(Image.open(d / "occupancy.png"))[::-1]        # row 0 -> min y
    meta = json.loads((d / "meta.json").read_text())["occupancy"]
    return room_from_grid(d.name, img != 254, meta["origin_xy"], meta["cell_m"], rover_radius)


def geodesic_fields(drivable: torch.Tensor, goals: torch.Tensor, cell: float,
                    max_iter: int = 4000) -> torch.Tensor:
    """Octile distance (m) from each goal cell over drivable cells: [K, H, W], inf elsewhere."""
    K = goals.shape[0]
    H, W = drivable.shape
    INF = float("inf")
    d = torch.full((K, H, W), INF, device=drivable.device)
    d[torch.arange(K), goals[:, 0], goals[:, 1]] = 0.0
    nbrs = [(dy, dx, cell * (math.sqrt(2) if dy and dx else 1.0))
            for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dy or dx]
    for it in range(max_iter):
        dn = d.clone()
        for dy, dx, c in nbrs:
            ys, yd = slice(max(0, -dy), H - max(0, dy)), slice(max(0, dy), H - max(0, -dy))
            xs, xd = slice(max(0, -dx), W - max(0, dx)), slice(max(0, dx), W - max(0, -dx))
            dn[:, yd, xd] = torch.minimum(dn[:, yd, xd], d[:, ys, xs] + c)
        dn = torch.where(drivable, dn, torch.full_like(dn, INF))
        if it % 16 == 15 and torch.equal(dn, d):
            break
        d = dn
    return d


class NavEnv:
    def __init__(self, rooms: Sequence[RoomMap], num_envs: int, device="cpu",
                 cfg: EnvCfg = EnvCfg(), goals_per_room: int = 64, seed: int = 0,
                 fields: Optional[List[torch.Tensor]] = None):
        self.cfg, self.N, self.dev = cfg, num_envs, torch.device(device)
        self.g = torch.Generator(device=self.dev).manual_seed(seed)
        rng = np.random.default_rng(seed)
        self.rooms = list(rooms)
        R = len(self.rooms)
        cells = {r.cell for r in self.rooms}
        assert len(cells) == 1, "all rooms must share one cell size"
        self.cell = cells.pop()
        H = max(r.wall.shape[0] for r in self.rooms); W = max(r.wall.shape[1] for r in self.rooms)
        self.H, self.W = H, W
        wall = np.ones((R, H, W), bool); drv = np.zeros((R, H, W), bool)
        for i, r in enumerate(self.rooms):
            h, w = r.wall.shape
            wall[i, :h, :w] = r.wall; drv[i, :h, :w] = r.drivable
        self.wall = torch.as_tensor(wall, device=self.dev).reshape(-1)
        self.drv = torch.as_tensor(drv, device=self.dev)
        self.origin = torch.tensor([r.origin for r in self.rooms], dtype=torch.float32, device=self.dev)
        # goal cells + geodesic fields
        K = goals_per_room
        goal_cells, flds = [], []
        for i, r in enumerate(self.rooms):
            ys, xs = np.nonzero(drv[i])
            pick = rng.choice(len(ys), size=K, replace=len(ys) < K)
            gc = torch.as_tensor(np.stack([ys[pick], xs[pick]], 1), device=self.dev)
            goal_cells.append(gc)
            flds.append(fields[i].to(self.dev) if fields else geodesic_fields(self.drv[i], gc, self.cell))
        self.goal_cells = torch.stack(goal_cells)                     # [R, K, 2] (iy, ix)
        self.fields = torch.stack(flds).reshape(R, K, -1)              # [R, K, H*W]
        self.K = K
        # spawnable cells per room: drivable, eroded so episodes do not start touching a wall
        spawn = ~torch.as_tensor(_inflate(~drv.reshape(R * H, W), cfg.spawn_margin_cells).reshape(R, H, W),
                                 device=self.dev) & self.drv
        free_lists = [torch.nonzero(spawn[i].reshape(-1)).squeeze(1) for i in range(R)]
        F = max(len(f) for f in free_lists)
        self.free_idx = torch.zeros((R, F), dtype=torch.long, device=self.dev)
        self.free_cnt = torch.tensor([len(f) for f in free_lists], device=self.dev)
        for i, f in enumerate(free_lists):
            self.free_idx[i, :len(f)] = f
        n = cfg.n_rays
        self.ray_ang = torch.arange(n, device=self.dev) * (2 * math.pi / n)
        self.ray_r = (torch.arange(int(cfg.ray_range / cfg.ray_step), device=self.dev) + 1) * cfg.ray_step
        sub_n = 16
        self.sub_ang = torch.arange(sub_n, device=self.dev) * (2 * math.pi / sub_n)
        self.obs_dim = n + 3 + 2 + 2 + 2 * cfg.history
        self.act_dim = 2
        z = lambda *s: torch.zeros(*s, device=self.dev)
        self.room = torch.zeros(self.N, dtype=torch.long, device=self.dev)
        self.goal = torch.zeros(self.N, dtype=torch.long, device=self.dev)
        self.x, self.y, self.yaw, self.v, self.w = z(self.N), z(self.N), z(self.N), z(self.N), z(self.N)
        self.d_prev, self.steps = z(self.N), torch.zeros(self.N, dtype=torch.long, device=self.dev)
        D = cfg.delay_steps[1] + 1
        self.abuf = z(self.N, D, 2)
        self.hist = z(self.N, cfg.history, 2)
        self.p = {k: z(self.N) for k in ("v_max", "v_rev", "w_max", "tau")}
        self.delay = torch.zeros(self.N, dtype=torch.long, device=self.dev)
        self.ep_ret, self.ep_len = z(self.N), z(self.N)
        self.ep_speed, self.ep_jerk = z(self.N), z(self.N)
        self.stats: List[Dict[str, float]] = []
        self.reset_all()

    # ── helpers ────────────────────────────────────────────────────────────
    def _u(self, n, lo, hi):
        return lo + (hi - lo) * torch.rand(n, generator=self.g, device=self.dev)

    def _flat(self, room, x, y):
        """Flat cell index into a room's padded grid (+ in-bounds mask)."""
        o = self.origin[room]
        ix = torch.floor((x - o[..., 0]) / self.cell).long()
        iy = torch.floor((y - o[..., 1]) / self.cell).long()
        inb = (ix >= 0) & (ix < self.W) & (iy >= 0) & (iy < self.H)
        return iy.clamp(0, self.H - 1) * self.W + ix.clamp(0, self.W - 1), inb

    def geo_dist(self, room, goal, x, y):
        f, inb = self._flat(room, x, y)
        d = self.fields[room, goal, f]
        return torch.where(inb, d, torch.full_like(d, float("inf")))

    def goal_xy(self, room, goal):
        c = self.goal_cells[room, goal].float()
        o = self.origin[room]
        return o[:, 0] + (c[:, 1] + 0.5) * self.cell, o[:, 1] + (c[:, 0] + 0.5) * self.cell

    # ── reset ──────────────────────────────────────────────────────────────
    def reset_all(self):
        self.reset_idx(torch.arange(self.N, device=self.dev))
        return self.observe()

    def reset_idx(self, ids: torch.Tensor):
        if len(ids) == 0:
            return
        n, c = len(ids), self.cfg
        R = len(self.rooms)
        room = torch.randint(0, R, (n,), generator=self.g, device=self.dev)
        best_cell = torch.zeros(n, dtype=torch.long, device=self.dev)
        best_goal = torch.zeros(n, dtype=torch.long, device=self.dev)
        ok = torch.zeros(n, dtype=torch.bool, device=self.dev)
        for _ in range(12):                                   # rejection-sample start/goal pairs
            u = (torch.rand(n, generator=self.g, device=self.dev) * self.free_cnt[room]).long()
            cell = self.free_idx[room, u]
            goal = torch.randint(0, self.K, (n,), generator=self.g, device=self.dev)
            d = self.fields[room, goal, cell]
            good = (d >= c.goal_min) & (d <= c.goal_max)
            fin = torch.isfinite(d) & (d > c.goal_tol * 2)
            take = (~ok & good) | (~ok & fin & (best_cell == 0))
            best_cell = torch.where(take, cell, best_cell); best_goal = torch.where(take, goal, best_goal)
            ok = ok | good
        iy, ix = best_cell // self.W, best_cell % self.W
        o = self.origin[room]
        self.room[ids], self.goal[ids] = room, best_goal
        self.x[ids] = o[:, 0] + (ix.float() + self._u(n, 0.3, 0.7)) * self.cell
        self.y[ids] = o[:, 1] + (iy.float() + self._u(n, 0.3, 0.7)) * self.cell
        self.yaw[ids] = self._u(n, -math.pi, math.pi)
        self.v[ids] = 0.0; self.w[ids] = 0.0; self.steps[ids] = 0
        self.abuf[ids] = 0.0; self.hist[ids] = 0.0
        for k in ("v_max", "v_rev", "w_max", "tau"):
            lo, hi = getattr(c, k)
            self.p[k][ids] = self._u(n, lo, hi)
        hi = max(c.delay_steps[0], min(c.delay_steps[1], c.delay_max_now))
        self.delay[ids] = torch.randint(c.delay_steps[0], hi + 1, (n,), generator=self.g, device=self.dev)
        self.d_prev[ids] = self.geo_dist(room, best_goal, self.x[ids], self.y[ids])
        self.ep_ret[ids] = 0; self.ep_len[ids] = 0; self.ep_speed[ids] = 0; self.ep_jerk[ids] = 0

    # ── sensing ────────────────────────────────────────────────────────────
    def cast(self) -> torch.Tensor:
        """Ray distances [N, n_rays] from the rover centre (m), range-capped."""
        ang = self.yaw[:, None] + self.ray_ang[None, :]
        px = self.x[:, None, None] + torch.cos(ang)[..., None] * self.ray_r
        py = self.y[:, None, None] + torch.sin(ang)[..., None] * self.ray_r
        room = self.room[:, None, None].expand_as(px)
        f, inb = self._flat(room, px, py)
        hit = self.wall[room * self.H * self.W + f] | ~inb
        S = hit.shape[-1]
        first = torch.where(hit.any(-1), hit.float().argmax(-1), torch.full(hit.shape[:2], S, device=self.dev))
        return torch.clamp((first.float() + 1) * self.cfg.ray_step, max=self.cfg.ray_range)

    def observe(self):
        c = self.cfg
        rays = self.cast()
        self._rays = rays
        noisy = rays + c.ray_noise * torch.randn(rays.shape, generator=self.g, device=self.dev)
        drop = torch.rand(rays.shape, generator=self.g, device=self.dev) < c.ray_dropout
        noisy = torch.where(drop, torch.full_like(noisy, c.ray_range), noisy).clamp(0, c.ray_range)
        gx, gy = self.goal_xy(self.room, self.goal)
        dx, dy = gx - self.x, gy - self.y
        gb = torch.atan2(dy, dx) - self.yaw
        gd = torch.hypot(dx, dy)
        # look-ahead point along the geodesic (the planner's waypoint at deployment)
        ang = self.sub_ang[None, :]
        sx = self.x[:, None] + c.sub_radius * torch.cos(ang)
        sy = self.y[:, None] + c.sub_radius * torch.sin(ang)
        sd = self.geo_dist(self.room[:, None].expand_as(sx), self.goal[:, None].expand_as(sx), sx, sy)
        k = torch.argmin(sd, dim=1)
        sb = self.sub_ang[k] - self.yaw
        near = gd < c.sub_radius
        sb = torch.where(near | ~torch.isfinite(sd.min(1).values), gb, sb)
        return torch.cat([
            noisy / c.ray_range,
            torch.clamp(gd / 5.0, max=2.0)[:, None], torch.cos(gb)[:, None], torch.sin(gb)[:, None],
            torch.cos(sb)[:, None], torch.sin(sb)[:, None],
            (self.v / CALIBRATED["v_max"])[:, None], (self.w / 2.0)[:, None],
            self.hist.reshape(self.N, -1),
        ], dim=1)

    # ── step ───────────────────────────────────────────────────────────────
    def step(self, actions: torch.Tensor):
        c, dt = self.cfg, self.cfg.dt
        a = actions.clamp(-1, 1)
        prev = self.hist[:, -1].clone()
        self.abuf = torch.roll(self.abuf, 1, dims=1); self.abuf[:, 0] = a
        ap = self.abuf[torch.arange(self.N, device=self.dev), self.delay]
        v_cmd = torch.where(ap[:, 0] >= 0, ap[:, 0] * self.p["v_max"], ap[:, 0] * self.p["v_rev"])
        w_cmd = ap[:, 1] * self.p["w_max"]
        alpha = 1 - torch.exp(-dt / self.p["tau"])
        self.v = self.v + torch.clamp((v_cmd - self.v) * alpha, -c.a_max * dt, c.a_max * dt)
        self.w = self.w + (w_cmd - self.w) * alpha
        yaw_mid = self.yaw + 0.5 * self.w * dt
        self.x = self.x + self.v * torch.cos(yaw_mid) * dt
        self.y = self.y + self.v * torch.sin(yaw_mid) * dt
        self.yaw = torch.remainder(self.yaw + self.w * dt + math.pi, 2 * math.pi) - math.pi
        self.hist = torch.roll(self.hist, -1, dims=1); self.hist[:, -1] = a
        self.steps += 1

        f, inb = self._flat(self.room, self.x, self.y)
        on_drv = inb & self.drv.reshape(len(self.rooms), -1)[self.room, f]
        d_now = self.geo_dist(self.room, self.goal, self.x, self.y)
        collision = ~on_drv | ~torch.isfinite(d_now)
        success = ~collision & (d_now < c.goal_tol)
        timeout = ~collision & ~success & (self.steps >= c.max_steps)
        prog = torch.where(collision, torch.zeros_like(d_now), self.d_prev - d_now)
        prog = torch.where(self.v < 0, 0.5 * prog, prog)
        rays = self.cast()
        clear = rays.min(1).values - c.rover_radius
        da = ((a - prev) ** 2).sum(1)
        stall = (self.v.abs() < 0.03) & (self.w.abs() < 0.1)
        # stopping distance: what the rover covers before a stop command can act, plus braking
        lag = self.delay.float() * dt + self.p["tau"]
        stop = self.v.abs() * lag + self.v ** 2 / (2 * c.brake)
        n4 = c.n_rays // 12                                     # +-30 deg sector
        front = torch.cat([rays[:, : n4 + 1], rays[:, -n4:]], 1).min(1).values - c.rover_radius
        back = rays[:, c.n_rays // 2 - n4: c.n_rays // 2 + n4 + 1].min(1).values - c.rover_radius
        ahead = torch.where(self.v >= 0, front, back)
        intrude = torch.clamp(stop - ahead, min=0) / torch.clamp(stop, min=1e-3)
        r = (c.w_progress * prog + c.w_time + c.w_action_rate * da
             + c.w_clearance * torch.clamp(c.clear_margin - clear, min=0) / c.clear_margin
             + c.w_stopping * intrude
             + c.w_stall * stall.float() + c.w_reverse * torch.clamp(-a[:, 0], min=0)
             + c.r_success * success.float() + c.r_collision * collision.float())
        self.d_prev = torch.where(torch.isfinite(d_now), d_now, self.d_prev)
        self.ep_ret += r; self.ep_len += 1
        self.ep_speed += self.v.abs(); self.ep_jerk += da.sqrt()
        done = collision | success | timeout
        if done.any():
            ids = torch.nonzero(done).squeeze(1)
            L = self.ep_len[ids]
            self.stats.append({
                "episodes": float(len(ids)),
                "success": float(success[ids].float().sum()), "collision": float(collision[ids].float().sum()),
                "timeout": float(timeout[ids].float().sum()), "return": float(self.ep_ret[ids].sum()),
                "length": float(L.sum()), "speed": float((self.ep_speed[ids] / L).sum()),
                "jerk": float((self.ep_jerk[ids] / L).sum()),
            })
            self.reset_idx(ids)
        return self.observe(), r, done, timeout

    def pop_stats(self) -> Dict[str, float]:
        if not self.stats:
            return {}
        tot = {k: sum(s[k] for s in self.stats) for k in self.stats[0]}
        n = max(tot.pop("episodes"), 1.0)
        self.stats = []
        return {"episodes": n, **{k: v / n for k, v in tot.items()}}
