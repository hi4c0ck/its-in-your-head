"""Host-child Tier-1 perception poller (A-cutover live engine).

The shared multiplex gateway PERSISTs agent events to the profile DB's
``events`` table (its in-process hooks fire on real tool calls). The stable
isolated host child does NOT receive those hooks, so when it owns the ONNX
worker (the owner gate is on) it becomes the Tier-1 perception computer:

    gateway  : persist events (PERSIST-only, no on_events)
    host child: poll ``events`` for rows after a persisted high-water id,
                reconstruct the derived-only (C6) event dicts, feed them to
                ``engine.on_events`` (Tier-1 via its owned ONNX worker), and
                advance the cursor.

Each row is computed exactly once: while the gate is on the gateway skips
``on_events`` (see :func:`metrics._worker_main`), so the host child is the
sole Tier-1 computer. The cursor is a persisted ``meta`` high-water id, so a
restart resumes without reprocessing. ``start()`` bootstraps the cursor to the
current max ``id`` (process-only-new-events; already-computed history is left
to the persisted pulse/patterns state), and never raises out of the loop — a
poll fault degrades to the next poll.

Off by default: this is only started by the host-child register path when the
live owner gate is armed; it is inert otherwise.
"""

from __future__ import annotations

import json
import logging
import threading
import traceback
from typing import Callable, Optional

logger = logging.getLogger("its-in-your-head.perception.poller")

# The persisted events columns, in the exact order a poll SELECT returns them
# (excluding the leading ``id``). A reconstructed event dict is a straight
# column->same-name-key map: ``on_events`` reads only derived fields that are
# all persisted here (C6), so nothing is lost. ``operation`` is the
# gateway-derived canonical tool descriptor (key/type tags only — no raw arg
# values), now persisted so the host child reconstructs the exact descriptor
# the gateway's in-memory on_events used.
_EVENT_COLS = [
    "ts", "type", "session_id", "turn_id", "api_request_id", "model",
    "provider", "api_duration", "finish_reason", "prompt_tokens",
    "completion_tokens", "total_tokens", "status_code", "retry_count",
    "retryable", "error_type", "error_message", "user_chars", "user_message",
    "sketch", "tool_name", "task_id", "tool_call_id", "operation",
    "duration_ms", "result_type", "result_chars", "status", "finished",
    "reasoning_chars", "reasoning_deltas", "final_chars",
]

_POLL_SQL = (
    "SELECT id, " + ", ".join(_EVENT_COLS)
    + " FROM events WHERE id > ? ORDER BY id ASC LIMIT ?"
)


class PerceptionPoller:
    """Poll the ``events`` table and feed new rows to ``engine.on_events``.

    Parameters
    ----------
    engine:
        A LIVE engine (not the dashboard D3 fallback) whose ``on_events``
        runs Tier-1 perception. Must be the process's owned engine.
    db_connect:
        Zero-arg callable returning a connected profile-DB handle (WAL). The
        host child passes ``storage.database.connect``; tests inject a
        lambda. The poller opens a fresh connection per poll and closes it,
        so a long-lived loop never holds a connection across sleeps.
    """

    def __init__(
        self,
        engine,
        db_connect: Callable,
        *,
        poll_interval_s: float = 5.0,
        batch_max: int = 64,
        cursor_key: str = "pulse_poll_cursor",
    ) -> None:
        self._engine = engine
        self._db_connect = db_connect
        self._poll_interval = max(0.1, float(poll_interval_s))
        self._batch_max = max(1, int(batch_max))
        self._cursor_key = cursor_key
        self._cursor: Optional[int] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._polls = 0
        self._rows_fed = 0
        self._last_fault: Optional[str] = None

    # -- cursor ----------------------------------------------------------
    def _read_cursor(self) -> Optional[int]:
        conn = self._db_connect()
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = ?", (self._cursor_key,)
            ).fetchone()
        finally:
            conn.close()
        if row and row[0]:
            try:
                return int(json.loads(row[0]).get("rowid", 0))
            except Exception:
                return None
        return None

    def _write_cursor(self, rowid: int) -> None:
        conn = self._db_connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (self._cursor_key, json.dumps({"rowid": rowid})),
            )
            conn.commit()
        finally:
            conn.close()

    def _bootstrap_cursor(self) -> int:
        """First start: resume from the persisted cursor, else from the
        current max event id (process-only-new-events; already-computed
        history is carried by the persisted pulse/patterns state)."""
        saved = self._read_cursor()
        if saved is not None:
            self._cursor = saved
            return saved
        conn = self._db_connect()
        try:
            row = conn.execute(
                "SELECT MAX(id) FROM events"
            ).fetchone()
        finally:
            conn.close()
        hi = int(row[0]) if row and row[0] is not None else 0
        self._cursor = hi
        self._write_cursor(hi)
        return hi

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        # I/O-free (the lazy-DB rule): register() runs under a temp HERMES_HOME
        # the doctor deletes, so the thread must not open the DB here. Cursor
        # bootstrap + the first poll are deferred to the first loop tick.
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="iyyh-perception-poller", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    # -- poll -----------------------------------------------------------
    def poll_once(self) -> int:
        """One poll pass (also callable directly for tests / a first tick).

        Returns the number of rows fed to ``on_events``. Live-follows the
        owner gate: this host child computes Tier-1 ONLY while it owns the
        ONNX worker (gate ON). Gate OFF -> the gateway is the computer, so we
        stay fully inert (no cursor bootstrap/advance, no double-compute).
        The gate read is TTL-cached in the settings provider, so it stays
        cheap even when off.
        """
        try:
            gate_on = self._engine.owner_gate_live()
        except Exception:
            gate_on = False
        if not gate_on:
            return 0
        if self._cursor is None:
            self._bootstrap_cursor()
        conn = self._db_connect()
        try:
            rows = conn.execute(
                _POLL_SQL, (self._cursor, self._batch_max)
            ).fetchall()
            if not rows:
                return 0
            batch = [self._row_to_event(r) for r in rows]
            self._engine.on_events(batch)
            self._cursor = rows[-1][0]
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (self._cursor_key, json.dumps({"rowid": self._cursor})),
            )
            conn.commit()
            self._polls += 1
            self._rows_fed += len(batch)
            return len(batch)
        finally:
            conn.close()

    def _row_to_event(self, row) -> dict:
        # row = (id, <_EVENT_COLS...>); map each column to the same-named
        # event-dict key on_events reads. Values keep their stored types
        # (sketch BLOB stays bytes; None stays None).
        return {col: value for col, value in zip(_EVENT_COLS, row[1:])}

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception:
                # A poll fault must never kill the perception loop; degrade
                # to the next poll. Cursor is unchanged, so nothing is lost.
                self._last_fault = traceback.format_exc(limit=2)
                logger.warning(
                    "its-in-your-head: perception poll fault; degrading to next poll"
                )
            self._stop.wait(self._poll_interval)

    # -- introspection ---------------------------------------------------
    @property
    def polls(self) -> int:
        return self._polls

    @property
    def rows_fed(self) -> int:
        return self._rows_fed

    @property
    def cursor(self) -> Optional[int]:
        return self._cursor

    @property
    def last_fault(self) -> Optional[str]:
        return self._last_fault
