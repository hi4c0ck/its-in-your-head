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
import time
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
        assert srv._stop_reason == "shutdown-request", \
            "a shutdown op must record the shutdown-request stop reason"
        assert srv._stop_client_pid is not None, \
            "the requesting client PID must be attributed (GetNamedPipeClientProcessId)"
    finally:
        srv.stop()


@_SKIP_NO_WIN
def test_stop_reason_idle_watchdog():
    """The idle watchdog records 'idle-watchdog' as the first stop reason
    (distinct from a shutdown op), so a 13-exit from idle is attributable."""
    pipe_name = "iwyh-test-idle-" + uuid.uuid4().hex[:8]
    srv = pipe_server._Server(pipe_name, _echo, max_clients=1, idle_exit_s=0.2)
    srv.start()
    try:
        # The watchdog fires ~idle_exit_s after the last activity; poll until
        # the stop flag is set (bounded so a regression can't hang the suite).
        deadline = time.monotonic() + 10.0
        while not srv.stopped and time.monotonic() < deadline:
            time.sleep(0.05)
        assert srv.stopped, "idle watchdog must stop the server"
        assert srv._stop_reason == "idle-watchdog", \
            f"stop reason must be idle-watchdog, got {srv._stop_reason!r}"
        assert srv._stop_client_pid is None, "idle stop has no requesting client"
    finally:
        srv.stop()


def test_stop_reason_external_and_first_wins():
    """An external stop() records 'external-stop', and only the FIRST setter
    wins: a pre-set reason is never clobbered by a later stop() call."""
    srv = pipe_server._Server("iwyh-test-external", _echo,
                              max_clients=1, idle_exit_s=0.0)
    # No start(): construct + stop() is cross-platform safe (no pipe API).
    assert srv._stop_reason is None
    srv.stop()
    assert srv._stop_reason == "external-stop", \
        f"stop() must record external-stop, got {srv._stop_reason!r}"
    # First-setter-wins: simulate a shutdown reason that already landed; a
    # subsequent stop() must NOT overwrite it.
    srv._stop_reason = "shutdown-request"
    srv.stop()
    assert srv._stop_reason == "shutdown-request", \
        "a later stop() must not clobber an already-recorded reason"


@_SKIP_NO_WIN
def test_owner_lock_single_instance(monkeypatch):
    """Named-mutex early claim: the first creator gets "owner" and a later
    duplicate for the same pipe sees ERROR_ALREADY_EXISTS -> "duplicate"
    (must exit before any model I/O). Uses a unique pipe name so it never
    clashes with a live owner or another test."""
    import worker

    monkeypatch.setattr(worker, "_owner_lock_handle", None)
    name = "iwyh-test-ownerlock-" + uuid.uuid4().hex[:8]
    assert worker._acquire_owner_lock(name) == "owner", \
        "the first creator must win the owner lock"
    # The first handle is still open (module global), so a second acquire for
    # the same pipe finds the mutex already created -> duplicate.
    assert worker._acquire_owner_lock(name) == "duplicate", \
        "a duplicate acquire must see ERROR_ALREADY_EXISTS -> 'duplicate'"


@_SKIP_NO_WIN
def test_owner_lock_multiprocess_barrier():
    """Pre-model-I/O single-owner guarantee: N workers that claim the owner
    lock SIMULTANEOUSLY must yield exactly one "owner" (which proceeds to
    Worker()/verify_manifest) and N-1 "duplicate" exits -- never an unguarded
    "claim-failed" and never two owners. After the winner's handle is
    released, a fresh process can claim again. The existing concurrent-spawner
    and post-bind tests do not establish this pre-I/O barrier."""
    import subprocess

    name = "iwyh-test-barrier-" + uuid.uuid4().hex[:8]
    script = (
        "import sys; sys.path.insert(0, %r); import worker; "
        "s = worker._acquire_owner_lock(sys.argv[1]); "
        "print(s, flush=True); "
        "import time; time.sleep(30) if s == 'owner' else None"
    ) % str(_OW_DIR)

    def spawn():
        return subprocess.Popen([sys.executable, "-c", script, name],
                                stdout=subprocess.PIPE, text=True,
                                encoding="utf-8")

    procs = [spawn() for _ in range(4)]
    late = None
    try:
        statuses = [p.stdout.readline().strip() for p in procs]
        assert statuses.count("owner") == 1, \
            f"exactly one worker must win the claim, got {statuses}"
        assert all(s in ("owner", "duplicate") for s in statuses), \
            f"the claim must never be unguarded (no claim-failed), got {statuses}"
        # Terminate -> the OS closes the winner's handle -> the Global\ mutex
        # is destroyed, so a fresh process can claim it.
        for p in procs:
            p.terminate()
            p.wait(timeout=15)
        late = spawn()
        late_status = late.stdout.readline().strip()
        assert late_status == "owner", \
            f"a fresh process must claim after the holder dies, got {late_status!r}"
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
        if late is not None and late.poll() is None:
            late.kill()


def test_acquire_or_spawn_inflight_reservation(tmp_path, monkeypatch):
    """Spawner-level atomic in-flight reservation: a just-written registry entry
    (valid pid, still inside the startup grace window) is COALESCED by every
    later spawner even though the worker has not materialized / claimed the
    owner slot yet -- exactly one Popen, the rest WAIT. Only a STALE entry or a
    pid-0/absent registry spawns. This collapses a burst of N concurrent ensure
    requests into a single spawn; the worker-level owner mutex stays the
    independent last line (deliberately NOT used for this reservation)."""
    from perception import daemon_spawn as ds
    import json

    def write_reg(started_age_s: float, pid: int = 999999):
        p = tmp_path / "onnx-workers" / "daemon.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        started = time.strftime("%Y-%m-%dT%H:%M:%S",
                                time.localtime(time.time() - started_age_s))
        p.write_text(json.dumps({
            "pid": pid, "session": 0, "pipe": "iwyh-onnx", "idle_exit_min": 10.0,
            "started": started, "model_dir": str(tmp_path),
        }), encoding="utf-8")

    # The first worker's start is DELAYED past its own claim: the pid is not
    # yet ALIVE (still in the WMI-materialization / pre-claim window).
    monkeypatch.setattr(ds, "_pid_state", lambda pid: "DEAD")
    monkeypatch.setattr(ds, "_write_registry", lambda *a, **k: None)
    spawned = []
    monkeypatch.setattr(ds, "spawn_daemon_wmi", lambda: spawned.append(1) or 12345)

    # A fresh in-flight entry (just requested, not yet up) -> WAIT, no spawn.
    write_reg(started_age_s=0)
    assert ds._acquire_or_spawn(tmp_path) == 999999     # coalesced, in-flight pid
    assert len(spawned) == 0

    # A stale entry (requested long ago, pid gone) -> SPAWN a clean one.
    write_reg(started_age_s=300)
    assert ds._acquire_or_spawn(tmp_path) == 12345
    assert len(spawned) == 1

    # A pid-0 registry (no owner recorded) -> SPAWN.
    write_reg(started_age_s=0, pid=0)
    assert ds._acquire_or_spawn(tmp_path) == 12345
    assert len(spawned) == 2


def test_inflight_reservation_concurrent_cross_process():
    """The burst race, proved under REAL concurrency: 5 spawner processes, NO
    owner, and the first spawn DELAYED past its owner-mutex claim (the exact
    window where a racy check-then-act would spawn a duplicate). Exactly ONE
    spawn must fire; every other request coalesces onto the in-flight registry
    entry and WAITs. This is the guarantee the spawner-level in-flight
    reservation provides -- the worker-level owner mutex is only the
    independent last line, not this reservation."""
    import subprocess
    import tempfile
    if os.name != "nt":
        pytest.skip("the in-flight spawner coalesce is the Windows WMI path")

    workdir = Path(tempfile.mkdtemp(prefix="iwyh-inflight-"))
    (workdir / "onnx-workers").mkdir()
    # Each spawner runs the REAL _acquire_or_spawn under the REAL file lock,
    # with a fake WMI spawn that records a marker + DELAYS 1 s (the first
    # worker's start is late, past its claim). Count markers afterwards.
    script = (
        "import sys, os, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from perception import daemon_spawn as ds\n"
        "model_dir = Path(sys.argv[1]); marker = sys.argv[2]\n"
        "def fake_spawn():\n"
        "    with open(os.path.join(str(model_dir), 'onnx-workers', marker), 'w') as f:\n"
        "        f.write('1')\n"
        "    time.sleep(1.0)  # delay the first worker's materialization/claim\n"
        "    return 4242\n"
        "ds.spawn_daemon_wmi = fake_spawn\n"
        "with ds._file_lock(model_dir):\n"
        "    ds._acquire_or_spawn(model_dir)\n"
    )
    procs = [
        subprocess.Popen([sys.executable, "-c", script, str(workdir), f"m-{i}"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for i in range(5)
    ]
    for p in procs:
        p.wait(timeout=90)
    markers = sorted((workdir / "onnx-workers").glob("m-*"))
    assert len(markers) == 1, \
        f"5 concurrent ensure requests must fire exactly ONE spawn, got {len(markers)}: {markers}"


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


def test_pid_state_three_valued():
    """_pid_state separates ALIVE / DEAD / UNKNOWN so an access refusal is
    never conflated with a proven exit (the 2026-12-18 twin-wave root cause:
    a live cross-session owner was read as 'dead' because OpenProcess
    refused, and the old two-valued check had no UNKNOWN to express that).

    - our own pid -> ALIVE
    - 0 / negative / garbage / None -> DEAD (not a process at all)
    - a live child -> ALIVE or UNKNOWN (a refusal is not death evidence),
      and _pid_alive() reports it coalescable either way
    - an exited child -> DEAD (exit code != STILL_ACTIVE, or gone from the
      pid table)
    """
    from perception import daemon_spawn
    import subprocess

    assert daemon_spawn._pid_state(os.getpid()) == "ALIVE"
    assert daemon_spawn._pid_state(0) == "DEAD"
    assert daemon_spawn._pid_state(-1) == "DEAD"
    assert daemon_spawn._pid_state(None) == "DEAD"
    assert daemon_spawn._pid_state("garbage") == "DEAD"

    p = subprocess.Popen(["python", "-c", "pass"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    live_state = daemon_spawn._pid_state(p.pid)
    assert live_state in ("ALIVE", "UNKNOWN"), live_state
    assert daemon_spawn._pid_alive(p.pid) is True
    assert p.wait() == 0
    # Give the process object a moment to leave the pid table, then it is a
    # proven DEAD (exit code set / removed).
    import time
    for _ in range(40):
        if daemon_spawn._pid_state(p.pid) == "DEAD":
            break
        time.sleep(0.1)
    assert daemon_spawn._pid_state(p.pid) == "DEAD"
    assert daemon_spawn._pid_alive(p.pid) is False


@pytest.mark.skipif(sys.platform != "win32",
                    reason="Psapi.EnumProcesses pid-table check is Windows-only")
def test_pid_in_process_table_and_unopenable_fallback():
    """_pid_in_process_table (cross-session liveness): requires NO access
    rights on the target (the OpenProcess exit-code check is impossible for a
    daemon spawned by a WMI provider under a different account/session).
    Live pid -> listed; an exited pid -> gone from the table; and a spawner
    that cannot OpenProcess a pid still reports it alive via the table."""
    import subprocess
    from perception import daemon_spawn

    assert daemon_spawn._pid_in_process_table(os.getpid()) is True
    p = subprocess.Popen(["python", "-c", "pass"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    live = p.pid
    assert daemon_spawn._pid_in_process_table(live) is True
    p.wait()
    # give the process object a moment to leave the table
    import time
    for _ in range(20):
        if not daemon_spawn._pid_in_process_table(live):
            break
        time.sleep(0.1)
    assert daemon_spawn._pid_in_process_table(live) is False
    # a non-existent pid is trivially not listed
    assert daemon_spawn._pid_in_process_table(99999999) is False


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
    # Before the shutdown the registry names the stopped owner (12345);
    # after it a RACING respawn (99999) already wrote its own fresh entry.
    entries = {"pre": {"pid": 12345, "started": now_stamp},
                "post": {"pid": 99999, "started": now_stamp}}
    _read_calls = {"done": False}
    def _read(md):
        key = "pre" if not _read_calls["done"] else "post"
        _read_calls["done"] = True
        return entries[key]
    monkeypatch.setattr(ds, "_read_registry", _read)
    writes = []
    monkeypatch.setattr(ds, "_write_registry", lambda md, e: writes.append(e))
    res = ds.daemon_control("stop")
    assert res["ok"] is True
    assert writes == [], "a fresh entry naming a DIFFERENT racing owner must survive a stop"

def test_stop_clears_just_stopped_entry(tmp_path, monkeypatch):
    """The registry still names the just-stopped pid (fresh or stale): that
    is the dying owner's own record and must be cleared, otherwise the next
    spawner waits out the 30s coalesce window on a pipe that will never
    come up (2026-12-18 audit: stop kept any entry younger than 90s,
    including the stopped owner's own)."""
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
    assert len(writes) == 1 and writes[0]["pid"] is None, \
        "a registry entry naming the stopped owner itself must be cleared"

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


def test_embed_contract_worker_response_passes_client_parse(tmp_path, monkeypatch):
    """The 2026-12-18 Tier-1 silent-failure regression, pinned end-to-end at
    the protocol boundary: a SUCCESSFUL worker handle(embed) response must
    parse through the shared-daemon client layer to EmbedResult(ok=True),
    NOT be misclassified as a failure and fall back to Tier-0 vectors
    stamped under Tier-1 labels. No model files, no pipes, no WMI: the
    worker's REAL handle() produces the response (session laziness stubbed),
    and the client's REAL parse logic consumes it.

    This is the e2e link `Worker.handle(embed) -> pipe -> OnnxDaemonClient
    .embed()` that CI was missing: the transport is faked only at the
    pipe boundary, both sides' real logic run."""
    import worker as _worker
    from perception import worker_client as wc
    from perception import daemon_spawn as ds

    w = _worker.Worker.__new__(_worker.Worker)  # bypass __init__ (no model files)
    w.model_version = "test-model@rev-test"
    w.dim = 4
    w._embed_one = lambda t: [0.1, 0.2, 0.3, 0.4]
    resp = w.handle({"op": "embed", "texts": ["hello"], "request_id": "r1"})
    # the worker side of the contract: success responses carry vectors + ok
    assert resp.get("ok") is True
    assert resp["vectors"] == [[0.1, 0.2, 0.3, 0.4]]
    assert resp["dim"] == 4

    class _FakePipe:
        def request(self, req, timeout_s=60.0):
            assert req["op"] == "embed"
            return resp
        def ping(self, timeout_s=10.0):
            return {"ok": True, "model_version": w.model_version}
        def close(self):
            pass
    monkeypatch.setattr(ds, "ensure_daemon", lambda: _FakePipe())
    client = wc.OnnxDaemonClient()
    result = client.embed(["hello"])
    assert result.ok is True, \
        f"successful embed must NOT fall back to Tier-0: {result.failure}"
    assert result.vectors == [[0.1, 0.2, 0.3, 0.4]]
    assert result.dim == 4
    assert result.model_version == "test-model@rev-test"

    # the failure side of the contract stays a failure
    class _ErrPipe(_FakePipe):
        def request(self, req, timeout_s=60.0):
            return {"request_id": "r2", "error": "ValueError: unknown op"}
    monkeypatch.setattr(ds, "ensure_daemon", lambda: _ErrPipe())
    bad = wc.OnnxDaemonClient().embed(["hello"])
    assert bad.ok is False and "unknown op" in str(bad.failure)


@pytest.mark.skipif(not _IS_WIN, reason="run() requires the Win32 pipe server")
def test_run_invokes_on_serving_after_bind(monkeypatch):
    """pipe_server.run calls the on_serving hook exactly once, after a
    successful bind (srv.start() returned) and before the wait loop --
    the point at which this process is the authoritative pipe owner."""
    calls: list[str] = []

    class _FakeSrv:
        def __init__(self, *a, **k):
            self._done = False
            self._stop_reason = None
            self._stop_client_pid = None

        def start(self):
            calls.append("start")

        @property
        def stopped(self):
            # first read after start(): end the wait loop immediately
            self._done = True
            return self._done

        def stop(self):
            calls.append("stop")
            if self._stop_reason is None:
                self._stop_reason = "external-stop"

    monkeypatch.setattr(pipe_server, "_Server", lambda *a, **k: _FakeSrv())
    rc = pipe_server.run("test-pipe-x", _echo, max_clients=4,
                         on_serving=lambda: calls.append("on_serving"))
    # the fake reports stopped -> run() takes the idle-exit path (code 13,
    # same clean-exit contract as the real daemon's 10-minute idle exit)
    assert rc == 13
    assert calls.index("start") < calls.index("on_serving")
    assert calls.count("on_serving") == 1, "hook fires exactly once"


def test_run_heartbeat_reasserts_on_serving(monkeypatch):
    """The on_serving hook (owner registry self-registration) re-fires every
    5s while serving: a spawner's immediate post-spawn registry write can
    land AFTER the owner's bind-time write and clobber it (2026-12-18
    08:33 wave); the owner's periodic re-assert makes the registry converge
    to the true pipe owner. Virtual clock: time.sleep advances 0.25s, so
    ~22 loop iterations cover one 5s heartbeat window."""
    import types

    calls = []

    class _FakeSrv:
        def __init__(self, *a, **k):
            self._stop = threading.Event()
            self._stop_reason = None
            self._stop_client_pid = None

        def start(self):
            calls.append("start")

        @property
        def stopped(self):
            return self._stop.is_set()

        def stop(self):
            calls.append("stop")
            if self._stop_reason is None:
                self._stop_reason = "external-stop"

    fake_srv = _FakeSrv()
    monkeypatch.setattr(pipe_server, "_Server", lambda *a, **k: fake_srv)
    # CI (Linux): bypass the Windows-only gate and the ownership probe so
    # run() reaches the REAL heartbeat loop with the faked server + clock.
    # _KERNEL32 is None off-Windows and would raise before the loop; the
    # probe would touch the (absent) kernel32. Neither is what we're testing.
    monkeypatch.setattr(pipe_server, "_KERNEL32", object())
    monkeypatch.setattr(
        pipe_server, "pipe_already_served",
        lambda name, timeout_s=5.0: False)

    clock = {"now": 1000.0}
    real_sleep = time.sleep

    def _fake_sleep(s):
        clock["now"] += s
        # end the run once two heartbeat windows have passed
        if clock["now"] >= 1000.0 + 11.0:
            fake_srv._stop.set()

    class _FakeTime:
        time = staticmethod(lambda: clock["now"])
        sleep = staticmethod(_fake_sleep)

        def __getattr__(self, name):  # delegate strftime etc. to real time
            return getattr(time, name)

    monkeypatch.setattr(pipe_server, "time", _FakeTime())
    rc = pipe_server.run("test-pipe-hb", _echo, max_clients=4,
                          on_serving=lambda: calls.append("on_serving"))
    assert rc == 13
    # bind-time call + at least two 5s heartbeats over the 11s virtual run
    assert calls.count("on_serving") >= 3, calls
    assert calls.index("start") < calls.index("on_serving")

