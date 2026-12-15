"""Relevance-vector persistence (2026-12-15).

Root cause of the all-zero PULSE lane values: capsule relevance
(prompt-domain) vectors lived only in the gateway engine's memory.
The dashboard child loads capsules from the DB, found no
``relevance_vector``, and fell back to operation vectors — whose
cross-domain cosine against the prompt-domain banks/goal (~0.03–0.33)
never reaches the lane gates (0.6/0.8), pinning every value at 0.
The vector must round-trip through ``pulse_capsules``.
"""
import sqlite3

import pytest

import metrics
from pulse import persistence


def _setup(tmp_path, monkeypatch):
    db = tmp_path / "rel.db"
    metrics.set_db_path(db)
    import engine
    monkeypatch.setattr(engine, "_engine", None)
    return db


def test_relevance_vector_round_trips_through_capsule_persistence(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    op = [0.1] * 8
    rel = [0.9, 0.1, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    persistence.persist_capsule(
        {"tool_name": "terminal", "ts": 100.0, "vector": op,
         "relevance_vector": rel, "backend": "tier-1-onnx"}, cap=32)
    state, ok = persistence.load_pulse_state_checked()
    assert ok
    caps = state["capsules"]["terminal"]
    assert len(caps) == 1
    assert caps[0]["relevance_vector"] == pytest.approx(rel)
    assert caps[0]["vector"] == pytest.approx(op)


def test_loader_adds_column_to_preexisting_schema(tmp_path, monkeypatch):
    db = _setup(tmp_path, monkeypatch)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE pulse_capsules (id INTEGER PRIMARY KEY,"
        " tool_name TEXT NOT NULL, ts REAL NOT NULL, vector BLOB NOT NULL,"
        " backend TEXT, model_version TEXT)")
    blob = persistence.pack_vector([0.5] * 4)
    conn.execute(
        "INSERT INTO pulse_capsules (tool_name, ts, vector) VALUES (?, ?, ?)",
        ("terminal", 1.0, blob))
    conn.commit()
    conn.close()
    state, ok = persistence.load_pulse_state_checked()
    assert ok
    caps = state["capsules"]["terminal"]
    assert caps[0]["relevance_vector"] is None
