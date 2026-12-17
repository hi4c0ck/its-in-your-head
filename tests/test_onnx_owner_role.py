"""Owner-role gate for the shared ONNX worker (A-cutover key primitive).

The gate CLASSIFIES the owning process so the destructive A switch can later
be wired into ``get_shared_client`` without re-deriving the signal. It is
inert-safe today: undetermined roles default to OWN (current behaviour).

Signals (worker_client._process_role):
  * ``argv[0]`` (or any argv) names ``hermes_cli.plugin_host_child`` ->
    'host-child' (the stable ONNX owner).
  * argv carries both ``gateway`` and ``run`` (the shared multiplex host,
    ``hermes_cli.main ... gateway run``) -> 'gateway' (must NOT own).
  * anything else -> 'direct' (CLI / doctor / tests -> own).
"""
from __future__ import annotations

import importlib
import sys

import pytest


def _reload():
    import perception.worker_client as wc
    importlib.reload(wc)
    return wc


@pytest.fixture
def wc():
    return _reload()


def test_gateway_multiplex_does_not_own(wc, monkeypatch):
    # The live gateway argv (run_module('hermes_cli.main') ... gateway run).
    monkeypatch.setattr(
        sys, "argv",
        ["C:/.../hermes_cli/main.py", "--profile", "default",
         "gateway", "run", "--replace"])
    assert wc._process_role() == "gateway"
    assert wc._should_own_onnx() is False


def test_gateway_dash_c_form(wc, monkeypatch):
    # `python -c "...run_module('hermes_cli.main')..." --profile default gateway run`
    # -> sys.argv[0] == '-c' after the -c launch.
    monkeypatch.setattr(
        sys, "argv",
        ["-c", "--profile", "default", "gateway", "run", "--replace"])
    assert wc._process_role() == "gateway"
    assert wc._should_own_onnx() is False


def test_isolated_host_child_owns(wc, monkeypatch):
    # `python -P -m hermes_cli.plugin_host_child` -> argv[0] is the module path.
    monkeypatch.setattr(
        sys, "argv",
        ["C:/.../hermes_cli/plugin_host_child.py"])
    assert wc._process_role() == "host-child"
    assert wc._should_own_onnx() is True


def test_isolated_host_child_bare_argv(wc, monkeypatch):
    # No args at all (the -m form with a clean argv) -> direct, still owns.
    monkeypatch.setattr(sys, "argv", [])
    assert wc._process_role() == "direct"
    assert wc._should_own_onnx() is True


def test_direct_cli_owns(wc, monkeypatch):
    # A direct maintainer/CLI invocation: owns (current behaviour).
    monkeypatch.setattr(sys, "argv", ["worker_client.py", "--probe"])
    assert wc._process_role() == "direct"
    assert wc._should_own_onnx() is True


def test_host_child_signal_wins_over_gateway(wc, monkeypatch):
    # A host child whose argv somehow also mentions 'gateway'/'run' is still
    # the isolated owner (the host-child signal is checked first).
    monkeypatch.setattr(
        sys, "argv",
        ["C:/.../hermes_cli/plugin_host_child.py", "gateway", "run"])
    assert wc._process_role() == "host-child"
    assert wc._should_own_onnx() is True


def test_never_raises_on_odd_argv(wc, monkeypatch):
    for odd in (None, ["non-str", 123], ["x"]):
        monkeypatch.setattr(sys, "argv", odd if odd is not None else [])
        if odd is None:
            monkeypatch.setattr(sys, "argv", [])
        r = wc._process_role()
        assert r in ("host-child", "gateway", "direct")
