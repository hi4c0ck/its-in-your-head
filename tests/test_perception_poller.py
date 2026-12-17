"""PerceptionPoller: the host-child Tier-1 event feed (A-cutover).

The poller polls the gateway-persisted ``events`` table, reconstructs the
derived-only (C6) event dicts, feeds them to a LIVE engine's ``on_events``,
and advances a persisted high-water ``id`` cursor. It live-follows the owner
gate (inert when off) and never reprocesses rows. Deterministic + fast:
a real on-disk SQLite DB, a fake engine, all timing-free.
"""
from __future__ import annotations

import json
import sqlite3

from perception import poller as _poller
from perception.poller import PerceptionPoller


# -- fakes ------------------------------------------------------------------

class _FakeEngine:
    def __init__(self, gate: bool = True) -> None:
        self._gate = gate
        self.feeds: list = []

    def owner_gate_live(self) -> bool:
        return self._gate

    def on_events(self, batch: list) -> None:
        self.feeds.append(batch)


def _make_db(tmp_path, name="data.db"):
    path = tmp_path / name
    cols = ", ".join(
        f"{c} " + ("REAL" if c in ("ts", "api_duration", "duration_ms")
                   else "INTEGER" if c in (
                       "prompt_tokens", "completion_tokens", "total_tokens",
                       "status_code", "retry_count", "retryable", "user_chars",
                       "result_chars", "finished", "reasoning_chars",
                       "reasoning_deltas", "final_chars")
                   else "BLOB" if c == "sketch" else "TEXT")
        for c in _poller._EVENT_COLS
    )
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.execute(
        "CREATE TABLE events (id INTEGER PRIMARY KEY, " + cols + ")")
    conn.execute(
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    conn.close()
    return lambda: sqlite3.connect(str(path), check_same_thread=False)


def _insert_event(connect, *, etype="tool_start", tool="write_file",
                  operation="write_file{path:str}", sketch=None, **extra):
    cols = ["id"]  # autoincrement; insert explicit column list
    conn = connect()
    try:
        vals = {
            "ts": 1000.0, "type": etype, "session_id": "s1",
            "turn_id": "t1", "api_request_id": "a1", "model": "m",
            "provider": "p", "api_duration": 1.0, "finish_reason": "stop",
            "prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3,
            "status_code": 200, "retry_count": 0, "retryable": 0,
            "error_type": None, "error_message": None, "user_chars": 10,
            "user_message": None, "sketch": sketch, "tool_name": tool,
            "task_id": "task1", "tool_call_id": "call1",
            "operation": operation, "duration_ms": 5.0,
            "result_type": "ok", "result_chars": 7, "status": "ok",
            "finished": 1, "reasoning_chars": None,
            "reasoning_deltas": None, "final_chars": None,
        }
        vals.update(extra)
        present = [c for c in _poller._EVENT_COLS if c in vals]
        col_sql = ", ".join(present)
        ph = ", ".join(":" + c for c in present)
        cur = conn.execute(
            f"INSERT INTO events ({col_sql}) VALUES ({ph})",
            {k: vals[k] for k in present})
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


# -- behaviour --------------------------------------------------------------

def test_poller_inert_when_gate_off(tmp_path):
    connect = _make_db(tmp_path)
    _insert_event(connect)
    eng = _FakeEngine(gate=False)
    p = _poller.PerceptionPoller(eng, connect, poll_interval_s=0.01)
    assert p.poll_once() == 0
    assert eng.feeds == [], "gate off -> on_events never called"
    assert p.cursor is None, "no cursor is bootstrapped while inert"


def test_poller_feeds_events_when_gate_on(tmp_path):
    connect = _make_db(tmp_path)
    _insert_event(connect, operation="opX")  # id 1: prior history
    eng = _FakeEngine(gate=True)
    p = _poller.PerceptionPoller(eng, connect, poll_interval_s=0.01,
                                 batch_max=10)
    p.poll_once()  # bootstrap cursor -> 1; no new rows yet
    _insert_event(connect, operation="opY")  # id 2: new
    n = p.poll_once()
    assert n == 1
    assert len(eng.feeds) == 1 and len(eng.feeds[0]) == 1
    ev = eng.feeds[0][0]
    assert ev["type"] == "tool_start"
    assert ev["operation"] == "opY", "the persisted descriptor round-trips"
    assert p.cursor == 2, "cursor advanced to the max processed id"
    # Cursor is persisted to meta.
    c = connect()
    row = c.execute(
        "SELECT value FROM meta WHERE key='pulse_poll_cursor'").fetchone()
    c.close()
    assert json.loads(row[0])["rowid"] == 2


def test_poller_bootstrap_skips_prior_history(tmp_path):
    connect = _make_db(tmp_path)
    # Two rows exist BEFORE the poller runs (already computed by the gateway).
    _insert_event(connect)
    _insert_event(connect)
    eng = _FakeEngine(gate=True)
    p = _poller.PerceptionPoller(eng, connect, poll_interval_s=0.01)
    n = p.poll_once()  # bootstrap -> start at max id (2), nothing new
    assert n == 0, "no reprocessing of already-computed history"
    assert p.cursor == 2
    # A new row now lands after the bootstrap point -> it is fed.
    _insert_event(connect)
    assert p.poll_once() == 1


def test_poller_resumes_from_saved_cursor(tmp_path):
    connect = _make_db(tmp_path)
    for _ in range(4):
        _insert_event(connect)
    eng = _FakeEngine(gate=True)
    p = _poller.PerceptionPoller(eng, connect, poll_interval_s=0.01)
    p.poll_once()  # cursor -> 4
    _insert_event(connect)
    _insert_event(connect)  # ids 5, 6
    assert p.poll_once() == 2, "only rows after the saved cursor are fed"
    assert p.cursor == 6


def test_poller_batch_max_bounds_a_pass(tmp_path):
    connect = _make_db(tmp_path)
    for _ in range(3):
        _insert_event(connect)  # ids 1,2,3: prior history
    eng = _FakeEngine(gate=True)
    p = _poller.PerceptionPoller(eng, connect, poll_interval_s=0.01,
                                 batch_max=2)
    p.poll_once()  # bootstrap cursor -> 3
    for _ in range(3):
        _insert_event(connect)  # ids 4,5,6: new
    assert p.poll_once() == 2  # ids 4,5
    assert p.cursor == 5
    assert p.poll_once() == 1  # id 6
    assert p.poll_once() == 0  # caught up


def test_poller_reconstructs_reasoning_row(tmp_path):
    connect = _make_db(tmp_path)
    _insert_event(connect)  # id 1: history
    eng = _FakeEngine(gate=True)
    p = _poller.PerceptionPoller(eng, connect, poll_interval_s=0.01)
    p.poll_once()  # bootstrap cursor -> 1
    _insert_event(connect, etype="reasoning_seg", tool=None, operation=None,
                  reasoning_chars=42, reasoning_deltas=3, sketch=None)
    n = p.poll_once()
    assert n == 1
    ev = eng.feeds[0][0]
    assert ev["type"] == "reasoning_seg"
    assert ev["reasoning_chars"] == 42
    assert ev["reasoning_deltas"] == 3
    assert ev["sketch"] is None, "reasoning rows carry no sketch (D4)"
