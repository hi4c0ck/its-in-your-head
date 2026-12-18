"""Lane C (2026-12-14): LLM-response rupture is the primary friction
source; the phrase dictionary (feedback.py) is fallback only. Plus G1:
str tool results must surface failure markers as status=error.
"""
import sqlite3
import time

import pytest

import metrics
from pulse import rupture


@pytest.fixture(autouse=True)
def _no_live_daemon(monkeypatch):
    """Deterministic encode in tests: the Tier-1 shared-daemon path is treated
    as unavailable, so OnnxMiniLMBackend falls back to the Tier-0 sketch --
    the assumption these tests were written under (2026-12-18: they passed
    while a protocol bug made every Tier-1 embed 'fail'; after the fix a
    LIVE daemon on the dev machine would leak real Tier-1 vectors into
    rupture expectations and break them). CI has no daemon; this makes the
    dev machine behave like CI."""
    import perception.worker_client as wc

    class _NoDaemon:
        def embed(self, texts):
            return wc.EmbedResult(ok=False, failure=wc.Tier1Failure(
                "test", "daemon disabled in tests"))

        def ping(self):
            return wc.EmbedResult(ok=False, failure=wc.Tier1Failure(
                "test", "daemon disabled in tests"))

    monkeypatch.setattr(wc, "OnnxDaemonClient", _NoDaemon)
    monkeypatch.setattr(wc, "_shared_daemon", None)


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    db = tmp_path / "rupture.db"
    metrics.set_db_path(db)
    import engine
    monkeypatch.setattr(engine, "_engine", None)
    yield db
    try:
        metrics.stop_worker()
    except Exception:
        pass


def _turn(text, turn_id, ts):
    return {"type": "turn", "ts": ts, "session_id": "s1",
            "turn_id": turn_id, "user_message": text,
            "user_chars": len(text)}


def _tool_end(tool, turn_id, ts):
    return {"type": "tool_end", "ts": ts, "tool_name": tool,
            "status": "ok", "duration_ms": 12, "session_id": "s1",
            "turn_id": turn_id}


def _reasoning(text, turn_id, ts):
    return {"type": "reasoning_seg", "ts": ts, "session_id": "s1",
            "turn_id": turn_id, "reasoning_text": text}


# -- detector units ---------------------------------------------------------- #

def test_marker_en_and_ru():
    assert rupture.detect_marker("You're right, let me fix that.")
    assert rupture.detect_marker("Ты прав, моя ошибка, исправлю.")
    assert rupture.detect_marker("Понял проблему, переделаю подход.")


def test_marker_negative():
    assert not rupture.detect_marker("Let me look at the relevant code.")
    assert not rupture.detect_marker("Продолжаю исследование кода.")
    assert not rupture.detect_marker("")


def test_evaluate_marker_without_backend():
    verdict = rupture.evaluate("My mistake, let me correct it.", None)
    assert verdict["marker"] is True
    assert verdict["rupture"] is True
    assert verdict["anchor"] is None


# -- engine flow -------------------------------------------------------------- #

def test_rupture_credits_previous_turn_tools(_tmp_db, monkeypatch):
    import engine
    eng = engine.Engine()
    # No dictionaries (2026-12-14): the watch arms on the upset-anchor
    # score only — stub it open (anchor quality is upset-suite scope;
    # with the real multilingual encoder the RU text scores near the
    # English anger anchors by construction).
    monkeypatch.setattr(eng.upset, "score_reasoning", lambda *a, **k: 0.8)
    t = time.time()
    eng.on_events([
        _turn("Fix the parser please", "t1", t),
        _tool_end("terminal", "t1", t + 0.1),
        _turn("это всё сломано, переделай", "t2", t + 1.0),
        _reasoning("The user is right, my mistake. Let me fix it.",
                   "t2", t + 1.1),
    ])
    bank = eng.protos.bank("terminal")
    assert len(bank["friction"]) >= 1
    conn = sqlite3.connect(str(_tmp_db))
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM pulse_prototypes"
            " WHERE tool_name='terminal' AND bank='friction'").fetchone()[0]
    finally:
        conn.close()
    assert n >= 1


def test_no_rupture_no_credit(_tmp_db):
    import engine
    eng = engine.Engine()
    t = time.time()
    eng.on_events([
        _turn("Fix the parser please", "t1", t),
        _tool_end("terminal", "t1", t + 0.1),
        _turn("это всё сломано, переделай", "t2", t + 1.0),
        _reasoning("Let me continue investigating the parser code.",
                   "t2", t + 1.1),
    ])
    bank = eng.protos.bank("terminal")
    assert bank["friction"] == []


def test_calm_turn_does_not_arm_watch(_tmp_db):
    import engine
    eng = engine.Engine()
    t = time.time()
    eng.on_events([
        _turn("Fix the parser please", "t1", t),
        _tool_end("terminal", "t1", t + 0.1),
        _turn("and then run the tests too", "t2", t + 1.0),
        _reasoning("You're right, let me fix the test run.", "t2", t + 1.1),
    ])
    # The t2 message is not unpleasant, so no watch was armed and the
    # rupture-flavoured reasoning credits nothing.
    assert eng.protos.bank("terminal")["friction"] == []


# -- G1: str-result error markers -------------------------------------------- #

def test_collector_str_error_markers(monkeypatch):
    from core import collector
    captured = []
    monkeypatch.setattr(metrics, "enqueue", captured.append)

    def status_of(result):
        captured.clear()
        collector._on_post_tool_call(tool_name="terminal", result=result)
        assert captured, "tool_end event must be enqueued"
        return captured[-1].get("status")

    assert status_of('{"output": "boom", "exit_code": 1}') == "error"
    assert status_of('{"success": false, "error": "nope"}') == "error"
    assert status_of('{"output": "fine", "exit_code": 0}') == "ok"
    assert status_of('{"success": true}') == "ok"
    assert status_of("plain text output") == "ok"
