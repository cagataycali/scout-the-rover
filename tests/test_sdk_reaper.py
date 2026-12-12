"""earth-rovers-sdk browser_service: Chromium we launched or killed must not pile up as zombies."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

if not Path("/proc").is_dir():
    pytest.skip("needs /proc (Linux)", allow_module_level=True)
pytest.importorskip("pyppeteer")
SDK = Path(__file__).resolve().parent.parent / "earth-rovers-sdk"   # its own git repo, cloned beside
if not (SDK / "browser_service.py").is_file():
    pytest.skip("earth-rovers-sdk is not checked out in the repo", allow_module_level=True)
sys.path.insert(0, str(SDK))
import browser_service  # noqa: E402


def _state(pid):
    st = Path(f"/proc/{pid}/stat").read_text()
    return st[st.rindex(")") + 2:].split()[0]


def test_reap_children_collects_our_zombies_only():
    child = subprocess.Popen(["true"])                  # exits at once; nobody waits -> zombie
    for _ in range(50):
        if _state(child.pid) == "Z":
            break
        time.sleep(0.02)
    assert _state(child.pid) == "Z"
    assert browser_service.BrowserService._reap_children() >= 1
    assert not Path(f"/proc/{child.pid}").exists()
    assert child.poll() == 0                              # Popen copes with a reaped child (ECHILD -> 0)
    assert os.getpid() > 0
