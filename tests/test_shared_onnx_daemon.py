"""Tests for the shared ONNX daemon (Option S, 2026-12-17).

Covers the transport (multi-client named-pipe framing, the client, the
WMI-spawn command shape), the inert-safe control surface, and the settings
key / engine live-switch. No real ONNX model and no real WMI spawn are
required: the pipe tests run an echo handler in-process, and the spawn test
only checks the assembled command line.
"""
from __future__ import annotations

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
