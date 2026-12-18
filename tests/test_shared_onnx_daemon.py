"""Tests for the shared ONNX daemon (Option S, 2026-12-17).

Covers the transport (multi-client named-pipe framing, the client, the
WMI-spawn command shape), the inert-safe control surface, and the settings
key / engine live-switch. No real ONNX model and no real WMI spawn are
required: the pipe tests run an echo handler in-process, and the spawn test
only checks the assembled command line.
"""
from __future__ import annotations

import os
import sys
import threading
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
# onnx-worker/ is a scripts dir (hyphen, not a package); put it on the path so
# ``import pipe_server`` works exactly like the WMI-spawned daemon does.
_OW_DIR = ROOT / "onnx-worker"
if _OW_DIR.is_dir() and str(_OW_DIR) not in sys.path:
    sys.path.insert(0, str(_OW_DIR))

import pipe_server  # noqa: E402
from perception import pipe_client  # noqa: E402

# Win32 named pipes are Windows-only; the two live-pipe tests skip elsewhere.
_IS_WIN = (sys.platform == "win32")
_SKIP_NO_WIN = pytest.mark.skipif(not _IS_WIN,
                                  reason="Win32 named pipes are Windows-only")


def _echo(req: dict):
    return {"ok": True, "echo": req.get("payload"), "request_id": req.get("request_id")}


@_SKIP_NO_WIN
def test_pipe_server_multi_client_framing():
    """Two concurrent clients over one pipe; newline framing must not
    concatenate requests (regression: the 'Extra data' shutdown bug)."""
    pipe_name = "iwyh-test-framing-" + uuid.uuid4().hex[:8]
    srv = pipe_server._Server(pipe_name, _echo, max_clients=4, idle_exit_s=0.0)
    srv.start()
    try:
        results: list[dict] = []
        errors: list[BaseException] = []

        def one_client(n: int) -> None:
            c = pipe_client.PipeClient(pipe_name)
            try:
                c.connect(wait_s=5.0)
                for i in range(5):
                    r = c.request({"op": "embed", "request_id": f"c{n}-{i}",
                                   "payload": f"{n}:{i}"})
                    assert r.get("ok") is True
                    assert r.get("echo") == f"{n}:{i}"
                results.append({"n": n, "ok": True})
            except BaseException as exc:  # noqa: PERF203
                errors.append(exc)
            finally:
                c.close()

        threads = [threading.Thread(target=one_client, args=(k,)) for k in (0, 1)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)
        assert not errors, errors
        assert sorted(r["n"] for r in results) == [0, 1]
        # Both clients got correct, un-corrupted framing across 10 requests.
    finally:
        srv.stop()


@_SKIP_NO_WIN
def test_pipe_client_shutdown_stops_server():
    """A client sending {"op":"shutdown"} must set the server's stop flag."""
    pipe_name = "iwyh-test-shutdown-" + uuid.uuid4().hex[:8]
    state = {"stopped_by_handler": False}

    def handler(req: dict):
        if req.get("op") == "shutdown":
            state["stopped_by_handler"] = True
            return None
        return {"ok": True, "request_id": req.get("request_id")}

    srv = pipe_server._Server(pipe_name, handler, max_clients=2, idle_exit_s=0.0)
    srv.start()
    try:
        c = pipe_client.PipeClient(pipe_name)
        c.connect(wait_s=5.0)
        c.request({"op": "ping"})
        try:
            c.request({"op": "shutdown"})
        except pipe_client.PipeError:
            pass  # the server closes the connection as it exits: expected
        c.close()
        assert state["stopped_by_handler"], "handler must see the shutdown op"
        assert srv.stopped, "stop flag must be set after a shutdown op"
    finally:
        srv.stop()


def test_daemon_spawn_cmdline_shape():
    """build_daemon_cmdline() must assemble the exact WMI command line
    (windowless launcher + worker.py + shared model dir + manifest + pipe
    flags)."""
    from perception import daemon_spawn
    try:
        launcher = daemon_spawn.resolve_daemon_launcher()
        model_dir = daemon_spawn.shared_model_dir()
    except daemon_spawn.DaemonSpawnError as exc:
        pytest.skip(f"no ONNX venv / model on this host: {exc}")
    cmd = daemon_spawn.build_daemon_cmdline()
    assert launcher in cmd
    assert "worker.py" in cmd
    assert str(model_dir) in cmd
    assert "--pipe" in cmd and "iwyh-onnx" in cmd
    assert "--idle-exit" in cmd and "10" in cmd
    assert "manifest.json" in cmd


def test_daemon_launcher_prefers_pythonw():
    """The daemon launcher must be the windowless ``pythonw.exe`` when the
    venv ships it (no flashing console on spawn); it falls back to the plain
    interpreter only when pythonw is genuinely absent (e.g. off-Windows)."""
    from pathlib import Path
    from perception import daemon_spawn
    try:
        launcher = daemon_spawn.resolve_daemon_launcher()
        plain = daemon_spawn.resolve_daemon_venv_python()
    except daemon_spawn.DaemonSpawnError as exc:
        pytest.skip(f"no ONNX venv on this host: {exc}")
    p, pp = Path(launcher), Path(plain)
    if pp.name.lower().endswith(".exe") and pp.with_name("pythonw.exe").is_file():
        assert p.name.lower() == "pythonw.exe", f"expected pythonw, got {p.name}"
        assert p.parent == pp.parent
    else:
        # pythonw not available here -> fall back to the plain interpreter.
        assert launcher == plain


def test_daemon_status_inert_when_no_daemon():
    """With no daemon running, daemon_status is inert-safe (no exception,
    state is a known non-running value)."""
    from perception import daemon_spawn
    try:
        st = daemon_spawn.daemon_status()
    except daemon_spawn.DaemonSpawnError as exc:
        pytest.skip(f"no model dir on this host: {exc}")
    assert st.get("state") in ("not-started", "idle-exited", "running")
    assert st.get("pipe") == "iwyh-onnx"
    assert st.get("idle_exit_min") == 10


def test_settings_key_registered_everywhere():
    """The new C4 key lives in core.settings.DEFAULTS AND the dashboard
    _settings_defaults mirror (the fallback-mirror test pins the two equal)."""
    from core import settings as core_settings
    assert "perception.onnx_shared_daemon" in core_settings.DEFAULTS
    assert core_settings.DEFAULTS["perception.onnx_shared_daemon"] is True
    try:
        from dashboard import plugin_api
    except Exception as exc:
        pytest.skip(f"dashboard not importable in this env: {exc}")
    mirror = plugin_api._settings_defaults()
    assert mirror.get("perception.onnx_shared_daemon") is True


def test_engine_shared_daemon_live_switch():
    """engine.shared_daemon_live() is inert (False) with no provider and
    follows the live key when a provider is registered."""
    import engine
    engine.set_live_settings_provider(None)
    assert engine.shared_daemon_live() is False
    engine.set_live_settings_provider(lambda: {"perception.onnx_shared_daemon": True})
    try:
        assert engine.shared_daemon_live() is True
    finally:
        engine.set_live_settings_provider(None)
    assert engine.shared_daemon_live() is False


def test_onnx_daemon_client_singleton():
    """get_shared_daemon_client() returns one process-wide connector."""
    from perception import worker_client
    a = worker_client.get_shared_daemon_client()
    b = worker_client.get_shared_daemon_client()
    assert a is b
    worker_client.reset_shared_daemon_client()
    assert worker_client.get_shared_daemon_client() is not a


def test_worker_pipe_mode_self_exits_before_model_io(monkeypatch):
    """Duplicate-spawn zombie fix (2026-12-18): in pipe mode worker.main()
    must probe pipe ownership BEFORE any model I/O (verify_manifest / load)
    and self-exit (rc=0) when a live owner is present.

    Regression: a duplicate spawned by a spawner that does not share our
    lock (e.g. a stale pre-LOCALAPPDATA host-child still on the old
    gettempdir lock) ran the eager sha256 verify first and blocked forever
    on the owner's open model-file handles -- never reaching run()'s
    self-exit probe, so it lingered as a zombie twin until the owner died.

    The stubbed probe also proves ordering: with the pipe 'free' the same
    call falls through to Worker construction and fails on the bogus model
    dir (rc=1) -- i.e. model I/O only happens when we may be the owner.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "iwyh_test_worker_mod", _OW_DIR / "worker.py")
    assert spec is not None and spec.loader is not None
    worker_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker_mod)

    args = ["worker.py", "/nonexistent-iwyh-model",
            "/nonexistent-iwyh-manifest.json",
            "--pipe", "iwyh-test-worker-preprobe-" + uuid.uuid4().hex[:8]]

    # Owned pipe: pre-probe self-exit; Worker is never constructed.
    monkeypatch.setattr(pipe_server, "pipe_already_served", lambda name: True)
    assert worker_mod.main(args) == 0

    # Free pipe: pre-probe passes, Worker construction runs and fails on the
    # bogus model dir (rc=1) -- model I/O happens only when we may be owner.
    monkeypatch.setattr(pipe_server, "pipe_already_served", lambda name: False)
    assert worker_mod.main(args) == 1


def test_pid_alive():
    """Cross-process liveness: our own pid is alive (STILL_ACTIVE); garbage /
    0 / None / an EXITED process are not. The exited-process case is what the
    GetExitCodeProcess check adds: a just-terminated process may still be
    openable on Windows for a window, but its exit code is no longer
    STILL_ACTIVE (259) -> 'not alive' for coalescing purposes."""
    from perception import daemon_spawn
    import subprocess
    assert daemon_spawn._pid_alive(os.getpid()) is True
    assert daemon_spawn._pid_alive(0) is False
    assert daemon_spawn._pid_alive(-1) is False
    assert daemon_spawn._pid_alive(None) is False
    assert daemon_spawn._pid_alive("garbage") is False
    # An exited process: exit code != STILL_ACTIVE -> dead.
    p = subprocess.Popen(["python", "-c", "pass"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert p.wait() == 0
    assert daemon_spawn._pid_alive(p.pid) is False


def test_acquire_or_spawn_coalesces_on_midstartup_registry(tmp_path, monkeypatch):
    """Spawn coalescing (2026-12-18 twin regression): a FRESH registry entry
    (pid alive + 'started' within the startup grace window) means the daemon
    is mid-startup (another spawner just released the lock) -> WAIT for its
    pipe, do NOT double-spawn and do not clobber the live registry entry."""
    from perception import daemon_spawn as ds
    import time as _time

    started_now = _time.strftime("%Y-%m-%dT%H:%M:%S")
    events: list[str] = []
    monkeypatch.setattr(ds, "_read_registry",
                        lambda md: {"pid": os.getpid(), "started": started_now})
    monkeypatch.setattr(ds, "spawn_daemon_wmi",
                        lambda: events.append("spawn") or 4242)
    monkeypatch.setattr(ds, "_write_registry",
                       lambda md, entry: events.append("write"))
    pid = ds._acquire_or_spawn(tmp_path)
    assert pid == os.getpid()
    assert "spawn" not in events, "must NOT double-spawn while the registry daemon is alive"
    assert "write" not in events, "must not clobber the live registry entry"


def test_stop_keeps_fresh_registry_entry(tmp_path, monkeypatch):
    """A racing (re)spawn may replace the stopped owner mid-call: the stop
    must NOT clobber a FRESH registry entry (pid + started within the
    startup grace window) or every later spawner sees 'no owner' and
    double-spawns (the repeated 2026-12-18 twin at app-restart waves)."""
    from perception import daemon_spawn as ds
    import time as _time

    monkeypatch.setattr(ds, "shared_model_dir", lambda: tmp_path)
    monkeypatch.setattr(ds, "pipe_is_reachable", lambda timeout_s=2.0: True)

    class _FakePipe:
        def connect(self, wait_s=15.0): pass
        def request(self, req, timeout_s=60.0): return {"ok": True}
        def close(self): pass
    import types
    monkeypatch.setattr(ds, "pipe_client",
                        types.SimpleNamespace(PipeClient=lambda *a, **k: _FakePipe()))

    now_stamp = _time.strftime("%Y-%m-%dT%H:%M:%S")
    monkeypatch.setattr(ds, "_read_registry", lambda md: {"pid": 12345, "started": now_stamp})
    writes = []
    monkeypatch.setattr(ds, "_write_registry", lambda md, e: writes.append(e))
    res = ds.daemon_control("stop")
    assert res["ok"] is True
    assert writes == [], "fresh registry entry must survive a racing stop"

def test_stop_clears_stale_registry(tmp_path, monkeypatch):
    """A STALE registry entry (or no entry) names a long-dead owner: the
    stop must clear it so the next spawner spawns fresh instead of waiting
    on a pipe that will not come up."""
    from perception import daemon_spawn as ds
    import time as _time

    monkeypatch.setattr(ds, "shared_model_dir", lambda: tmp_path)
    monkeypatch.setattr(ds, "pipe_is_reachable", lambda timeout_s=2.0: True)

    class _FakePipe:
        def connect(self, wait_s=15.0): pass
        def request(self, req, timeout_s=60.0): return {"ok": True}
        def close(self): pass
    import types
    monkeypatch.setattr(ds, "pipe_client",
                        types.SimpleNamespace(PipeClient=lambda *a, **k: _FakePipe()))

    stale_stamp = _time.strftime("%Y-%m-%dT%H:%M:%S", _time.localtime(_time.time() - 3600))
    monkeypatch.setattr(ds, "_read_registry", lambda md: {"pid": 12345, "started": stale_stamp})
    writes = []
    monkeypatch.setattr(ds, "_write_registry", lambda md, e: writes.append(e))
    res = ds.daemon_control("stop")
    assert res["ok"] is True
    assert len(writes) == 1 and writes[0]["pid"] is None


def test_acquire_or_spawn_spawns_on_stale_registry(tmp_path, monkeypatch):
    """A STALE registry entry (old 'started' stamp, pid still briefly
    openable -- the idle-exited/dying/zombie owner window) must NOT coalesce:
    waiting on it stalls every spawner 30 s on a pipe that will not come up.
    The 2026-12-18 06:03 twin: both spawners saw the just-idle-exited pid as
    'alive' and waited; nobody spawned. Freshness is the distinguishing signal.
    """
    from perception import daemon_spawn as ds
    import time as _time

    # 'started' an hour ago: pid (this process) is alive, entry is stale.
    stale_started = _time.strftime("%Y-%m-%dT%H:%M:%S",
                                   _time.localtime(_time.time() - 3600))
    monkeypatch.setattr(ds, "_read_registry",
                        lambda md: {"pid": os.getpid(), "started": stale_started})
    monkeypatch.setattr(ds, "spawn_daemon_wmi", lambda: 4242)
    monkeypatch.setattr(ds, "_session_of_pid", lambda pid: "test-session")
    writes: list[dict] = []
    monkeypatch.setattr(ds, "_write_registry", lambda md, entry: writes.append(entry))
    pid = ds._acquire_or_spawn(tmp_path)
    assert pid == 4242, "stale registry must fall through to the spawn branch"
    assert len(writes) == 1 and writes[0]["pid"] == 4242


def test_acquire_or_spawn_spawns_on_dead_registry(tmp_path, monkeypatch):
    """No live registry pid (absent / dead / stale) -> spawn and write the
    registry THE MOMENT the WMI spawn returns, so concurrent spawners can
    coalesce on it instead of spawning their own daemon."""
    from perception import daemon_spawn as ds

    writes: list[dict] = []
    monkeypatch.setattr(ds, "_read_registry", lambda md: {"pid": 0})
    monkeypatch.setattr(ds, "spawn_daemon_wmi", lambda: 4242)
    monkeypatch.setattr(ds, "_session_of_pid", lambda pid: "test-session")
    monkeypatch.setattr(ds, "_write_registry", lambda md, entry: writes.append(entry))
    pid = ds._acquire_or_spawn(tmp_path)
    assert pid == 4242
    assert len(writes) == 1, "registry must be written immediately after spawn"
    assert writes[0]["pid"] == 4242
    assert writes[0]["session"] == "test-session"


def test_worker_self_register_writes_registry_atomically(tmp_path):
    """worker._self_register: the owner writes its own pid to the registry
    (model_dir/onnx-workers/daemon.json) via temp-file + os.replace so
    concurrent readers never observe a half-written file."""
    import json as _json
    import os as _os

    import worker

    worker._self_register(str(tmp_path), "iwyh-onnx", 10.0)
    reg = tmp_path / "onnx-workers" / "daemon.json"
    assert reg.is_file(), "registry file must exist after self-registration"
    entry = _json.loads(reg.read_text(encoding="utf-8"))
    assert entry["pid"] == _os.getpid()
    assert entry["pipe"] == "iwyh-onnx"
    assert entry["idle_exit_min"] == 10.0
    assert str(tmp_path) in entry["model_dir"]
    # atomic replace leaves no temp litter
    leftovers = list((tmp_path / "onnx-workers").glob("daemon.json.*.tmp"))
    assert not leftovers, f"temp registry files left behind: {leftovers}"


@pytest.mark.skipif(not _IS_WIN, reason="run() requires the Win32 pipe server")
def test_run_invokes_on_serving_after_bind(monkeypatch):
    """pipe_server.run calls the on_serving hook exactly once, after a
    successful bind (srv.start() returned) and before the wait loop --
    the point at which this process is the authoritative pipe owner."""
    calls: list[str] = []

    class _FakeSrv:
        def __init__(self, *a, **k):
            self._done = False

        def start(self):
            calls.append("start")

        @property
        def stopped(self):
            # first read after start(): end the wait loop immediately
            self._done = True
            return self._done

        def stop(self):
            calls.append("stop")

    monkeypatch.setattr(pipe_server, "_Server", lambda *a, **k: _FakeSrv())
    rc = pipe_server.run("test-pipe-x", _echo, max_clients=4,
                         on_serving=lambda: calls.append("on_serving"))
    # the fake reports stopped -> run() takes the idle-exit path (code 13,
    # same clean-exit contract as the real daemon's 10-minute idle exit)
    assert rc == 13
    assert calls.index("start") < calls.index("on_serving")
    assert calls.count("on_serving") == 1, "hook fires exactly once"
