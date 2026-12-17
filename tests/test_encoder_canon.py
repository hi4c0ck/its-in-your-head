"""Lane B (2026-12-14): encoder single source of truth.

Canon = durable DB ``plugin_settings``; ctx config is fallback only.
The live provider previously read ctx config exclusively, so the pane's
DB-persisted flip never reached the encoding path (split-brain banks).
"""
import importlib.util
from pathlib import Path

import pytest

import metrics

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path):
    db = tmp_path / "canon.db"
    metrics.set_db_path(db)
    yield db
    try:
        metrics.stop_worker()
    except Exception:
        pass


def _plugin_module():
    spec = importlib.util.spec_from_file_location(
        "iyyh_plugin_canon", str(ROOT / "__init__.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Ctx:
    def __init__(self, cfg=None):
        self._cfg = cfg or {}

    def get_config(self, key, default=None):
        return self._cfg.get(key, default)


def _save_settings(values):
    from storage import database, userstore
    conn = database.connect()
    try:
        assert userstore.save(conn, values)
    finally:
        conn.close()


def test_provider_db_wins_over_ctx(_tmp_db):
    _save_settings({"perception.encoder": "tier-1-onnx"})
    mod = _plugin_module()
    provider = mod._live_encoder_provider(
        _Ctx({"perception.encoder": "tier-0"}))
    assert provider()["perception.encoder"] == "tier-1-onnx"


def test_provider_fault_retains_last_good(_tmp_db, monkeypatch, caplog):
    """2026-12-16 silent-flip fault class: a transient DB lock during an
    encode burst made the provider's DB read raise; the old code
    swallowed to {} and the engine STUCK on the Tier-0 floor backend
    for the rest of the process life — no log line, friction lane
    dead. Now: an I/O fault retains the last successfully-resolved
    canon (sticky-healthy) and logs the fault (bounded)."""
    _save_settings({"perception.encoder": "tier-1-onnx"})
    mod = _plugin_module()
    ctx = _Ctx({})  # ctx fallback would be {} — must NOT be consulted
    provider = mod._live_encoder_provider(ctx, ttl=0.0)
    assert provider()["perception.encoder"] == "tier-1-onnx"

    import storage.userstore as userstore

    def _locked(conn):
        raise RuntimeError("disk lock")

    monkeypatch.setattr(userstore, "load", _locked)
    import logging

    with caplog.at_level(logging.WARNING, logger="iyyh_plugin_canon"):
        assert provider()["perception.encoder"] == "tier-1-onnx"
    assert any("encoder DB read failed" in r.message for r in caplog.records)
    # The retained value is still the LAST GOOD one, not the ctx mirror.
    assert provider()["perception.encoder"] == "tier-1-onnx"


def test_provider_fault_without_last_good_falls_to_ctx(_tmp_db, monkeypatch):
    """Fault before any successful read: the legacy ctx mirror is the
    fallback (unchanged chain), never a silent Tier-0 stick."""
    mod = _plugin_module()
    provider = mod._live_encoder_provider(
        _Ctx({"perception.encoder": "tier-1-onnx"}), ttl=0.0)

    import storage.userstore as userstore

    monkeypatch.setattr(userstore, "load",
                       lambda conn: (_ for _ in ()).throw(
                           RuntimeError("disk lock")))
    assert provider()["perception.encoder"] == "tier-1-onnx"


def test_provider_canon_transition_is_logged(_tmp_db, monkeypatch, caplog):
    """A real canon change (DB value flipped) logs exactly one
    transition line — bounded, no per-read noise."""
    _save_settings({"perception.encoder": "tier-1-onnx"})
    mod = _plugin_module()
    provider = mod._live_encoder_provider(_Ctx({}), ttl=0.0)
    assert provider()["perception.encoder"] == "tier-1-onnx"
    caplog.clear()  # the None -> tier-1-onnx start line is not a transition

    _save_settings({"perception.encoder": "tier-0"})
    import logging

    with caplog.at_level(logging.WARNING, logger="iyyh_plugin_canon"):
        assert provider()["perception.encoder"] == "tier-0"
    assert sum("encoder canon" in r.message for r in caplog.records) == 1


def test_provider_falls_back_to_ctx_when_db_silent(_tmp_db):
    mod = _plugin_module()
    provider = mod._live_encoder_provider(
        _Ctx({"perception.encoder": "tier-1-onnx"}))
    assert provider()["perception.encoder"] == "tier-1-onnx"


def test_provider_invalid_db_value_falls_back(_tmp_db):
    _save_settings({"perception.encoder": "bogus-backend"})
    mod = _plugin_module()
    provider = mod._live_encoder_provider(
        _Ctx({"perception.encoder": "tier-0"}))
    assert provider()["perception.encoder"] == "tier-0"


def test_engine_status_effective_and_worker_na(_tmp_db):
    _save_settings({"perception.encoder": "tier-0"})
    import dashboard.plugin_api as api
    out = api.engine_status()
    assert out["encoder_effective"] == "tier-0"
    assert out["encoder_worker"] == "n/a"


def test_settings_response_carries_effective(_tmp_db):
    _save_settings({"perception.encoder": "tier-0"})
    import dashboard.plugin_api as api
    out = api.settings()
    assert out["encoder_effective"] == "tier-0"
    assert out["encoder_worker"] == "n/a"


def test_provider_exposes_onnx_daemon_keys(_tmp_db):
    """Option S + A-cutover: the engine reads these LIVE through the
    provider, so the provider must surface them. Before this, only
    perception.encoder was returned, so the engine's live reload
    clobbered use_daemon to False on every _get_backend() call and the
    daemon path could never activate."""
    _save_settings({"perception.onnx_shared_daemon": True,
                    "perception.onnx_owner_gate": True})
    mod = _plugin_module()
    out = mod._live_encoder_provider(_Ctx({}))()
    assert out["perception.onnx_shared_daemon"] is True
    assert out["perception.onnx_owner_gate"] is True


def test_provider_daemon_keys_default_false(_tmp_db):
    """Keys absent from the durable store surface as False (off)."""
    mod = _plugin_module()
    out = mod._live_encoder_provider(_Ctx({}))()
    assert out.get("perception.onnx_shared_daemon") is False
    assert out.get("perception.onnx_owner_gate") is False
