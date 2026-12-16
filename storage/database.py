"""Single DB path resolver + lazy connection facade.

The connection opens on first use (first persisted event / first route
request), NEVER at register()/import time — doctor runs register() under a
temp HERMES_HOME and deletes it (WinError 145 on Windows). The DDL source
of truth is storage.migration.EVENTS_DDL; this module owns only path
resolution and the connection lifecycle. metrics.py and
dashboard/plugin_api.py both resolve/connect through here (P2 unification:
no per-module override state).
"""
import sqlite3
from pathlib import Path

PLUGIN_ID = "its-in-your-head"

_db_path_override = None  # test-only, see set_override()


def set_override(path) -> None:
    """TEST ONLY: point storage at a local file instead of plugin_db()."""
    global _db_path_override
    _db_path_override = path


def _pinned_data_root():
    """The pinned profile-home plugin-data root, or None (ambient).

    core/home_pin pins the data home from ctx.profile_name at
    register() time: gateway host CHILDREN lack HERMES_HOME (the owner
    profile is bound in the gateway via scope contextvars, which do not
    cross process boundaries), so ambient plugin_data_dir() in a child
    outside a serving task lands on the DEFAULT home — the 2026-12-16
    split-brain (capsules/fstate in the wrong DB, Tier-0 pin, dead
    friction lane). The pinned home is the deterministic answer for
    every process; None keeps the ambient chain intact when the ctx
    carries no profile_name (default profile, doctor temp home, tests).
    Never raises.
    """
    try:
        try:
            from .core import home_pin as _hp
        except ImportError:
            from core import home_pin as _hp
        home = _hp.pinned_home()
        if home is None:
            return None
        root = Path(home) / "plugin-data" / PLUGIN_ID
        root.mkdir(parents=True, exist_ok=True)
        return root
    except Exception:
        return None


def _pinned_db_path():
    root = _pinned_data_root()
    return root / "data.db" if root is not None else None


def resolve_path():
    """The file storage.connect() will open.

    The test override when set, else the pinned profile-home location
    when core/home_pin has a pin (deterministic in every process — see
    _pinned_data_root), else the plugin_db() ambient location
    (<hermes home>/plugin-data/its-in-your-head/data.db). Resolving the
    non-pinned location goes through plugin_data_dir (which creates the
    plugin-data dir, exactly as plugin_db() itself does on connect), so
    only call this at connect/request time, never at register time.
    """
    if _db_path_override is not None:
        return Path(_db_path_override)
    pinned = _pinned_db_path()
    if pinned is not None:
        return pinned
    from plugins.plugin_storage import plugin_data_dir
    return plugin_data_dir(PLUGIN_ID) / "data.db"


def _open_wal(path) -> sqlite3.Connection:
    """A fresh WAL connection to an explicit file path (pinned or
    test-override locations)."""
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # Bound WAL writer/checkpoint contention instead of failing
    # fast (the metrics worker writes the same file concurrently).
    conn.execute("PRAGMA busy_timeout=5000")
    # §8: physically overwrite deleted pages so an ordinary DELETE does
    # not leave the raw bytes recoverable from the free list.
    conn.execute("PRAGMA secure_delete=ON")
    return conn


def connect() -> sqlite3.Connection:
    """Open a fresh WAL connection. Callers close it (check_same_thread
    False handles arrive from plugin_db; our own connects are closed by
    the caller too)."""
    pinned = _pinned_db_path()
    if pinned is not None:
        return _open_wal(pinned)
    if _db_path_override is not None:
        return _open_wal(Path(_db_path_override))
    from plugins.plugin_storage import plugin_db
    conn = plugin_db(PLUGIN_ID)
    # §8: honor secure_delete on the host-managed connection too (best
    # effort — the host may open the file read-only).
    # busy_timeout bounds WAL writer/checkpoint contention (the
    # metrics worker persists into the same file concurrently).
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA secure_delete=ON")
    except Exception:
        pass
    return conn
