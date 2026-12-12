"""sim.room_prep: Y-up scan -> Z-up room with the floor at z = 0, collision mesh, occupancy."""
import json

import numpy as np
import pytest

pxr = pytest.importorskip("pxr")
from pxr import Gf, Usd, UsdGeom, Vt  # noqa: E402

from sim import room_prep  # noqa: E402

FLOOR_Y = -1.4   # RoomPlan-style origin, 1.4 m above the floor


def _box(stage, path, lo, hi):
    """Axis-aligned box mesh (Y-up coords) as 6 quads."""
    x0, y0, z0 = lo; x1, y1, z1 = hi
    p = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
         (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    q = [0, 3, 2, 1, 4, 5, 6, 7, 0, 1, 5, 4, 2, 3, 7, 6, 1, 2, 6, 5, 3, 0, 4, 7]
    m = UsdGeom.Mesh.Define(stage, path)
    m.CreatePointsAttr(Vt.Vec3fArray([Gf.Vec3f(*v) for v in p]))
    m.CreateFaceVertexCountsAttr(Vt.IntArray([4] * 6))
    m.CreateFaceVertexIndicesAttr(Vt.IntArray(q))


def _scan(tmp_path, units=1.0):
    f = tmp_path / "toy_room.usda"
    st = Usd.Stage.CreateNew(str(f))
    UsdGeom.SetStageUpAxis(st, UsdGeom.Tokens.y)
    UsdGeom.SetStageMetersPerUnit(st, units)
    UsdGeom.Xform.Define(st, "/object")
    _box(st, "/object/floor_Living0", (-2, FLOOR_Y - 0.1, -1.5), (2, FLOOR_Y, 1.5))     # 4 x 3 m slab
    _box(st, "/object/sofa_rect0", (1.0, FLOOR_Y, -0.5), (1.8, FLOOR_Y + 0.8, 0.5))      # 0.8 x 1.0 m
    _box(st, "/object/wall0", (-2, FLOOR_Y, -1.55), (2, FLOOR_Y + 2.5, -1.5))
    st.GetRootLayer().Save()
    return f


def test_room_is_zup_floor_at_zero_with_obstacle(tmp_path):
    meta = room_prep.prep_scan(_scan(tmp_path), tmp_path / "out")
    assert abs(meta["floor_height_in_source_m"] - FLOOR_Y) < 0.02
    d = tmp_path / "out" / "toy_room"
    st = Usd.Stage.Open(str(d / "room.usda"))
    assert UsdGeom.GetStageUpAxis(st) == UsdGeom.Tokens.z and st.GetDefaultPrim().GetName() == "Room"
    r = UsdGeom.BBoxCache(Usd.TimeCode.Default(), ["default"]).ComputeWorldBound(
        st.GetPrimAtPath("/Room/Scan")).ComputeAlignedRange()
    assert abs(r.GetMax()[2] - 2.5) < 0.02 and abs(r.GetMin()[2] + 0.1) < 0.02     # wall top, slab bottom
    assert "PhysicsCollisionAPI" in st.GetPrimAtPath("/Room/Collision").GetAppliedSchemas()
    occ = meta["occupancy"]
    assert 9.0 < occ["free_m2"] < 12.0                        # 12 m2 floor minus the sofa footprint
    assert 0.6 < occ["obstacle_m2"] < 1.6                     # sofa 0.8 m2 + wall strip
    assert meta["objects"] and meta["objects"][0]["name"] == "sofa_rect"
    c = np.load(d / "collision.npz")
    assert c["faces"].shape[1] == 3 and len(c["faces"]) >= 24
    assert json.loads((d / "meta.json").read_text())["source_up_axis"] == "Y"


def test_centimetre_scan_is_scaled_to_metres(tmp_path):
    """Same toy room authored in cm: geometry ×100, metersPerUnit 0.01 -> identical room in metres."""
    f = tmp_path / "toy_cm.usda"
    st = Usd.Stage.CreateNew(str(f))
    UsdGeom.SetStageUpAxis(st, UsdGeom.Tokens.y)
    UsdGeom.SetStageMetersPerUnit(st, 0.01)
    UsdGeom.Xform.Define(st, "/object")
    k = 100.0
    _box(st, "/object/floor_Living0", (-2 * k, (FLOOR_Y - 0.1) * k, -1.5 * k), (2 * k, FLOOR_Y * k, 1.5 * k))
    _box(st, "/object/wall0", (-2 * k, FLOOR_Y * k, -1.55 * k), (2 * k, (FLOOR_Y + 2.5) * k, -1.5 * k))
    st.GetRootLayer().Save()
    meta = room_prep.prep_scan(f, tmp_path / "out")
    assert abs(meta["floor_height_in_source_m"] - FLOOR_Y) < 0.02
    room = Usd.Stage.Open(str(tmp_path / "out" / "toy_cm" / "room.usda"))
    r = UsdGeom.BBoxCache(Usd.TimeCode.Default(), ["default"]).ComputeWorldBound(
        room.GetPrimAtPath("/Room/Scan")).ComputeAlignedRange()
    assert abs(r.GetMax()[2] - 2.5) < 0.02 and abs(r.GetSize()[0] - 4.0) < 0.02
