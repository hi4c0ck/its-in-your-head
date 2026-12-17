"""End-to-end: WMI-spawn the real shared ONNX daemon, connect, embed, stop.
Run:  HERMES_HOME=<hermes root>  <onnx-venv-python> onnx-worker/_daemon_e2e.py
"""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

HERMES_HOME = os.environ.get("HERMES_HOME") or r"C:\Users\user\AppData\Local\hermes"
os.environ["HERMES_HOME"] = HERMES_HOME

import perception.daemon_spawn as ds  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(f"  {'OK ' if cond else 'FAIL'} {name} {extra}")
    if not cond:
        failures.append(name)


print("cmdline:", ds.build_daemon_cmdline())
print("model_dir:", ds.shared_model_dir())
print("venv:", ds.resolve_daemon_venv_python())

print("== ensure_daemon (WMI spawn + connect) ==")
client = ds.ensure_daemon()
check("connected", client.connected)

print("== ping ==")
p = client.ping()
check("ping_ok", p.get("ok") is True, str(p))

print("== embed ==")
e = client.request({"op": "embed", "request_id": "t1",
                    "texts": ["hello world", "the cat sat on the mat"]})
vecs = e.get("vectors")
dim = e.get("dim")
check("two_vectors", isinstance(vecs, list) and len(vecs) == 2, f"n={len(vecs) if vecs else 0}")
check("dim", dim == 384, f"dim={dim}")
check("vector_len", all(len(v) == 384 for v in (vecs or [])))
print("  latency_ms:", e.get("latency_ms"), "model_version:", e.get("model_version"))

print("== status ==")
st = ds.daemon_status()
print(" ", st)
check("state_running", st.get("state") == "running")
check("has_pid", st.get("pid"))
check("session_user", st.get("session") == 1, f"session={st.get('session')}")

print("== second concurrent client ==")
c2 = ds.ensure_daemon()
e2 = c2.request({"op": "embed", "request_id": "t2", "texts": ["another sentence"]})
check("second_client_embeds", len(e2.get("vectors") or []) == 1)
c2.close()

print("== stop ==")
res = ds.daemon_control("stop")
print(" ", res)
check("stopped", res.get("state") == "stopped")
import time
time.sleep(1.0)
check("pipe_gone_after_stop", not ds.pipe_is_reachable(timeout_s=0.5))

client.close()
print("E2E_PASS" if not failures else f"E2E_FAIL: {failures}")
raise SystemExit(0 if not failures else 1)
