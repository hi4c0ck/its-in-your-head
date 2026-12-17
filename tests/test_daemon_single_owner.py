"""Regression: the shared ONNX daemon is a SINGLE cross-process singleton.

Root cause this pins down: the spawn lock used to be per-``model_dir``
(``shared_model_dir()`` resolves to a different path string per Hermes
context -- the global-home junction path vs a profile-home path -- so two
concurrent ``ensure_daemon()`` callers took two DIFFERENT lock files and
BOTH spawned, leaving two daemons on the one ``iwyh-onnx`` pipe.

The fix keys the lock by the global pipe name under the per-user temp dir,
so every context serializes on ONE lock file. These tests prove:

* the lock path is context-independent (stable, pipe-keyed); and
* two real OS processes calling ``ensure_daemon()`` concurrently yield
  exactly ONE spawn (the winner spawns, the loser re-checks under the lock
  and just connects).

The cross-process test runs on a test-local lock file (no real WMI spawn,
no real ONNX model, no contention with the production lock) but exercises
the real msvcrt cross-process locking mechanism.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_IS_WIN = (sys.platform == "win32")
_SKIP_NO_WIN = pytest.mark.skipif(not _IS_WIN,
                                 reason="msvcrt cross-process lock is Windows-only")


def test_global_lock_path_is_context_independent():
    """The lock is one global, pipe-keyed file -- not per model_dir/context."""
    from perception import daemon_spawn as ds
    p = ds._global_lock_path()
    assert p == ds._global_lock_path()  # stable across calls
    assert p.name.endswith("iwyh-onnx-daemon.lock")
    # It lives in the per-user temp dir (shared by every Hermes context
    # that runs as the same OS user), not under a context-dependent root.
    import tempfile
    assert p.parent == Path(tempfile.gettempdir())


# -- driver: runs in a child process, patches the fakes, calls ensure_daemon --
_DRIVER = r'''
import sys, os, json, time, pathlib
sys.path.insert(0, os.environ["IWYH_REPO"])
from perception import daemon_spawn as ds
from types import SimpleNamespace

tmp = pathlib.Path(os.environ["IWYH_TEST_TMP"])
flag = tmp / "pipe_up.flag"
log = pathlib.Path(os.environ["IWYH_SPAWN_LOG"])
model_dir = pathlib.Path(os.environ["IWYH_MODEL_DIR"])
lockp = pathlib.Path(os.environ["IWYH_LOCK_PATH"])
delay = float(os.environ.get("IWYH_SPAWN_DELAY", "0.4"))

def fake_reachable(timeout_s=2.0):
    return flag.exists()

def fake_spawn():
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"spawn_pid": os.getpid()}) + "\n")
    time.sleep(delay)          # model-load latency: window where a 2nd caller
    flag.write_text("1")       # re-checks under the lock and must NOT spawn
    return 424242

fake_pc = SimpleNamespace()
class _FakePipeClient:
    def __init__(self, name, buf_size=65536): self.name = name
    def connect(self, wait_s=15.0): pass
    def ping(self): return {"ok": True}
    def request(self, req): return {"ok": True}
    def close(self): pass
fake_pc.PipeClient = _FakePipeClient

# Patch the fakes (ensure_daemon looks these up as module globals).
ds.shared_model_dir = lambda: model_dir
ds._session_of_pid = lambda pid: 1
ds.pipe_is_reachable = fake_reachable
ds.spawn_daemon_wmi = fake_spawn
ds.pipe_client = fake_pc
# Isolate the cross-process lock to this test's file (no prod contention).
ds._global_lock_path = lambda: lockp

ds.ensure_daemon()
print("driver-ok")
'''


def _run_drivers(n: int, tmp_path: Path, preset_pipe_up: bool = False) -> int:
    spawn_log = tmp_path / "spawn.log"
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    lockp = tmp_path / "iwyh-test-daemon.lock"
    if preset_pipe_up:
        (tmp_path / "pipe_up.flag").write_text("1")
    env = os.environ.copy()
    env.update({
        "IWYH_REPO": str(ROOT),
        "IWYH_TEST_TMP": str(tmp_path),
        "IWYH_SPAWN_LOG": str(spawn_log),
        "IWYH_MODEL_DIR": str(model_dir),
        "IWYH_LOCK_PATH": str(lockp),
        "IWYH_SPAWN_DELAY": "0.4",
    })
    procs = [subprocess.Popen([sys.executable, "-c", _DRIVER], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) for _ in range(n)]
    outs = [p.communicate(timeout=60) for p in procs]
    for stdout, stderr in outs:
        assert "driver-ok" in stdout, (stdout, stderr)
    if not spawn_log.exists():
        return 0
    return sum(1 for line in spawn_log.read_text().splitlines() if line.strip())


@_SKIP_NO_WIN
def test_two_concurrent_ensure_daemon_spawn_once(tmp_path):
    """Two real OS processes racing ensure_daemon -> exactly ONE daemon spawn."""
    spawns = _run_drivers(2, tmp_path)
    assert spawns == 1, f"expected exactly 1 spawn, got {spawns}"


@_SKIP_NO_WIN
def test_concurrent_ensure_daemon_no_spawn_when_pipe_up(tmp_path):
    """Pipe already up: concurrent callers connect, zero spawns."""
    spawns = _run_drivers(2, tmp_path, preset_pipe_up=True)
    assert spawns == 0, f"expected 0 spawns when the pipe is already up, got {spawns}"
