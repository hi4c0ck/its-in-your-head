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
    assert provider() == {"perception.encoder": "tier-1-onnx"}


def test_provider_falls_back_to_ctx_when_db_silent(_tmp_db):
    mod = _plugin_module()
    provider = mod._live_encoder_provider(
        _Ctx({"perception.encoder": "tier-1-onnx"}))
    assert provider() == {"perception.encoder": "tier-1-onnx"}


def test_provider_invalid_db_value_falls_back(_tmp_db):
    _save_settings({"perception.encoder": "bogus-backend"})
    mod = _plugin_module()
    provider = mod._live_encoder_provider(
        _Ctx({"perception.encoder": "tier-0"}))
    assert provider() == {"perception.encoder": "tier-0"}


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
