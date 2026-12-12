"""sim.nav_env: geodesic fields, ray casting, dynamics with delay, collisions, PPO smoke."""
import math

import numpy as np
import pytest

torch = pytest.importorskip("torch")

from sim import nav_env as ne  # noqa: E402
from sim.ppo import PPOCfg, train  # noqa: E402

CELL = 0.05


def _room(name="box", w_m=4.0, h_m=3.0, inner_wall=False):
    """Walled rectangle (1 cell walls); optional wall across the middle with a gap at the top."""
    H, W = int(h_m / CELL), int(w_m / CELL)
    wall = np.zeros((H, W), bool)
    wall[0, :] = wall[-1, :] = wall[:, 0] = wall[:, -1] = True
    if inner_wall:
        wall[: int(0.75 * H), W // 2] = True           # gap in the top quarter
    return ne.room_from_grid(name, wall, origin=(0.0, 0.0), cell=CELL, rover_radius=0.15)


def test_geodesic_goes_around_a_wall():
    r = _room(inner_wall=True)
    drv = torch.as_tensor(r.drivable)
    H, W = r.wall.shape
    goal = torch.tensor([[H // 4, W // 2 - 10]])        # left of the wall, low
    f = ne.geodesic_fields(drv, goal, CELL)[0]
    straight = f[H // 4, W // 2 - 5].item()             # same side, 5 cells away (outside inflation)
    across = f[H // 4, W // 2 + 10].item()              # other side: must go round the gap
    assert abs(straight - 5 * CELL) < 1e-4
    assert across > 2 * (0.75 * 3.0 - 0.75)              # at least up to the gap and back down
    assert math.isinf(f[0, 0].item())                    # wall cell


def test_ray_distance_to_wall_and_forward_drive_with_delay():
    env = ne.NavEnv([_room()], 1, "cpu", ne.EnvCfg(ray_noise=0.0, ray_dropout=0.0), goals_per_room=4)
    env.x[:] = 1.0; env.y[:] = 1.5; env.yaw[:] = 0.0
    env.delay[:] = 3; env.p["tau"][:] = 0.1; env.p["v_max"][:] = 0.6
    rays = env.cast()[0]
    assert abs(rays[0].item() - 2.95) <= 0.06            # east wall at x = 3.95 m (cell 79)
    assert abs(rays[env.cfg.n_rays // 2].item() - 1.0) <= 0.06   # west wall: the 180 deg ray, 1 m away
    xs = []
    for _ in range(12):
        env.step(torch.tensor([[1.0, 0.0]]))
        xs.append(env.x.item())
    assert xs[2] == pytest.approx(1.0, abs=1e-6)         # nothing moves during the 3-step delay
    assert xs[-1] > 1.3                                  # then it drives forward ...
    assert abs(env.y.item() - 1.5) < 1e-5                # ... in a straight line


def test_driving_into_a_wall_is_a_collision():
    env = ne.NavEnv([_room()], 1, "cpu", ne.EnvCfg(), goals_per_room=4)
    env.x[:] = 3.6; env.y[:] = 1.5; env.yaw[:] = 0.0; env.delay[:] = 1; env.p["tau"][:] = 0.08
    hit = False
    for _ in range(20):
        _, r, done, _ = env.step(torch.tensor([[1.0, 0.0]]))
        if done.item():
            hit = r.item() < -50
            break
    assert hit


def test_ppo_smoke_improves_return():
    env = ne.NavEnv([_room(w_m=3.0, h_m=3.0)], 64, "cpu", ne.EnvCfg(goal_min=0.5, goal_max=2.0), goals_per_room=8)
    rows = []
    train(env, 25, PPOCfg(steps_per_env=32), log=rows.append)
    first = np.mean([r["step_reward"] for r in rows[:5]])
    last = np.mean([r["step_reward"] for r in rows[-5:]])
    assert last > first


def test_delay_curriculum_ceiling_limits_sampled_delays():
    cfg = ne.EnvCfg(delay_steps=(1, 20), delay_max_now=4)
    env = ne.NavEnv([_room()], 256, "cpu", cfg, goals_per_room=4, seed=0)
    env.reset_all()
    assert int(env.delay.max()) <= 4 and int(env.delay.min()) >= 1
    cfg.delay_max_now = 20                       # the trainer raises it in place
    env.reset_all()
    assert int(env.delay.max()) > 4 and int(env.delay.max()) <= 20
    assert env.abuf.shape[1] == 21               # buffer sized for the full range from the start


def test_exploration_noise_is_capped():
    from sim import ppo
    m = ppo.ActorCritic(10, 2, ppo.PPOCfg())
    with torch.no_grad():
        m.log_std.fill_(3.0)                     # std e^3 = 20 before the cap
    d = m.dist(torch.zeros(4, 10))
    assert float(d.stddev.max()) <= 1.0 + 1e-6


def test_exploration_noise_can_come_back_down_from_the_cap():
    """The bound is a projection after each step, so a parameter at the cap still gets gradient."""
    from sim import ppo
    cfg = PPOCfg(max_std=0.8, ent_coef=0.0)
    m = ppo.ActorCritic(4, 2, cfg)
    with torch.no_grad():
        m.log_std.fill_(5.0)
        m.log_std.clamp_(math.log(cfg.min_std), math.log(cfg.max_std))
    d = m.dist(torch.zeros(8, 4))
    (-d.log_prob(torch.zeros(8, 2)).sum()).backward()    # samples at the mean pull the noise down
    assert m.log_std.grad is not None and float(m.log_std.grad.abs().sum()) > 0
