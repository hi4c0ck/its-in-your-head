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


# --- Owner-gate (the A-cutover switch, default OFF = current behaviour) ----
# The gate short-circuits the SPAWN path only: when armed and the role is the
# shared multiplex gateway, _spawn raises Tier1Failure("owner-not-this-process")
# BEFORE interpreter resolution / Popen, so no worker is ever spawned here.
# The host child (and direct use) are NOT blocked by the gate.


def test_owner_gate_setter(wc):
    assert wc.owner_gate_enabled() is False  # fresh reload = default OFF
    wc.set_owner_gate(True)
    assert wc.owner_gate_enabled() is True
    wc.set_owner_gate(1)  # truthy coerces
    assert wc.owner_gate_enabled() is True
    wc.set_owner_gate(False)
    assert wc.owner_gate_enabled() is False


def test_gate_on_blocks_gateway_spawn(wc, monkeypatch, tmp_path):
    monkeypatch.setattr(
        sys, "argv", ["-c", "--profile", "default", "gateway", "run"])
    wc.set_owner_gate(True)
    client = wc.OnnxWorkerClient(model_dir=str(tmp_path / "models"))
    with pytest.raises(wc.Tier1Failure) as exc:
        client._spawn()
    assert exc.value.kind == "owner-not-this-process"
    assert client._proc is None  # gate short-circuited before any Popen
    wc.set_owner_gate(False)


def test_gate_on_does_not_block_host_child(wc, monkeypatch, tmp_path):
    # host-child role passes the gate; _spawn proceeds to interpreter
    # resolution. Point at a missing interpreter so it fails FAST there
    # (post-gate) with NO Popen — proving the gate let it through.
    monkeypatch.setattr(sys, "argv", ["C:/.../plugin_host_child.py"])
    wc.set_owner_gate(True)
    client = wc.OnnxWorkerClient(model_dir=str(tmp_path / "models"))
    client.interpreter = str(tmp_path / "no-such-python")
    with pytest.raises(wc.Tier1Failure) as exc:
        client._spawn()
    assert exc.value.kind == "runtime-unavailable"  # not the gate
    assert client._proc is None
    wc.set_owner_gate(False)


def test_gate_off_allows_gateway_spawn(wc, monkeypatch, tmp_path):
    # Default (off) = current behaviour: the gateway is NOT blocked by the
    # gate; _spawn proceeds to interpreter resolution.
    monkeypatch.setattr(
        sys, "argv", ["-c", "--profile", "default", "gateway", "run"])
    assert wc.owner_gate_enabled() is False
    client = wc.OnnxWorkerClient(model_dir=str(tmp_path / "models"))
    client.interpreter = str(tmp_path / "no-such-python")
    with pytest.raises(wc.Tier1Failure) as exc:
        client._spawn()
    assert exc.value.kind == "runtime-unavailable"  # post-gate, not the gate
    assert client._proc is None
