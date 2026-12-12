"""Turn a room scan (.usdz from Polycam or Apple RoomPlan) into a sim-ready scout room.

Scans arrive Y-up, with no defaultPrim and an arbitrary origin (RoomPlan puts it about
1.4 m above the floor). Isaac Lab wants Z-up, metres, a defaultPrim, the floor at z = 0,
and for the ray-cast RL teacher one static mesh to cast against. Per scan this writes:

  <out>/<name>/scan.usdz        the original scan, untouched (textures, semantics); a .usda
                                or .usdc source keeps its own extension
  <out>/<name>/room.usda        defaultPrim /Room: the scan referenced and re-posed to Z-up,
                                floor at z = 0, centred; plus /Room/Collision, a merged,
                                vertex-clustered triangle mesh with UsdPhysics collision
                                (purpose "guide", so it is invisible to cameras)
  <out>/<name>/collision.npz    the same collision mesh as numpy (vertices, faces) for warp
                                ray casting without loading USD
  <out>/<name>/occupancy.png    top-down map, 5 cm cells, ROS map_server colours
                                (254 free floor, 0 obstacle in the rover's height band,
                                205 unknown); occupancy.yaml beside it
  <out>/<name>/meta.json        floor height, transform, sizes, free and drivable area,
                                RoomPlan object labels with their centres (room frame)

Run with usd-core + numpy + pillow (no Isaac needed):
  python -m sim.room_prep scans/*.usdz --out sim/rooms
"""
from __future__ import annotations

import argparse
import json
import math
import re
import shutil
from collections import deque
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np

try:
    from pxr import Gf, Sdf, Usd, UsdGeom, UsdPhysics, Vt
except ImportError as e:  # pragma: no cover
    raise SystemExit("room_prep needs usd-core: pip install usd-core") from e


@dataclass
class PrepConfig:
    cell_m: float = 0.05            # occupancy resolution
    cluster_m: float = 0.03         # collision-mesh vertex clustering
    band_lo_m: float = 0.03         # obstacle band: above floor bumps ...
    band_hi_m: float = 0.40         # ... and below what a ~25 cm rover could pass under
    floor_tol_m: float = 0.04       # floor samples within this of z = 0
    rover_radius_m: float = 0.15    # inflation for the "drivable" area
    sample_m: float = 0.02          # surface sampling step for rasterising


# ── geometry ────────────────────────────────────────────────────────────────
def _yup_to_zup(p: np.ndarray) -> np.ndarray:
    """Rotate +90 deg about X: (x, y, z) -> (x, -z, y)."""
    return np.stack([p[:, 0], -p[:, 2], p[:, 1]], axis=1)


def collect_triangles(stage: Usd.Stage) -> Tuple[np.ndarray, np.ndarray, List[dict]]:
    """World-space vertices and fan-triangulated faces of every mesh, plus per-mesh info."""
    xc = UsdGeom.XformCache(Usd.TimeCode.Default())
    verts, faces, info = [], [], []
    base = 0
    for prim in stage.Traverse():
        if not prim.IsA(UsdGeom.Mesh):
            continue
        if UsdGeom.Imageable(prim).ComputeVisibility() == UsdGeom.Tokens.invisible:
            continue
        mesh = UsdGeom.Mesh(prim)
        pts = mesh.GetPointsAttr().Get()
        counts = mesh.GetFaceVertexCountsAttr().Get()
        idx = mesh.GetFaceVertexIndicesAttr().Get()
        if not pts or not counts:
            continue
        m = np.array(xc.GetLocalToWorldTransform(prim), dtype=np.float64)    # row-vector convention
        p = np.asarray(pts, dtype=np.float64)
        p = np.c_[p, np.ones(len(p))] @ m
        p = p[:, :3] / p[:, 3:4]
        counts = np.asarray(counts); idx = np.asarray(idx)
        tri = []
        off = 0
        for c in counts:                      # fan triangulation
            for k in range(1, c - 1):
                tri.append((idx[off], idx[off + k], idx[off + k + 1]))
            off += c
        tri = np.asarray(tri, dtype=np.int64).reshape(-1, 3)
        verts.append(p); faces.append(tri + base); base += len(p)
        info.append({"path": str(prim.GetPath()), "name": prim.GetName(),
                     "parent": prim.GetParent().GetName(), "tris": int(len(tri))})
    if not verts:
        raise ValueError("scan has no meshes")
    return np.concatenate(verts), np.concatenate(faces), info


def tri_normals_areas(v: np.ndarray, f: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    a, b, c = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
    n = np.cross(b - a, c - a)
    area2 = np.linalg.norm(n, axis=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        n = n / area2[:, None]
    return np.nan_to_num(n), area2 / 2.0


def find_floor_z(v: np.ndarray, f: np.ndarray, search_m: float = 0.6) -> float:
    """Height with the most up-facing area in the lowest `search_m` of the scan (Z-up)."""
    n, area = tri_normals_areas(v, f)
    zc = v[f].mean(axis=1)[:, 2]
    zmin = float(v[:, 2].min())
    sel = (np.abs(n[:, 2]) > 0.9) & (zc < zmin + search_m)
    if not sel.any():
        return zmin
    bins = np.arange(zmin, zmin + search_m + 0.01, 0.01)
    hist, edges = np.histogram(zc[sel], bins=bins, weights=area[sel])
    i = int(np.argmax(hist))
    m = (zc[sel] >= edges[i]) & (zc[sel] < edges[i + 1])
    return float(np.average(zc[sel][m], weights=area[sel][m]))


def cluster_mesh(v: np.ndarray, f: np.ndarray, cell: float) -> Tuple[np.ndarray, np.ndarray]:
    """Vertex-clustering decimation: snap to a grid, merge, drop degenerate/duplicate faces."""
    key = np.floor(v / cell).astype(np.int64)
    uniq, inv = np.unique(key, axis=0, return_inverse=True)
    inv = inv.reshape(-1)
    nv = np.zeros((len(uniq), 3)); cnt = np.zeros(len(uniq))
    np.add.at(nv, inv, v); np.add.at(cnt, inv, 1)
    nv /= cnt[:, None]
    nf = inv[f]
    ok = (nf[:, 0] != nf[:, 1]) & (nf[:, 1] != nf[:, 2]) & (nf[:, 0] != nf[:, 2])
    nf = nf[ok]
    nf = np.unique(np.sort(nf, axis=1), axis=0) if len(nf) else nf
    return nv.astype(np.float32), nf.astype(np.int32)


def sample_surface(v: np.ndarray, f: np.ndarray, step: float) -> Tuple[np.ndarray, np.ndarray]:
    """Points on every triangle about `step` apart (grid in barycentric coords); per-point
    triangle index. Large wall triangles get many points, slivers get their vertices."""
    a, b, c = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
    longest = np.maximum(np.linalg.norm(b - a, axis=1),
                         np.maximum(np.linalg.norm(c - b, axis=1), np.linalg.norm(a - c, axis=1)))
    k = np.clip(np.ceil(longest / step).astype(int), 1, 400)
    pts, tid = [], []
    for kk in np.unique(k):
        sel = np.where(k == kk)[0]
        i, j = np.meshgrid(np.arange(kk + 1), np.arange(kk + 1), indexing="ij")
        m = (i + j) <= kk
        u = (i[m] / kk)[None, :, None]; w = (j[m] / kk)[None, :, None]
        p = a[sel][:, None, :] * (1 - u - w) + b[sel][:, None, :] * u + c[sel][:, None, :] * w
        pts.append(p.reshape(-1, 3)); tid.append(np.repeat(sel, p.shape[1]))
    return np.concatenate(pts), np.concatenate(tid)


# ── occupancy ───────────────────────────────────────────────────────────────
def occupancy(v: np.ndarray, f: np.ndarray, cfg: PrepConfig):
    n, _ = tri_normals_areas(v, f)
    pts, tid = sample_surface(v, f, cfg.sample_m)
    xy0 = v[:, :2].min(axis=0) - 0.2
    xy1 = v[:, :2].max(axis=0) + 0.2
    W, H = (np.ceil((xy1 - xy0) / cfg.cell_m).astype(int) + 1)
    ix = ((pts[:, 0] - xy0[0]) / cfg.cell_m).astype(int)
    iy = ((pts[:, 1] - xy0[1]) / cfg.cell_m).astype(int)
    z = pts[:, 2]
    floor = (np.abs(z) <= cfg.floor_tol_m) & (n[tid, 2] > 0.8)
    obst = (z >= cfg.band_lo_m) & (z <= cfg.band_hi_m)
    grid = np.full((H, W), 205, np.uint8)
    grid[iy[floor], ix[floor]] = 254
    grid[iy[obst], ix[obst]] = 0
    # fill single-cell holes in the floor (sampling gaps), never over obstacles
    free = grid == 254
    nb = np.zeros_like(free, dtype=int)
    for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        nb += np.roll(np.roll(free, dy, 0), dx, 1)
    grid[(grid == 205) & (nb >= 3)] = 254
    return grid, xy0


def inflate(occ: np.ndarray, r_cells: int) -> np.ndarray:
    out = occ.copy()
    for dy in range(-r_cells, r_cells + 1):
        for dx in range(-r_cells, r_cells + 1):
            if dx * dx + dy * dy <= r_cells * r_cells:
                out |= np.roll(np.roll(occ, dy, 0), dx, 1)
    return out


def largest_component(mask: np.ndarray) -> np.ndarray:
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


# ── USD output ──────────────────────────────────────────────────────────────
def write_room_usda(path: Path, scan_ref: str, scan_root: str, src_up: str, mpu: float,
                    shift: Tuple[float, float, float], cv: np.ndarray, cf: np.ndarray):
    stage = Usd.Stage.CreateNew(str(path))
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z)
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    room = UsdGeom.Xform.Define(stage, "/Room")
    stage.SetDefaultPrim(room.GetPrim())
    Usd.ModelAPI(room.GetPrim()).SetKind("component")
    scan = UsdGeom.Xform.Define(stage, "/Room/Scan")
    scan.GetPrim().GetReferences().AddReference(scan_ref, Sdf.Path(scan_root))
    xf = UsdGeom.XformCommonAPI(scan)
    xf.SetTranslate(Gf.Vec3d(*shift))
    if src_up == "Y":
        xf.SetRotate(Gf.Vec3f(90.0, 0.0, 0.0), UsdGeom.XformCommonAPI.RotationOrderXYZ)
    if mpu != 1.0:                                   # common API order: T * R * S
        xf.SetScale(Gf.Vec3f(mpu, mpu, mpu))
    col = UsdGeom.Mesh.Define(stage, "/Room/Collision")
    col.CreatePointsAttr(Vt.Vec3fArray.FromNumpy(cv.astype(np.float32)))
    col.CreateFaceVertexCountsAttr(Vt.IntArray([3] * len(cf)))
    col.CreateFaceVertexIndicesAttr(Vt.IntArray.FromNumpy(cf.reshape(-1).astype(np.int32)))
    col.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
    col.CreatePurposeAttr(UsdGeom.Tokens.guide)
    UsdPhysics.CollisionAPI.Apply(col.GetPrim())
    UsdPhysics.MeshCollisionAPI.Apply(col.GetPrim()).CreateApproximationAttr(UsdPhysics.Tokens.none)
    stage.GetRootLayer().Save()


ROOMPLAN_SKIP = re.compile(r"^(wall|joint|floor|window|door|opening)", re.I)


def roomplan_labels(info: List[dict], v: np.ndarray, f: np.ndarray, starts: np.ndarray) -> List[dict]:
    out = []
    for k, m in enumerate(info):
        name = m["name"] if not m["name"].lower().startswith("mesh") else m["parent"]
        if ROOMPLAN_SKIP.match(name) or name.lower() in ("geom", "object"):
            continue
        tri = f[starts[k]: starts[k] + m["tris"]]
        p = v[np.unique(tri)]
        lo, hi = p.min(axis=0), p.max(axis=0)
        out.append({"name": re.sub(r"\d+$", "", name), "center": np.round((lo + hi) / 2, 3).tolist(),
                    "size": np.round(hi - lo, 3).tolist()})
    return out


def prep_scan(src: Path, out_root: Path, cfg: PrepConfig = PrepConfig()) -> dict:
    stage = Usd.Stage.Open(str(src))
    up = UsdGeom.GetStageUpAxis(stage)
    mpu = UsdGeom.GetStageMetersPerUnit(stage) or 1.0
    roots = [p for p in stage.GetPseudoRoot().GetChildren()]
    root = stage.GetDefaultPrim() or roots[0]
    v, f, info = collect_triangles(stage)
    v = v * mpu
    vz = _yup_to_zup(v) if up == "Y" else v
    floor = find_floor_z(vz, f)
    lo, hi = vz.min(axis=0), vz.max(axis=0)
    cx, cy = (lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2
    shift = (-cx, -cy, -floor)
    vr = vz + np.array(shift)
    cv, cf = cluster_mesh(vr, f, cfg.cluster_m)
    grid, xy0 = occupancy(vr, f, cfg)
    occ = grid == 0
    free = grid == 254
    drivable = free & ~inflate(occ, int(math.ceil(cfg.rover_radius_m / cfg.cell_m)))
    reach = largest_component(drivable)

    name = re.sub(r"[^A-Za-z0-9_]+", "_", src.stem)
    d = out_root / name
    d.mkdir(parents=True, exist_ok=True)
    scan_name = f"scan{src.suffix.lower()}"
    shutil.copy2(src, d / scan_name)
    write_room_usda(d / "room.usda", f"./{scan_name}", str(root.GetPath()), up, mpu, shift, cv, cf)
    np.savez_compressed(d / "collision.npz", vertices=cv, faces=cf)
    from PIL import Image
    img = grid.copy()
    Image.fromarray(img[::-1]).save(d / "occupancy.png")         # row 0 = top = max y
    Image.fromarray(np.where(reach, 254, np.where(occ, 0, 205)).astype(np.uint8)[::-1]).save(d / "drivable.png")
    (d / "occupancy.yaml").write_text(
        f"image: occupancy.png\nresolution: {cfg.cell_m}\norigin: [{xy0[0]:.3f}, {xy0[1]:.3f}, 0.0]\n"
        f"negate: 0\noccupied_thresh: 0.65\nfree_thresh: 0.196\nmode: trinary\n")
    starts = np.cumsum([0] + [m["tris"] for m in info])[:-1]
    meta = {
        "source": src.name, "source_up_axis": up, "meters_per_unit": mpu,
        "kind": "roomplan" if any(m["name"].startswith(("wall", "floor_")) for m in info) else "photogrammetry",
        "floor_height_in_source_m": round(float(floor), 3),
        "transform": {"rotate_x_deg": 90.0 if up == "Y" else 0.0, "translate": [round(s, 4) for s in shift]},
        "size_m": np.round(vr.max(axis=0) - vr.min(axis=0), 3).tolist(),
        "visual": {"meshes": len(info), "triangles": int(len(f))},
        "collision": {"vertices": int(len(cv)), "triangles": int(len(cf)), "cluster_m": cfg.cluster_m},
        "occupancy": {"cell_m": cfg.cell_m, "shape_hw": list(grid.shape), "origin_xy": np.round(xy0, 3).tolist(),
                      "free_m2": round(float(free.sum()) * cfg.cell_m ** 2, 2),
                      "obstacle_m2": round(float(occ.sum()) * cfg.cell_m ** 2, 2),
                      "drivable_m2": round(float(reach.sum()) * cfg.cell_m ** 2, 2),
                      "band_m": [cfg.band_lo_m, cfg.band_hi_m], "rover_radius_m": cfg.rover_radius_m},
        "objects": roomplan_labels(info, vr, f, starts),
        "config": asdict(cfg),
    }
    (d / "meta.json").write_text(json.dumps(meta, indent=2))
    return meta


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("scans", nargs="+")
    ap.add_argument("--out", default="sim/rooms")
    ap.add_argument("--band-hi", type=float, default=PrepConfig.band_hi_m)
    ap.add_argument("--rover-radius", type=float, default=PrepConfig.rover_radius_m)
    a = ap.parse_args(argv)
    cfg = PrepConfig(band_hi_m=a.band_hi, rover_radius_m=a.rover_radius)
    for s in a.scans:
        m = prep_scan(Path(s), Path(a.out), cfg)
        o = m["occupancy"]
        print(f"{m['source']}: {m['kind']}, {m['size_m']} m, floor {m['floor_height_in_source_m']} m in source, "
              f"collision {m['collision']['triangles']} tris (from {m['visual']['triangles']}), "
              f"free {o['free_m2']} m2, drivable {o['drivable_m2']} m2, objects {len(m['objects'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
