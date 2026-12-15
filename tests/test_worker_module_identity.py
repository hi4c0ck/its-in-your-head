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
