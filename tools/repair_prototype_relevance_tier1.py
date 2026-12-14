"""Repair Tier-1 prototype vectors to the PROMPT text domain (dry-run default).

v1 repair wrongly used `events.sketch`, which is a 256-d Tier-0 vector,
for 384-d Tier-1 prototype rows. This version encodes the ORIGINAL USER
MESSAGE (recovered transiently from the profile state.db by timestamp)
with the active Tier-1 backend and stores ONLY the derived vector.

No schema change, no new raw-text persistence, no fabrication: rows with no
recoverable message or a vector-dim mismatch are skipped.
"""
from __future__ import annotations
import argparse
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from hermes_constants import get_default_hermes_root  # noqa: E402

PLUGIN_ID = "its-in-your-head"
BACKEND_NAME = "tier-1-onnx"

SQL = """
SELECT pr.id, pr.tool_name, pr.bank, length(pr.vector),
       (SELECT ev.ts FROM events ev
        WHERE ev.type='turn' AND ev.ts <= ca.ts AND ev.sketch IS NOT NULL
        ORDER BY ev.ts DESC LIMIT 1) AS turn_ts
FROM pulse_prototypes pr
JOIN pulse_capsules ca ON ca.vector = pr.vector
WHERE pr.backend = ?
"""


def nearest_message(state_db: Path, ts: float) -> str | None:
    c = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True)
    try:
        row = c.execute(
            "SELECT content, timestamp FROM messages "
            "WHERE role='user' AND content IS NOT NULL "
            "AND timestamp BETWEEN ? AND ? "
            "ORDER BY ABS(timestamp - ?) LIMIT 1",
            (ts - 300, ts + 300, ts)).fetchone()
        return row[0] if row else None
    finally:
        c.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--db", type=Path, default=None)
    args = ap.parse_args()

    root = get_default_hermes_root()
    db = args.db or (root / "profiles" / "plugin-studio" / "plugin-data"
                     / PLUGIN_ID / "data.db")
    state_db = root / "profiles" / "plugin-studio" / "state.db"
    db = Path(db)
    if not db.exists() or not state_db.exists():
        raise SystemExit("DB not found")

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    seen: set[int] = set()
    candidates = []
    for pid, tool, bank, dim, ts in conn.execute(SQL, (BACKEND_NAME,)):
        if pid in seen or ts is None or dim != 1536:
            continue  # only real 384-d Tier-1 rows
        seen.add(pid)
        text = nearest_message(state_db, float(ts))
        if text:
            candidates.append((pid, tool, bank, text))
    conn.close()

    print(f"Tier-1 candidates with recoverable message: {len(candidates)}")
    print("(text is used only in memory; never printed or persisted)")

    if not args.apply:
        print("DRY RUN — no writes. Pass --apply to encode + rewrite.")
        return

    from perception import encoder as _enc
    backend = _enc.create_backend(None, BACKEND_NAME)
    vecs = backend.encode([c[3] for c in candidates])
    if len(vecs) != len(candidates):
        raise SystemExit("encoder returned wrong vector count")

    rows = []
    for (pid, tool, bank, _text), vec in zip(candidates, vecs):
        if len(vec) != 384:
            print(f"skip id={pid}: encoder dim {len(vec)} != 384")
            continue
        rows.append((pid, list(vec)))

    backup = db.with_suffix(".db.pre-tier1-relevance-repair")
    shutil.copy2(db, backup)
    print(f"backup: {backup}")
    conn = sqlite3.connect(db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for pid, vec in rows:
            blob = sqlite3.Binary(
                __import__("struct").pack("<384f", *vec))
            conn.execute("UPDATE pulse_prototypes SET vector=? WHERE id=?",
                         (blob, pid))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    print(f"rewrote {len(rows)} Tier-1 prototype vectors from prompt text")


if __name__ == "__main__":
    main()
