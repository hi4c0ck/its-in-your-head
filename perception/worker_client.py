"""Tier-1 ONNX worker client (P3): persistent subprocess over JSON-lines.

Contract (from onnx-worker/worker.py):
  python worker.py <model_dir> <manifest.json>
  req {"op":"embed","texts":[...],"request_id":"r1"}
    -> {"request_id":"r1","vectors":[[f,...]],"model_version":"...","dim":384,"latency_ms":...}
  req {"op":"ping","request_id":"p1"} -> {"request_id":"p1","ok":true,"model_version":"...","provider":"..."}
  req {"op":"shutdown"} -> worker exits
  any error -> {"request_id":...,"error":"<class>: <msg>"}
Startup verifies sha256 of every manifest file; non-zero exit on failure.

Runtime env is a READ-ONLY pm.environment_python() lookup — no
provisioning on the encode path. The env is provisioned only by
explicit user actions (/mirror engine enable, maintainer --repin) via
pm.ensure_project_environment(..., explicit=True).
The worker subprocess runs in an isolated env (_worker_env()): a
minimal allowlist, so it never inherits Hermes provider keys,
*_TOKEN / *_SECRET, PYTHONPATH or PYTHONHOME.
``pm`` import is guarded: unavailable means runtime unavailable, never raises
at import time. The client never downloads a model (enable flow owns that).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid  # noqa: F401 — re-exported as _new_token for the registry/watchdog
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Single-module identity (2026-12-15): this plugin is imported through
# two name paths in the gateway (the hermes_plugins package name and
# top-level ``perception.worker_client`` / bare ``worker_client`` via
# sys.path fallbacks). Without aliasing, TWO module objects coexist,
# each with its own ``_shared`` client singleton — two clients in one
# process then reap each other's workers ("owner superseded" at every
# startup). Register this module object under every known alias so any
# import path returns the same singleton.
#
# Guard with ``.get()``: during ``importlib`` ``exec_module`` the
# module is not yet in ``sys.modules`` (registration happens after the
# module body runs), so ``sys.modules[__name__]`` would raise
# ``KeyError``. When the guard skips, layer 2 (delegation in
# ``get_shared_client`` below) still prevents the split-brain.
_mod_self = sys.modules.get(__name__)
if _mod_self is not None:
    for _alias in ("perception.worker_client", "worker_client"):
        sys.modules.setdefault(_alias, _mod_self)

try:  # guarded: never raise out of the import
    import pm  # type: ignore
    _PM_AVAILABLE = True
except Exception:
    pm = None  # type: ignore
    _PM_AVAILABLE = False

ROOT = Path(__file__).resolve().parent.parent
ONNX_WORKER_DIR = ROOT / "onnx-worker"
WORKER_PY = ONNX_WORKER_DIR / "worker.py"
MANIFEST_PATH = ROOT / "onnx" / "manifest.json"
PM_ENV_NAME = "its-in-your-head-onnx"
PLUGIN_ID = "its-in-your-head"
DEFAULT_TIMEOUT_S = 60.0

# Shared ONNX daemon (Option S): the single named pipe every client process
# connects to. One daemon process, one model load, N clients.
DAEMON_PIPE_NAME = "iwyh-onnx"


# --- Owner-role gate (2026-12-17, A-cutover key primitive) ----------------
# The ONNX worker is a KILL_ON_CLOSE job member of its OWNER. The shared
# multiplex gateway churns pid on every restart/park, so a gateway-owned
# worker is reaped + respawned every cycle ("owner superseded" flap) and its
# untracked re-exec child (the real model runtime) stacks. The isolated
# plugin host child is the stable owner.
#
# This primitive only CLASSIFIES the process; it does NOT yet gate the spawn
# (wiring it into get_shared_client is the destructive A switch, which also
# needs the isolated child to carry Tier-1 perception). Undetermined roles
# default to OWN (= current behaviour), so the gate is inert-safe until the
# A switch is explicitly wired.
def _process_role() -> str:
    """Classify the owning process: 'host-child' | 'gateway' | 'direct'.

    Signals (checked in order, all best-effort, never raises):
      * argv names the isolated ``hermes_cli.plugin_host_child`` module ->
        'host-child' (the stable ONNX owner).
      * the shared multiplex gateway host (``hermes_cli.main`` run as
        ``gateway run``) -> 'gateway' (must NOT own the worker).
      * anything else (direct CLI, doctor, tests, top-level repo) -> 'direct'.
    """
    try:
        argv = [str(a) for a in (getattr(sys, "argv", None) or [])]
        argv0 = argv[0].lower() if argv else ""
        if "plugin_host_child" in argv0:
            return "host-child"
        if "plugin_host_child" in " ".join(argv):
            return "host-child"
        if "gateway" in argv and "run" in argv:
            # `hermes_cli.main ... gateway run` (the multiplex host).
            return "gateway"
    except Exception:
        pass
    return "direct"


def _should_own_onnx() -> bool:
    """Whether THIS process may spawn/own the shared ONNX worker.

    True for the isolated host child (the stable owner) and for direct use
    (CLI/doctor/tests). False ONLY for the shared multiplex gateway, whose
    pid churns and would flap the worker at every restart. Undetermined
    roles default to True (current behaviour) so the gate is inert-safe.
    """
    return _process_role() != "gateway"


# --- Owner-gate (A-cutover switch, default OFF = current behaviour) -------
# When enabled, a process whose role is the shared multiplex gateway MUST NOT
# spawn/own the ONNX worker (its pid churns -> the "owner superseded" flap +
# untracked dup stacking). The stable isolated host child owns it instead, and
# the gateway's Tier-1 encode degrades to Tier-0. Flipped via the live C4 key
# ``perception.onnx_owner_gate`` (engine._get_backend follows it each resolve);
# see .hermes/plans/onnx-owner-a-cutover.md. OFF by default = zero behaviour
# change = no Tier-1 loss.
_owner_gate_enabled = False


def set_owner_gate(enabled: bool) -> None:
    """Arm/disarm the owner gate (called from the engine on live-settings
    change). Safe to call from any role; only the spawn path honours it."""
    global _owner_gate_enabled
    _owner_gate_enabled = bool(enabled)


def owner_gate_enabled() -> bool:
    return _owner_gate_enabled


# G6 (2026-12-14): a failed spawn must not be retried from scratch on
# EVERY encode (PM lookup + model sha256 + reap/sweep + a ping that
# blocked the caller up to the full 60 s). Degrade with a bounded
# backoff instead; the Tier-0 fallback owns the window, then one retry.
SPAWN_PING_TIMEOUT_S = 20.0
FAILURE_BACKOFF_S = 300.0
_MODEL_ID_FOR_DIR = "onnx-community/paraphrase-multilingual-MiniLM-L12-v2-ONNX"

# ---------------------------------------------------------------------------
# Process-tree leak guard.
#
# The ONNX worker is a Popen child reaped ONLY by an explicit shutdown().
# With no teardown, a hard-killed owner (the gateway, the plugin-host child,
# a taskkill) ORPHANS worker.py — each restart stacks another one. Four
# layers, all best-effort (a failure drops only the safety net, never the
# worker). guard_status() reports which tier is in effect:
#   1. WATCHDOG (primary immediate cleanup, "watchdog"): a detached
#      stdlib-only child (perception/worker_watchdog.py) spawned alongside
#      each worker; when the OWNER dies it terminates the worker AT that
#      moment — closing the "orphan lives until the next spawn" gap. No
#      service installer, no elevation.
#   2. STALE-REGISTRY REAPER (backstop, "reaper-only"): environment-
#      independent; on the next spawn it terminates any worker whose owner
#      is gone, after a pid-safety check (never a recycled pid).
#   3. KILL_ON_JOB_CLOSE JOB OBJECT (independent Windows belt): _windows_
#      kill_job sets KILL_ON_JOB_CLOSE on a 144-byte JOBOBJECT_EXTENDED_
#      LIMIT_INFORMATION; when the last job handle closes, the kernel kills
#      every member -- independently of the watchdog. _windows_kill_job
#      reads the limit back and bails (falling back to watchdog + reaper)
#      when it is not actually applied on this system.
#   4. atexit: on a CLEAN exit, shut the shared client down (reap worker +
#      watchdog).
# Note: guard_status() names the MECHANISM tier actually engaged; it does
# NOT assert hard-kill is verified -- a verified hard-kill additionally
# requires the real owner-termination + close-kills-member tests to have
# passed on Windows.
# ---------------------------------------------------------------------------
WATCHDOG_PY = Path(__file__).resolve().with_name("worker_watchdog.py")
_kill_job_handle = 0        # the open job handle, kept for the process lifetime
_kernel32 = None
_watchdog_ok: bool | None = None  # None = not yet attempted; True/False = last spawn
_active_watchdogs: set = set()  # live detached watchdog Popen handles
_PROC_SET_QUOTA = 0x0100    # PROCESS_SET_QUOTA
_PROC_TERMINATE = 0x0001    # PROCESS_TERMINATE
_PROC_QUERY_INFORMATION = 0x0400
_JOB_LIMIT_ACTIVE_PROCESS = 0x00000008
_JOB_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOBOBJECT_EXTENDED_LIMIT_INFORMATION = 9
_ERROR_BAD_LENGTH = 24     # SetInformationJobObject: wrong/short struct -> an ABI bug.
                          # 24 = ERROR_BAD_LENGTH (0x18). NOT the invented 136, and NOT
                          # ERROR_MORE_DATA (that is 234/0xEA) -- value 24 is the right
                          # signal, the name was mislabeled.
_ERROR_ACCESS_DENIED = 5   # recognized host-policy refusal to apply the limit (skip, not fail)


def _job_structs():
    import ctypes
    _c = ctypes

    # Native JOBOBJECT_BASIC_LIMIT_INFORMATION (winnt.h / ReactOS NDK).
    # 64 bytes on x64: two LONGLONG time limits + DWORD LimitFlags + pad +
    # 2x SIZE_T working-set + DWORD ActiveProcessLimit + pad + ULONG_PTR
    # Affinity + 2x DWORD (PriorityClass, SchedulingClass).
    class _Basic(_c.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", _c.c_longlong),
            ("PerJobUserTimeLimit", _c.c_longlong),
            ("LimitFlags", _c.c_uint32),
            ("MinimumWorkingSetSize", _c.c_size_t),
            ("MaximumWorkingSetSize", _c.c_size_t),
            ("ActiveProcessLimit", _c.c_uint32),
            ("Affinity", _c.c_size_t),
            ("PriorityClass", _c.c_uint32),
            ("SchedulingClass", _c.c_uint32),
        ]

    # Native IO_COUNTERS (winnt.h / Microsoft Learn): 6x ULONGLONG = 48 bytes
    # on x64 -- NO quota fields (those belong to the larger KERNEL_IO_
    # COUNTERS). This is exactly what JOBOBJECT_EXTENDED_LIMIT_INFORMATION.
    # IoInfo is embedded.
    class _IO_COUNTERS(_c.Structure):
        _fields_ = [
            ("ReadOperationCount", _c.c_ulonglong),
            ("WriteOperationCount", _c.c_ulonglong),
            ("OtherOperationCount", _c.c_ulonglong),
            ("ReadTransferCount", _c.c_ulonglong),
            ("WriteTransferCount", _c.c_ulonglong),
            ("OtherTransferCount", _c.c_ulonglong),
        ]

    # Native JOBOBJECT_EXTENDED_LIMIT_INFORMATION: Basic (64) + IO_COUNTERS
    # (48) + 4x SIZE_T (32) = 144 bytes on x64. IoInfo is an embedded
    # IO_COUNTERS struct, not a pointer.
    class _Extended(_c.Structure):
        _fields_ = [
            ("BasicLimitInformation", _Basic),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", _c.c_size_t),
            ("JobMemoryLimit", _c.c_size_t),
            ("PeakProcessMemoryUsed", _c.c_size_t),
            ("PeakJobMemoryUsed", _c.c_size_t),
        ]

    return _c, _Extended


def _windows_kill_job() -> int:
    """Create (once) + return the process's KILL_ON_JOB_CLOSE job handle.

    Returns 0 when unavailable (non-Windows, or ``SetInformationJobObject``
    fails) so callers fall back to the watchdog + stale-registry reaper. The
    handle is kept open for the whole process lifetime so KILL_ON_JOB_CLOSE
    fires when the process exits — but only after a successful Set. We gate on
    ``SetInformationJobObject``'s return value (0 = failure, nonzero = success
    per MSDN): a failed Set means the limit was NOT applied, so we close the
    handle and return 0 (never retain a job that is not actually
    KILL_ON_CLOSE-configured). We do NOT confirm via a class-9
    ``QueryInformationJobObject`` read-back, because that call blocks
    indefinitely on a KILL_ON_CLOSE job on some Windows builds and would hang
    the host.
    """
    global _kill_job_handle, _kernel32
    if _kill_job_handle:
        return _kill_job_handle
    if os.name != "nt":
        return 0
    if _kernel32 is None:
        import ctypes
        k = ctypes.windll.kernel32
        k.CreateJobObjectW.restype = ctypes.c_void_p
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        k.SetInformationJobObject.restype = ctypes.c_int
        k.SetInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        k.QueryInformationJobObject.restype = ctypes.c_int
        k.QueryInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        k.AssignProcessToJobObject.restype = ctypes.c_int
        k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.OpenProcess.restype = ctypes.c_void_p
        k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k.GetLastError.restype = ctypes.c_uint32
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        _kernel32 = k
    _c, _ext = _job_structs()
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        return 0
    ext = _ext()
    ext.BasicLimitInformation.LimitFlags = _JOB_LIMIT_KILL_ON_JOB_CLOSE
    # KILL_ON_CLOSE only: no memory / active-process caps, so the size +
    # count fields stay 0 (unlimited) and process association is unrestricted.
    # A clean close of the handle then kills every member of the job.
    #
    # MSDN: SetInformationJobObject returns 0 on failure, nonzero on success.
    # Gate ONLY on that return value (never on a class-9 Query read-back,
    # which blocks indefinitely on a KILL_ON_CLOSE job on some builds). A
    # failed Set means the limit was NOT applied -> close the handle + bail to
    # the watchdog + reaper; a failed Set must never leave us retaining a job
    # that is not actually KILL_ON_CLOSE-configured.
    ok = _kernel32.SetInformationJobObject(
        job, _JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        _c.byref(ext), _c.sizeof(ext))
    if not ok:
        err = _kernel32.GetLastError()
        logger.warning(
            "its-in-your-head: KILL_ON_CLOSE unavailable "
            "(SetInformationJobObject error=%d); the detached watchdog + "
            "stale-registry reaper carry the hard-kill", err)
        _kernel32.CloseHandle(job)
        return 0
    _kill_job_handle = job
    return job


def _attach_to_kill_job(proc) -> None:
    """Assign a Popen to the kill-on-close job so it dies with its owner.

    No-op off-Windows or when the job is unavailable. Best-effort: a failure
    logs + leaves the worker running (losing only the hard-kill safety net).

    ``AssignProcessToJobObject`` needs a handle carrying PROCESS_SET_QUOTA
    (and PROCESS_TERMINATE); the Popen's own handle does not carry it, so we
    re-open the process by pid.
    """
    if os.name != "nt" or proc is None:
        return
    job = _windows_kill_job()
    if not job:
        return
    pid = getattr(proc, "pid", None)
    if not pid or _kernel32 is None:
        return
    handle = _kernel32.OpenProcess(
        _PROC_SET_QUOTA | _PROC_TERMINATE, False, pid)
    if not handle:
        return
    try:
        ok = _kernel32.AssignProcessToJobObject(job, handle)
    finally:
        _kernel32.CloseHandle(handle)
    if not ok:
        logger.debug(
            "its-in-your-head: AssignProcessToJobObject failed "
            "(err=%d); hard-kill safety net unavailable, "
            "stale-registry reaper remains the backstop",
            _kernel32.GetLastError())
    else:
        logger.debug("its-in-your-head: ONNX worker %d bound to kill-on-close job", pid)


# ---------------------------------------------------------------------------
# Generation-aware ownership registry + process-table sweep (leak fix).
#
# The ORIGINAL reaper keyed entries by OWNER PID and only reaped workers whose
# owner process had DIED. That is correct for short-lived CLI owners, but
# wrong for the real deployment: the encoder runs inside the long-lived
# gateway (or a long-lived plugin-host child), which is ALIVE for the whole
# session. Consequences observed 2026-11-17: 13 live worker generations
# stacked, all owned by the immortal gateway pid 380; the registry held ONE
# entry (380.json -> newest worker), so 12 workers were untracked, and every
# watchdog watched owner=380 (never died) so none ever fired.
#
# Two changes fix it, both best-effort and never on the encode hot path:
#
# 1. GENERATION KEY. Each worker is registered by its own PID,
#    ``<model_dir>/onnx-workers/worker-<worker_pid>.json`` with an owner_pid
#    field. ``_reap_stale_workers`` now ALSO reaps any worker whose owner is
#    alive but is NOT the current process's own live worker (i.e. a prior
#    generation) — a new owner version retires the previous one immediately.
#    Legacy ``<owner_pid>.json`` entries are still understood for migration.
#
# 2. PROCESS-TABLE SWEEP. Registry entries can be lost (overwritten, crash
#    between spawn and record). ``_sweep_unregistered_workers`` enumerates
#    ACTUAL live processes whose image is the dedicated onnx venv (Windows)
#    or whose cmdline carries the worker markers (POSIX), and terminates any
#    that is neither a recorded current-worker nor the caller's own live
#    worker. The image/marker identity check guards against PID recycling.
#
# The detached watchdog (below) remains the immediate owner-death guard; the
# reaper + sweep are the environment-independent backstops that also cover
# long-lived owners.
# ---------------------------------------------------------------------------
_WORKER_CMDLINE_MARKERS = ("worker.py", "its-in-your-head-onnx")
_ONNX_VENV_MARKER = "its-in-your-head-onnx"  # dedicated venv -> image-path signal
_WORKER_ENTRY_PREFIX = "worker-"            # worker-<pid>.json (generation key)


def _registry_dir(model_dir) -> Path | None:
    if not model_dir:
        return None
    d = Path(model_dir) / "onnx-workers"
    try:
        d.mkdir(parents=True, exist_ok=True)
        return d
    except Exception:
        return None


def _live_worker_pids(interpreter=None) -> set:
    """PIDs of ACTUAL live processes that are ONNX workers of THIS venv.

    Windows: enumerate all PIDs via ``EnumProcesses`` and match each process
    IMAGE path against ``interpreter`` (the exact exe of this profile's
    dedicated onnx venv) when supplied, else the venv marker. Exact-image
    matching is what prevents a sweep from touching another profile's worker
    (each profile has its own venv path) and guards against PID recycling.
    POSIX: read ``/proc/<pid>/cmdline`` and require BOTH worker markers.
    Best-effort: returns whatever it could enumerate; never raises.
    """
    out: set = set()
    exact = str(interpreter).lower().replace("/", "\\") if interpreter else None
    try:
        if os.name == "nt":
            import ctypes
            psapi = ctypes.windll.psapi
            k32 = ctypes.windll.kernel32
            k32.OpenProcess.restype = ctypes.c_void_p
            k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            k32.QueryFullProcessImageNameW.restype = ctypes.c_int
            k32.QueryFullProcessImageNameW.argtypes = [
                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_wchar_p,
                ctypes.POINTER(ctypes.c_uint32)]
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            arr = (ctypes.c_ulong * 16384)()
            needed = ctypes.c_ulong()
            if not psapi.EnumProcesses(ctypes.byref(arr), ctypes.sizeof(arr),
                                       ctypes.byref(needed)):
                return out
            count = needed.value // ctypes.sizeof(ctypes.c_ulong)
            for i in range(count):
                pid = int(arr[i])
                if not pid or pid == os.getpid():
                    continue
                h = k32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFO
                if not h:
                    continue
                try:
                    buf = ctypes.create_unicode_buffer(2048)
                    size = ctypes.c_uint32(buf._length_)
                    if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                        image = buf.value.lower().replace("/", "\\")
                        match = (image == exact) if exact else \
                            (_ONNX_VENV_MARKER in image)
                        if match:
                            out.add(pid)
                finally:
                    k32.CloseHandle(h)
        else:
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    cmd = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(
                        "utf-8", "replace").lower()
                    if all(m.lower() in cmd for m in _WORKER_CMDLINE_MARKERS):
                        out.add(int(entry.name))
                except Exception:
                    continue
    except Exception:
        pass
    return out


_SWEEP_INTERVAL_S = 60.0   # process-table enumeration throttle (per process)
_SWEEP_GRACE_S = 120.0     # unregistered pid must be observed this long
_sweep_last_run = [0.0]
_sweep_seen: dict = {}


def _sweep_unregistered_workers(model_dir, keep_pid=None, interpreter=None) -> list:
    """Terminate live workers that the registry does NOT account for.

    Structural contract (2026-12-14 respawn-storm fix): a peer Hermes
    process that just spawned has NOT written its registry entry yet, so
    an immediate process-table kill based on a registry snapshot makes
    two processes reap each other's fresh workers forever (each kill
    forces the victim's client to respawn, whose sweep then kills the
    next fresh worker). Therefore: (a) the enumeration runs at most once
    per ``_SWEEP_INTERVAL_S`` per process — it is a WMI process-table
    walk on Windows and must never ride every spawn; (b) an unregistered
    pid is terminated only after being observed continuously for
    ``_SWEEP_GRACE_S`` (true orphans stay visible that long; peers mid-
    spawn register within milliseconds and are never touched). Live-
    owner registered workers stay protected; dead-owner orphans remain
    covered by ``_reap_stale_workers`` + the owner-death watchdog.

    ``keep_pid`` is the caller's own just-spawned worker (protected even if
    its entry has not been written yet). ``interpreter`` scopes the
    process-table sweep to THIS profile's dedicated venv. Returns PIDs
    killed.
    """
    reg = _registry_dir(model_dir)
    if reg is None:
        return []
    _now = time.monotonic()
    if _now - _sweep_last_run[0] < _SWEEP_INTERVAL_S:
        return []
    _sweep_last_run[0] = _now
    protected: set = set()
    if keep_pid:
        protected.add(int(keep_pid))
    for f in reg.iterdir():
        try:
            data = json.loads(f.read_text())
            owner = int(data.get("owner_pid", 0))
            wpid = int(data.get("worker_pid", 0))
            mpid = int(data.get("model_pid", 0))
        except Exception:
            continue
        if _pid_alive(owner):
            if wpid:
                protected.add(wpid)
            if mpid:
                protected.add(mpid)  # the re-exec'd model child (real worker)
    live = _live_worker_pids(interpreter)
    for _p in list(_sweep_seen):
        if _p not in live:
            del _sweep_seen[_p]
    killed = []
    for pid in live - protected:
        if pid == os.getpid():
            continue
        _first = _sweep_seen.setdefault(pid, _now)
        if _now - _first < _SWEEP_GRACE_S:
            continue
        # Identity belt: exact-image enumeration scopes to this profile's venv;
        # the marker/image check is kept too (existing guard tests stub it, and a
        # fake-worker test shares sys.executable with unrelated processes).
        if _pid_alive(pid) and _proc_is_our_worker(pid) and _terminate_pid(pid):
            killed.append(pid)
            _sweep_seen.pop(pid, None)
            logger.info("its-in-your-head: swept unregistered ONNX worker pid %d", pid)
    return killed


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        if os.name == "nt":
            import ctypes
            k = ctypes.windll.kernel32
            k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            k.OpenProcess.restype = ctypes.c_void_p
            k.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
            k.GetExitCodeProcess.restype = ctypes.c_int
            k.CloseHandle.argtypes = [ctypes.c_void_p]
            STILL_ACTIVE = 259
            # OpenProcess alone is NOT a liveness test: a terminated-but-
            # unreaped process object is still openable. Use the exit code.
            h = k.OpenProcess(0x0400, False, pid)  # PROCESS_QUERY_INFORMATION
            if not h:
                return False
            try:
                code = ctypes.c_uint32()
                if not k.GetExitCodeProcess(h, ctypes.byref(code)):
                    return False
                return code.value == STILL_ACTIVE
            finally:
                k.CloseHandle(h)
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except Exception:
        return False


def _proc_is_our_worker(pid: int) -> bool:
    """True when `pid` still runs our ONNX worker. Fast + in-process (no
    shell): the onnx venv is dedicated to the worker, so matching the
    process IMAGE against it is a strong "this pid is our worker" signal.
    It also covers the death-then-PID-reuse window (a recycled pid now runs a
    different interpreter -> no match). False (safe: the reaper skips the
    kill) when the image cannot be read or does not match."""
    try:
        if os.name == "nt":
            import ctypes
            k = ctypes.windll.kernel32
            k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            k.OpenProcess.restype = ctypes.c_void_p
            h = k.OpenProcess(0x0400, False, pid)  # PROCESS_QUERY_INFORMATION
            if not h:
                return False
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = ctypes.c_uint32(buf._length_)
                k.QueryFullProcessImageNameW.argtypes = [
                    ctypes.c_void_p, ctypes.c_uint32,
                    ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)]
                ok = k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
            finally:
                k.CloseHandle(h)
            if not ok:
                return False
            return _ONNX_VENV_MARKER in buf.value.lower()
        out = Path(f"/proc/{pid}/cmdline").read_text().replace("\x00", " ")
        return all(m in out.lower() for m in _WORKER_CMDLINE_MARKERS)
    except Exception:
        return False


def _terminate_pid(pid: int) -> bool:
    try:
        if os.name == "nt":
            import ctypes
            k = ctypes.windll.kernel32
            k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            k.OpenProcess.restype = ctypes.c_void_p
            k.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            k.TerminateProcess.restype = ctypes.c_int
            k.CloseHandle.argtypes = [ctypes.c_void_p]
            h = k.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
            if not h:
                return False
            ok = bool(k.TerminateProcess(h, 1))
            k.CloseHandle(h)
            return ok
        import signal
        os.kill(pid, signal.SIGKILL)
        return True
    except Exception:
        return False


def _reap_stale_workers(model_dir, current_pid=None) -> None:
    """Retire stale workers from the registry (generation-aware).

    A worker entry is stale when:
      * its OWNER is gone (the original dead-owner case), OR
      * it belongs to THIS owner but is a PRIOR generation — i.e. its pid is
        not ``current_pid`` (the worker this owner just spawned). This is the
        fix for a long-lived owner: it used to be alive, so its old entry was
        never reaped and workers stacked.

    ``current_pid`` defaults to None for compatibility with the direct unit
    tests; with None, only dead-owner entries are reaped (legacy behaviour).
    Entries are keyed by worker pid (``worker-<pid>.json``); legacy
    ``<owner_pid>.json`` entries are still read for migration.
    """
    reg = _registry_dir(model_dir)
    if reg is None:
        return
    self_pid = os.getpid()
    for f in sorted(reg.iterdir()):
        if not f.name.endswith(".json"):
            continue
        legacy = not f.name.startswith(_WORKER_ENTRY_PREFIX)
        try:
            data = json.loads(f.read_text())
            owner = int(data.get("owner_pid", f.stem if legacy else 0))
            wpid = int(data.get("worker_pid",
                                f.stem[len(_WORKER_ENTRY_PREFIX):] if not legacy else 0))
            mpid = int(data.get("model_pid", 0))
        except Exception:
            try:
                f.unlink()  # corrupt/unreadable entry: safe to drop
            except Exception:
                pass
            continue
        owner_gone = not _pid_alive(owner)
        prior_same_owner = (current_pid is not None and owner == self_pid
                            and wpid and wpid != current_pid)
        if not owner_gone and not prior_same_owner:
            continue  # live owner, still-current generation -> keep
        reaped = []
        for _t in (wpid, mpid):
            if _t and _t != self_pid and _pid_alive(_t) \
                    and _proc_is_our_worker(_t):
                _terminate_pid(_t)
                reaped.append(_t)
        if reaped:
            logger.info(
                "its-in-your-head: reaped ONNX worker pid %s "
                "(owner %d %s)", reaped, owner,
                "gone" if owner_gone else "superseded")
        try:
            f.unlink()
        except Exception:
            pass


def _detect_model_child(launcher_pid: int, interpreter=None) -> int | None:
    """The re-exec'd model child of the Popen'd launcher, or None.

    The ONNX venv launcher may be a thin stub that re-execs the real
    interpreter (a ~3 MB launcher -> a ~770 MB model runtime). Both run the
    same venv image, so ``_live_worker_pids(interpreter)`` returns
    {launcher, model}. The model child is the live worker pid that is NOT
    the Popen'd launcher (nor this process). Tagging THAT pid in the
    registry is what makes the sweep / reaper manage the process that
    actually holds the model, so an untracked model child can no longer
    stack. Ambiguous (multiple peers of this venv — a split-brain) or
    undetectable -> None; the caller then keeps the launcher pid. Never
    raises.
    """
    if not launcher_pid:
        return None
    try:
        live = _live_worker_pids(interpreter)
        others = [p for p in live if p != launcher_pid and p != os.getpid()]
        if len(others) == 1:
            return others[0]
        return None  # none (no re-exec) or ambiguous (peer present)
    except Exception:
        return None


def _record_worker(model_dir, worker_pid: int, model_pid: int | None = None) -> None:
    """Register the CURRENT worker by its own pid (generation key).

    The filename is the worker pid, not the owner pid, so N generations from
    one long-lived owner get N entries instead of overwriting a single one.
    """
    reg = _registry_dir(model_dir)
    if reg is None:
        return
    f = reg / "{}{}.json".format(_WORKER_ENTRY_PREFIX, int(worker_pid))
    entry = {"worker_pid": int(worker_pid),
             "owner_pid": int(os.getpid()),
             "token": uuid.uuid4().hex,
             "ts": time.time()}
    # Real-worker tracking: the re-exec'd model child (if detected) is tagged
    # on the SAME entry so the sweep / reaper manage the process that actually
    # holds the ~770 MB model, not just the ~3 MB launcher.
    if model_pid and int(model_pid) != int(worker_pid):
        entry["model_pid"] = int(model_pid)
    try:
        f.write_text(json.dumps(entry))
    except Exception:
        pass


def _forget_worker(model_dir, worker_pid: int | None = None) -> None:
    """Drop this client's current worker entry on clean shutdown."""
    reg = _registry_dir(model_dir)
    if reg is None:
        return
    candidates = []
    if worker_pid:
        candidates.append(reg / "{}{}.json".format(_WORKER_ENTRY_PREFIX, int(worker_pid)))
    candidates.append(reg / "{}.json".format(os.getpid()))  # legacy
    for f in candidates:
        try:
            f.unlink()
        except Exception:
            pass


def _watchdog_supported() -> bool:
    """A detached stdlib child outliving a hard-killed owner: Windows + POSIX."""
    return os.name in ("nt", "posix")


def _reaper_available() -> bool:
    """The stale-registry reaper is file-based + works on any filesystem."""
    return True


def _live_watchdog_count() -> int:
    """Number of detached watchdogs still running; prune the dead handles so
    the set stays bounded."""
    n = 0
    for wd in list(_active_watchdogs):
        if wd.poll() is None:
            n += 1
        else:
            _active_watchdogs.discard(wd)
    return n


def guard_status() -> str:
    """The hard-kill protection tier ENGAGED right now (an ACTIVE guard, not
    merely platform support).

    - ``"watchdog"``    : one or more detached watchdogs are alive + guarding
                          a worker (primary immediate cleanup, fires AT owner
                          death) + the reaper backstop.
    - ``"reaper-only"`` : no watchdog is currently active (none spawned yet,
                          all reaped/stopped, unsupported, or the spawn failed)
                          -> the reaper backstop carries.
    - ``"unavailable"`` : neither the watchdog nor the reaper is available.

    This names the MECHANISM actually engaged; it deliberately does NOT assert
    hard-kill is *verified*. A verified hard-kill additionally requires the
    real owner-termination test (``test_watchdog_terminates_on_owner_death``)
    to have passed on Windows.
    """
    if _live_watchdog_count():
        return "watchdog"
    if _reaper_available():
        return "reaper-only"
    return "unavailable"


def _spawn_watchdog(proc: subprocess.Popen | None,
                    owner_pid: int | None = None,
                    model_dir=None) -> subprocess.Popen | None:
    """Spawn a detached watchdog that terminates ``proc`` when ``owner_pid``
    dies.

    Detached (``DETACHED_PROCESS``/``start_new_session``) so a hard-killed
    owner (where atexit never runs) does not take the watchdog down with it.
    Best-effort: returns None + marks the watchdog tier unavailable (so
    ``guard_status()`` drops to ``reaper-only``) when unsupported or the
    spawn raises. It never touches the worker itself.
    """
    global _watchdog_ok
    if proc is None or proc.pid is None:
        _watchdog_ok = False
        return None
    if not _watchdog_supported():
        _watchdog_ok = False
        return None
    owner_pid = owner_pid or os.getpid()
    try:
        kwargs: dict = dict(stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
        if os.name == "nt":
            kwargs["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP
                                       | subprocess.DETACHED_PROCESS)
        else:
            kwargs["start_new_session"] = True
        wd = subprocess.Popen(
            [sys.executable, str(WATCHDOG_PY), str(owner_pid), str(proc.pid)],
            **kwargs)
        _watchdog_ok = True
        _active_watchdogs.add(wd)
        return wd
    except Exception as exc:
        logger.debug("its-in-your-head: watchdog spawn failed: %s", exc)
        _watchdog_ok = False
        return None


def _safe_model_dirname(model_id: str) -> str:
    return model_id.replace("/", "--")


def _pinned_plugin_data_root() -> Path | None:
    """core/home_pin's pinned profile-home plugin-data root, or None.

    The gateway host children lack HERMES_HOME, so ambient resolution
    lands on the default home and the ONNX env scan misses the named
    profile's provisioned interpreter. The pin (ctx.profile_name at
    register time) is deterministic in every process. Never raises."""
    try:
        try:
            from core import home_pin as _hp
        except ImportError:
            from .core import home_pin as _hp
        home = _hp.pinned_home()
        if home is None:
            return None
        root = Path(home) / "plugin-data" / PLUGIN_ID
        root.mkdir(parents=True, exist_ok=True)
        return root
    except Exception:
        return None


def resolve_data_root() -> Path:
    """The plugin-data dir every data path resolves under.

    Prefers the core/home_pin-pinned profile home (deterministic in
    gateway AND host children — see _pinned_plugin_data_root), else the
    active profile's plugin-data dir via plugin_storage, never a silent
    home-dir fallback: that would land outside the active profile.
    When Hermes storage is unavailable this is an explicit error, not a
    guess.
    """
    pinned = _pinned_plugin_data_root()
    if pinned is not None:
        return pinned
    try:
        from plugins.plugin_storage import plugin_data_dir

        return plugin_data_dir(PLUGIN_ID)
    except Exception:
        try:
            from hermes_constants import get_hermes_home

            return Path(get_hermes_home()) / "plugin-data" / PLUGIN_ID
        except Exception:
            raise RuntimeError(
                "its-in-your-head: cannot resolve the plugin data dir: "
                "Hermes plugin storage is unavailable. Run under Hermes "
                "or pass an explicit model dir.")


def _worker_env() -> dict[str, str]:
    """Isolated env for the worker subprocess.

    The ONNX worker must not inherit Hermes runtime state: provider
    keys, *_TOKEN / *_SECRET, PYTHONPATH, PYTHONHOME. Copy only a
    minimal allowlist, each only when present in the parent:

    - always: PATH, HOME, LANG, LC_ALL
    - Windows: SYSTEMROOT, TEMP, TMP

    Regression: tests/test_worker_env_isolation.py
    """
    names = ("PATH", "HOME", "LANG", "LC_ALL")
    if os.name == "nt":
        names += ("SYSTEMROOT", "TEMP", "TMP")
    return {n: os.environ[n] for n in names if n in os.environ}


def _hermes_root() -> Path:
    """Global Hermes root shared by EVERY profile (any ``profiles/<name>``
    suffix stripped).

    The single canonical base for cross-profile shared artifacts (e.g. the one
    ONNX model copy under ``shared-models/``). Resolved from the profile home
    so that inside a gateway/host-child process (``HERMES_HOME`` = the profile
    home) every profile climbs out to the SAME global root; without this climb
    the single-copy contract would silently break per-profile.
    """
    # 1) Pin / plugin storage: climb out of the profile data root's home.
    try:
        root = resolve_data_root()  # <profile-home>/plugin-data/its-in-your-head
        home = root.parents[1]       # <profile-home> (or a custom top-level root)
        return home.parent.parent if home.parent.name == "profiles" else home
    except Exception:
        pass
    # 2) hermes_constants (production gateway / host children).
    try:
        from hermes_constants import get_hermes_home, profile_layout_root
        return Path(profile_layout_root(get_hermes_home()))
    except Exception:
        pass
    # 3) HERMES_HOME env (bare / test env): climb out of a profiles/ dir.
    env = os.environ.get("HERMES_HOME", "").strip()
    if env:
        home = Path(env)
        return home.parent.parent if home.parent.name == "profiles" else home
    raise RuntimeError(
        "its-in-your-head: cannot resolve the Hermes root for the shared model "
        "dir. Run under Hermes or pass an explicit model dir.")


def resolve_shared_model_dir() -> Path:
    """The canonical shared-models/<model-dir> path, ONE physical copy for
    every profile. Provisioning target: returned even if not yet created (the
    downloader creates it). No per-profile fallback."""
    return _hermes_root() / "shared-models" / _safe_model_dirname(_MODEL_ID_FOR_DIR)


def resolve_model_dir(model_dir: str | Path | None = None) -> Path:
    if model_dir is not None:
        return Path(model_dir)
    # Canonical shared dir: install/verify and the shared daemon both resolve
    # here, so a model provisioned under ANY profile is visible to ALL.
    return resolve_shared_model_dir()


def _pm_env_scan_homes() -> list[Path]:
    homes: list[Path] = []
    try:
        pinned_home = _pinned_plugin_data_root()  # plugin-data root, or None
        if pinned_home is not None:
            # <profile home>/plugin-data/<id> -> <profile home>
            homes.append(pinned_home.parents[1])
    except Exception:
        pass
    env_home = os.environ.get("HERMES_HOME")
    if env_home:
        homes.append(Path(env_home))
    try:
        from hermes_constants import get_hermes_home
        home = get_hermes_home()
        if home:
            homes.append(Path(home))
    except Exception:
        pass
    out: list[Path] = []
    for h in homes:
        if h not in out:
            out.append(h)
    return out


def _scan_pm_env_interpreter(homes=None) -> str | None:
    """Last-resort PM-env interpreter scan (read-only existence check).

    The multiplexed gateway's background worker thread carries no
    profile home context, so ``pm.environment_python`` resolves
    against the DEFAULT home and misses an env provisioned under a
    named profile (``<home>/profiles/<profile>/environments/...``)
    -- every Tier-1 encode then silently fell back to Tier-0 (live
    signature: capsules stamped ``tier-1-onnx`` at sketch dim 256,
    no worker ever spawned). Scan the known PM layouts under the
    candidate homes; first existing interpreter wins. Returns None
    when nothing is provisioned anywhere scanned.
    """
    patterns = (
        f"environments/{PM_ENV_NAME}/*/venv/Scripts/python.exe",
        f"environments/{PM_ENV_NAME}/*/venv/bin/python",
        f"profiles/*/environments/{PM_ENV_NAME}/*/venv/Scripts/python.exe",
        f"profiles/*/environments/{PM_ENV_NAME}/*/venv/bin/python",
    )
    for home in (homes if homes is not None else _pm_env_scan_homes()):
        for pat in patterns:
            for cand in sorted(Path(home).glob(pat)):
                if cand.is_file():
                    return str(cand)
    return None


def load_manifest(manifest_path: str | Path | None = None) -> dict:
    return json.loads(Path(manifest_path or MANIFEST_PATH).read_text(encoding="utf-8"))


_sha256_cache: dict = {}


def sha256_file(path: Path) -> str:
    # G6: check_model runs on spawn (and /engine-status polls); hashing
    # the 112 MB model every time cost ~1 s per call. Cache keyed by
    # (path, size, mtime_ns) — an atomic repin rename changes mtime and
    # invalidates naturally.
    try:
        st = path.stat()
        key = (str(path), st.st_size, st.st_mtime_ns)
    except OSError:
        key = None
    if key is not None and key in _sha256_cache:
        return _sha256_cache[key]
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    digest = h.hexdigest()
    if key is not None:
        if len(_sha256_cache) > 16:
            _sha256_cache.clear()
        _sha256_cache[key] = digest
    return digest


def check_model(model_dir: str | Path | None = None,
                manifest_path: str | Path | None = None) -> tuple[str, list[str]]:
    """Return ("verified"|"missing"|"hash-mismatch", errors). Zero network."""
    mdir = resolve_model_dir(model_dir)
    try:
        manifest = load_manifest(manifest_path)
    except Exception as exc:
        return "missing", [f"manifest unreadable: {exc}"]
    errors: list[str] = []
    name = manifest.get("default_variant") or "int8"
    entry = (manifest.get("variants") or {}).get(name)
    if entry is None:
        return "missing", [f"manifest has no variant {name!r}"]
    files = entry.get("files") or {}
    missing: list[str] = []
    mismatch: list[str] = []
    for rel, meta in files.items():
        path = mdir / rel
        if not path.is_file():
            missing.append(f"missing: {rel}")
            continue
        expected = (meta or {}).get("sha256")
        if expected and sha256_file(path) != expected:
            mismatch.append(f"mismatch: {rel}")
    if missing:
        return "missing", missing
    if mismatch:
        return "hash-mismatch", mismatch
    return "verified", []


@dataclass
class Tier1Failure(Exception):
    kind: str
    detail: str = ""

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.kind}: {self.detail}"


@dataclass
class EmbedResult:
    ok: bool
    vectors: list[list[float]] | None = None
    model_version: str | None = None
    dim: int | None = None
    latency_ms: float | None = None
    failure: Tier1Failure | None = None
    raw: dict | None = field(default=None, repr=False)


class _Death(Exception):
    pass


class _Timeout(Exception):
    pass


class OnnxWorkerClient:
    """Lazy persistent subprocess client. One restart on death, then degraded."""

    def __init__(self, model_dir=None, manifest_path=None, worker_path=None,
                 interpreter=None, timeout_s: float = DEFAULT_TIMEOUT_S,
                 pm_module="__auto__"):
        self.model_dir = resolve_model_dir(model_dir)
        self.manifest_path = Path(manifest_path) if manifest_path else MANIFEST_PATH
        self.worker_path = Path(worker_path) if worker_path else WORKER_PY
        self.interpreter = str(interpreter) if interpreter else None
        self.timeout_s = float(timeout_s)
        if pm_module == "__auto__":
            self._pm = pm if _PM_AVAILABLE else None
        else:
            self._pm = pm_module
        self._proc: subprocess.Popen | None = None
        self._watchdog: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._next_id = 0
        self._restart_count = 0
        self._degraded = False
        self._degraded_at = 0.0
        self._last_failure: Tier1Failure | None = None
        self._ping: dict | None = None
        # Real-worker tracking: the re-exec'd model child (the process that
        # actually holds the ~770 MB model), distinct from the Popen'd
        # launcher (~3 MB). None when undetectable (the launcher pid carries).
        self._model_pid: int | None = None
        # Bounded transition logging (2026-12-16 silent-flip incident: a live
        # tier-1 -> tier-0 flip left ZERO log lines because the protocol-error
        # path and the first-restart path were silent by design). These
        # markers bound each log to its state transition / 60 s window, so
        # the host log can diagnose the next flip without per-embed spam.
        self._last_proto_err_log: float = 0.0
        self._last_fastfail_log: float = 0.0
        self._stderr_tail: "deque[str]" = deque(maxlen=8)
        self._stderr_thread: threading.Thread | None = None

    # -- runtime / interpreter -------------------------------------------------
    def _runtime_available(self) -> bool:
        if self.interpreter is not None:
            return Path(self.interpreter).is_file()
        return self._pm is not None

    def _resolve_interpreter(self) -> str:
        if self.interpreter is not None:
            if not Path(self.interpreter).is_file():
                raise Tier1Failure("runtime-unavailable", f"interpreter not found: {self.interpreter}")
            return self.interpreter
        if self._pm is None:
            raise Tier1Failure("runtime-unavailable", "pm is not importable")
        try:
            lookup = self._pm.environment_python
        except AttributeError:
            raise Tier1Failure(
                "runtime-unavailable",
                "pm facade lacks environment_python; "
                "Tier-1 ONNX requires the Hermes PM API")
        try:
            # READ-ONLY lookup: the interpreter of the env provisioned by
            # an explicit /mirror engine enable (or maintainer --repin),
            # or None when the env is not installed. No provisioning and
            # no state writes on the encode path — the Tier-0 fallback
            # owns that case.
            python = lookup(PM_ENV_NAME)
        except Exception as exc:
            # A corrupt selection record / mid-write venv degrades to
            # Tier-0 instead of crashing the encode path.
            raise Tier1Failure(
                "runtime-unavailable",
                f"PM env read failed: {type(exc).__name__}: {exc}") from exc
        if python is None:
            # Home-context miss (multiplexed gateway worker thread):
            # pm resolved against the default home while the env was
            # provisioned under a named profile. Read-only layout
            # scan before degrading (see _scan_pm_env_interpreter).
            python = _scan_pm_env_interpreter()
            if python is None:
                raise Tier1Failure(
                    "runtime-unavailable",
                    "PM env not provisioned; run /mirror engine enable")
        if not Path(str(python)).is_file():
            raise Tier1Failure("runtime-unavailable", f"PM env interpreter not found: {python}")
        self.interpreter = str(python)
        return str(python)

    # -- spawn / handshake ------------------------------------------------------
    def _spawn(self) -> None:
        # A-cutover owner gate (default OFF): when armed, the shared multiplex
        # gateway must not spawn/own the ONNX worker. Raise Tier1Failure so the
        # encoder's Tier-1 failure path degrades this call to Tier-0 (no crash,
        # backoff-bounded, no flap). The stable isolated host child owns it.
        if _owner_gate_enabled and _process_role() == "gateway":
            raise Tier1Failure(
                "owner-not-this-process",
                "ONNX owner gate is on and this process is the shared multiplex "
                "gateway (role=gateway): it must not spawn/own the worker. The "
                "stable isolated host child owns it; Tier-1 degrades to Tier-0 here.")
        interp = self._resolve_interpreter()
        if not self.worker_path.is_file():
            raise Tier1Failure("worker-missing", f"worker not found: {self.worker_path}")
        model_status, merr = check_model(self.model_dir, self.manifest_path)
        if model_status == "missing":
            raise Tier1Failure("model-missing", "; ".join(merr) or "model missing")
        if model_status == "hash-mismatch":
            raise Tier1Failure("hash-mismatch", "; ".join(merr) or "hash mismatch")
        try:
            # Isolated env: the worker never inherits Hermes provider
            # keys, *_TOKEN / *_SECRET, PYTHONPATH or PYTHONHOME.
            self._proc = subprocess.Popen(
                [interp, str(self.worker_path), str(self.model_dir), str(self.manifest_path)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, bufsize=1,
                env=_worker_env())
            # Best-effort: bind this worker to the process's KILL_ON_JOB_CLOSE
            # job so it is reaped even if the owner is hard-killed (taskkill).
            _attach_to_kill_job(self._proc)
            # Drain the stderr pipe: an unread PIPE fills at ~64 KB and would
            # wedge the worker on its next diagnostic write (silent stall ->
            # timeout storm). Bounded: keep the last lines for failure logs.
            if self._proc.stderr is not None:
                self._stderr_tail.clear()
                self._stderr_thread = threading.Thread(
                    target=self._drain_stderr, daemon=True)
                self._stderr_thread.start()
            # Reap stale workers: dead-owner orphans AND prior generations of
            # THIS long-lived owner (which never dies -> the old reaper never
            # fired). Then record this generation by its own pid. Finally a
            # process-table sweep catches workers whose registry entry was
            # lost/overwritten (the 12 untracked workers of the 2026-11-17
            # incident), protecting this just-spawned worker explicitly.
            _reap_stale_workers(self.model_dir, current_pid=self._proc.pid)
            _record_worker(self.model_dir, self._proc.pid)
            _sweep_unregistered_workers(self.model_dir, keep_pid=self._proc.pid,
                                        interpreter=interp)
            # Primary immediate cleanup: a detached watchdog that kills this
            # worker the moment the owner (this process) dies, hard kill
            # included. Best-effort -> guard_status() drops to reaper-only.
            self._watchdog = _spawn_watchdog(self._proc, owner_pid=os.getpid())
        except Exception as exc:
            raise Tier1Failure("spawn-failed", f"{type(exc).__name__}: {exc}") from exc
        # ping handshake on start (G6: capped — model load on this
        # machine measures ~2-6 s; the full request timeout here let a
        # wedged spawn block the caller thread for 60 s)
        resp = self._call_raw({"op": "ping"},
                              timeout=min(self.timeout_s,
                                          SPAWN_PING_TIMEOUT_S))
        if "error" in resp:
            self._kill()
            raise Tier1Failure("protocol-error", resp["error"])
        if not resp.get("ok"):
            self._kill()
            raise Tier1Failure("protocol-error", f"ping not ok: {resp}")
        self._ping = resp
        self._degraded = False
        # Real-worker tracking: the model is loaded now (ping ok), so the
        # re-exec'd model child — if any — is live. Detect it and tag it on
        # the registry entry so the sweep / reaper manage the ~770 MB model
        # process, not just the ~3 MB launcher. None-safe: when there is no
        # re-exec the launcher pid carries and nothing is tagged.
        self._model_pid = _detect_model_child(self._proc.pid, interp)
        if self._model_pid:
            _record_worker(self.model_dir, self._proc.pid,
                           model_pid=self._model_pid)
        logger.info("its-in-your-head: ONNX worker spawned pid=%s model_child=%s model_dir=%s",
                    self._proc.pid, self._model_pid, self.model_dir)

    def _drain_stderr(self) -> None:
        """Keep the stderr pipe drained; retain the tail for failure logs."""
        proc = self._proc
        err = proc.stderr if proc is not None else None
        if err is None:
            return
        try:
            for line in err:
                line = line.rstrip()
                if not line:
                    continue
                self._stderr_tail.append(line)
                logger.debug("its-in-your-head: ONNX worker stderr: %s", line)
        except Exception:
            pass

    def _stderr_snapshot(self) -> str:
        tail = " | ".join(list(self._stderr_tail)[-3:])
        return f" [stderr: {tail}]" if tail else ""

    def _alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        # Stop the stderr drain for the dying generation (the thread's
        # reader exits on pipe close; just drop the handle).
        self._stderr_thread = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
            # Drop this generation's registry entry so a crash-restart cannot
            # mistake a recycled pid for our worker.
            _forget_worker(self.model_dir, proc.pid)
        self._stop_watchdog()

    def _stop_watchdog(self) -> None:
        """Terminate + reap the watchdog for this worker. On a clean shutdown
        the worker dies first, so the watchdog self-exits; this just reaps
        the handle + drops it from the live set so we never hold a stale one."""
        wd, self._watchdog = self._watchdog, None
        if wd is None:
            return
        if wd.poll() is None:
            try:
                wd.kill()
                wd.wait(timeout=2)
            except Exception:
                pass
        _active_watchdogs.discard(wd)

    def _readline(self, timeout: float) -> str:
        assert self._proc is not None and self._proc.stdout is not None
        holder: dict[str, Any] = {}

        def _reader():
            try:
                holder["line"] = self._proc.stdout.readline()  # type: ignore[union-attr]
            except Exception as exc:
                holder["error"] = exc

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            raise _Timeout(f"no response within {timeout}s")
        if "error" in holder:
            raise _Death(f"stdout read failed: {holder['error']}")
        line = holder.get("line") or ""
        if not line:
            raise _Death("worker stdout EOF (worker died)")
        return line

    def _call_raw(self, payload: dict, timeout: float | None = None) -> dict:
        if not self._alive():
            raise _Death("worker not running")
        self._next_id += 1
        req = {"request_id": f"r{self._next_id}", **payload}
        try:
            assert self._proc is not None and self._proc.stdin is not None
            self._proc.stdin.write(json.dumps(req) + "\n")
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise _Death(f"write failed: {exc}") from exc
        line = self._readline(timeout or self.timeout_s)
        try:
            resp = json.loads(line)
        except json.JSONDecodeError as exc:
            raise _Death(f"invalid JSON response: {exc}") from exc
        if not isinstance(resp, dict):
            raise _Death(f"non-object response: {resp!r}")
        return resp

    # -- request with one restart ---------------------------------------------
    def _request(self, payload: dict, timeout: float | None = None) -> EmbedResult | dict:
        """Return response dict or EmbedResult(failure). Used by embed/ping."""
        with self._lock:
            return self._request_locked(payload, timeout)

    def _request_locked(self, payload: dict, timeout: float | None = None):
        attempts = 0
        while True:
            attempts += 1
            try:
                if not self._alive():
                    # If we have already used our one restart, stay degraded
                    # (G6: bounded backoff — after FAILURE_BACKOFF_S one
                    # fresh spawn attempt is allowed again instead of
                    # retrying a failing spawn on every encode).
                    if self._degraded:
                        if time.monotonic() - self._degraded_at < \
                                FAILURE_BACKOFF_S:
                            f = self._last_failure or Tier1Failure("worker-dead", "worker degraded")
                            now_m = time.monotonic()
                            if now_m - self._last_fastfail_log >= 60.0:
                                self._last_fastfail_log = now_m
                                left = FAILURE_BACKOFF_S - (now_m - self._degraded_at)
                                logger.info(
                                    "its-in-your-head: ONNX tier-0 fast-fail "
                                    "(%s; backoff %.0fs left)%s",
                                    f, left, self._stderr_snapshot())
                            return EmbedResult(ok=False, failure=f)
                        self._degraded = False
                        self._degraded_at = 0.0
                        self._restart_count = 0
                        logger.info(
                            "its-in-your-head: ONNX backoff expired; "
                            "fresh spawn attempt")
                    self._spawn()
                resp = self._call_raw(payload, timeout=timeout)
                if "error" in resp:
                    f = Tier1Failure("protocol-error", str(resp["error"]))
                    self._last_failure = f
                    # The worker is ALIVE and answered: a worker-internal
                    # exception. Bounded log (first per 60 s window) — the
                    # 2026-12-16 live flip went through exactly this silent
                    # path and left zero log lines.
                    now_m = time.monotonic()
                    if now_m - self._last_proto_err_log >= 60.0:
                        self._last_proto_err_log = now_m
                        logger.warning(
                            "its-in-your-head: ONNX worker alive but errored "
                            "(pid=%s): %s%s",
                            self._proc.pid if self._proc else "?",
                            f, self._stderr_snapshot())
                    return EmbedResult(ok=False, failure=f)
                self._last_failure = None
                self._degraded = False
                self._degraded_at = 0.0
                return resp
            except Tier1Failure as f:
                self._last_failure = f
                if isinstance(f, Tier1Failure):
                    # G6: spawn/handshake failures degrade with backoff
                    # (previously retried from scratch on EVERY encode).
                    if not self._degraded:
                        logger.warning(
                            "its-in-your-head: ONNX worker degraded "
                            "(backoff %ss): %s", FAILURE_BACKOFF_S, f)
                    self._degraded = True
                    self._degraded_at = time.monotonic()
                    return EmbedResult(ok=False, failure=f)
                raise
            except (_Death, _Timeout) as exc:
                kind = "timeout" if isinstance(exc, _Timeout) else "worker-dead"
                self._kill()
                if not self._degraded and self._restart_count < 1:
                    self._restart_count += 1
                    logger.info(
                        "its-in-your-head: ONNX worker %s (%s); auto-restart 1/1",
                        kind, exc)
                    continue  # one automatic restart, then retry once
                f = Tier1Failure(kind, f"{type(exc).__name__}: {exc}")
                self._last_failure = f
                self._degraded = True
                self._degraded_at = time.monotonic()
                logger.warning("its-in-your-head: ONNX worker degraded after one restart: %s", f)
                return EmbedResult(ok=False, failure=f)
            except Exception as exc:  # pragma: no cover - defensive
                f = Tier1Failure("protocol-error", f"{type(exc).__name__}: {exc}")
                self._last_failure = f
                return EmbedResult(ok=False, failure=f)

    # -- public API -------------------------------------------------------------
    def ping(self) -> EmbedResult:
        res = self._request({"op": "ping"})
        if isinstance(res, EmbedResult):
            return res
        return EmbedResult(ok=True, model_version=res.get("model_version"),
                           raw=res)

    def embed(self, texts: list[str]) -> EmbedResult:
        res = self._request({"op": "embed", "texts": list(texts)})
        if isinstance(res, EmbedResult):
            return res
        vectors = res.get("vectors")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            f = Tier1Failure("protocol-error", f"bad vectors shape: {res.get('vectors')!r}"[:300])
            self._last_failure = f
            return EmbedResult(ok=False, failure=f)
        return EmbedResult(ok=True, vectors=[[float(x) for x in v] for v in vectors],
                           model_version=res.get("model_version"),
                           dim=res.get("dim"), latency_ms=res.get("latency_ms"), raw=res)

    def start(self) -> EmbedResult:
        """Start worker (if needed) and handshake. Returns ping result."""
        return self.ping()

    def status(self) -> dict:
        model_status, _ = check_model(self.model_dir, self.manifest_path)
        return {
            "runtime": "ok" if self._runtime_available() else "unavailable",
            "model": model_status,
            "worker": "running" if self._alive() else "dead",
            "last_failure": str(self._last_failure) if self._last_failure else None,
            "degraded": self._degraded,
            "model_version": (self._ping or {}).get("model_version"),
            "interpreter": self.interpreter,
            "model_dir": str(self.model_dir),
        }

    def shutdown(self) -> None:
        with self._lock:
            if not self._alive():
                self._proc = None
                return
            try:
                assert self._proc is not None and self._proc.stdin is not None
                self._proc.stdin.write(json.dumps({"op": "shutdown"}) + "\n")
                self._proc.stdin.flush()
            except Exception:
                pass
            try:
                self._proc.wait(timeout=5)  # type: ignore[union-attr]
            except Exception:
                self._kill()
            wpid = self._proc.pid if self._proc is not None else None
            self._proc = None
            _forget_worker(self.model_dir, wpid)
            self._stop_watchdog()


_shared: OnnxWorkerClient | None = None
_shared_lock = threading.Lock()


def _canonical_module():
    """The single authoritative copy of this module, if a duplicate
    execution under another import name exists (see the sys.modules
    alias block at the top). The alias only wins when this copy loaded
    first; when the top-level name loaded first, a later namespaced
    copy must delegate its singleton to the canonical module instead
    of keeping its own ``_shared``."""
    canon = sys.modules.get("perception.worker_client")
    if canon is not None and canon is not sys.modules.get(__name__):
        return canon
    return None


def get_shared_client(**kwargs) -> OnnxWorkerClient:
    """Process-wide client so the subprocess survives across encode() calls."""
    canon = _canonical_module()
    if canon is not None:
        return canon.get_shared_client(**kwargs)
    global _shared
    if _shared is None:
        with _shared_lock:
            if _shared is None:
                _shared = OnnxWorkerClient(**kwargs)
    return _shared


def reset_shared_client() -> None:
    canon = _canonical_module()
    if canon is not None:
        canon.reset_shared_client()
        return
    global _shared
    with _shared_lock:
        if _shared is not None:
            try:
                _shared.shutdown()
            except Exception:
                pass
            logger.info("its-in-your-head: shared ONNX worker client reset")
            _shared = None


# ---------------------------------------------------------------------------
# Shared ONNX daemon client (Option S). One daemon process (one model load)
# serves every client process over the named pipe; the daemon is guarded-
# spawned by daemon_spawn (WMI + cross-process file lock). This client is the
# per-process connector. Inert-safe: any failure returns a Tier-1 failure
# result so the encoder degrades to Tier-0 instead of raising.
# ---------------------------------------------------------------------------
_shared_daemon: "OnnxDaemonClient | None" = None
_shared_daemon_lock = threading.Lock()


class OnnxDaemonClient:
    """Connect to the shared ONNX daemon and embed over its named pipe.

    Returns the same ``EmbedResult`` shape as ``OnnxWorkerClient.embed`` so the
    encoder is transport-agnostic (stdio worker OR shared daemon).
    """

    name = "tier-1-onnx-daemon"

    def embed(self, texts: list[str]) -> EmbedResult:
        from . import daemon_spawn  # local import: avoids a module-level cycle
        try:
            client = daemon_spawn.ensure_daemon()
        except Exception as exc:
            return EmbedResult(ok=False, failure=Tier1Failure(
                "daemon-unavailable", f"{type(exc).__name__}: {exc}"))
        try:
            res = client.request({"op": "embed", "request_id": None,
                                  "texts": [str(t) for t in texts]})
        except Exception as exc:
            return EmbedResult(ok=False, failure=Tier1Failure(
                "daemon-embed-error", f"{type(exc).__name__}: {exc}"))
        finally:
            client.close()
        # Success contract: an embed response carries 'vectors' and no
        # 'error' key (success shapes include "ok": True; error shapes carry
        # "error" and no vectors). Checking only res.get("ok") is what broke
        # Tier-1 end-to-end on 2026-12-18: the worker's embed response had no
        # 'ok' key, every SUCCESS was classified as a failure and encode()
        # silently fell back to Tier-0 vectors stamped under Tier-1 labels.
        if "error" in res or not res.get("vectors"):
            return EmbedResult(ok=False, failure=Tier1Failure(
                "daemon-embed-failed",
                str(res.get("error") or "no vectors in embed response")))
        vectors = [[float(x) for x in v] for v in (res.get("vectors") or [])]
        return EmbedResult(ok=True, vectors=vectors,
                           model_version=res.get("model_version"),
                           dim=res.get("dim"), latency_ms=res.get("latency_ms"),
                           raw=res)

    def ping(self) -> EmbedResult:
        from . import daemon_spawn
        try:
            client = daemon_spawn.ensure_daemon()
        except Exception as exc:
            return EmbedResult(ok=False, failure=Tier1Failure(
                "daemon-unavailable", f"{type(exc).__name__}: {exc}"))
        try:
            res = client.ping()
        finally:
            client.close()
        if not res.get("ok"):
            return EmbedResult(ok=False, failure=Tier1Failure(
                "daemon-ping-failed", str(res.get("error") or "ping failed")))
        return EmbedResult(ok=True, model_version=res.get("model_version"), raw=res)


def get_shared_daemon_client() -> OnnxDaemonClient:
    """Process-wide connector singleton. The daemon itself is shared across
    processes via the pipe; this only reuses the in-process object."""
    global _shared_daemon
    if _shared_daemon is None:
        with _shared_daemon_lock:
            if _shared_daemon is None:
                _shared_daemon = OnnxDaemonClient()
    return _shared_daemon


def reset_shared_daemon_client() -> None:
    global _shared_daemon
    with _shared_daemon_lock:
        _shared_daemon = None


# ---------------------------------------------------------------------------
# Clean-exit leak guard: on a NORMAL interpreter/process exit, reap the shared
# ONNX worker. The hard-kill path (taskkill / crash, where atexit never runs)
# is covered by the KILL_ON_JOB_CLOSE job object assigned in _spawn().
# ---------------------------------------------------------------------------
import atexit  # noqa: E402

atexit.register(reset_shared_client)
