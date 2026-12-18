"""Profile-DB persistence of the bounded PULSE vector state (S4).

Cross-process bridge: the agent half (metrics worker + engine) and the
isolated dashboard half (plugin-host child, which cannot import the
agent's in-memory ``engine`` module) run in separate processes against
the same profile DB. The live /pulse route reads the in-process engine;
when that engine is unavailable the dashboard serves /pulse from the
tables persisted here (see storage.migration v4).

Locked rules honoured:
- derived vectors ONLY: the goal row stores the embedding of the last
  user prompt, never the prompt text (v0.1.3 privacy ruling); capsule
  rows store the capsule vector, never the text payload.
- bounded: prototype banks follow the store's cap (FIFO), capsule rows
  follow the engine's per-tool bound; pruning happens on write.
- worker-side only: every public function here is called from the
  metrics worker path (engine.on_events / _on_tool_end / _on_user_turn),
  never from the collector's hot path (hot-path feedback labels only
  mark the in-memory store dirty; the next worker pass persists them).
- fault isolated: public functions log and never raise — a persistence
  fault must not break perception or the worker.
"""
from __future__ import annotations

import logging
import struct
import time

try:  # hermes namespaced import (gateway) vs top-level import (tests)
    from ..storage import database as _database
    from ..storage import migration as _migration
except ImportError:  # pragma: no cover
    from storage import database as _database  # type: ignore[no-redef]
    from storage import migration as _migration  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

_BANKS = ("good", "friction", "objective_friction")

# Honest provenance (v9, 2026-12-18 data-integrity release): a bank may hold
# mixed-dim rows (a 256-d Tier-0 sketch accumulated in a Tier-1 down window +
# the 384-d active ONNX). The dim uniquely identifies the tier in this system,
# so a Tier-0-dim row persisted under the Tier-1 backend name is a lie. Tell
# the two apart at the write boundary. Import the constants from perception,
# with an inert fallback so this module stays importable where perception is
# unavailable (tests / dashboard child).
try:
    try:
        from ..perception import encoder as _encoder
    except ImportError:  # pragma: no cover
        from perception import encoder as _encoder  # type: ignore[no-redef]
    _TIER0_BACKEND = getattr(_encoder, "TIER0_BACKEND", "tier-0")
    _TIER0_DIM = int(getattr(_encoder, "TIER0_DIM", 256))
    _TIER0_MODEL_VERSION = getattr(
        _encoder, "TIER0_MODEL_VERSION", "tier0-sketch-v1")
except Exception:  # pragma: no cover
    _TIER0_BACKEND = "tier-0"
    _TIER0_DIM = 256
    _TIER0_MODEL_VERSION = "tier0-sketch-v1"


def _honest_row_label(vec, backend, model_version):
    """Per-row provenance: a Tier-0-dim (sketch) vector never persists under
    the Tier-1 backend name. The dim is the tier's identity, so label the
    sketch-dim rows with the Tier-0 identity and leave every other row with
    the caller's (active encoder) label. Pure metadata -- it changes no
    scoring, only makes the stored (backend, model_version) truthful."""
    try:
        dim = len(vec)
    except TypeError:
        dim = None
    if dim == _TIER0_DIM:
        return (str(_TIER0_BACKEND), _TIER0_MODEL_VERSION)
    return (str(backend) if backend else None,
            str(model_version) if model_version else None)


# Vectors are stored at their NATIVE encoder dimension (256-d sketch or
# 384-d Tier-1): nothing is downconverted on write, so no resolution is
# ever lost. Cross-dim reachability is handled read-side
# (perception.canonical.cross_dim_cosine via pulse.prototypes.cosine).


def pack_vector(vector) -> bytes | None:
    """float vector -> little-endian float32 BLOB (the ``events.sketch``
    convention). None/empty -> None."""
    if not vector:
        return None
    try:
        return struct.pack(f"<{len(vector)}f",
                           *(float(x) for x in vector))
    except (TypeError, ValueError):
        return None


def unpack_vector(blob) -> list[float] | None:
    """Inverse of :func:`pack_vector`; malformed -> None."""
    if not blob:
        return None
    if len(blob) % 4:
        return None
    return list(struct.unpack(f"<{len(blob) // 4}f", bytes(blob)))


def _ensure_schema(conn) -> None:
    """Lazy bootstrap of the derived-vector tables (idempotent; the
    pulse_tools table is bootstrapped by the registry/migration)."""
    conn.executescript(_migration.PULSE_STATE_DDL)
    # Additive column (2026-12-15): prompt-domain relevance vector per
    # capsule, so the dashboard child scores lanes in the same domain
    # as the banks/goal instead of falling back to operation vectors
    # (cross-domain cosine pins every lane value at ~0).
    cols = {r[1] for r in conn.execute("PRAGMA table_info(pulse_capsules)")}
    if cols and "relevance_vector" not in cols:
        conn.execute(
            "ALTER TABLE pulse_capsules ADD COLUMN relevance_vector BLOB")
    conn.commit()


def persist_tool_banks(store, tool: str, backend: str | None = None,
                       model_version: str | None = None,
                       hydrated: bool = True) -> None:
    """Re-sync one tool's persisted banks to the in-memory store state
    (delete + insert the current capped banks; converged because the
    engine worker is the single writer per profile DB).

    ``backend``/``model_version`` tag the vector-space identity of the
    encoder that produced the bank's vectors (v8); omitted -> NULL
    (unknown provenance). The engine passes its active encoder.

    Lane A defence in depth (2026-12-14): with ``hydrated=False`` and an
    all-empty in-memory bank this is a NO-OP — an un-hydrated writer must
    never delete persisted evidence it has not loaded. Best effort:
    logs and never raises.
    """
    try:
        banks = store.bank(str(tool))
        if not hydrated and not any(banks.get(label) for label in _BANKS):
            return
        vectors = []
        for label in _BANKS:
            for vec in banks.get(label, ()) or []:
                packed = pack_vector(vec)
                if packed is not None:
                    # Honest per-row provenance: a Tier-0-dim sketch row must
                    # not persist under the Tier-1 backend name (v9).
                    bk, mv = _honest_row_label(vec, backend, model_version)
                    vectors.append(
                        (str(tool), label, packed, bk, mv))
        conn = _database.connect()
        try:
            _ensure_schema(conn)
            conn.execute(
                "DELETE FROM pulse_prototypes WHERE tool_name = ?",
                (str(tool),))
            if vectors:
                now = time.time()
                conn.executemany(
                    "INSERT INTO pulse_prototypes"
                    " (tool_name, bank, ts, vector, backend,"
                    " model_version) VALUES (?, ?, ?, ?, ?, ?)",
                    [(t, b, now, v, bk, mv)
                     for t, b, v, bk, mv in vectors])
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.exception(
            "its-in-your-head: prototype bank persist failed for %s", tool)


def purge_mislabeled_tier0(conn=None, db_path: str | None = None,
                           take_backup: bool = True) -> dict:
    """One-time versioned data cleanup (v9, 2026-12-18 data-integrity
    release): delete stored PULSE rows that are Tier-0 sketch dim
    (``TIER0_DIM`` = 256) but are NOT labeled ``tier-0`` -- i.e. they leaked
    into the Tier-1 lane during an ONNX down window and were stamped with
    the active ``tier-1-onnx`` name (or no name). A Tier-0-dim vector under
    a Tier-1 label is a lie; the raw prompt text is never persisted, so it
    cannot be re-embedded as a real Tier-1 vector -- the honest cleanup is
    deletion.

    Idempotent: a second run deletes 0 rows. Takes a timestamped backup of
    the DB file first (skippable). Returns per-table deleted counts + the
    backup path. Works on the live profile DB or an explicit ``db_path``
    (tests)."""
    import shutil
    close_own = conn is None
    if close_own:
        conn = _database.connect()
    if db_path is None and take_backup:
        try:
            db_path = str(_database.resolve_path())
        except Exception:
            db_path = None
    backup = None
    if db_path and take_backup:
        try:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            backup = f"{db_path}.pre-tier0-purge-{stamp}"
            shutil.copy2(db_path, backup)
        except Exception:
            logger.exception("its-in-your-head: tier-0 purge backup failed")
    # Every derived-vector table that carries a (vector, backend) pair.
    # length(vector)/4 = float32 count = the vector dim. A Tier-0-dim row
    # that is not labeled tier-0 is a mislabeled Tier-1/Tier-0 leak.
    deleted = {}
    for table in ("pulse_prototypes", "pulse_capsules",
                  "pulse_goal", "pulse_goal_history"):
        try:
            cur = conn.execute(
                f"SELECT COUNT(*) FROM {table}"
                f" WHERE length(vector) / 4 = ?"
                f" AND COALESCE(backend, '') != ?",
                (_TIER0_DIM, str(_TIER0_BACKEND)))
            n = int(cur.fetchone()[0])
            if n:
                conn.execute(
                    f"DELETE FROM {table}"
                    f" WHERE length(vector) / 4 = ?"
                    f" AND COALESCE(backend, '') != ?",
                    (_TIER0_DIM, str(_TIER0_BACKEND)))
            deleted[table] = n
        except Exception:
            # Table absent (pre-schema) or locked: not this table's fault.
            deleted[table] = 0
    conn.commit()
    if close_own:
        conn.close()
    return {"deleted": deleted, "total": sum(deleted.values()),
            "backup": backup}


def persist_capsule(capsule: dict, cap: int) -> None:
    """Append one encoded activity capsule (vector + ts only — never the
    text payload fields) and prune per-tool rows past ``cap`` (newest
    kept, mirroring the engine's deque bound). No-op for vector-less
    capsules. Best effort: logs and never raises.
    """
    if not isinstance(capsule, dict) or capsule.get("vector") is None:
        return
    tool = str(capsule.get("tool_name") or "unknown")
    ts = float(capsule.get("ts") or time.time())
    blob = pack_vector(capsule["vector"])
    if blob is None:
        return
    # v8 vector-space provenance: the encoder identity attached by the
    # engine at capsule build time (None pre-v8 / never attached =
    # unknown space).
    backend = capsule.get("backend")
    model_version = capsule.get("model_version")
    # Honest per-row provenance (v9): a Tier-0-dim capsule vector must not
    # persist under a Tier-1 backend name.
    backend, model_version = _honest_row_label(
        capsule["vector"], backend, model_version)
    relevance_blob = pack_vector(capsule.get("relevance_vector"))
    try:
        conn = _database.connect()
        try:
            _ensure_schema(conn)
            conn.execute(
                "INSERT INTO pulse_capsules (tool_name, ts, vector,"
                " backend, model_version, relevance_vector)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (tool, ts, blob,
                 str(backend) if backend else None,
                 str(model_version) if model_version else None,
                 relevance_blob))
            conn.execute(
                "DELETE FROM pulse_capsules WHERE tool_name = ? AND id"
                " NOT IN (SELECT id FROM pulse_capsules WHERE tool_name = ?"
                " ORDER BY ts DESC, id DESC LIMIT ?)",
                (tool, tool, max(1, int(cap))))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.exception(
            "its-in-your-head: capsule persist failed for %s", tool)


def persist_goal_vector(vector, ts: float | None = None,
                       backend: str | None = None) -> None:
    """Persist the derived goal vector (singleton row, id = 1): the
    embedding of the last user prompt. The raw prompt is NEVER written.
    Best effort: logs and never raises.
    """
    blob = pack_vector(vector)
    if blob is None:
        return
    try:
        conn = _database.connect()
        try:
            _ensure_schema(conn)
            conn.execute(
                "INSERT OR REPLACE INTO pulse_goal"
                " (id, ts, vector, backend) VALUES (1, ?, ?, ?)",
                (float(ts) if ts is not None else time.time(), blob,
                 str(backend) if backend else None))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.exception("its-in-your-head: goal vector persist failed")


def persist_trajectory(objective, operations) -> None:
    """Persist the bounded global objective history + operation records.

    Derived vectors and bounded metadata ONLY: no raw prompt/reasoning/
    tool result is ever written. Fault-isolated; never raises.
    """
    try:
        conn = _database.connect()
        try:
            _ensure_schema(conn)
            conn.execute("DELETE FROM pulse_goal_history")
            versions = []
            for v in list(getattr(objective, "history", ()) or [])[-32:]:
                versions.append((int(v.version), float(v.ts),
                                 pack_vector(v.vector), None, v.label))
            if getattr(objective, "version", 0):
                versions.append((int(objective.version),
                                 float(getattr(objective, "ts", 0.0) or 0.0),
                                 pack_vector(objective.vector), None,
                                 getattr(objective, "label", None)))
            if versions:
                conn.executemany(
                    "INSERT OR REPLACE INTO pulse_goal_history"
                    " (version, ts, vector, backend, label)"
                    " VALUES (?, ?, ?, ?, ?)", versions)
            conn.execute("DELETE FROM pulse_operations")
            rows = []
            for rec in list(operations or [])[-32:]:
                d = rec if isinstance(rec, dict) else rec.to_dict()
                rows.append((
                    str(d.get("call_id") or ""),
                    str(d.get("tool") or "unknown"),
                    str(d.get("turn_id") or "") or None,
                    str(d.get("operation") or "")[:160],
                    pack_vector(d.get("vector")),
                    str(d.get("status") or "ok"),
                    float(d.get("ts") or 0.0),
                    d.get("ended_ts"),
                    d.get("objective_version"),
                    d.get("historical_assessment"),
                    d.get("result_assessment"),
                    d.get("current_assessment"),
                    d.get("historical_category") or d.get("category")
                    or "pending",
                    d.get("current_category") or d.get("category")
                    or "pending"))
            if rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO pulse_operations"
                    " (call_id, tool_name, turn_id, operation, vector,"
                    " status, ts, ended_ts, objective_version,"
                    " historical_assessment, result_assessment,"
                    " current_assessment, historical_category, category)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.exception("its-in-your-head: trajectory persist failed")


def load_trajectory_state() -> dict:
    """Load the bounded trajectory state (fault-isolated, never raises)."""
    empty = {"objective": None, "operations": []}
    try:
        conn = _database.connect()
        try:
            _ensure_schema(conn)
            versions = []
            for version, ts, blob, backend, label in conn.execute(
                    "SELECT version, ts, vector, backend, label"
                    " FROM pulse_goal_history ORDER BY version ASC"):
                vec = unpack_vector(blob)
                if vec is None:
                    continue
                versions.append({"version": int(version), "ts": float(ts),
                                 "vector": vec, "label": label})
            objective = None
            if versions:
                objective = dict(versions[-1])
                objective["history"] = versions[:-1][-32:]
            operations = []
            for row in conn.execute(
                    "SELECT call_id, tool_name, turn_id, operation, vector,"
                    " status, ts, ended_ts, objective_version,"
                    " historical_assessment, result_assessment,"
                    " current_assessment, historical_category, category"
                    " FROM pulse_operations ORDER BY ts ASC, id ASC"):
                operations.append({
                    "call_id": row[0], "tool": row[1], "turn_id": row[2],
                    "operation": row[3], "vector": unpack_vector(row[4]),
                    "status": row[5], "ts": float(row[6]),
                    "ended_ts": row[7], "objective_version": row[8],
                    "historical_assessment": row[9],
                    "result_assessment": row[10],
                    "current_assessment": row[11],
                    "historical_category": row[12],
                    "category": row[13], "current_category": row[13]})
            return {"objective": objective, "operations": operations}
        finally:
            conn.close()
    except Exception:
        logger.exception("its-in-your-head: trajectory load failed")
        return empty


def load_pulse_state() -> dict:
    """Legacy fault-isolated load (pre-v0.1.10 signature): returns the
    empty shape on any failure, never raises. New code uses
    :func:`load_pulse_state_checked` (success flag, retry-capable)."""
    state, _ok = load_pulse_state_checked()
    return state


_ADAPTATION_STATS_KEY = "adaptation_stats"


def record_adaptation_fire(rule_id, tool, ts=None) -> None:
    """Durable adaptation-injection counters (meta KV, fault-isolated).

    Written by the collector at pre_llm_call fire time (the injection
    log itself is in-memory and process-local — the dashboard child
    cannot read it). Read-modify-write on one meta key; a concurrent
    increment may be lost under contention (acceptable for counters).
    """
    try:
        import json as _json
        conn = _database.connect()
        try:
            _ensure_schema(conn)
            _migration.schema_bootstrap(conn)
            row = conn.execute(
                "SELECT value FROM meta WHERE key = ?",
                (_ADAPTATION_STATS_KEY,)).fetchone()
            stats = {}
            if row and row[0]:
                try:
                    stats = _json.loads(row[0]) or {}
                except Exception:
                    stats = {}
            rid = str(rule_id or "unknown")
            stats["total"] = int(stats.get("total") or 0) + 1
            by_rule = stats.get("by_rule") or {}
            by_rule[rid] = int(by_rule.get(rid) or 0) + 1
            stats["by_rule"] = by_rule
            stats["last"] = {"rule_id": rid,
                             "tool": str(tool or "unknown"),
                             "ts": float(ts if ts is not None else time.time())}
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (_ADAPTATION_STATS_KEY, _json.dumps(stats)))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.exception("its-in-your-head: adaptation fire persist failed")


def load_adaptation_stats() -> dict:
    """Durable adaptation counters (empty shape on any fault)."""
    empty = {"total": 0, "by_rule": {}, "last": None}
    try:
        import json as _json
        conn = _database.connect()
        try:
            _ensure_schema(conn)
            _migration.schema_bootstrap(conn)
            row = conn.execute(
                "SELECT value FROM meta WHERE key = ?",
                (_ADAPTATION_STATS_KEY,)).fetchone()
            if not row or not row[0]:
                return empty
            stats = _json.loads(row[0]) or {}
            return {"total": int(stats.get("total") or 0),
                    "by_rule": stats.get("by_rule") or {},
                    "last": stats.get("last")}
        finally:
            conn.close()
    except Exception:
        logger.exception("its-in-your-head: adaptation stats load failed")
        return empty


def load_pulse_state_checked() -> tuple[dict, bool]:
    """Load persisted PULSE state for hydration (profile-scoped DB).

    Returns ``(state, ok)``: ``state`` has the shape
    {"banks": {tool: {"good":[...], "friction":[...],
    "objective_friction":[...]}}, "banks_meta": {tool: {label:
    {"backend": str|None, "model_version": str|None}}},
    "capsules": {tool: [{"vector":..., "ts":..., "tool_name":...,
    "backend": str|None, "model_version": str|None}]},
    "goal_vector": [...|None], "goal_ts": float|None,
    "goal_backend": str|None} and ``ok`` tells whether the database
    read actually succeeded (v0.1.10: the legacy wrapper could not
    distinguish a failed read from an empty database — a failed load
    must leave the engine un-hydrated for a later retry, not mark it
    hydrated with nothing loaded). Derived vectors only — no raw text
    is read (none is stored). Fault-isolated: logs and returns the
    empty shape with ``ok=False`` on failure, never raises.
    """
    empty = {"banks": {}, "banks_meta": {}, "capsules": {},
             "goal_vector": None, "goal_ts": None, "goal_backend": None}
    try:
        conn = _database.connect()
        try:
            _migration.schema_bootstrap(conn)
            _ensure_schema(conn)  # additive-column guard (relevance_vector)
            banks: dict = {}
            banks_meta: dict = {}
            for tool, bank, blob, backend, model_version in conn.execute(
                    "SELECT tool_name, bank, vector, backend,"
                    " model_version FROM pulse_prototypes"
                    " ORDER BY tool_name, bank, id"):
                if bank not in _BANKS:
                    continue
                vec = unpack_vector(blob)
                if vec is None:
                    continue
                banks.setdefault(str(tool), {
                    "good": [], "friction": [],
                    "objective_friction": []})[bank].append(vec)
                # The writer delete+inserts a tool's whole bank under
                # one active encoder, so the LAST row's tags cover the
                # bank (newest rows carry the current space).
                banks_meta.setdefault(str(tool), {})[bank] = {
                    "backend": backend, "model_version": model_version}
            capsules: dict = {}
            for tool, ts, blob, backend, model_version, rel_blob in conn.execute(
                    "SELECT tool_name, ts, vector, backend,"
                    " model_version, relevance_vector FROM pulse_capsules"
                    " ORDER BY tool_name, ts, id"):
                vec = unpack_vector(blob)
                if vec is None:
                    continue
                capsules.setdefault(str(tool), []).append(
                    {"vector": vec, "ts": ts, "tool_name": str(tool),
                     "backend": backend, "model_version": model_version,
                     "relevance_vector": unpack_vector(rel_blob)})
            goal_vector = None
            goal_ts = None
            goal_backend = None
            row = conn.execute(
                "SELECT ts, vector, backend FROM pulse_goal WHERE id = 1"
            ).fetchone()
            if row is not None:
                goal_ts = row[0]
                goal_backend = row[2]
                goal_vector = unpack_vector(row[1])
            return {"banks": banks, "banks_meta": banks_meta,
                    "capsules": capsules, "goal_vector": goal_vector,
                    "goal_ts": goal_ts, "goal_backend": goal_backend,
                    }, True
        finally:
            conn.close()
    except Exception:
        logger.exception("its-in-your-head: pulse state load failed")
        return dict(empty), False
