"""Single-module identity for the ONNX worker client (2026-12-15).

The gateway imports this plugin under both its hermes_plugins package
name and top-level ``perception.*`` paths. If ``worker_client`` were
loaded twice, each copy would own a separate ``_shared`` client
singleton and the two clients would reap each other's workers
("owner superseded" respawn storm at startup). The module therefore
aliases itself in sys.modules under every import name; any path must
return the identical module object (and thus the identical singleton).
"""
import importlib
import sys


def test_worker_client_single_module_identity():
    pkg = importlib.import_module("perception.worker_client")
    top = importlib.import_module("perception.worker_client")
    assert pkg is top
    bare = sys.modules["worker_client"]
    assert bare is pkg
    # The shared-client singleton is one object across import paths:
    # get_shared_client must not construct a second client.
    assert pkg.get_shared_client is top.get_shared_client


def test_get_shared_client_delegates_to_canonical_module(monkeypatch):
    """A duplicate module copy (alias race lost) must delegate to the
    canonical module's singleton instead of creating its own client,
    or two clients in one process reap each other's workers."""
    import types
    pkg = importlib.import_module("perception.worker_client")
    calls = []
    sentinel = object()
    fake = types.ModuleType("perception.worker_client")

    def fake_get(**kwargs):
        calls.append(kwargs)
        return sentinel

    fake.get_shared_client = fake_get
    real = sys.modules["perception.worker_client"]
    monkeypatch.setitem(sys.modules, "perception.worker_client", fake)
    monkeypatch.setitem(sys.modules, pkg.__name__, real)
    assert pkg.get_shared_client(model_dir="/tmp/m") is sentinel
    assert calls == [{"model_dir": "/tmp/m"}]


def test_duplicate_module_delegates_to_canonical(monkeypatch):
    # Simulate the gateway's second load: exec a fresh copy of this
    # module under a different name. Its get_shared_client must
    # delegate to the canonical module's singleton instead of
    # constructing a rival client (which reaps the canonical worker).
    import importlib.util

    import perception.worker_client as wc

    sentinel = object()
    monkeypatch.setattr(wc, "_shared", sentinel)
    spec = importlib.util.spec_from_file_location(
        "dup.worker_client", wc.__file__)
    dup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dup)
    assert dup.get_shared_client() is sentinel


def test_duplicate_module_delegates_to_canonical_singleton(monkeypatch):
    # Simulate the order where the top-level copy loaded first and a
    # namespaced duplicate execution exists: calls on the duplicate
    # must delegate to the canonical module's singleton, never create
    # a second client (two clients in one process reap each other's
    # workers at startup).
    import types
    pkg = importlib.import_module("perception.worker_client")
    sentinel = object()
    fake = types.ModuleType("perception.worker_client")
    calls = []
    fake.get_shared_client = lambda **kw: calls.append(kw) or sentinel
    fake.reset_shared_client = lambda: calls.append("reset")
    monkeypatch.setitem(sys.modules, "perception.worker_client", fake)
    assert pkg.get_shared_client() is sentinel
    pkg.reset_shared_client()
    assert calls == [{}, "reset"]
