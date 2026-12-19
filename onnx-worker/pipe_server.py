"""Stdlib-only (ctypes) multi-client Win32 named-pipe server.

This is the transport for the shared ONNX daemon (Option S). A single daemon
process owns ONE loaded model and serves ANY NUMBER of client OS processes
over one named pipe (``\\\\.\\pipe\\<name>``). No pywin32 / no extra dep.

Design (per the shared-daemon plan, .hermes/plans/onnx-shared-daemon.md):
  * a POOL of pipe instances (default 16 >= #profiles) each served by its own
    thread -- one blocking client per instance, up to the pool size concurrent;
  * newline-framed JSON (identical to the legacy stdio protocol, so the client
    framing is unchanged);
  * ``handle_fn(req: dict) -> dict | None``: None means SHUTDOWN (the daemon
    stops serving and exits);
  * ``idle_exit_s``: a watchdog thread stops the server after this much idle
    time (no client requests), for the lazy-respawn pattern.

The pipe is ephemeral: when every instance handle is closed the pipe name
disappears (no on-disk file to "unlink"); the next client's CreateFile fails
and triggers a respawn.
"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
import time
from typing import Callable, Optional

_IS_WINDOWS = (os.name == "nt")

# --- debug instrumentation (marker-gated, zero cost when off) ---------------
# When the marker file exists, both the spawners (daemon_spawn.ensure_daemon)
# and the daemons (this module) append timestamped decision lines to the log.
# This is how the 5-spawner double-daemon race was diagnosed: no env var
# survives the WMI spawn, but a file on disk does.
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

# --- constants --------------------------------------------------------------
# Plain-integer Windows pipe constants (platform-independent to READ). The
# ctypes kernel32 handle + argtypes/restype wiring is guarded so this module
# imports on every platform (named pipes are Windows-only; off-Windows
# _KERNEL32 is None and run() raises a clear error instead of crashing at
# import time, which would break cross-platform test collection).
PIPE_ACCESS_DUPLEX = 0x00000003
PIPE_ACCESS_INBOUND = 0x00000001
PIPE_ACCESS_OUTBOUND = 0x00000002
PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_UNLIMITED_INSTANCES = 0xFF
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
ERROR_PIPE_BUSY = 0x2A          # 42
ERROR_BROKEN_PIPE = 0x00000035  # 53
ERROR_FILE_NOT_FOUND = 2        # 2
NMPWAIT_WAITFORONE = 0x00000001
NMPWAIT_NOWAIT = 0x00000002
INFINITE = 0xFFFFFFFF

if _IS_WINDOWS:
    from ctypes import wintypes

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

    _KERNEL32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
    ]
    _KERNEL32.CreateNamedPipeW.restype = wintypes.HANDLE
    _KERNEL32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
    _KERNEL32.ConnectNamedPipe.restype = wintypes.BOOL
    _KERNEL32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    _KERNEL32.DisconnectNamedPipe.restype = wintypes.BOOL
    _KERNEL32.CloseHandle.argtypes = [wintypes.HANDLE]
    _KERNEL32.CloseHandle.restype = wintypes.BOOL
    _KERNEL32.ReadFile.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]
    _KERNEL32.ReadFile.restype = wintypes.BOOL
    _KERNEL32.WriteFile.argtypes = [
        wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]
    _KERNEL32.WriteFile.restype = wintypes.BOOL
    # Named-pipe client attribution: resolve the PID of the process connected
    # to a pipe instance. Used to record WHICH client sent a shutdown op, so
    # a stop is attributable from the log rather than inferred from exit code.
    _KERNEL32.GetNamedPipeClientProcessId.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
    ]
    _KERNEL32.GetNamedPipeClientProcessId.restype = wintypes.BOOL
    _KERNEL32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    _KERNEL32.WaitNamedPipeW.restype = wintypes.BOOL
    _KERNEL32.GetLastError.restype = wintypes.DWORD
else:
    # Non-Windows: no kernel32. The names exist so cross-platform
    # import/collection never crashes; run() raises if actually used.
    wintypes = None  # type: ignore[assignment]
    _KERNEL32 = None
    INVALID_HANDLE_VALUE = -1


def _pipe_name(name: str) -> str:
    return name if name.startswith("\\\\.") else f"\\\\.\\pipe\\{name.lstrip(chr(92))}"


# The shared ONNX daemon pipe (matches perception.worker_client.DAEMON_PIPE_NAME).
# Stop-reason diagnostic lines are written to the shared debug log ONLY for this
# production pipe, so test _Server instances (iwyh-test-*) stay out of it --
# attribution then never depends on filtering test pids by hand.
_PRODUCTION_PIPE = "iwyh-onnx"


def _is_production_pipe(pipe_name: str) -> bool:
    """True when this is the shared daemon pipe (not a test ``iwyh-test-*`` pipe)."""
    return pipe_name.endswith(_PRODUCTION_PIPE)


def pipe_already_served(name: str, timeout_s: float = 5.0) -> bool:
    """Return True when a live daemon is already serving this pipe.

    A named pipe is ephemeral: a daemon that dies leaves no pipe name behind
    (the OS closes its instance handles). So ``WaitNamedPipeW`` with a 0-timeout
    is a clean ownership probe:

      * it returns TRUE when an instance exists and can accept a connection
        -> a serving daemon owns the pipe;
      * it returns FALSE with ``ERROR_FILE_NOT_FOUND`` when the pipe name does
        not exist -> no owner, this process may become the owner;
      * it returns FALSE with ``ERROR_PIPE_BUSY`` when instances exist but are
        all connected -> a serving daemon (busy) owns the pipe.

    This is the SERVER-side half of the single-owner guarantee. The
    client-side ``ensure_daemon`` lock (daemon_spawn) already prevents two
    *concurrent* spawners from both creating a daemon; this probe closes the
    remaining hole where two daemons both start in a window where the pipe was
    free and each forms its own instance pool. The duplicate self-exits here
    instead of persisting as a second live owner.
    """
    if _KERNEL32 is None:
        return False
    pipe = _pipe_name(name)
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    while True:
        ok = _KERNEL32.WaitNamedPipeW(pipe, 0)  # 0 = return immediately
        if ok:
            return True  # an instance is ready to accept a client -> served
        err = _KERNEL32.GetLastError()
        if err == ERROR_FILE_NOT_FOUND:
            return False  # no such pipe -> nothing serving it
        if err == ERROR_PIPE_BUSY:
            # Instances exist but are all busy: a daemon is serving. Wait a
            # little and re-probe; if it stays busy we treat it as owned.
            if time.monotonic() > deadline:
                return True
            time.sleep(0.1)
            continue
        return False


class _Server:
    """A pool of named-pipe instances, each on its own serving thread."""

    def __init__(self, pipe_name: str, handle_fn: Callable[[dict], Optional[dict]],
                 max_clients: int = 16, idle_exit_s: float = 0.0,
                 buf_size: int = 65536):
        self.pipe_name = _pipe_name(pipe_name)
        self.handle_fn = handle_fn
        self.max_clients = max(1, int(max_clients))
        self.idle_exit_s = float(idle_exit_s)
        self.buf_size = buf_size
        self._last_activity = time.monotonic()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._handles: list[int] = []
        # First-stop attribution: the reason that FIRST set the stop event,
        # so a clean stop is attributable from the log (exit code 13 is
        # shared by idle/shutdown/external and cannot distinguish them on its
        # own). Only the first setter wins; later stop() calls are no-ops.
        self._stop_reason: Optional[str] = None
        self._stop_client_pid: Optional[int] = None
        # Write stop-reason diagnostics to the shared log only for the
        # production pipe; test instances (iwyh-test-*) stay out of it.
        self._logs_stops = _is_production_pipe(pipe_name)

    # -- instance creation ---------------------------------------------------
    def _create_instance(self, first: bool) -> int:
        access = PIPE_ACCESS_DUPLEX
        if first:
            access |= FILE_FLAG_FIRST_PIPE_INSTANCE
        mode = PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT
        h = _KERNEL32.CreateNamedPipeW(
            self.pipe_name, access, mode, self.max_clients,
            self.buf_size, self.buf_size, 0, None)
        if h in (None, 0, INVALID_HANDLE_VALUE, -1):
            raise OSError(f"CreateNamedPipeW failed: {ctypes.get_last_error()}")
        return h

    def start(self) -> None:
        for i in range(self.max_clients):
            h = self._create_instance(first=(i == 0))
            self._handles.append(h)
            t = threading.Thread(target=self._serve_instance, args=(h,),
                                 name=f"iwyh-pipe-{i}", daemon=True)
            t.start()
            self._threads.append(t)
        if self.idle_exit_s > 0:
            threading.Thread(target=self._idle_watchdog, daemon=True).start()

    def _serve_instance(self, h: int) -> None:
        while not self._stop.is_set():
            ok = _KERNEL32.ConnectNamedPipe(h, None)
            if not ok:
                err = ctypes.get_last_error()
                if err == ERROR_PIPE_BUSY:
                    # A client is actually connected on this instance.
                    _KERNEL32.WaitNamedPipeW(self.pipe_name, NMPWAIT_NOWAIT)
                    continue
                break
            self._client_session(h)

    def _client_session(self, h: int) -> None:
        acc = b""
        try:
            while not self._stop.is_set():
                line, acc = self._read_line(h, acc)
                if line is None:
                    break  # client closed
                req = json.loads(line.decode("utf-8"))
                self._last_activity = time.monotonic()
                resp = self.handle_fn(req)
                if resp is None:
                    # shutdown requested -> stop the whole server. Record the
                    # first stop reason + the requesting client's PID so a
                    # stop is attributable from the log (not from exit code).
                    if self._stop_reason is None:
                        self._stop_reason = "shutdown-request"
                        self._stop_client_pid = self._client_pid(h)
                        if self._logs_stops:
                            _dbg(f"run: stop reason=shutdown-request "
                                 f"client_pid={self._stop_client_pid}")
                    self._stop.set()
                    break
                out = (json.dumps(resp) + "\n").encode("utf-8")
                if not self._write_all(h, out):
                    break
        finally:
            try:
                _KERNEL32.DisconnectNamedPipe(h)
            except Exception:
                pass

    def _read_line(self, h: int, acc: bytes) -> tuple[Optional[bytes], bytes]:
        """Blocking read of one newline-terminated line.

        Returns ``(line, rest)``: ``line`` is the bytes before the first
        newline (or None on EOF), and ``rest`` is any leftover bytes after it
        that must be carried into the next call. This is what keeps the
        accumulator correct across multiple requests.
        """
        buf = acc
        while b"\n" not in buf:
            chunk = ctypes.create_string_buffer(self.buf_size)
            got = wintypes.DWORD(0)
            ok = _KERNEL32.ReadFile(h, chunk, self.buf_size,
                                    ctypes.byref(got), None)
            if not ok or got.value == 0:
                return (None, buf)  # EOF / broken pipe
            buf += chunk.raw[: got.value]
        line, rest = buf.split(b"\n", 1)
        return (line, rest)

    def _write_all(self, h: int, data: bytes) -> bool:
        off = 0
        while off < len(data):
            got = wintypes.DWORD(0)
            ok = _KERNEL32.WriteFile(h, data[off:off + self.buf_size],
                                      min(self.buf_size, len(data) - off),
                                      ctypes.byref(got), None)
            if not ok or got.value == 0:
                return False
            off += got.value
        return True

    def _client_pid(self, h: int) -> Optional[int]:
        """PID of the process connected to this pipe instance, or None.

        Best-effort attribution for a shutdown request: tells us WHICH client
        stopped the daemon so the stop is a fact in the log, not an inference
        from the shared exit code. Off-Windows / failed call -> None.
        """
        if _KERNEL32 is None:
            return None
        try:
            pid = wintypes.DWORD(0)
            if _KERNEL32.GetNamedPipeClientProcessId(h, ctypes.byref(pid)):
                return int(pid.value)
        except Exception:
            pass
        return None

    def _idle_watchdog(self) -> None:
        # Check every 30 s; stop when idle for idle_exit_s.
        interval = min(30.0, self.idle_exit_s)
        while not self._stop.is_set():
            time.sleep(interval)
            if (time.monotonic() - self._last_activity) >= self.idle_exit_s:
                if self._stop_reason is None:
                    self._stop_reason = "idle-watchdog"
                    if self._logs_stops:
                        _dbg(f"run: stop reason=idle-watchdog "
                             f"(idle>={self.idle_exit_s:.0f}s)")
                self._stop.set()
                return

    def stop(self) -> None:
        # Signal stop. Do NOT CloseHandle the instance handles: an instance
        # with a PENDING ConnectNamedPipe (the common idle case) makes
        # CloseHandle block until a client connects (MS docs). The serving
        # threads are daemons, so when the process exits the OS closes every
        # handle and kills the blocked threads. For the daemon use-case
        # (run/main returns -> process exits) that is exactly the clean path.
        if self._stop_reason is None:
            self._stop_reason = "external-stop"
            if self._logs_stops:
                _dbg("run: stop reason=external-stop (stop() called)")
        self._stop.set()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()


def run(pipe_name: str, handle_fn: Callable[[dict], Optional[dict]],
        max_clients: int = 16, idle_exit_s: float = 0.0,
        on_serving: Optional[Callable[[], None]] = None) -> int:
    """Blocking run; returns the process exit code (0 clean, 13 stopped).

    ``13`` means a CLEAN stop of ANY kind (idle-watchdog, a shutdown op, or
    an external stop() call) -- the stop() path is shared, so the code alone
    cannot attribute the cause. The first stop reason is recorded on the
    server (``_stop_reason`` / ``_stop_client_pid``) and logged at exit, so
    attribution comes from the log, not from inferring off exit code 13.

    ``on_serving`` is invoked exactly once, right after the pipe bind
    succeeds and the server is live -- the point at which this process is
    the authoritative owner. The worker uses it for owner-side registry
    self-registration (see worker._self_register). Failures are non-fatal:
    the daemon keeps serving; the next spawner wave will regenerate the
    registry entry via the coalescing/freshness paths.
    """
    if _KERNEL32 is None:
        raise RuntimeError(
            "the ONNX shared-daemon named-pipe server is Windows-only")
    owned = pipe_already_served(pipe_name)
    _dbg(f"run: probe pipe={pipe_name!r} owned={owned}")
    if owned:
        # A live daemon already owns this pipe. This process is the duplicate
        # (the client-side ensure_daemon guard normally prevents this; two can
        # coexist only if both start while the pipe was free). Self-exit
        # instead of forming a second instance pool: exactly one daemon per
        # pipe, enforced on the server side as well as the client.
        print(f"iwyh: pipe {pipe_name!r} already served by a live daemon; "
              f"this duplicate is exiting (single-owner)", file=sys.stderr)
        return 0
    srv = _Server(pipe_name, handle_fn, max_clients=max_clients,
                  idle_exit_s=idle_exit_s)
    try:
        srv.start()
    except Exception as exc:
        _dbg(f"run: start() FAILED {exc!r} -> exit 1")
        raise
    _dbg(f"run: serving started (pool={max_clients}, idle_exit={idle_exit_s})")
    if on_serving is not None:
        try:
            on_serving()
        except Exception as exc:  # non-fatal: serving continues, next wave regenerates
            _dbg(f"run: on_serving hook failed {exc!r} (non-fatal)")
    # Main thread waits until a stop signal (shutdown op or idle-exit).
    # The on_serving hook (owner-side registry self-registration) also
    # re-asserts itself every 5s: spawners' immediate post-spawn registry
    # writes can LAND AFTER the owner's bind-time write (a slow WMI return
    # vs a fast model load) and clobber it (2026-12-18 08:33 wave: owner
    # 24288 registered at +0.3s, zombie spawner's write at +0.4s won the
    # race). The owner's periodic re-write makes the registry converge to
    # the true pipe owner regardless of spawner write timing; a blocked
    # zombie never reaches run() and therefore never writes.
    last_heartbeat = time.time()
    while not srv.stopped:
        time.sleep(0.25)
        if on_serving is not None and time.time() - last_heartbeat >= 5.0:
            last_heartbeat = time.time()
            try:
                on_serving()
            except Exception:
                pass
    srv.stop()
    code = 13 if srv.stopped else 0
    if _is_production_pipe(pipe_name):
        _dbg(f"run: exit code={code} stop_reason={srv._stop_reason} "
             f"client_pid={srv._stop_client_pid}")
    return code
