"""Lane A regression (2026-12-14): the worker write path must never
wipe persisted prototype banks.

Root cause of the starved GOOD/Friction banks: persist_tool_banks is
delete-all-for-tool + insert-in-memory, and the engine worker feed
(metrics -> on_events -> _on_tool_end) persisted without ever hydrating
from the DB. Any fresh process therefore overwrote accumulated banks
with just its own first entries.
"""
import sqlite3
import time

import pytest

import metrics
from pulse import persistence
from pulse.prototypes import PrototypeStore


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    db = tmp_path / "wipe.db"
    metrics.set_db_path(db)
    import engine
    monkeypatch.setattr(engine, "_engine", None)
    yield db
    try:
        metrics.stop_worker()
    except Exception:
        pass


def _count(db, tool="terminal", bank="good"):
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM pulse_prototypes"
            " WHERE tool_name = ? AND bank = ?", (tool, bank)).fetchone()[0]
    finally:
        conn.close()


def _seed(db, n=3):
    store = PrototypeStore()
    for i in range(n):
        vec = [0.0, 0.0, 0.0, 0.0]
        vec[i % 4] = 1.0
        store.add("terminal", vec, "good")
    persistence.persist_tool_banks(store, "terminal", backend="tier-0")
    assert _count(db) == n


def test_unhydrated_empty_persist_is_noop(_tmp_db):
    _seed(_tmp_db)
    empty = PrototypeStore()
    persistence.persist_tool_banks(empty, "terminal", hydrated=False)
    assert _count(_tmp_db) == 3


def test_hydrated_empty_persist_still_replaces(_tmp_db):
    # The replace semantics stay for hydrated writers (reset paths).
    _seed(_tmp_db)
    empty = PrototypeStore()
    persistence.persist_tool_banks(empty, "terminal", hydrated=True)
    assert _count(_tmp_db) == 0


def test_fresh_engine_feed_preserves_seeded_bank(_tmp_db):
    _seed(_tmp_db)
    import engine
    eng = engine.Engine()
    assert not eng._pulse_hydrated
    eng.on_events([
        {"type": "turn", "ts": time.time(), "session_id": "s1",
         "turn_id": "t1", "user_message": "run the checks please"},
        {"type": "tool_end", "ts": time.time(), "tool_name": "terminal",
         "status": "ok", "duration_ms": 12, "session_id": "s1",
         "turn_id": "t1"},
    ])
    assert eng._pulse_hydrated
    # Seeded rows survive; the fresh prompt-domain write may add one
    # more (different vector space/dim — counted only as >= seeded).
    assert _count(_tmp_db) >= 3
    bank = eng.protos.bank("terminal")
    assert len(bank["good"]) >= 3
