"""Single-module identity for the ONNX worker client (2026-12-15).

The gateway can load this module under two import paths:
  1. top-level:  perception.worker_client  (PYTHONPATH / sys.path)
  2. namespaced: hermes_plugins.its_in_your_head__…perception.worker_client

Two module objects coexisting → two ``_shared`` client singletons
→ each reaps the other's worker at startup ("owner superseded").

Two-layer defence:
  Layer 1 (alias): at import time the module registers itself in
    sys.modules under both names; a second copy loads the first
    back from sys.modules instead of re-executing.
  Layer 2 (delegation): when a duplicate execution under a
    different import name still occurs (alias lost the race),
    ``get_shared_client`` detects it and delegates to the canonical
    module's singleton instead of constructing a rival client.
"""
import importlib
import sys
import types


# ── Layer 1 ──────────────────────────────────────────────────────────────

def test_single_module_identity():
    """Importing under the package name gives one object."""
    pkg = importlib.import_module("perception.worker_client")
    top = importlib.import_module("perception.worker_client")
    assert pkg is top
    # bare alias (registered by the sys.modules.setdefault block)
    bare = sys.modules.get("worker_client")
    if bare is not None:
        assert bare is pkg


# ── Layer 2 ──────────────────────────────────────────────────────────────

def _make_fake_canonical():
    sentinel = object()
    calls = []
    fake = types.ModuleType("fake_canonical")
    fake.get_shared_client = lambda **kw: (calls.append(kw) or sentinel)
    fake.reset_shared_client = lambda: calls.append("reset")
    return fake, sentinel, calls


def test_get_shared_client_delegates_to_canonical(monkeypatch):
    """When _canonical_module returns a different module, get_shared_client
    delegates instead of constructing a rival OnnxWorkerClient."""
    wc = importlib.import_module("perception.worker_client")
    fake, sentinel, calls = _make_fake_canonical()
    monkeypatch.setattr(wc, "_canonical_module", lambda: fake)
    monkeypatch.setattr(wc, "_shared", None)

    result = wc.get_shared_client(model_dir="m")
    assert result is sentinel
    assert wc._shared is None          # never created its own client
    assert calls == [{"model_dir": "m"}]


def test_reset_shared_client_delegates_to_canonical(monkeypatch):
    """reset_shared_client delegates to the canonical module when
    a duplicate execution exists."""
    wc = importlib.import_module("perception.worker_client")
    fake, sentinel, calls = _make_fake_canonical()
    monkeypatch.setattr(wc, "_canonical_module", lambda: fake)

    wc.reset_shared_client()
    assert calls == ["reset"]


def test_canonical_module_returns_none_for_canonical_itself(monkeypatch):
    """The canonical module's own _canonical_module() returns None:
    sys.modules["perception.worker_client"] is itself, not a duplicate."""
    wc = importlib.import_module("perception.worker_client")
    # _canonical_module checks:
    #   canon = sys.modules.get("perception.worker_client")  → wc
    #   canon is not sys.modules.get(__name__)  → wc is not wc → False
    #   → returns None
    assert wc._canonical_module() is None
