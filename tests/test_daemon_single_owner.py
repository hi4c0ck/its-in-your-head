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


def test_global_lock_path_is_context_independent(monkeypatch):
    """The lock is one global, pipe-keyed file under a STABLE per-user root
    (LOCALAPPDATA) -- NOT under the TMPDIR-overridden ``gettempdir()``.

    The bug this pins: ``gettempdir()`` follows ``TMPDIR``, and Hermes sets
    ``TMPDIR`` to a per-profile scratch dir, so a ``gettempdir()``-keyed lock
    silently became per-context -- two spawners took two different files and
    both spawned. The lock must not move when ``TMPDIR``/``TEMP``/``TMP``
    change.
    """
    from perception import daemon_spawn as ds
    p = ds._global_lock_path()
    assert p == ds._global_lock_path()  # stable across calls
    assert p.name.endswith("iwyh-onnx-daemon.lock")
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(var, "C:\\fake\\per-context\\scratch")
    p2 = ds._global_lock_path()
    assert p == p2, "lock path must be context-independent (not TMPDIR-keyed)"
    import os
    localapp = os.environ.get("LOCALAPPDATA")
    if localapp:
        assert p == os.path.join(localapp, "iwyh", "iwyh-onnx-daemon.lock") \
            or p == Path(localapp, "iwyh", "iwyh-onnx-daemon.lock")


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


# -- server-side single-owner (pipe_server.pipe_already_served) -------------
# The client-side ensure_daemon lock (above) stops two CONCURRENT spawners from
# both creating a daemon. But if two daemons both start in a window where the
# pipe was free, each forms its own 16-instance pool and BOTH persist. The
# server-side probe (pipe_server.run self-exits when a live owner is present)
# closes that hole. These tests exercise it with REAL named pipes (a unique
# uuid name per test, so they never touch the production iwyh-onnx pipe).

def _import_pipe_server():
    import sys
    ow = ROOT / "onnx-worker"
    if str(ow) not in sys.path:
        sys.path.insert(0, str(ow))
    import pipe_server
    return pipe_server


@_SKIP_NO_WIN
def test_pipe_already_served_probe():
    """probe: False with no owner, True once a live owner serves the pipe."""
    import time
    import uuid
    pipe_server = _import_pipe_server()
    name = "iwyh-test-" + uuid.uuid4().hex[:8]
    assert pipe_server.pipe_already_served(name, timeout_s=0.5) is False

    def _h(req):
        return {"ok": True} if req.get("op") == "ping" else None

    srv = pipe_server._Server(name, _h, max_clients=2, idle_exit_s=0.0)
    srv.start()
    try:
        for _ in range(50):
            if pipe_server.pipe_already_served(name, timeout_s=0.2):
                break
            time.sleep(0.1)
        assert pipe_server.pipe_already_served(name, timeout_s=0.5) is True
    finally:
        srv.stop()


@_SKIP_NO_WIN
def test_duplicate_daemon_run_self_exits():
    """A second run() on an already-served pipe self-exits 0, no 2nd pool."""
    import subprocess
    import time
    import uuid
    pipe_server = _import_pipe_server()
    name = "iwyh-test-" + uuid.uuid4().hex[:8]
    owner_src = (
        "import sys; sys.path.insert(0, %r); import pipe_server; "
        "pipe_server.run(%r, lambda r: {'ok': True} if r.get('op')=='ping' "
        "else None, max_clients=4)" % (str(ROOT / "onnx-worker"), name)
    )
    owner = subprocess.Popen([sys.executable, "-c", owner_src],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True)
    try:
        for _ in range(100):
            if pipe_server.pipe_already_served(name, timeout_s=0.3):
                break
            time.sleep(0.1)
        assert pipe_server.pipe_already_served(name, timeout_s=0.5), \
            "owner pipe never came up"
        # The duplicate: same pipe already served -> run() must self-exit 0
        # (NOT block, NOT form a second pool).
        rc = pipe_server.run(name, lambda r: None, max_clients=4)
        assert rc == 0, f"expected duplicate run() to self-exit 0, got {rc}"
    finally:
        owner.terminate()
        try:
            owner.wait(timeout=10)
        except Exception:
            pass
