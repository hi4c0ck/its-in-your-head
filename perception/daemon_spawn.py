"""Shared ONNX daemon lifecycle (Option S): WMI spawn + registry + guarded
first-spawn + status/control.

One ONNX daemon process (one model load) is spawned via WMI
``Win32_Process.Create`` so its parent is the WMI provider host, NOT the
churning multiplex gateway -- it is therefore outside the gateway's
KILL_ON_CLOSE job and survives gateway restarts (tremor survival), while still
living in the caller's user session (so logoff/shutdown ends it: general-exit
correctness). See .hermes/plans/onnx-shared-daemon.md (G1).

Everything here is best-effort and inert-safe: a failure degrades Tier-1 to
Tier-0 and raises a narrow exception the encoder catches.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Optional

from . import pipe_client
from .worker_client import (
    DAEMON_PIPE_NAME,
    PLUGIN_ID,
    _MODEL_ID_FOR_DIR,
    _safe_model_dirname,
    _scan_pm_env_interpreter,
    _pm_env_scan_homes,
    _hermes_root,
    resolve_shared_model_dir,
    ROOT,
)

# idle self-exit: no clients for this long -> daemon exits + unlinks the pipe.
# Must exceed the gateway crash-respawn window (~30 s) so a tremor does not
# idle-exit a still-wanted daemon; 10 min is the owner-confirmed value.
DAEMON_IDLE_EXIT_MIN = 10

# Subprocess flag to hide the console window of the ``powershell`` spawn
# helper (and the session-query helper). The daemon itself runs under a
# windowless launcher (see resolve_daemon_launcher), so it has no console
# either. 0 off-Windows, where creationflags is ignored.
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# Same marker-gated debug as onnx-worker/pipe_server._dbg: when the marker
# file exists, spawner decisions are appended to the shared log so a
# multi-spawner race can be read back exactly (file, not env, survives WMI).
_DBG_MARKER = os.path.join(
    os.environ.get("LOCALAPPDATA", r"C:\Users\user\AppData\Local"),
    "iwyh", "debug")
_DBG_LOG = os.path.join(
    os.environ.get("LOCALAPPDATA", r"C:\Users\user\AppData\Local"),
    "iwyh", "daemon-debug.log")


def _dbg(msg: str) -> None:
    try:
        if os.path.exists(_DBG_MARKER):
            with open(_DBG_LOG, "a", encoding="utf-8") as f:
                f.write(f"{time.time():.3f} pid={os.getpid()} {msg}\n")
    except Exception:
        pass

_WORKER_PY = ROOT / "onnx-worker" / "worker.py"
_MANIFEST = ROOT / "onnx" / "manifest.json"

# WMI spawn helper (writes nothing; runs Win32_Process.Create and prints the pid).
_WMI_PS1 = (
    "$ErrorActionPreference='Stop'\n"
    "$cmd = $env:IWYH_DAEMON_CMD\n"
    "if (-not $cmd) { Write-Error 'IWYH_DAEMON_CMD not set'; exit 2 }\n"
    "$res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
    "-Arguments @{ CommandLine = $cmd }\n"
    "if ($res.ReturnValue -ne 0) { Write-Error 'WMI create rc=' + $res.ReturnValue; exit 1 }\n"
    "Write-Output $res.ProcessId\n"
)


class DaemonSpawnError(RuntimeError):
    pass


def _hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        env = os.environ.get("HERMES_HOME")
        if env:
            return Path(env)
        raise DaemonSpawnError("cannot resolve the Hermes home root")


def shared_model_dir() -> Path:
    """Canonical shared ONNX model dir (``<global-root>/shared-models/...``),
    ONE physical copy for every profile.

    Delegates the path to ``worker_client.resolve_shared_model_dir`` (single
    source of truth shared with the provisioning/install path) so the daemon
    and the model installer always agree on the same directory. A missing dir
    is a hard error, not a silent per-profile fallback.
    """
    root = resolve_shared_model_dir()
    if not root.is_dir():
        raise DaemonSpawnError(
            f"shared ONNX model dir not found: {root}\n"
            f"(run /mirror engine enable to provision it)"
        )
    return root


def resolve_daemon_venv_python() -> str:
    """First existing ONNX venv interpreter across the global + profile homes.

    The venv is provisioned once under a profile's ``environments/`` dir; the
    ``profiles/*/environments/...`` glob only matches when scanned from the
    GLOBAL root, so we add the root (and the profile home) to the candidate
    homes. Otherwise a spawn initiated outside the provisioning profile cannot
    find the interpreter and the shared daemon silently fails to start there.
    """
    homes = list(_pm_env_scan_homes())
    try:
        homes.append(_hermes_home())
    except Exception:
        pass
    try:
        homes.append(_hermes_root())  # global root: profiles/*/environments/* glob
    except Exception:
        pass
    seen = set()
    uniq = []
    for h in homes:
        h = Path(h)
        if h not in seen:
            seen.add(h)
            uniq.append(h)
    py = _scan_pm_env_interpreter(uniq)
    if not py:
        raise DaemonSpawnError("ONNX venv not provisioned (run /mirror engine enable)")
    return py


def resolve_daemon_launcher() -> str:
    """The windowless launcher for the daemon.

    On Windows, prefer ``pythonw.exe`` (the no-console launcher) over the
    ``python.exe`` that ``resolve_daemon_venv_python`` returns: the daemon
    talks only over the named pipe, so its console carries no traffic and
    pythonw simply stops the visible cmd window from flashing on every
    (re)spawn. Falls back to the regular interpreter when pythonw is
    absent or we are off Windows (``pythonw`` is a Windows-only thing).
    """
    py = resolve_daemon_venv_python()
    p = Path(py)
    if p.name.lower().endswith(".exe"):
        windowless = p.with_name("pythonw.exe")
        if windowless.is_file():
            return str(windowless)
    return py


def _registry_dir(model_dir: Path) -> Path:
    d = Path(model_dir) / "onnx-workers"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _registry_path(model_dir: Path) -> Path:
    return _registry_dir(model_dir) / "daemon.json"


def build_daemon_cmdline() -> str:
    venv = resolve_daemon_launcher()
    model_dir = shared_model_dir()
    if not _WORKER_PY.is_file():
        raise DaemonSpawnError(f"worker.py not found: {_WORKER_PY}")
    if not _MANIFEST.is_file():
        raise DaemonSpawnError(f"manifest not found: {_MANIFEST}")
    args = [
        f'"{venv}"', f'"{_WORKER_PY}"', f'"{model_dir}"', f'"{_MANIFEST}"',
        "--pipe", DAEMON_PIPE_NAME,
        "--idle-exit", str(DAEMON_IDLE_EXIT_MIN),
    ]
    return " ".join(args)


def spawn_daemon_wmi() -> int:
    """Win32_Process.Create the daemon; return the new pid."""
    cmdline = build_daemon_cmdline()
    env = os.environ.copy()
    env["IWYH_DAEMON_CMD"] = cmdline
    tmp = Path(os.environ.get("TMP", "/tmp"))
    ps1 = tmp / "iwyh-daemon-spawn.ps1"
    ps1.write_text(_WMI_PS1, encoding="ascii")
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1)],
            env=env, capture_output=True, text=True, timeout=60,
            creationflags=_CREATE_NO_WINDOW,
        )
    finally:
        ps1.unlink(missing_ok=True)
    out = (proc.stdout or "").strip()
    if proc.returncode != 0 or not out:
        raise DaemonSpawnError(
            f"WMI daemon spawn failed rc={proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '').strip()[:300]}")
    pid = int(out.splitlines()[-1])
    return pid


def _read_registry(model_dir: Path) -> Optional[dict]:
    p = _registry_path(model_dir)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _write_registry(model_dir: Path, entry: dict) -> None:
    _registry_path(model_dir).write_text(json.dumps(entry), encoding="utf-8")


def _session_of_pid(pid: int) -> Optional[int]:
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\" -ErrorAction SilentlyContinue).SessionId"],
            capture_output=True, text=True, timeout=20,
            creationflags=_CREATE_NO_WINDOW,
        )
        out = (r.stdout or "").strip()
        return int(out) if out.isdigit() else None
    except Exception:
        return None


def _global_lock_path() -> Path:
    """One cross-context spawn lock for the shared daemon, keyed by the
    (global) pipe name under the per-USER ``LOCALAPPDATA`` dir.

    This is the SAME file for every Hermes context that shares an OS user
    (the global home AND every profile home all run as one user). The version
    that keyed it on ``tempfile.gettempdir()`` was BROKEN: Hermes overrides
    ``TMPDIR`` to a per-profile scratch dir, and ``gettempdir()`` follows
    ``TMPDIR`` -- so the lock file differed per context and two concurrent
    ``ensure_daemon()`` callers took two DIFFERENT lock files and both
    spawned, leaving two daemons on the one ``iwyh-onnx`` pipe.

    ``LOCALAPPDATA`` (``%LOCALAPPDATA%`` = C:\\Users\\<user>\\AppData\\Local)
    is stable per OS user and is NOT shadowed by the ``TMPDIR`` override, so
    every context serializes on the one file. Falls back to
    ``~\\AppData\\Local`` if the env var is ever unset.
    """
    localapp = os.environ.get("LOCALAPPDATA")
    base = Path(localapp) if localapp else Path(os.path.expanduser("~")) / "AppData" / "Local"
    return base / "iwyh" / f"{DAEMON_PIPE_NAME}-daemon.lock"


def _file_lock(model_dir: Optional[Path] = None):
    """Cross-process advisory lock (Windows msvcrt). Context manager.

    ``model_dir`` is accepted for signature stability but IGNORED: the lock
    file is the single global one (see ``_global_lock_path``), shared by every
    context, so concurrent spawners from different Hermes homes still
    serialize on the same file.
    """
    import msvcrt

    lockp = _global_lock_path()

    class _Lock:
        def __enter__(self):
            lockp.parent.mkdir(parents=True, exist_ok=True)
            self._f = open(lockp, "a+")
            self._f.seek(0)
            while True:
                try:
                    msvcrt.locking(self._f.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            # Write the owner pid only NOW that we hold the byte-range lock.
            # A pre-lock write/flush to byte 0 is a Windows sharing violation
            # when another spawner is holding the lock (the old per-model_dir
            # lock never raced on one file, so this bug stayed latent until the
            # lock went global).
            try:
                self._f.seek(0)
                self._f.write(f"{os.getpid()}\n")
                self._f.flush()
            except Exception:
                pass
            return self

        def __exit__(self, *exc):
            try:
                import msvcrt as _m
                _m.locking(self._f.fileno(), _m.LK_UNLCK, 1)
            except Exception:
                pass
            self._f.close()

    return _Lock()


def pipe_is_reachable(timeout_s: float = 2.0) -> bool:
    """True when a live daemon answers a ping over the pipe."""
    try:
        c = pipe_client.PipeClient(DAEMON_PIPE_NAME)
        c.connect(wait_s=timeout_s)
        try:
            c.ping()
            return True
        finally:
            c.close()
    except Exception:
        return False


def _pid_in_process_table(pid: int) -> bool:
    """Psapi.EnumProcesses membership: ALIVE if the pid appears in the
    system pid table. Requires NO access rights on the target process,
    which is exactly what makes it work cross-session / cross-account: a
    WMI provider in a service session spawns the daemon under that
    provider's account, and a user-session spawner cannot OpenProcess it
    without SeDebug (handle=0) -- the exit-code check is then simply
    unavailable, and pid-table membership (the pre-exit-code liveness
    test) is the correct fallback. A truly dead pid is removed from the
    table on exit.

    Psapi (not Toolhelp32): the Toolhelp32 Process32First/W pair
    misbehaves on this host (ERROR_MORE_DATA for both struct sizes,
    2026-12-18) while EnumProcesses is the documented, snapshot-free
    enumerator and verifies cleanly: live pid in, exited pid out."""
    import ctypes
    psapi = ctypes.windll.psapi
    psapi.EnumProcesses.argtypes = [
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    BUF = 4096
    arr = (ctypes.c_ulong * BUF)()
    ptr = ctypes.cast(arr, ctypes.POINTER(ctypes.c_ulong))
    needed = ctypes.c_ulong()
    # The table may grow between calls: a truncated first pass re-queries
    # with the reported need until it fits (bounded by BUF).
    for _ in range(3):
        if not psapi.EnumProcesses(ptr, BUF, ctypes.byref(needed)):
            return False
        if needed.value <= BUF * ctypes.sizeof(ctypes.c_ulong):
            break
    else:
        return False
    count = min(needed.value // ctypes.sizeof(ctypes.c_ulong), BUF)
    return any(arr[i] == pid for i in range(count))


_TYPED_K32 = None


def _kernel32_typed():
    """A kernel32 handle with 64-bit-correct ctypes signatures, cached.

    OpenProcess returns a HANDLE (void*, 64-bit). ctypes' default restype is
    c_int, which truncates the handle to 32 bits: the liveness check is then
    unreliable (a zeroed low word reads as 'no handle' for a live
    cross-session owner). Declaring restype=c_void_p and the arg types makes
    the probe trustworthy. Windows-only; the module-level cache + the
    os.name guards keep this importable off Windows.
    """
    global _TYPED_K32
    if _TYPED_K32 is None:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [
            ctypes.c_uint,  # dwDesiredAccess
            ctypes.c_int,   # bInheritHandle
            ctypes.c_uint32,  # dwProcessId
        ]
        k32.GetExitCodeProcess.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        _TYPED_K32 = k32
    return _TYPED_K32


def _pid_state(pid) -> str:
    """Classify a pid's liveness: 'ALIVE', 'DEAD', or 'UNKNOWN'.

    Used for spawn coalescing: a registry pid that is alive while the pipe is
    down means the daemon is mid-startup (model load 2-6 s) -- a second
    spawner must WAIT for the pipe, not double-spawn.

    ALIVE/DEAD come from the exit-code check; UNKNOWN is the case the
    previous two-valued _pid_alive conflated with DEAD and which drove the
    repeated twin waves (2026-12-18, 'coalesce pid=31888 stale age=9.2s'):
    a WMI provider in a service session spawns the daemon under that
    provider's account, and a spawner in a different session/account cannot
    OpenProcess it (access is checked against the process security
    descriptor, not the session). OpenProcess then refuses even though the
    process is alive. An access refusal is NOT evidence of exit, so it is
    reported as UNKNOWN and the caller decides (fresh UNKNOWN coalesces with
    a bounded wait; only a proven DEAD spawns).

    The mask is PROCESS_QUERY_LIMITED_INFORMATION (0x1000): the narrowest
    access that still permits GetExitCodeProcess, and the one most likely to
    be granted cross-session/cross-account (the broad PROCESS_QUERY_
    INFORMATION is the more likely to be refused).
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return "DEAD"
    if pid <= 0:
        return "DEAD"
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = _kernel32_typed()
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            try:
                code = ctypes.c_ulong(STILL_ACTIVE)
                if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return "DEAD"
                return "ALIVE" if code.value == STILL_ACTIVE else "DEAD"
            finally:
                k32.CloseHandle(handle)
        # OpenProcess refused (access): the exit-code check is impossible.
        # Table membership separates 'still here' (UNKNOWN) from 'gone'
        # (DEAD) without needing any access right on the target.
        return "UNKNOWN" if _pid_in_process_table(pid) else "DEAD"
    try:
        os.kill(pid, 0)
        return "ALIVE"
    except ProcessLookupError:
        return "DEAD"
    except PermissionError:
        # Exists but is not ours: we cannot prove it dead -> UNKNOWN.
        return "UNKNOWN"
    except OSError:
        return "DEAD"


def _pid_alive(pid) -> bool:
    """Coalescability, as the boolean callers (and existing tests) expect:
    True for a pid that is NOT proven dead -- i.e. ALIVE or UNKNOWN; False
    only for DEAD. A fresh UNKNOWN (access-refused but still in the table)
    must coalesce, not spawn, because the refusal is not exit evidence."""
    return _pid_state(pid) in ("ALIVE", "UNKNOWN")


# How long ensure_daemon waits for a (mid-startup or freshly spawned) daemon's
# pipe to come up. Model load is 2-6 s; 30 s is a generous upper bound that
# still bounds a sync caller.
_DAEMON_STARTUP_WAIT_S = 30.0

# A registry entry younger than this = its daemon is MID-STARTUP (another
# spawner just released the lock, model load in progress) -> coalesce (wait).
# Older + pid openable = an idle-exited / dying / zombie owner's stale entry
# -> spawn, do not wait on a pipe that will not come up on its own.
# (A terminating process stays openable on Windows for a window, so liveness
# alone is NOT the signal -- 2026-12-18 06:03 twin: both spawners saw the
# just-idle-exited registry pid as 'alive' and waited; nobody spawned.)
_STARTUP_GRACE_S = 90.0


def _registry_start_age_s(reg: dict) -> Optional[float]:
    """Age (s) of the registry entry's 'started' stamp; None if absent/undated."""
    ts = reg.get("started")
    if not ts:
        return None
    try:
        started = time.mktime(time.strptime(str(ts), "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, TypeError):
        return None
    return time.time() - started


def _acquire_or_spawn(model_dir: Path) -> int:
    """SINGLE-OWNER SPAWN COALESCING (called by the caller under the global
    file lock): if the registry's pid is alive while the pipe is down, that
    daemon is mid-startup (another spawner released the lock just before us)
    -> WAIT for its pipe instead of double-spawning.

    Regression (2026-12-18, 5:10:21 twin): at app restart N children warm up
    near-simultaneously; the lock serializes their decisions, but the pipe
    only goes live after verify+bind (~2-6 s), so every later spawner saw
    'pipe down' + a stale registry (it was written only AFTER the 30 s wait
    loop) and spawned again -- N-1 extra daemons, the extras zombie-blocking
    on the owner's open model-file handles. The registry is now written the
    moment the WMI spawn returns, so 'pid alive + pipe down' is detectable.
    """
    reg = _read_registry(model_dir) or {}
    try:
        reg_pid = int(reg.get("pid") or 0)
    except (TypeError, ValueError):
        reg_pid = 0
    # Coalesce only for a FRESH entry: pid alive AND 'started' within the
    # startup grace window (= the daemon is mid-model-load right now). A stale
    # entry (old started stamp) names an idle-exited/dying/zombie owner whose
    # process may still be briefly openable -- waiting on it would stall every
    # spawner for 30 s on a pipe that will not come up (2026-12-18 06:03 twin).
    # No 'started' stamp (legacy entry) is treated as coalescable when the pid
    # is alive: the conservative choice (wait <= 30 s) beats a duplicate spawn.
    age = _registry_start_age_s(reg)
    state = _pid_state(reg_pid) if reg_pid else "DEAD"
    fresh = age is None or age < _STARTUP_GRACE_S
    # In-flight spawn reservation (spawner-level coalescing): a valid registry
    # entry still inside the startup grace window means a worker was JUST
    # requested. It may not have materialized yet (WMI spawn is async) or
    # claimed the owner slot, so every later spawner coalesces onto it instead
    # of firing a second spawn -- this collapses N concurrent ensure requests
    # into exactly one Popen. Only a STALE entry (>= grace) or an
    # absent/pid-0 entry spawns. The worker-level owner mutex is the
    # independent last line if two slip through; probing that mutex here is
    # deliberately NOT the reservation (a named-mutex probe has the same
    # check-then-act gap as the very burst this fixes).
    coalesce = fresh and reg_pid != 0
    if coalesce:
        _dbg(f"ensure: coalesce pid={reg_pid} state={state} age="
             f"{(f'{age:.0f}s' if age is not None else 'n/a')} -> WAIT "
             f"(in-flight owner, no second spawn)")
        return reg_pid
    _dbg(f"ensure: coalesce pid={reg_pid} state={state} age="
         f"{(f'{age:.0f}s' if age is not None else 'n/a')} -> SPAWN")
    reg_pid = spawn_daemon_wmi()
    _write_registry(model_dir, {
        "pid": reg_pid, "session": _session_of_pid(reg_pid),
        "pipe": DAEMON_PIPE_NAME,
        "idle_exit_min": DAEMON_IDLE_EXIT_MIN,
        "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model_dir": str(model_dir),
    })
    return reg_pid


def ensure_daemon() -> pipe_client.PipeClient:
    """Return a connected pipe client; guarded-spawn the daemon if absent."""
    model_dir = shared_model_dir()
    if pipe_is_reachable():
        _dbg("ensure: fast-path reachable -> connect")
        c = pipe_client.PipeClient(DAEMON_PIPE_NAME)
        c.connect(wait_s=15.0)
        return c
    _dbg("ensure: fast-path UNREACHABLE -> lock")
    with _file_lock(model_dir):
        _dbg("ensure: lock acquired -> double-check")
        if pipe_is_reachable():
            _dbg("ensure: double-check reachable -> connect")
            c = pipe_client.PipeClient(DAEMON_PIPE_NAME)
            c.connect(wait_s=15.0)
            return c
        _dbg("ensure: double-check UNREACHABLE -> coalesce-or-spawn")
        _acquire_or_spawn(model_dir)
        # wait for the pipe to come up (model load 2-6 s + margin)
        deadline = time.monotonic() + _DAEMON_STARTUP_WAIT_S
        while time.monotonic() < deadline:
            if pipe_is_reachable(timeout_s=1.0):
                break
            time.sleep(0.2)
        c = pipe_client.PipeClient(DAEMON_PIPE_NAME)
        c.connect(wait_s=15.0)
        _dbg("ensure: connected -> return")
        return c


def daemon_status() -> dict:
    try:
        model_dir = shared_model_dir()
    except Exception as exc:
        # Inert-safe on a bare host (no resolvable Hermes home): no exception,
        # a known non-running state, and the home-INDEPENDENT constants so the
        # control surface can always render the pipe name + idle window.
        return {"state": "not-started", "error": str(exc),
                "pipe": DAEMON_PIPE_NAME,
                "idle_exit_min": DAEMON_IDLE_EXIT_MIN}
    reg = _read_registry(model_dir) or {}
    # Keep the probe short: when the daemon is up the pipe ping returns in
    # single-digit ms; when it is down this is the only cost. A 0.6 s window
    # cleanly separates "running" from "down" without stalling a sync caller
    # (the host-child loop contract) on a dashboard poll.
    live = pipe_is_reachable(timeout_s=0.6)
    pid = reg.get("pid")
    state = "running" if live else ("idle-exited" if reg.get("pid") else "not-started")
    return {
        "state": state,
        "pid": pid,
        "session": reg.get("session"),
        "pipe": DAEMON_PIPE_NAME,
        "idle_exit_min": reg.get("idle_exit_min", DAEMON_IDLE_EXIT_MIN),
        "model_dir": reg.get("model_dir"),
        "live": live,
    }


def daemon_control(action: str) -> dict:
    model_dir = shared_model_dir()
    action = (action or "").lower()
    if action in ("stop", "shutdown"):
        _dbg(f"control: stop requested")
        if not pipe_is_reachable(timeout_s=1.5):
            return {"ok": True, "state": "not-running"}
        # Who we are about to stop: a registry entry naming THIS pid is the
        # stopped owner's own record and must NOT survive the stop -- only a
        # FRESH entry naming a DIFFERENT (racing respawn) owner may.
        stopped_pid = (_read_registry(model_dir) or {}).get("pid")
        c = pipe_client.PipeClient(DAEMON_PIPE_NAME)
        c.connect(wait_s=5.0)
        try:
            c.request({"op": "shutdown"})
        except Exception:
            pass
        finally:
            c.close()
        # Only clear the registry when it does NOT name a FRESHER owner
        # different from the one just asked to exit: a racing (re)spawn may
        # have replaced the stopped owner while this call was in flight, and
        # clobbering its fresh entry makes every later spawner see 'no
        # owner' and spawn a duplicate (2026-12-18 twin at app-restart
        # waves). An entry still naming the just-stopped pid (fresh or not)
        # is that dying process's own record -- clear it.
        reg = _read_registry(model_dir) or {}
        reg_pid = reg.get("pid")
        age = _registry_start_age_s(reg)
        if not (reg_pid and reg_pid != stopped_pid
                and age is not None and age < _STARTUP_GRACE_S):
            _write_registry(model_dir, {"pid": None, "stopped": time.strftime("%Y-%m-%dT%H:%M:%S")})
            _dbg(f"control: registry cleared (stopped_pid={stopped_pid}, "
                 f"post-pid={reg_pid}, age={age if age is None else round(age, 1)}s)")
        else:
            _dbg(f"control: registry keeps fresh racing owner pid={reg_pid} "
                 f"(age={age:.0f}s, stopped_pid={stopped_pid})")
        return {"ok": True, "state": "stopped"}
    if action in ("start", "connect", "reconnect"):
        _dbg(f"control: {action} requested")
        client = ensure_daemon()
        return {"ok": True, "state": "running",
                "pid": (_read_registry(model_dir) or {}).get("pid")}
    if action in ("restart", "force-respawn"):
        _dbg(f"control: {action} requested")
        daemon_control("stop")
        # brief settle so the pipe is gone before we respawn
        for _ in range(20):
            if not pipe_is_reachable(timeout_s=0.3):
                break
            time.sleep(0.1)
        client = ensure_daemon()
        return {"ok": True, "state": "running",
                "pid": (_read_registry(model_dir) or {}).get("pid")}
    raise DaemonSpawnError(f"unknown daemon control action: {action!r}")


__all__ = [
    "DAEMON_PIPE_NAME", "DAEMON_IDLE_EXIT_MIN", "DaemonSpawnError",
    "shared_model_dir", "resolve_daemon_venv_python", "resolve_daemon_launcher",
    "build_daemon_cmdline",
    "spawn_daemon_wmi", "ensure_daemon", "daemon_status", "daemon_control",
    "pipe_is_reachable", "_read_registry",
]
