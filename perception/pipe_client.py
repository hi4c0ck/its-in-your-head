"""Client side of the shared ONNX daemon named pipe (Option S).

Each client OS process (a profile's perception, the gateway persist path, the
doctor CLI, ...) opens the daemon's named pipe and speaks the SAME newline-
framed JSON protocol as the legacy stdio worker. The daemon (one process, one
model) serves all of them. No Popen / stdio ownership here -- this is a plain
``CreateFileW`` connection, so it works across OS processes and survives the
daemon's owner churning.

Stdlib-only (ctypes). The pipe is ephemeral: if no daemon is running the
CreateFile fails and the caller triggers a guarded spawn (see daemon_spawn).
"""
from __future__ import annotations

import ctypes
import json
import os
import time
from typing import Optional

_IS_WINDOWS = (os.name == "nt")

# Plain-integer Windows pipe constants (platform-independent to READ). The
# ctypes kernel32 handle + argtypes/restype wiring is guarded so this module
# imports on every platform (named-pipe connect is Windows-only; off-Windows
# _K32 is None and connect() raises a clear PipeError instead of crashing at
# import time, which would break cross-platform test collection).
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_FILE_FLAG_OVERLAPPED = 0x1
_ERROR_PIPE_BUSY = 0x2A          # 42
_ERROR_FILE_NOT_FOUND = 0x2      # 2
_WAIT_FOREVER = 0xFFFFFFFF

if _IS_WINDOWS:
    from ctypes import wintypes

    _K32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _INVALID_HANDLE = wintypes.HANDLE(-1).value

    _K32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID]
    _K32.CreateFileW.restype = wintypes.HANDLE
    _K32.CloseHandle.argtypes = [wintypes.HANDLE]
    _K32.CloseHandle.restype = wintypes.BOOL
    _K32.ReadFile.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    _K32.ReadFile.restype = wintypes.BOOL
    _K32.WriteFile.argtypes = [
        wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    _K32.WriteFile.restype = wintypes.BOOL
    _K32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    _K32.WaitNamedPipeW.restype = wintypes.BOOL
else:
    # Non-Windows: no kernel32. Names exist so import never crashes.
    wintypes = None  # type: ignore[assignment]
    _K32 = None
    _INVALID_HANDLE = -1


def _pipe_path(name: str) -> str:
    return name if name.startswith("\\\\.") else f"\\\\.\\pipe\\{name.lstrip(chr(92))}"


class PipeError(RuntimeError):
    pass


class PipeClient:
    """A single connection to the shared ONNX daemon's named pipe."""

    def __init__(self, pipe_name: str, buf_size: int = 65536):
        self.pipe_name = _pipe_path(pipe_name)
        self.buf_size = buf_size
        self._handle: Optional[int] = None

    # -- connect / close -----------------------------------------------------
    def connect(self, wait_s: float = 15.0) -> None:
        """CreateFileW, retrying on PIPE_BUSY via WaitNamedPipe. Raises
        PipeError if the pipe cannot be reached within ``wait_s``."""
        if _K32 is None:
            raise PipeError(
                "the shared ONNX daemon named pipe is Windows-only; "
                "connect() is unavailable on this platform")
        deadline = time.monotonic() + max(0.0, wait_s)
        while True:
            h = _K32.CreateFileW(self.pipe_name, _GENERIC_READ | _GENERIC_WRITE,
                                 0, None, _OPEN_EXISTING, _FILE_FLAG_OVERLAPPED, None)
            if h not in (0, _INVALID_HANDLE, -1):
                self._handle = h
                return
            err = ctypes.get_last_error()
            if err == _ERROR_PIPE_BUSY:
                _K32.WaitNamedPipeW(self.pipe_name, 0)  # 0 = return immediately
            if time.monotonic() > deadline:
                raise PipeError(f"cannot connect to ONNX pipe {self.pipe_name!r} "
                                 f"(last_error={err})")
            time.sleep(0.05)

    def close(self) -> None:
        h, self._handle = self._handle, None
        if h:
            try:
                _K32.CloseHandle(h)
            except Exception:
                pass

    @property
    def connected(self) -> bool:
        return self._handle is not None

    # -- request/response ----------------------------------------------------
    def request(self, req: dict) -> dict:
        """Send one JSON-line request, read one JSON-line response."""
        if self._handle is None:
            raise PipeError("not connected")
        out = (json.dumps(req) + "\n").encode("utf-8")
        self._write_all(out)
        line = self._read_line()
        if line is None:
            raise PipeError("daemon closed the connection")
        return json.loads(line.decode("utf-8"))

    def ping(self) -> dict:
        return self.request({"op": "ping", "request_id": None})

    # -- raw io --------------------------------------------------------------
    def _write_all(self, data: bytes) -> None:
        off = 0
        while off < len(data):
            got = wintypes.DWORD(0)
            n = min(self.buf_size, len(data) - off)
            ok = _K32.WriteFile(self._handle, data[off:off + n], n,
                                ctypes.byref(got), None)
            if not ok or got.value == 0:
                raise PipeError(f"write failed (last_error={ctypes.get_last_error()})")
            off += got.value

    def _read_line(self) -> Optional[bytes]:
        acc = b""
        while b"\n" not in acc:
            chunk = ctypes.create_string_buffer(self.buf_size)
            got = wintypes.DWORD(0)
            ok = _K32.ReadFile(self._handle, chunk, self.buf_size,
                               ctypes.byref(got), None)
            if not ok or got.value == 0:
                return None  # EOF / broken pipe
            acc += chunk.raw[: got.value]
        return acc.split(b"\n", 1)[0]
