"""Fresh-start migration to the MiniLM + shared-daemon light scenario.

Cleans a profile's pulse state so the plugin works out-of-the-box on the new
scheme, and pins the authoritative MiniLM defaults into the profile DB:

  * Wipes the legacy pulse reference + evidence state (the Tier-0 "wall of
    ones / dups / zero vectors" that made the echo-free good/friction
    channels read as noise). The ONNX model dir is NOT touched — it is the
    shared asset, not legacy data.
  * Sets ``perception.encoder = tier-1-onnx`` and
    ``perception.onnx_shared_daemon = true`` in the profile DB's
    ``meta.plugin_settings`` document (the authoritative source of truth),
    so this profile is out-of-the-box on MiniLM + the shared daemon.

Raw ``events`` are kept (the agent-event log; Tier-1 message recovery and
capsule re-derivation depend on it). This is DESTRUCTIVE for the wiped
pulse tables — a DB backup is written next to the target on --apply, and the
run is a no-op (counts + settings only) without --apply.

Idempotent and per-profile: run once per profile DB you want on the new
scheme. New profiles need no run — the code DEFAULTS already ship
MiniLM + shared-daemon (core/settings.py).

Usage:
  python tools/fresh_start_minilm.py                 # dry run (active profile)
  python tools/fresh_start_minilm.py --profile nmark  # target a profile
  python tools/fresh_start_minilm.py --apply          # back up + wipe + pin
  python tools/fresh_start_minilm.py --db <path>      # explicit DB path
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_ID = "its-in-your-head"
ACTIVE_PROFILE = "plugin-studio"
# The pulse state tables the fresh start resets (only those present are wiped).
PULSE_TABLES = (
    "pulse_prototypes",
    "pulse_capsules",
    "pulse_operations",
    "pulse_goal",
    "pulse_goal_history",
    "pulse_tools",
)
# Authoritative MiniLM + shared-daemon pin written into meta.plugin_settings.
SETTINGS_PIN = {
    "perception.encoder": "tier-1-onnx",
    "perception.onnx_shared_daemon": True,
}


def resolve_db(profile: str, explicit: Path | None) -> Path:
    if explicit is not None:
        return Path(explicit)
    try:
        from hermes_constants import get_default_hermes_root
        root = get_default_hermes_root()
    except Exception:
        root = Path.home() / "AppData" / "Local" / "hermes"
    return (root / "profiles" / profile / "plugin-data" / PLUGIN_ID / "data.db")


def _present_tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true",
                    help="back up + wipe + pin (without this: dry run)")
    ap.add_argument("--profile", default=ACTIVE_PROFILE,
                    help=f"profile name (default {ACTIVE_PROFILE})")
    ap.add_argument("--db", type=Path, default=None,
                    help="explicit DB path (overrides --profile)")
    args = ap.parse_args()

    db = resolve_db(args.profile, args.db)
    if not db.exists():
        raise SystemExit(f"DB not found: {db}")

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    present = _present_tables(conn)
    wipe = [t for t in PULSE_TABLES if t in present]
    counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in wipe}
    # The current authoritative settings doc (to report the before/after).
    meta = "meta" in present
    cur_doc: dict = {}
    if meta:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='plugin_settings'"
        ).fetchone()
        if row and row[0]:
            try:
                cur_doc = json.loads(row[0])
            except Exception:
                cur_doc = {}
    conn.close()

    print(f"target DB      : {db} (profile: {args.profile})")
    print("would WIPE     :")
    for t in wipe:
        print(f"  {t:20s} rows={counts[t]}")
    print("would PIN      :")
    for k, v in SETTINGS_PIN.items():
        before = cur_doc.get(k, "<unset>")
        print(f"  {k:32s} {before!s:14s} -> {v!r}")
    if not wipe:
        print("  (no pulse tables present — nothing to wipe)")
    if not args.apply:
        print("DRY RUN — no writes. Pass --apply to back up + wipe + pin.")
        return

    backup = db.with_suffix(".db.pre-fresh-start")
    shutil.copy2(db, backup)
    print(f"backup: {backup}")

    conn = sqlite3.connect(db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for t in wipe:
            conn.execute(f"DELETE FROM {t}")
        # Pin the authoritative MiniLM + daemon settings (merge, don't clobber
        # the rest of the user document).
        try:
            from storage import userstore
        except ImportError:  # flat layout
            import userstore  # type: ignore[no-redef]
        if not userstore.save(conn, SETTINGS_PIN):
            raise SystemExit("settings pin FAILED — DB left as-is (no wipe)")
        conn.commit()
    except Exception:
        conn.rollback()
        conn.close()
        raise
    finally:
        conn.close()
    print(f"wiped {len(wipe)} pulse table(s); pinned "
          f"{list(SETTINGS_PIN)} -> fresh MiniLM + shared-daemon start")


if __name__ == "__main__":
    main()
