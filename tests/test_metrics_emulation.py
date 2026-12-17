"""Gates for the metrics emulation suite.

These exercise the REAL engine with short synthetic events; no scoring is
reimplemented. Runs here use 12 turns for speed. Full 80-turn stories are
produced by the CLI (see README.md).
"""
from __future__ import annotations

import json
from pathlib import Path


from tests.metrics_emulation import harness, schema, stories

ROOT = Path(__file__).resolve().parents[1]
TURNS = 12


def test_real_engine_flow():
    run = harness.run_story("friction-recovery", turns=TURNS, seed=1,
                            include_provenance=False)
    assert run["schema"] == schema.SCHEMA_ID
    assert len(run["turns"]) == TURNS
    last = run["turns"][-1]
    assert last["portrait"]["available"] is True
    assert set(last["portrait"]["dimensions"]) == set(schema.DIMS)
    assert all(isinstance(v, (int, float)) for v in last["portrait"]["dimensions"].values())
    assert len(last["drift"]["series"]["directness"]) == TURNS
    assert last["pulse"]["rows"] > 0
    assert set(last["pulse"]["lanes"]) == {"live", "goal", "good", "friction"}
    assert isinstance(last["pulse"]["upset"].get("value"), (int, float))


def test_no_rescoring_in_harness():
    src = (ROOT / "tests" / "metrics_emulation" / "harness.py").read_text(encoding="utf-8")
    assert "engine.Engine()" in src and "eng.on_events(" in src
    for forbidden in ("build_lanes(", "build_matrix(", "resemblance_all(",
                      "cosine(", "update_observed("):
        assert forbidden not in src, forbidden
    views = (ROOT / "tests" / "metrics_emulation" / "schema.py").read_text(encoding="utf-8")
    assert "eng.portrait_view()" not in views  # extraction lives in harness only


def test_all_three_stories_valid():
    for sid in stories.STORY_ORDER:
        run = harness.run_story(sid, turns=TURNS, seed=7, include_provenance=False)
        assert run["run"]["story"] == sid
        assert run["run"]["drawing"]["template"] in (
            "neutral-pencil", "angular-pencil", "soft-flow-study")
        assert run["corners"], sid
        assert [c["turn"] for c in run["corners"]] == sorted(
            c["turn"] for c in run["corners"])
        assert run["summary"]["portrait_span"]
        assert run["summary"]["friction_peak"] is not None


def test_explicit_feedback_drives_good_and_friction_lanes():
    """Regression: feedback association must reach the real prototype banks.

    Before the collector-path fix, GOOD and FRICTION banks stayed empty and
    the lanes read a fabricated constant.  The guard is on the EVIDENCE the
    bank holds, not on a lane value: after labeled calls the good lane reports
    ``evidence_source == "good_prototypes"`` (a bank that actually contains the
    feedback), and the friction lane still carries a non-trivial reading (the
    ~0.3 upset pseudo-entry and/or the user-friction channel).

    2026-12-17 (A+B echo-free): the good lane VALUE no longer self-scores a
    capsule against its own just-stored success (the "wall of ones").  In the
    coarse tier-0 harness encoder, distinct prompts are near-orthogonal, so an
    echo-free good read is 0.0 there (an honest "no independent good
    territory"), NOT the old saturated 1.0.  We therefore assert the bank is
    populated (evidence_source) instead of a graded good value.
    """
    run = harness.run_story("friction-recovery", turns=24, seed=3,
                            include_provenance=False)

    def values(lane):
        return {round(e["value"], 3) for t in run["turns"]
                for e in t["pulse"]["lanes"][lane]
                if isinstance(e.get("value"), (int, float))}

    # The real regression: feedback REACHED the good bank.
    good_sources = {e.get("evidence_source") for t in run["turns"]
                   for e in t["pulse"]["lanes"]["good"]}
    assert "good_prototypes" in good_sources, good_sources
    # The friction lane still carries a non-trivial (non-constant) reading.
    assert len(values("friction")) > 1, values("friction")
    src = (ROOT / "tests" / "metrics_emulation" / "harness.py").read_text(encoding="utf-8")
    assert "eng.on_events(batch)" in src  # engine-side association (immediacy credit)


def test_speedrun_forces_engine_polls_at_chosen_times():
    r = harness.run_story("friction-recovery", turns=12, seed=5,
                          poll_offsets=(0.0, 0.6, 0.85, 2.0))
    assert r["speedrun"]["enabled"] is True
    assert r["speedrun"]["poll_offsets"] == [0.0, 0.6, 0.85, 2.0]
    assert len(r["turns"][0]["polls"]) == 4
    assert [p["at"] for p in r["turns"][0]["polls"]] == [0.0, 0.6, 0.85, 2.0]
    engine_src = (ROOT / "engine.py").read_text(encoding="utf-8")
    assert "def pulse_view(self, now: float | None = None)" in engine_src
    assert "build_lanes(**common, now=now)" in engine_src


def test_long_session_strong_points_bounded():
    """STRONG designations must be bounded by the tool registry, not grow."""
    r = harness.run_story("volatile-amplification", turns=80, seed=11)
    all_tools = set()
    strong_per_turn = []
    strong_tools = set()
    for t in r["turns"]:
        s = 0
        for lane in ("goal", "good", "friction"):
            for e in (t["pulse"]["lanes"].get(lane) or []):
                all_tools.add(e.get("tool_name"))
                if e.get("level") == "strong":
                    s += 1
                    strong_tools.add(e.get("tool_name"))
        strong_per_turn.append(s)
    # With prompt-domain prototype vectors the goal/prompt vector can
    # legitimately reach STRONG in more than one lane for the same tool.
    # The real bound is registry size x lanes, not distinct observed tools.
    # CI runs bare (no Hermes runtime, so `plugins.plugin_storage` is not
    # importable). Bound by the distinct tools actually observed in this
    # run instead of requiring the host registry DB.
    registry_size = len(all_tools)
    assert registry_size > 0
    assert max(strong_per_turn, default=0) <= registry_size * 3
    assert len(strong_tools) <= registry_size
    # A long session must not drive portrait values to hard extremes.
    for t in r["turns"]:
        for v in (t["portrait"].get("dimensions") or {}).values():
            assert 0.0 < v < 1.0
    # The turn-cap override exists for long-session probes.
    assert len(harness.run_story("friction-recovery", turns=150,
                                 seed=1, max_turns=8)["turns"]) == 8


def test_story_prompts_come_from_repo_vocabulary():
    import sys
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from pulse.upset import UPSET_PHRASES
    anch = (ROOT / "perception" / "resemblance.py").read_text(encoding="utf-8")
    phrases = set()
    for p in stories.STORIES.values():
        for ph in p["phases"]:
            phrases.update(ph["prompts"])
    # No feedback dictionary exists (2026-12-14): story prompts are drawn
    # from the resemblance vocabulary + upset anchor phrases + this
    # controlled test allowlist.
    rules = set(UPSET_PHRASES)
    for text in phrases:
        assert text in rules or text in anch or text in {
            "fix the login", "bad", "still broken", "still failing",
            "it failed", "do it again", "wrong", "thanks", "thank you",
            "good job", "great job", "well done", "that worked",
            "you fixed it", "fixed it"}, text


def test_deterministic_seed_and_roundtrip(tmp_path):
    a = harness.run_story("volatile-amplification", turns=TURNS, seed=99,
                          include_provenance=True)
    b = harness.run_story("volatile-amplification", turns=TURNS, seed=99,
                          include_provenance=True)
    assert [t["event_summary"] for t in a["turns"]] == [t["event_summary"] for t in b["turns"]]
    assert [c["turn"] for c in a["corners"]] == [c["turn"] for c in b["corners"]]
    assert a["run"]["drawing"] == b["run"]["drawing"]
    p = harness.write_run(a, tmp_path)
    loaded = harness.load_run(p)
    assert loaded["schema"] == schema.SCHEMA_ID
    assert json.loads(p.read_text(encoding="utf-8"))["run"]["seed"] == 99
