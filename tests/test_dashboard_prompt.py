"""The cockpit's per-turn prompt carries the same live state as every other face.

`agent.build_agent` and the REPL put memory, telemetry, the room map + estimated pose and the
current detections into the system prompt. The dashboard rebuilds the prompt on each turn, so it
must call the same blocks — or a cockpit turn loses where it is and what it sees after the first
turn. Importing dashboard_server starts the whole app, so this reads its source instead.
"""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BLOCKS = {"recall_block", "live_state_block", "spatial_block", "perception_block"}


def _calls_in(func_name: str) -> set[str]:
    tree = ast.parse((ROOT / "dashboard_server.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            return {
                n.func.attr
                for n in ast.walk(node)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            }
    raise AssertionError(f"{func_name} not found in dashboard_server.py")


def test_cockpit_turn_refreshes_every_live_block():
    assert BLOCKS <= _calls_in("_run_turn_blocking")


def test_fleet_relay_turn_refreshes_every_live_block():
    assert BLOCKS <= _calls_in("api_chat")
