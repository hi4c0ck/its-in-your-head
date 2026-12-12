"""Separate-process fixture: the AGENT half (PULSE bridge test).

Feeds the engine a synthetic tool/user sequence and lets it persist the
bounded PULSE state to the profile DB at argv[1] — the way the metrics
worker does (off the hot path). The dashboard half
(pulse_dashboard_process.py) then reads the same DB in its own fresh
process, with no in-process engine.
"""
import sys
import time


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("usage: pulse_agent_process.py <db-path>")
    from storage import database
    database.set_override(sys.argv[1])

    # P1.5: honor the test-harness data root (conftest sets IYH_TEST_DATA_DIR;
    # a live Hermes install leaves it unset, so this is a no-op there).
    import os
    import perception.anchors as _anchors
    _env_root = os.environ.get("IYH_TEST_DATA_DIR")
    if _env_root:
        _anchors.set_data_dir_override(_env_root)

    import engine

    eng = engine.get_engine()
    now = time.time()
    # Production order: user turn first (populates the prompt cache the
    # relevance path reads), then tool calls, then feedback association.
    eng.on_events([
        {"type": "user_turn", "ts": now,
         "user_message": "please fix the flaky pulse bridge test"},
    ])
    eng.on_events([
        {"type": "tool_start", "tool_name": "terminal", "ts": now},
        {"type": "tool_start", "tool_name": "read_file", "ts": now},
    ])
    eng.on_events([
        # The error end is objective friction (never user friction).
        {"type": "tool_end", "tool_name": "terminal", "status": "error",
         "duration_ms": 40, "ts": now + 0.1},
        {"type": "tool_end", "tool_name": "read_file", "status": "ok",
         "duration_ms": 10, "ts": now + 0.2},
    ])
    # Hot-path feedback (the collector's association API): shares the
    # preceding turn's prompt vector across the turn's tools and marks
    # the bank dirty — no file I/O here; the next worker pass persists it.
    from core import collector
    collector._apply_explicit_feedback("great job")
    eng.on_events([])  # worker pass: dirty banks + goal vector persist
    print("agent done")


if __name__ == "__main__":
    main()
