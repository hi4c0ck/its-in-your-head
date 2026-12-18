"""Fresh-start MiniLM migration tests (2026-12-17).

Covers the three non-destructive + migration pieces:
  * core.settings.DEFAULTS now ship MiniLM (tier-1-onnx) + shared daemon ON.
  * __init__._maybe_warm_onnx_daemon() warms the shared daemon on connect
    ONLY for the MiniLM + shared-daemon scenario (DB canon -> ctx -> DEFAULTS
    resolution), and is idempotent across re-registers.
  * tools/fresh_start_minilm.py: dry-run is a no-write report; --apply wipes
    the legacy pulse tables + pins the authoritative MiniLM settings + writes
    a DB backup.
"""
import importlib.util
import json
from pathlib import Path

import pytest

import metrics
from storage import database, userstore, migration

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

def test_defaults_ship_minilm_and_shared_daemon():
    from core import settings
    assert settings.DEFAULTS["perception.encoder"] == "tier-1-onnx"
    assert settings.DEFAULTS["perception.onnx_shared_daemon"] is True


# ---------------------------------------------------------------------------
# Connect-time daemon warm-up
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _tmp_db(tmp_path):
    db = tmp_path / "warmup.db"
    metrics.set_db_path(db)
    conn = database.connect()
    migration.schema_bootstrap(conn)
    conn.close()
    yield db
    try:
        metrics.stop_worker()
    except Exception:
        pass
    metrics.set_db_path(None)


def _plugin_module():
    spec = importlib.util.spec_from_file_location(
        "iyyh_plugin_warmup", str(ROOT / "__init__.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Ctx:
    def __init__(self, cfg=None):
        self._cfg = cfg or {}

    def get_config(self, key, default=None):
        return self._cfg.get(key, default)


def _run_warm(mod, ctx, monkeypatch):
    """Run _maybe_warm_onnx_daemon and join its thread; return the recorder.

    The fake ensure_daemon must RETURN a working pipe client: the warm-up
    issues a real one-token embed through OnnxDaemonClient (inference
    readiness proof, not just pipe+ping), and its internal ensure_daemon()
    call records a second hit — one warm-up therefore logs [1, 1]."""
    calls = []
    from perception import daemon_spawn

    class _FakePipe:
        def request(self, req, timeout_s=60.0):
            return {"ok": True, "vectors": [[0.1, 0.2]],
                    "model_version": "test@rev-test", "dim": 2,
                    "latency_ms": 1.0}

        def ping(self, timeout_s=10.0):
            return {"ok": True, "model_version": "test@rev-test"}

        def close(self):
            pass
    _fake = _FakePipe()

    def _ensure(*a, **k):
        calls.append(1)
        return _fake
    monkeypatch.setattr(daemon_spawn, "ensure_daemon", _ensure)
    mod._maybe_warm_onnx_daemon(ctx)
    t = mod._daemon_warm_holder.get("thread")
    assert t is not None, "no thread spawned"
    t.join(timeout=10)
    return calls


def test_warm_fires_for_silently_default_profile(_tmp_db, monkeypatch):
    # No DB settings + no ctx mirror -> code DEFAULTS (MiniLM + daemon ON).
    mod = _plugin_module()
    calls = _run_warm(mod, _Ctx({}), monkeypatch)
    assert calls == [1, 1], "one warm-up: ensure_daemon + the embed probe's internal call"


def test_warm_fires_when_db_pins_minilm(_tmp_db, monkeypatch):
    conn = database.connect()
    userstore.save(conn, {"perception.encoder": "tier-1-onnx",
                          "perception.onnx_shared_daemon": True})
    conn.close()
    mod = _plugin_module()
    assert _run_warm(mod, _Ctx({}), monkeypatch) == [1, 1]


def test_warm_skips_when_db_pins_tier0(_tmp_db, monkeypatch):
    conn = database.connect()
    userstore.save(conn, {"perception.encoder": "tier-0"})
    conn.close()
    mod = _plugin_module()
    assert _run_warm(mod, _Ctx({}), monkeypatch) == []


def test_warm_skips_when_shared_daemon_off(_tmp_db, monkeypatch):
    conn = database.connect()
    userstore.save(conn, {"perception.encoder": "tier-1-onnx",
                          "perception.onnx_shared_daemon": False})
    conn.close()
    mod = _plugin_module()
    assert _run_warm(mod, _Ctx({}), monkeypatch) == []


def test_warm_uses_ctx_mirror_when_db_silent(_tmp_db, monkeypatch):
    mod = _plugin_module()
    ctx = _Ctx({"perception.encoder": "tier-1-onnx",
                "perception.onnx_shared_daemon": True})
    assert _run_warm(mod, ctx, monkeypatch) == [1, 1]


def test_warm_is_idempotent(_tmp_db, monkeypatch):
    calls = []
    from perception import daemon_spawn

    class _FakePipe:
        def request(self, req, timeout_s=60.0):
            return {"ok": True, "vectors": [[0.1, 0.2]],
                    "model_version": "test@rev-test", "dim": 2,
                    "latency_ms": 1.0}

        def ping(self, timeout_s=10.0):
            return {"ok": True, "model_version": "test@rev-test"}

        def close(self):
            pass
    _fake = _FakePipe()

    def _ensure(*a, **k):
        calls.append(1)
        return _fake
    monkeypatch.setattr(daemon_spawn, "ensure_daemon", _ensure)
    mod = _plugin_module()
    mod._maybe_warm_onnx_daemon(_Ctx({}))
    mod._maybe_warm_onnx_daemon(_Ctx({}))
    t = mod._daemon_warm_holder.get("thread")
    assert t is not None
    t.join(timeout=10)
    assert calls.count(1) == 2, \
        "one warm-up (ensure + its embed probe); a 2nd register() must not spawn a 2nd warm-up"


# ---------------------------------------------------------------------------
# Migration script
# ---------------------------------------------------------------------------

def _make_migratable_db(tmp_path):
    """A temp DB with pulse rows + a legacy settings doc, like a live profile."""
    db = tmp_path / "data.db"
    metrics.set_db_path(db)
    conn = database.connect()
    migration.schema_bootstrap(conn)
    conn.execute(
        "INSERT INTO pulse_prototypes (id, tool_name, bank, ts, vector, backend,"
        " model_version) VALUES (1, 'terminal', 'good', 1, X'0102', 'tier-1-onnx', NULL)")
    conn.execute(
        "INSERT INTO pulse_capsules (id, tool_name, ts, vector, backend,"
        " model_version, relevance_vector) VALUES (1, 'terminal', 1, X'0102',"
        " 'tier-1-onnx', NULL, X'0304')")
    conn.execute(
        "INSERT INTO pulse_tools (id, tool_name, first_seen, last_seen,"
        " calls_started, calls_completed, errors) VALUES (1, 'terminal', 1, 2,"
        " 3, 2, 0)")
    userstore.save(conn, {"perception.encoder": "tier-0"})
    conn.commit()
    conn.close()
    return db


def _load_migrator():
    spec = importlib.util.spec_from_file_location(
        "fresh_start_minilm", str(ROOT / "tools" / "fresh_start_minilm.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _counts(db):
    import sqlite3
    con = sqlite3.connect(db)
    out = {}
    for t in ("pulse_prototypes", "pulse_capsules", "pulse_tools"):
        out[t] = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    row = con.execute("SELECT value FROM meta WHERE key='plugin_settings'").fetchone()
    out["settings"] = json.loads(row[0]) if row and row[0] else {}
    con.close()
    return out


def _run_main(mf, args, monkeypatch):
    monkeypatch.setattr("sys.argv", ["fresh_start_minilm.py"] + args)
    mf.main()


def test_migration_dry_run_is_no_write(tmp_path, monkeypatch):
    db = _make_migratable_db(tmp_path)
    before = _counts(db)
    mf = _load_migrator()
    _run_main(mf, ["--db", str(db)], monkeypatch)  # no --apply
    after = _counts(db)
    assert after["pulse_prototypes"] == before["pulse_prototypes"] == 1
    assert after["pulse_capsules"] == before["pulse_capsules"] == 1
    assert after["settings"] == {"perception.encoder": "tier-0"}
    assert not db.with_suffix(".db.pre-fresh-start").exists()


def test_migration_apply_wipes_and_pins(tmp_path, monkeypatch):
    db = _make_migratable_db(tmp_path)
    mf = _load_migrator()
    _run_main(mf, ["--db", str(db), "--apply"], monkeypatch)
    after = _counts(db)
    assert after["pulse_prototypes"] == 0
    assert after["pulse_capsules"] == 0
    assert after["pulse_tools"] == 0
    assert after["settings"]["perception.encoder"] == "tier-1-onnx"
    assert after["settings"]["perception.onnx_shared_daemon"] is True
    assert db.with_suffix(".db.pre-fresh-start").exists()
