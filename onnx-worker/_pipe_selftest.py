"""Self-test for pipe_server: spawn a server subprocess, connect N clients
concurrently (separate OS process = the client side), verify multi-client
echo + clean shutdown. Run:  python onnx-worker/_pipe_selftest.py
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pipe_server  # noqa: E402

_PIPE = "iwyh-selftest"
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                             wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                             wintypes.LPVOID]
_k32.CreateFileW.restype = wintypes.HANDLE
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 0x3
FILE_FLAG_OVERLAPPED = 0x1
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

SERVER_MAIN = (
    "import sys; sys.path.insert(0, %r);\n"
    "import json, threading, time\n"
    "from pipe_server import _Server\n"
    "def h(req):\n"
    "  op=req.get('op'); rid=req.get('request_id')\n"
    "  if op=='shutdown': return None\n"
    "  if op=='echo': return {'request_id':rid,'echo':req.get('data'),'n':len(req.get('data',''))}\n"
    "  if op=='ping': return {'request_id':rid,'ok':True}\n"
    "  return {'request_id':rid,'error':'unknown'}\n"
    "s=_Server(%r,h,max_clients=8)\n"
    "s.start();\n"
    "while not s.stopped: time.sleep(0.2)\n"
    "s.stop();\n" % (os.path.dirname(os.path.abspath(__file__)), _PIPE)
)


def connect_pipe(name: str, retries: int = 50) -> int:
    path = f"\\\\.\\pipe\\{name}"
    for _ in range(retries):
        h = _k32.CreateFileW(path, GENERIC_READ | GENERIC_WRITE, 0, None,
                             OPEN_EXISTING, FILE_FLAG_OVERLAPPED, None)
        if h not in (0, INVALID_HANDLE_VALUE, -1):
            return h
        err = ctypes.get_last_error()
        if err != 0x2A:  # ERROR_PIPE_BUSY
            time.sleep(0.1)
    raise RuntimeError("could not connect to pipe")


def roundtrip(h: int, payload: str) -> dict:
    data = (json.dumps({"op": "echo", "request_id": "c", "data": payload}) + "\n").encode()
    written = 0
    while written < len(data):
        got = wintypes.DWORD(0)
        ok = _k32.WriteFile(h, data[written:], len(data) - written,
                            ctypes.byref(got), None)
        if not ok or got.value == 0:
            raise RuntimeError("write failed")
        written += got.value
    buf = b""
    while b"\n" not in buf:
        chunk = ctypes.create_string_buffer(4096)
        got = wintypes.DWORD(0)
        ok = _k32.ReadFile(h, chunk, 4096, ctypes.byref(got), None)
        if not ok or got.value == 0:
            raise RuntimeError("read failed")
        buf += chunk.raw[: got.value]
    return json.loads(buf.split(b"\n", 1)[0])


def main() -> int:
    srv = subprocess.Popen([sys.executable, "-c", SERVER_MAIN],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    time.sleep(2.0)  # let the server create its pipe instances
    results: dict[int, dict] = {}
    errs: list[str] = []

    def client(i: int) -> None:
        try:
            h = connect_pipe(_PIPE)
            r = roundtrip(h, f"hello-{i}")
            if r.get("echo") != f"hello-{i}" or r.get("n") != len(f"hello-{i}"):
                errs.append(f"client {i}: bad echo {r}")
            else:
                results[i] = r
            _k32.CloseHandle(h)
        except Exception as e:  # noqa: BLE001
            errs.append(f"client {i}: {e}")

    threads = [threading.Thread(target=client, args=(i,)) for i in range(4)]
    for t in threads: t.start()
    for t in threads: t.join()

    print(f"clients_ok={sorted(results)}")
    # shutdown
    h = connect_pipe(_PIPE)
    _k32.WriteFile(h, b'{"op":"shutdown"}\n', 18, wintypes.DWORD(0), None)
    _k32.CloseHandle(h)
    try:
        rc = srv.wait(timeout=10)
    except subprocess.TimeoutExpired:
        srv.kill()
        rc = "timeout"
    print(f"server_rc={rc} errs={errs}")
    ok = len(results) == 4 and not errs and rc in (0, 13)
    print("SELFTEST_PASS" if ok else "SELFTEST_FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
