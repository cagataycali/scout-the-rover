"""Isaac Lab tiled-camera throughput in scout's rooms (run inside nvcr.io/nvidia/isaac-lab).

For each room and env count: clone the room per env, put one TiledCamera per env at scout's
camera height in a random drivable spot (from occupancy.png), move the cameras every step,
render RGB + depth, and report frames/s and GPU memory. Saves a contact sheet of frames.

  /isaac-lab/isaaclab.sh -p sim/isaac_camera_bench.py --rooms rooms_usd --envs 16 64 256 1024
"""
from __future__ import annotations

import argparse
import json
import math
import time
import traceback
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--rooms", default="rooms_usd")
ap.add_argument("--only", nargs="*", default=[])
ap.add_argument("--envs", type=int, nargs="+", default=[16, 64, 256, 1024])
ap.add_argument("--width", type=int, default=320)
ap.add_argument("--height", type=int, default=180)
ap.add_argument("--steps", type=int, default=60)
ap.add_argument("--cam-z", type=float, default=0.12)
ap.add_argument("--out", default="bench_out")
args = ap.parse_args()

from isaaclab.app import AppLauncher  # noqa: E402

app = AppLauncher(headless=True, enable_cameras=True).app

import numpy as np  # noqa: E402
import torch  # noqa: E402
from PIL import Image  # noqa: E402

import isaaclab  # noqa: E402
import isaaclab.sim as sim_utils  # noqa: E402
from isaaclab.assets import AssetBaseCfg  # noqa: E402
from isaaclab.scene import InteractiveScene, InteractiveSceneCfg  # noqa: E402
from isaaclab.sensors import TiledCameraCfg  # noqa: E402
from isaaclab.utils import configclass  # noqa: E402

out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
print("isaaclab", getattr(isaaclab, "__version__", "?"), "torch", torch.__version__, flush=True)


def drivable_points(room_dir: Path, n: int, rng) -> np.ndarray:
    img = np.array(Image.open(room_dir / "drivable.png"))[::-1]
    meta = json.loads((room_dir / "meta.json").read_text())["occupancy"]
    ys, xs = np.nonzero(img == 254)
    k = rng.integers(0, len(ys), n)
    ox, oy = meta["origin_xy"]; c = meta["cell_m"]
    return np.stack([ox + (xs[k] + 0.5) * c, oy + (ys[k] + 0.5) * c], 1)


def run(room_dir: Path, n_envs: int) -> dict:
    usd = str((room_dir / "room.usda").resolve())
    size = json.loads((room_dir / "meta.json").read_text())["size_m"]

    @configclass
    class SceneCfg(InteractiveSceneCfg):
        room = AssetBaseCfg(prim_path="{ENV_REGEX_NS}/Room", spawn=sim_utils.UsdFileCfg(usd_path=usd))
        dome = AssetBaseCfg(prim_path="/World/Dome", spawn=sim_utils.DomeLightCfg(intensity=1200.0))
        sun = AssetBaseCfg(prim_path="/World/Sun", spawn=sim_utils.DistantLightCfg(intensity=1500.0))
        camera = TiledCameraCfg(
            prim_path="{ENV_REGEX_NS}/Cam",
            offset=TiledCameraCfg.OffsetCfg(pos=(0.0, 0.0, args.cam_z), rot=(1.0, 0.0, 0.0, 0.0), convention="world"),
            data_types=["rgb", "distance_to_image_plane"],
            spawn=sim_utils.PinholeCameraCfg(focal_length=10.0, horizontal_aperture=20.0, clipping_range=(0.05, 30.0)),
            width=args.width, height=args.height)

    sim = sim_utils.SimulationContext(sim_utils.SimulationCfg(dt=0.1, device="cuda:0"))
    spacing = float(max(size[0], size[1]) + 2.0)
    t0 = time.time()
    scene = InteractiveScene(SceneCfg(num_envs=n_envs, env_spacing=spacing, replicate_physics=False))
    sim.reset()
    t_build = time.time() - t0
    cam = scene["camera"]
    rng = np.random.default_rng(0)
    origins = scene.env_origins
    torch.cuda.synchronize(); torch.cuda.reset_peak_memory_stats()

    def place():
        xy = torch.as_tensor(drivable_points(room_dir, n_envs, rng), dtype=torch.float32, device=origins.device)
        pos = origins.clone(); pos[:, :2] += xy; pos[:, 2] = args.cam_z
        yaw = torch.rand(n_envs, device=origins.device) * 2 * math.pi
        q = torch.stack([torch.cos(yaw / 2), torch.zeros_like(yaw), torch.zeros_like(yaw), torch.sin(yaw / 2)], 1)
        cam.set_world_poses(pos, q, convention="world")

    for _ in range(5):                                       # warm-up (shader compile, BVH build)
        place(); sim.step(); scene.update(0.1)
    torch.cuda.synchronize(); t1 = time.time()
    for _ in range(args.steps):
        place(); sim.step(); scene.update(0.1)
        rgb = cam.data.output["rgb"]
    torch.cuda.synchronize(); dt = time.time() - t1
    rgb = cam.data.output["rgb"]; dep = cam.data.output["distance_to_image_plane"]
    sheet = rgb[: min(8, n_envs), ..., :3].detach().cpu().numpy().astype(np.uint8)
    d = dep[: min(8, n_envs), ..., 0].detach().cpu().numpy()
    dvis = (np.clip(np.nan_to_num(d, posinf=0.0) / 6.0, 0, 1) * 255).astype(np.uint8)
    rows = [np.concatenate([sheet[i], np.repeat(dvis[i][..., None], 3, -1)], 1) for i in range(len(sheet))]
    Image.fromarray(np.concatenate(rows, 0)).save(out / f"{room_dir.name}_{n_envs}.png")
    finite = d[np.isfinite(d) & (d > 0)]
    res = {"room": room_dir.name, "envs": n_envs, "res": [args.width, args.height],
           "build_s": round(t_build, 1), "step_s": round(dt / args.steps, 4),
           "frames_per_s": round(n_envs * args.steps / dt, 1),
           "gpu_mem_peak_gb": round(torch.cuda.max_memory_allocated() / 1e9, 2),
           "gpu_mem_used_gb": round((torch.cuda.mem_get_info()[1] - torch.cuda.mem_get_info()[0]) / 1e9, 2),
           "rgb_mean": round(float(sheet.mean()), 1), "rgb_std": round(float(sheet.std()), 1),
           "depth_p5_p95_m": [round(float(np.percentile(finite, 5)), 2), round(float(np.percentile(finite, 95)), 2)] if finite.size else None}
    sim.clear_all_callbacks() if hasattr(sim, "clear_all_callbacks") else None
    sim.clear_instance()
    return res


results = []
rooms = sorted(p for p in Path(args.rooms).iterdir() if (p / "room.usda").exists())
if args.only:
    rooms = [r for r in rooms if r.name in args.only]
for room in rooms:
    for n in args.envs:
        try:
            r = run(room, n)
        except Exception as e:  # keep going: one failure must not hide the others
            r = {"room": room.name, "envs": n, "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-1500:]}
        print("BENCH", json.dumps({k: v for k, v in r.items() if k != "trace"}), flush=True)
        if "trace" in r:
            print(r["trace"], flush=True)
        results.append(r)
        (out / "bench.json").write_text(json.dumps(results, indent=2))
        if "error" in r:
            break
app.close()
