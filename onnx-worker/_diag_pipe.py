import sys, threading, time, json, ctypes
from ctypes import wintypes
sys.path.insert(0, ".")
import pipe_server

def h(req):
    op = req.get("op")
    if op == "shutdown":
        return None
    if op == "ping":
        return {"request_id": req.get("request_id"), "ok": True}
    return {"request_id": req.get("request_id"), "error": "unknown"}

st = pipe_server._Server("iwyh-diag", h, max_clients=4)
st.start()
time.sleep(0.5)

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID]
k32.CreateFileW.restype = wintypes.HANDLE
k32.WriteFile.argtypes = [wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
                          ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
k32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                         ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]

path = "\\\\.\\pipe\\iwyh-diag"
hnd = k32.CreateFileW(path, 0xC0000000, 0, None, 3, 0x1, None)
print("client_handle_valid:", hnd not in (0, -1, wintypes.HANDLE(-1).value), "err:", ctypes.get_last_error())

def wf(hnd, data):
    got = wintypes.DWORD(0)
    ok = k32.WriteFile(hnd, data, len(data), ctypes.byref(got), None)
    return ok, got.value

got = wintypes.DWORD(0)
buf = ctypes.create_string_buffer(4096)

ok, w = wf(hnd, (json.dumps({"op": "ping", "request_id": "x"}) + "\n").encode())
got2 = wintypes.DWORD(0)
rok = k32.ReadFile(hnd, buf, 4096, ctypes.byref(got2), None)
print("ping_resp:", buf.raw[:got2.value].decode())

ok2, w2 = wf(hnd, b'{"op":"shutdown"}\n')
print("shutdown_written:", w2)
k32.CloseHandle(hnd)
time.sleep(0.6)
print("stopped_after_shutdown:", st.stopped)
st.stop()
print("DONE")
