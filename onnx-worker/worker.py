"""Isolated ONNX inference worker for its-in-your-head Tier-1.

JSON-lines protocol on stdin/stdout (pinned, see plan P3):

  {"op":"embed","texts":[...],"request_id":"r1"}
    -> {"ok":true,"request_id":"r1","vectors":[[f,...]],"model_version":"...",
        "dim":384,"latency_ms":...}
  {"op":"ping","request_id":"p1"}
    -> {"request_id":"p1","ok":true,"model_version":"...",
        "provider":"CPUExecutionProvider"}
  {"op":"shutdown"} -> worker exits
  any error -> {"request_id":<id or null>,"error":"<class>: <msg>"}

Startup: reads the model dir + manifest (argv), verifies sha256 of the
manifest's default-variant files (int8 — the runtime graph set; the optional
fp32 variant is a future selectable runtime graph and is NOT required),
loads the ONNX session lazily on first embed with
CPUExecutionProvider. Tokenization uses the `tokenizers` library against
tokenizer.json (no `transformers` dependency). Pooling is mean over the
attention mask; vectors are L2-normalized (manifest `embedding` block).

Usage: python worker.py <model_dir> <manifest.json>
         python worker.py <model_dir> <manifest.json> --pipe iwyh-onnx --idle-exit 10

The ``--pipe`` mode serves the same protocol over a multi-client Win32 named
pipe (the shared ONNX daemon, Option S) instead of stdio; see pipe_server.py.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import time
from pathlib import Path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def manifest_variant_files(manifest: dict, variant: str | None = None) -> dict:
    """Resolve ``variants.<variant>.files`` (default: manifest default_variant)."""
    name = variant or manifest.get("default_variant") or "int8"
    entry = (manifest.get("variants") or {}).get(name)
    if entry is None:
        raise ValueError(f"manifest has no variant {name!r}")
    return entry.get("files") or {}


def verify_manifest(model_dir: Path, manifest: dict) -> None:
    for rel, meta in manifest_variant_files(manifest).items():
        expected = meta.get("sha256")
        if not expected:
            raise ValueError(f"manifest has no sha256 for {rel}")
        path = model_dir / rel
        if not path.is_file():
            raise FileNotFoundError(f"manifest file missing: {rel}")
        actual = sha256_file(path)
        if actual != expected:
            raise ValueError(
                f"sha256 mismatch for {rel}: expected {expected}, got {actual}"
            )


class Worker:
    def __init__(self, model_dir: str, manifest_path: str):
        self.model_dir = Path(model_dir)
        self.manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        verify_manifest(self.model_dir, self.manifest)
        emb = self.manifest["embedding"]
        self.dim = int(emb["dimension"])
        self.max_len = int(emb["max_sequence_length"])
        self.model_version = (
            f"{self.manifest['model_id']}@rev-{self.manifest['revision']}"
        )
        self.provider = self.manifest.get("execution_provider", "CPUExecutionProvider")
        self._session = None
        self._tokenizer = None

    def _ensure(self):
        if self._session is None:
            import onnxruntime as ort

            model = self.model_dir / "onnx" / "model_int8.onnx"
            opts = ort.SessionOptions()
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            self._session = ort.InferenceSession(
                str(model), sess_options=opts, providers=[self.provider]
            )
        if self._tokenizer is None:
            from tokenizers import Tokenizer

            self._tokenizer = Tokenizer.from_file(
                str(self.model_dir / "tokenizer.json")
            )
        return self._session

    def _embed_one(self, text: str) -> list[float]:
        import numpy as np

        session = self._ensure()
        enc = self._tokenizer.encode(text, add_special_tokens=True)  # type: ignore[union-attr]
        ids = enc.ids[: self.max_len] or [0]
        mask = enc.attention_mask[: self.max_len] or [1]
        types = enc.type_ids[: self.max_len] or [0]
        feeds = {
            "input_ids": np.array([ids], dtype=np.int64),
            "attention_mask": np.array([mask], dtype=np.int64),
            "token_type_ids": np.array([types], dtype=np.int64),
        }
        (last_hidden,) = session.run(None, feeds)  # type: ignore[assignment]
        m = np.array(mask, dtype=np.float32).reshape(1, -1, 1)
        pooled = (last_hidden * m).sum(axis=1) / m.sum(axis=1)  # type: ignore[operator]
        vec = pooled[0]
        n = float(np.linalg.norm(vec))
        if n > 0:
            vec = vec / n
        return [float(v) for v in vec]

    def handle(self, req: dict) -> dict | None:
        op = req.get("op")
        rid = req.get("request_id")
        if op == "shutdown":
            return None
        if op == "ping":
            return {
                "request_id": rid,
                "ok": True,
                "model_version": self.model_version,
                "provider": self.provider,
            }
        if op == "embed":
            texts = req.get("texts")
            if not isinstance(texts, list) or not all(isinstance(t, str) for t in texts):
                raise ValueError("embed requires 'texts': list[str]")
            t0 = time.perf_counter()
            vectors = [self._embed_one(t) for t in texts]
            return {
                "ok": True,
                "request_id": rid,
                "vectors": vectors,
                "model_version": self.model_version,
                "dim": self.dim,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 3),
            }
        raise ValueError(f"unknown op: {op!r}")


def _self_register(model_dir: str, pipe_name: str, idle_exit_min: float) -> None:
    """Owner-side registry write: the process that actually BOUND the pipe
    records its own pid -- regardless of which spawner generation created it.

    Old spawners (pre-coalescing) never write the registry themselves, so a
    daemon they spawned owns the pipe while the registry stays stale; every
    fresh spawner then reads a stale/absent entry and spawns a duplicate
    twin. Writing from the owner (after a successful bind, temp+atomic
    replace so readers never see a half-written file) makes the registry
    authoritative for every spawner generation. Zombies that block before
    run() never reach this point and leave the registry untouched.
    """
    import os

    reg_dir = Path(model_dir) / "onnx-workers"
    reg_dir.mkdir(parents=True, exist_ok=True)
    entry = {
        "pid": os.getpid(),
        "session": int(time.time()),
        "pipe": pipe_name,
        "idle_exit_min": idle_exit_min,
        "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model_dir": str(model_dir),
    }
    final = reg_dir / "daemon.json"
    tmp = reg_dir / f"daemon.json.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(entry), encoding="utf-8")
    os.replace(tmp, final)  # atomic on Windows
    print(f"iwyh: owner pid={os.getpid()} registered -> {final}", file=sys.stderr)


# The single-owner named-mutex handle. Held at module scope for the process
# lifetime so the Global\ mutex stays claimed while the owner serves; when the
# owner exits the OS closes this handle and the mutex is destroyed, so the
# next owner claims it fresh.
_owner_lock_handle = None


def _owner_lock_dacl():
    """SECURITY_ATTRIBUTES granting World (WD) MUTEX_ALL_ACCESS (SDDL), so a
    contender in ANY session / identity can open the existing Global\\ mutex
    and observe ``ERROR_ALREADY_EXISTS``. The mutex is a claim signal, not a
    security boundary, so a World grant is safe. Returns ``(sa, sd_handle)``
    or ``(None, None)`` if the SD cannot be built (caller falls back to
    default security + fail-closed).

    SECURITY TRADE-OFF (documented, accepted): because the DACL grants World
    (WD) MUTEX_ALL_ACCESS on a ``Global\\`` object, ANY local user -- not just
    the spawner/worker -- can pre-create or hold ``Global\\iwyh-onnx-...`` and
    thereby make this worker observe ``duplicate``/``claim-failed`` and refuse
    to start. That is a local denial-of-service surface: a second user on the
    box can block this model daemon. We intentionally do NOT narrow the grant
    to the spawner+worker identities, because the WMI spawner may run in a
    different session/token than the worker; narrowing would make the cross-
    identity contender hit access-denial instead of a clean ERROR_ALREADY_
    EXISTS and would reopen the exact visibility problem the World grant
    solves. The accepted posture is fail-closed: a blocked/denied claim means
    "no owner starts" (bounded, recoverable -- next idle cycle retries),
    never "two owners run" (the two-holder RAM/G2 hazard this guard exists to
    prevent)."""
    import ctypes
    from ctypes import wintypes

    class _SA(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    p_sd = ctypes.c_void_p()
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    conv = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    conv.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                     ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    conv.restype = wintypes.BOOL
    # D: = DACL; (A;;0x1F0001;;;WD) = allow World MUTEX_ALL_ACCESS.
    if not conv("D:(A;;0x1F0001;;;WD)", 1, ctypes.byref(p_sd), None):
        return None, None
    sa = _SA()
    sa.nLength = ctypes.sizeof(_SA)
    sa.lpSecurityDescriptor = p_sd
    sa.bInheritHandle = False
    return sa, p_sd


def _acquire_owner_lock(pipe_name: str) -> str:
    """Claim the named single-owner mutex for this daemon pipe, BEFORE any
    model I/O. Returns ``"owner"`` (proceed), ``"duplicate"`` (another owner
    holds it -> exit) or ``"claim-failed"`` (could not claim -> FAIL CLOSED,
    exit). This is the deterministic early claim that closes the
    simultaneous-spawn burst the ``pipe_already_served`` probe leaves open:
    two workers can both probe "not served" before either binds and both
    would otherwise run the expensive manifest verification before the pipe's
    FIRST-INSTANCE flag rejects the loser at bind time. Keyed by the pipe
    identity, in the ``Global\\`` namespace so a cross-session spawner is
    covered, with a World DACL so cross-identity contenders cleanly see
    ``ERROR_ALREADY_EXISTS``.
    """
    global _owner_lock_handle
    if os.name != "nt":
        # No named mutexes outside Windows; the pipe probe + registry remain
        # the guards. Keep the module importable on Linux.
        _owner_lock_handle = True
        return "owner"
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateMutexW
    create.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    create.restype = wintypes.HANDLE
    kernel32.LocalFree.argtypes = [wintypes.LPVOID]
    kernel32.LocalFree.restype = wintypes.LPVOID

    sa, sd_handle = _owner_lock_dacl()
    handle = create(ctypes.byref(sa) if sa is not None else None,
                    False, f"Global\\iwyh-onnx-{pipe_name}")
    if sd_handle:
        kernel32.LocalFree(sd_handle)  # the kernel now owns the SD buffer
    if handle is None:
        return "claim-failed"  # FAIL CLOSED: never proceed without the claim
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return "duplicate"
    _owner_lock_handle = handle
    return "owner"


def main(argv: list[str]) -> int:
    args = list(argv[1:])
    model_dir = manifest = None
    pipe_name: str | None = None
    idle_exit_min = 0.0
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--pipe":
            pipe_name = args[i + 1]
            i += 2
        elif a == "--idle-exit":
            idle_exit_min = float(args[i + 1])
            i += 2
        elif model_dir is None:
            model_dir = a
            i += 1
        elif manifest is None:
            manifest = a
            i += 1
        else:
            i += 1
    if not model_dir or not manifest:
        print("usage: worker.py <model_dir> <manifest.json> "
              "[--pipe NAME] [--idle-exit MIN]", file=sys.stderr)
        return 2
    if pipe_name:
        # Shared-daemon mode. SINGLE-OWNER PRE-CHECK BEFORE ANY MODEL I/O:
        # a duplicate spawn (two spawners that do not share a lock -- e.g. a
        # stale pre-LOCALAPPDATA host-child still on the old gettempdir lock)
        # must self-exit HERE, milliseconds after start, without touching the
        # model files. If verify_manifest (sha256 of the model) ran first, a
        # duplicate would block on the owner's open model-file handles
        # (share-mode conflict after the owner's first embed) and linger as a
        # zombie forever -- it could never reach run()'s probe to self-exit.
        import pipe_server  # noqa: WPS433
        if pipe_server.pipe_already_served(pipe_name):
            print(f"iwyh: pipe {pipe_name!r} already served by a live daemon; "
                  f"this duplicate is exiting before model I/O (single-owner)",
                  file=sys.stderr)
            return 0
        # EARLY SINGLE-OWNER CLAIM (the deterministic backstop): the probe
        # above has a TOCTOU window (two spawners can both see "not served"
        # before either binds), so both would otherwise run the expensive
        # manifest verification before the pipe's FIRST-INSTANCE flag rejects
        # the loser at bind time. The mutex claims the single-owner slot HERE,
        # before any model I/O: "duplicate" -> exit (another owner holds it);
        # "claim-failed" -> FAIL CLOSED, exit (never verify the model
        # unguarded). The pipe's FILE_FLAG_FIRST_PIPE_INSTANCE remains the
        # independent final arbiter at bind time.
        claim = _acquire_owner_lock(pipe_name)
        if claim == "duplicate":
            print(f"iwyh: owner lock for {pipe_name!r} already held by a live "
                  f"daemon; this duplicate is exiting before model I/O "
                  f"(single-owner mutex)", file=sys.stderr)
            return 0
        if claim == "claim-failed":
            print(f"iwyh: could not claim the owner lock for {pipe_name!r}; "
                  f"failing closed before model I/O (single-owner, fail-closed)",
                  file=sys.stderr)
            return 1
    try:
        worker = Worker(model_dir, manifest)
    except Exception as exc:  # startup failure is reported on stderr, exit non-zero
        print(f"worker startup failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if pipe_name:
        # Same named-pipe server for the shared-daemon mode (Option S).
        # pipe_server is a sibling module in the onnx-worker dir (sys.path[0]
        # when run as a script). run() re-probes ownership right before
        # binding -- the second line of defence against the same race.
        import pipe_server  # noqa: WPS433
        return pipe_server.run(
            pipe_name, worker.handle, max_clients=16,
            idle_exit_s=idle_exit_min * 60.0,
            on_serving=lambda: _self_register(model_dir, pipe_name, idle_exit_min))
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            print(json.dumps({"request_id": None,
                              "error": f"JSONDecodeError: {exc}"}), flush=True)
            continue
        try:
            resp = worker.handle(req)
        except Exception as exc:
            resp = {"request_id": req.get("request_id"),
                    "error": f"{type(exc).__name__}: {exc}"}
        if resp is None:
            break
        print(json.dumps(resp), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
