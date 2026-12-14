"""One-time derived-vector repair for adaptation relevance (dry-run by default).

Problem: prototype banks stored CAPSULE-operation vectors ("tool run ok fast")
while the rule engine scores them against PROMPT vectors ("what the user
asked"). Different text domains => cosine ~0 => adaptation never fires.

This repair rewrites ONLY prototype rows whose vector exactly matches a
persisted capsule and for which a per-turn prompt sketch (derived vector, no
raw text) is available. The sketch is already stored in `events.sketch`.
Nothing is invented, no schema changes, raw prompts remain unstored.

Usage:
  python tools/repair_prototype_relevance.py            # dry run
  python tools/repair_prototype_relevance.py --apply    # backup + rewrite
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
ACTIVE_BACKEND = "tier-1-onnx"

SQL = """
SELECT pr.id, pr.tool_name, pr.bank, pr.backend,
       (SELECT ev.sketch FROM events ev
        WHERE ev.type='turn' AND ev.ts <= ca.ts
          AND ev.sketch IS NOT NULL
        ORDER BY ev.ts DESC LIMIT 1) AS prompt_sketch
FROM pulse_prototypes pr
JOIN pulse_capsules ca ON ca.vector = pr.vector
WHERE pr.backend = ?
"""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--db", type=Path, default=None)
    args = ap.parse_args()

    db = args.db or (get_default_hermes_root() / "profiles" / "plugin-studio"
                     / "plugin-data" / PLUGIN_ID / "data.db")
    db = Path(db)
    if not db.exists():
        raise SystemExit(f"DB not found: {db}")

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    seen: set[int] = set()
    repairs = []
    for pid, tool, bank, backend, sketch in conn.execute(SQL, (ACTIVE_BACKEND,)):
        if pid in seen or sketch is None:
            continue
        seen.add(pid)
        repairs.append((pid, tool, bank, sketch))
    conn.close()

    print(f"repairable prototypes: {len(repairs)}")
    for pid, tool, bank, _ in repairs:
        print(f"  id={pid} tool={tool} bank={bank}")
    if not args.apply:
        print("DRY RUN — no writes. Pass --apply to back up and rewrite.")
        return

    backup = db.with_suffix(".db.pre-relevance-repair")
    shutil.copy2(db, backup)
    print(f"backup: {backup}")
    conn = sqlite3.connect(db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for pid, _tool, _bank, sketch in repairs:
            conn.execute("UPDATE pulse_prototypes SET vector=? WHERE id=?",
                         (sketch, pid))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    print(f"rewrote {len(repairs)} prototype vectors from stored prompt sketches")


if __name__ == "__main__":
    main()
