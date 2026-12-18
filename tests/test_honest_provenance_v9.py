"""Honest Tier-0 provenance + versioned cleanup (v9, 2026-12-18).

During a Tier-1 (ONNX, 384-d) down window the Tier-0 sketch fallback
(256-d) produces vectors that were being persisted under the active
``tier-1-onnx`` name. In this system the vector dim uniquely identifies the
tier, so a 256-d row labeled ``tier-1-onnx`` is a lie. This release makes
the stored provenance truthful without touching the scoring gate:

  * ``persistence`` labels each row by its OWN dim (a Tier-0-dim row never
    carries a Tier-1 backend name) at both write boundaries;
  * ``prototypes.add()`` keeps the in-memory store's meta honest;
  * ``purge_mislabeled_tier0`` is the one-time versioned cleanup of rows
    already stored mislabeled (the raw prompt text is never persisted, so
    they cannot be re-embedded as real Tier-1 vectors).
"""
import os
import sqlite3

import metrics
from pulse import persistence, prototypes
from perception import encoder


def _setup(tmp_path, monkeypatch):
    db = tmp_path / "v9.db"
    metrics.set_db_path(db)
    conn = sqlite3.connect(str(db))
    persistence._ensure_schema(conn)
    conn.close()
    return db


# --- per-row honest labeling (persistence write boundary) ---

def test_honest_row_label_by_dim():
    t0 = [0.0] * encoder.TIER0_DIM          # the fixed sketch dim (256)
    t1 = [0.0] * 384
    # A Tier-0-dim vector must never carry a Tier-1 backend name.
    assert persistence._honest_row_label(
        t0, "tier-1-onnx", "x@rev-1") == ("tier-0", encoder.TIER0_MODEL_VERSION)
    # Unknown provenance on a Tier-0-dim vector -> honest Tier-0.
    assert persistence._honest_row_label(
        t0, None, None) == ("tier-0", encoder.TIER0_MODEL_VERSION)
    # An already-honest Tier-0 label passes through unchanged.
    assert persistence._honest_row_label(
        t0, "tier-0", encoder.TIER0_MODEL_VERSION) == \
        ("tier-0", encoder.TIER0_MODEL_VERSION)
    # A Tier-1-dim vector keeps the caller's active label.
    assert persistence._honest_row_label(
        t1, "tier-1-onnx", "x@rev-1") == ("tier-1-onnx", "x@rev-1")


def test_persist_tool_banks_honest_per_row(tmp_path, monkeypatch):
    db = _setup(tmp_path, monkeypatch)
    store = prototypes.PrototypeStore(cap=8)
    # Mislabeled input: a sketch-dim vector tagged with the Tier-1 name.
    store.add("t", [0.1] * encoder.TIER0_DIM, "friction",
              provenance=("tier-1-onnx", "x@rev-1"))
    store.add("t", [0.2] * 384, "friction",
              provenance=("tier-1-onnx", "x@rev-1"))
    persistence.persist_tool_banks(store, "t", "tier-1-onnx", "x@rev-1")
    conn = sqlite3.connect(str(db))
    rows = conn.execute(
        "SELECT length(vector)/4, COALESCE(backend,'') FROM pulse_prototypes"
        " WHERE tool_name='t' ORDER BY length(vector)").fetchall()
    conn.close()
    assert rows == [(encoder.TIER0_DIM, "tier-0"), (384, "tier-1-onnx")]


# --- in-memory store boundary ---

def test_store_add_honest_provenance():
    t0 = [0.1] * encoder.TIER0_DIM
    t1 = [0.2] * 384
    store = prototypes.PrototypeStore(cap=8)
    store.add("a", t0, "friction", provenance=("tier-1-onnx", "x@rev-1"))
    # The Tier-0-dim row is stored under the honest Tier-0 identity.
    assert store.bank_meta("a")["friction"] == \
        ("tier-0", encoder.TIER0_MODEL_VERSION)
    # A Tier-1-dim row on a different tool keeps its active label.
    store.add("b", t1, "friction", provenance=("tier-1-onnx", "x@rev-1"))
    assert store.bank_meta("b")["friction"] == ("tier-1-onnx", "x@rev-1")
    # A legitimate Tier-0 label is left untouched.
    store.add("c", t0, "friction",
              provenance=("tier-0", encoder.TIER0_MODEL_VERSION))
    assert store.bank_meta("c")["friction"] == \
        ("tier-0", encoder.TIER0_MODEL_VERSION)


# --- one-time versioned cleanup ---

def _insert_prototype(db, dim, backend, model_version, tool="t", bank="friction"):
    conn = sqlite3.connect(str(db))
    blob = persistence.pack_vector([0.5] * dim)
    conn.execute(
        "INSERT INTO pulse_prototypes"
        " (tool_name, bank, ts, vector, backend, model_version)"
        " VALUES (?, ?, 1.0, ?, ?, ?)",
        (tool, bank, blob, backend, model_version))
    conn.commit()
    conn.close()


def test_purge_mislabeled_tier0(tmp_path, monkeypatch):
    db = _setup(tmp_path, monkeypatch)
    _insert_prototype(db, 256, "tier-1-onnx", "x@rev-1", tool="a")  # mislabeled -> purge
    _insert_prototype(db, 256, "tier-0", encoder.TIER0_MODEL_VERSION,
                      tool="b")                                       # honest -> keep
    _insert_prototype(db, 384, "tier-1-onnx", "x@rev-1", tool="c")   # keep

    res = persistence.purge_mislabeled_tier0(db_path=str(db), take_backup=True)
    assert res["deleted"]["pulse_prototypes"] == 1
    assert res["total"] == 1
    # The two honest rows survive, the mislabeled one is gone.
    conn = sqlite3.connect(str(db))
    remain = conn.execute(
        "SELECT tool_name, length(vector)/4, COALESCE(backend,'')"
        " FROM pulse_prototypes ORDER BY tool_name").fetchall()
    conn.close()
    assert remain == [
        ("b", 256, "tier-0"),
        ("c", 384, "tier-1-onnx"),
    ]
    # Idempotent: a second run deletes nothing.
    res2 = persistence.purge_mislabeled_tier0(
        db_path=str(db), take_backup=False)
    assert res2["total"] == 0
    # The backup was taken before the first mutation.
    assert res["backup"] and os.path.exists(res["backup"])
