"""Stage 3: four independent PULSE lanes (backend selectors + envelope).

Pins the v2 contract: each lane (LIVE/GOAL/GOOD/FRICTION) ranks its own
tools independently — different tools can be rank 1 in different lanes;
ties break deterministically; sub-hysteresis float noise never
reshuffles; ALL eligible tools are returned (desktop picks the prefix).
FRICTION carries independent user/objective parts. The dashboard /
pulse response is the additive v2 envelope (schema_version 2,
lane_order, lanes) with byte-compatible legacy rows/columns, and the
DB-down / no-tools case still returns the full envelope.
"""
import time

import math

import pytest

from pulse.matrix import (
    HYSTERESIS, _assign_ranks, _q, _sem_sort_key, build_lanes,
    lanes_from_rows,
)

FORBIDDEN_ANIMATION_KEYS = {
    "destination_slot", "start", "end", "particles", "bubble", "animation",
    "transition", "travel_ms", "arrival_ms",
}


class _FakeRegistry:
    def __init__(self, rows):
        self._rows = rows

    def list_tools(self):
        return self._rows


class _FakeProtos:
    """Bank-by-tool fixture with per-category readiness attrs."""

    def __init__(self, banks, min_labeled=3, metas=None):
        self._banks = banks
        self._metas = metas or {}
        self.min_labeled = min_labeled
        self.goal_min_references: int | None = None
        self.good_min_samples: int | None = None
        self.user_friction_min_samples: int | None = None
        self.objective_friction_min_samples: int | None = None

    def bank(self, tool):
        return dict(self._banks.get(
            tool, {"good": [], "friction": [], "objective_friction": []}))

    def bank_meta(self, tool):
        """v0.1.10 provenance: label -> (backend, model_version) | None
        (None = legacy record without identifiable provenance)."""
        return dict(self._metas.get(tool, {}))

    def state(self, tool):
        return "learning"

    def labeled_count(self, tool):
        b = self._banks.get(tool) or {}
        return len(b.get("good", [])) + len(b.get("friction", []))


def _row(tool, tid, started=1, completed=1, errors=0, last=100.0):
    return {"tool_name": tool, "id": tid, "calls_started": started,
            "calls_completed": completed, "errors": errors,
            "first_seen": 0.0, "last_seen": last}


# (A)+(B) echo-free fixtures (2026-12-17).  The good/friction bubble channel
# now EXCLUDES a capsule's own echo (bank entries within PULSE_ECHO_GUARD
# 0.999 of the capsule's vector) and reads the K-th largest INDEPENDENT match,
# so a capsule whose vector is IDENTICAL to a bank entry (cos 1.0 -- the
# "wall of ones" tautology) scores as honest absence, not 1.0.  Fixtures
# therefore pair a bank on an axis with a "match" capsule that is HIGH but
# INDEPENDENT: unit vectors at cos 0.96 to the bank axis (< 0.999 echo guard,
# > threshold).  A capsule identical to its bank entry is the OLD broken
# behavior these tests must no longer encode.
BANK_X = [1.0, 0.0]        # good bank axis
BANK_Y = [0.0, 1.0]        # friction bank axis
MATCH = [0.96, 0.28]       # unit; cos(MATCH, BANK_X) == 0.96 (independent)
MATCH_F = [0.28, 0.96]     # unit; cos(MATCH_F, BANK_Y) == 0.96 (independent)
MATCH_SIM = 0.96           # the independent similarity the fixtures produce


# --- independent first-place + all-eligible ---------------------------------

def test_each_lane_ranks_independently():
    reg = _FakeRegistry([
        _row("tool_goal", 1),
        _row("tool_good", 2),
        _row("tool_fric", 3),
        _row("tool_live", 4),
    ])
    protos = _FakeProtos({
        # tool_goal: capsule-only evidence (GOAL falls back to recent
        # capsules); 3 refs at value 1.0 beat tool_fric's 1 ref on the
        # support tie-break, without ever entering the FRICTION lane.
        "tool_goal": {"good": [], "friction": [],
                      "objective_friction": []},
        # tool_good: GOOD vector at cosine 0.7 (also a GOAL reference,
        # but weaker than tool_goal's 1.0).
        "tool_good": {"good": [[0.7, 0.714142842854285]], "friction": [],
                      "objective_friction": []},
        # tool_fric: objective friction at cosine 1.0.
        "tool_fric": {"good": [], "friction": [],
                      "objective_friction": [[1.0, 0.0]]},
        "tool_live": {"good": [], "friction": [], "objective_friction": []},
    })
    caps = {"tool_live": [{"vector": [0.0, 1.0]} for _ in range(9)],
            "tool_goal": [{"vector": [1.0, 0.0]} for _ in range(3)],
            "tool_good": [], "tool_fric": []}
    lanes = build_lanes(reg, protos, goal_vector=[1.0, 0.0],
                        capsules_by_tool=caps)
    assert set(lanes) == {"live", "goal", "good", "friction"}
    firsts = {lane: lanes[lane][0]["tool_name"] for lane in lanes}
    assert firsts["goal"] == "tool_goal"
    assert firsts["good"] == "tool_good"
    assert firsts["friction"] == "tool_fric"
    assert firsts["live"] == "tool_live"
    # All four firsts are different tools — proof of independence.
    assert len(set(firsts.values())) == 4


def test_all_eligible_tools_returned_with_one_based_ranks():
    names = ["alpha", "beta", "gamma", "delta"]
    reg = _FakeRegistry([_row(n, i + 1) for i, n in enumerate(names)])
    lanes = build_lanes(reg, _FakeProtos({}), goal_vector=[1.0, 0.0])
    for lane, entries in lanes.items():
        assert len(entries) == 4, lane
        assert {e["tool_name"] for e in entries} == set(names), lane
        assert [e["rank"] for e in entries] == [1, 2, 3, 4], lane


def test_live_entry_shape_and_momentum_states():
    reg = _FakeRegistry([_row("hot", 1), _row("cold", 2)])
    caps = {"hot": [{"vector": [1.0, 0.0]} for _ in range(8)],
            "cold": [{"vector": [1.0, 0.0]}]}
    lanes = build_lanes(reg, _FakeProtos({}), capsules_by_tool=caps)
    hot = next(e for e in lanes["live"] if e["tool_name"] == "hot")
    assert set(hot) == {"tool_id", "tool_name", "rank", "activity", "momentum"}
    assert set(hot["activity"]) == {
        "calls_started", "calls_completed", "errors", "first_seen",
        "last_seen", "recent_capsules"}
    assert set(hot["momentum"]) == {"momentum", "surge", "value", "state"}
    assert hot["momentum"]["state"] in ("surging", "steady", "cooling")
    assert 0.0 <= hot["momentum"]["value"] <= 1.0


# --- deterministic tie-break + hysteresis ------------------------------------

def test_deterministic_tie_break_equal_scores():
    reg = _FakeRegistry([_row("zeta", 5), _row("alpha", 3), _row("mid", 4)])
    protos = _FakeProtos(
        {n: {"good": [[1.0, 0.0]], "friction": [],
             "objective_friction": []} for n in ("zeta", "alpha", "mid")})
    lanes = build_lanes(reg, protos, goal_vector=[1.0, 0.0])
    order = [e["tool_name"] for e in lanes["good"]]
    assert order == ["alpha", "mid", "zeta"]  # equal values -> name order
    assert [e["rank"] for e in lanes["good"]] == [1, 2, 3]


def test_hysteresis_sub_noise_never_reshuffles():
    # Within one HYSTERESIS bucket, name order wins over raw float value.
    assert _q(0.5) == _q(0.5 + 0.002)
    assert _q(0.5) != _q(0.5 + 0.02)
    close = [
        {"tool_id": 2, "tool_name": "alpha", "rank": 0, "value": 0.5,
         "support": {"count": 1, "required": 3, "ratio": 1 / 3}},
        {"tool_id": 1, "tool_name": "zeta", "rank": 0, "value": 0.5 + 0.002,
         "support": {"count": 1, "required": 3, "ratio": 1 / 3}},
    ]
    ordered = _assign_ranks([dict(e) for e in close], _sem_sort_key)
    assert ordered[0]["tool_name"] == "alpha"  # noise ignored, name wins
    far = [
        dict(close[0]),
        dict(close[1], value=0.5 + 0.02),
    ]
    ordered2 = _assign_ranks(far, _sem_sort_key)
    assert ordered2[0]["tool_name"] == "zeta"  # meaningful gap wins
    assert HYSTERESIS > 0


# --- friction user/objective parts -------------------------------------------

def test_friction_user_objective_parts_independent():
    reg = _FakeRegistry([_row("browser", 7)])
    protos = _FakeProtos({
        "browser": {"good": [], "friction": [[1.0, 0.0]] * 3,
                    "objective_friction": [[1.0, 0.0]]},
    })
    lanes = build_lanes(reg, protos, goal_vector=[1.0, 0.0])
    (fr,) = lanes["friction"]
    assert set(fr) == {"tool_id", "tool_name", "rank", "value", "threshold",
                       "level", "state", "dominant_source", "similarity",
                       "user", "objective",
                       "user_accumulation", "objective_hint",
                       "objective_hint_cap"}
    assert fr["threshold"] == 0.4
    # No capsules = no measurement: an honest absence (None), not a 0.00
    # that fabricates a reading for this tool.
    assert fr["value"] is None
    assert fr["similarity"] == 1.0
    # Tie in similarity -> support ratio decides (user 3/3 = 1.0 > 1/3).
    assert fr["dominant_source"] == "user"
    assert fr["state"] == "ready"
    for part in ("user", "objective"):
        assert set(fr[part]) == {"value", "level", "state", "support"}
        assert set(fr[part]["support"]) == {"count", "required", "ratio"}
    assert fr["user"]["support"]["count"] == 3
    assert fr["objective"]["support"]["count"] == 1
    assert fr["objective"]["state"] == "provisional"

    # Objective-only evidence: user stays learning, never summed.
    protos2 = _FakeProtos({
        "browser": {"good": [], "friction": [],
                    "objective_friction": [[1.0, 0.0]] * 3},
    })
    (fr2,) = build_lanes(reg, protos2, goal_vector=[1.0, 0.0])["friction"]
    assert fr2["dominant_source"] == "objective"
    assert fr2["state"] == "ready"
    assert fr2["user"]["state"] == "learning"
    assert fr2["user"]["value"] is None
    assert fr2["objective"]["state"] == "ready"


def test_good_friction_value_is_perceptual_curve():
    """2026-12-15: value = the perceptual channel curve. Low-mid bubbles
    follow the PEAK (a single signal responds quickly: thr-crossed -> 1,
    0.50 -> ~1.6, 0.65 -> ~3.7). The top tier 8-12 is gated by the SUSTAINED
    high-bar capsule count, so a lone strong signal caps at PULSE_SINGLE_CAP
    and 8-12 need the channel genuinely cranked. Good and user-friction each
    read their own channel (good = inverted logic)."""
    reg = _FakeRegistry([_row("browser", 7)])
    from pulse.matrix import _channel_value
    protos = _FakeProtos({
        "browser": {"good": [[1.0, 0.0]] * 3, "friction": [[0.0, 1.0]] * 3,
                    "objective_friction": []},
    })
    now = 1_000_000.0

    # ONE independent high call (cos 0.96, a single capsule): the top tier is
    # NOT open, so it caps below the maximum.
    one = build_lanes(reg, protos, goal_vector=[1.0, 0.0],
                      capsules_by_tool={"browser": [
                          {"vector": MATCH, "ts": now}]}, now=now)
    g1 = next(e for e in one["good"] if e["tool_name"] == "browser")
    assert g1["value"] == _channel_value([MATCH_SIM], 0.6)
    # SUSTAINED (5 independent high calls) opens the top tier.
    five = build_lanes(reg, protos, goal_vector=[1.0, 0.0],
                       capsules_by_tool={"browser": [
                           {"vector": MATCH, "ts": now} for _ in range(5)]},
                       now=now)
    g5 = next(e for e in five["good"] if e["tool_name"] == "browser")
    assert g5["value"] == _channel_value([MATCH_SIM] * 5, 0.6)
    assert g5["value"] > g1["value"]                # sustained beats a spike
    assert g5["similarity"] == 1.0                  # goal-vs-bank sub-field

    # Quality gate: no labeled good bank -> no reading at all (None).
    empty = build_lanes(
        reg, _FakeProtos({"browser": {"good": [], "friction": [],
                                      "objective_friction": []}}),
        goal_vector=[1.0, 0.0],
        capsules_by_tool={"browser": [{"vector": [1.0, 0.0], "ts": now}]},
        now=now)
    assert empty["good"][0]["value"] is None

    # Calls that do NOT match the GOOD bank (cos 0.28 < 0.6) read 0.0 for
    # GOOD ... but the SAME calls match the FRICTION bank (cos 0.96,
    # independent), so FRICTION reads the sustained curve (thr 0.40).
    dissim = build_lanes(reg, protos, goal_vector=[1.0, 0.0],
                         capsules_by_tool={
                             "browser": [{"vector": MATCH_F, "ts": now}
                                         for _ in range(5)]},
                         now=now)
    assert dissim["good"][0]["value"] == 0.0
    fr = dissim["friction"][0]
    assert fr["value"] == _channel_value([MATCH_SIM] * 5, 0.4)
    assert fr["similarity"] is not None  # objective/user sim sub-field kept


def test_value_decoupled_from_confidence():
    """P2: value (the channel curve) and confidence (the bank's support) are
    DECOUPLED. A thin bank still yields the full channel value; the
    confidence is a separate `support` field, never multiplied into the
    value. The value no longer carries a recency clock (2026-12-15: the
    curve is time-decay-free); it is a function of the recent evidence only."""
    reg = _FakeRegistry([_row("browser", 7)])
    from pulse.matrix import _channel_value

    now = 1_000_000.0

    # Thin GOOD bank (1 sample -> confidence 1/3) + 8 independent high
    # capsules: the value is the FULL channel at the sustained independent
    # similarity, NOT capped by the thin confidence -- value != confidence.
    thin = _FakeProtos({"browser": {"good": [BANK_X], "friction": [],
                                    "objective_friction": []}})
    fresh = [{"vector": MATCH, "ts": now} for _ in range(8)]
    g = build_lanes(reg, thin, goal_vector=[1.0, 0.0],
                    capsules_by_tool={"browser": fresh}, now=now)["good"][0]
    assert abs(g["value"] - _channel_value([MATCH_SIM] * 8, 0.6)) < 1e-3
    assert g["value"] >= 0.8                    # 8 sustained high capsules
    assert g["level"] == "strong"
    assert g["support"]["count"] == 1
    assert abs(g["support"]["ratio"] - 1.0 / 3.0) < 1e-3  # confidence, separate

    # No matching calls -> 0.0 (below threshold), decoupled from confidence.
    no_match = build_lanes(reg, thin, goal_vector=[1.0, 0.0],
                           capsules_by_tool={
                               "browser": [{"vector": [0.0, 1.0], "ts": now}]},
                           now=now)["good"][0]
    assert no_match["value"] == 0.0

    # Objective-friction ONLY (no user labels): the user display value is
    # absent (None, not a fabricated 0.00), while the capped objective_hint
    # < 0.4 (never 'strong') is reported on its own.
    obj_only = _FakeProtos({"browser": {"good": [], "friction": [],
                                        "objective_friction": [BANK_Y] * 3}})
    ocaps = [{"vector": MATCH_F} for _ in range(8)]
    f = build_lanes(reg, obj_only, goal_vector=[1.0, 0.0],
                    capsules_by_tool={"browser": ocaps})["friction"][0]
    assert f["value"] is None                           # no user measurement
    assert f["level"] == "neutral"
    assert f["user_accumulation"] is None
    assert 0.0 < f["objective_hint"] <= 0.30            # capped hint
    assert f["objective_hint"] < 0.4                     # never 'strong'


def test_good_friction_values_are_continuous_no_jumps():
    """P1 regression, re-framed for the 2026-12-15 channel curve.

    The low-mid (peak-driven) is SMOOTH: holding the sustained high-bar
    count constant, the value moves in bounded increments as similarity
    rises continuously. The TOP tier (8-12) is gated by the SUSTAINED count
    of high capsules, so it steps discretely when one more capsule crosses
    the high bar -- that step is intended (discrete evidence), not a
    hard-gate jump. The value no longer carries a recency clock."""
    reg = _FakeRegistry([_row("browser", 7)])
    protos = _FakeProtos({
        "browser": {"good": [[1.0, 0.0]] * 3, "friction": [],
                    "objective_friction": []}})
    now = 1_000_000.0

    def value_single(c):
        # One capsule whose UNIT vector sits at cos `c` to the good bank axis
        # [1,0] (independent when c <= PULSE_ECHO_GUARD 0.999).  Nothing else,
        # so the sustained high-bar count stays at 0: the value is the pure
        # curve, smooth in similarity.
        caps = [{"vector": [c, math.sqrt(max(0.0, 1.0 - c * c))], "ts": now}]
        lanes = build_lanes(reg, protos, goal_vector=[1.0, 0.0],
                            capsules_by_tool={"browser": caps}, now=now)
        return next(e for e in lanes["good"]
                    if e["tool_name"] == "browser")["value"]

    # Smooth low-mid sweep 0.61 -> 0.73 (stays under the 0.80 high bar for
    # thr 0.60, so no sustained step intervenes): monotone, and the moves are
    # the curve's own slope -- bounded far below a full-capsule cliff.
    sims = [0.61 + i * 0.03 for i in range(5)]
    vals = [value_single(s) for s in sims]
    assert all(b >= a for a, b in zip(vals, vals[1:])), vals
    assert max(b - a for a, b in zip(vals, vals[1:])) < 0.12, vals

    # Top-tier gating: a lone independent high capsule caps below the max ...
    lone = value_single(MATCH_SIM)           # single high capsule (cos 0.96)
    assert lone < 1.0                       # single spike cannot reach full
    # ... and SUSTAINED independent high capsules open it higher (but, with
    # the self-echo excluded, never to the literal 1.0 wall).
    sustained = build_lanes(
        reg, protos, goal_vector=[1.0, 0.0],
        capsules_by_tool={"browser": [{"vector": MATCH, "ts": now}
                                       for _ in range(5)]},
        now=now)
    full = next(e for e in sustained["good"]
                if e["tool_name"] == "browser")["value"]
    assert full > lone
    assert full < 1.0                       # echo excluded: no 1.0 wall


def test_good_and_friction_read_independent_curves():
    """2026-12-15: good and user-friction are INDEPENDENT channels, each the
    perceptual curve of its own recent similarities. A tool matching both
    banks (sustained) reads full in BOTH lanes (the old shared-evidence
    budget that capped their sum is retired)."""
    reg = _FakeRegistry([_row("browser", 7)])
    from pulse.matrix import _channel_value
    now = 1_000_000.0

    # Same vector in both banks (8 sustained independent capsules): the
    # value drives both lanes to their sustained independent reading,
    # independently -- their sum may exceed 1.0.
    both = _FakeProtos({
        "browser": {"good": [BANK_X] * 3,
                    "friction": [BANK_X] * 3,
                    "objective_friction": []}})
    caps = [{"vector": MATCH, "ts": now} for _ in range(8)]
    lanes = build_lanes(reg, both, goal_vector=[1.0, 0.0],
                        capsules_by_tool={"browser": caps}, now=now)
    g = next(e for e in lanes["good"] if e["tool_name"] == "browser")["value"]
    f = next(e for e in lanes["friction"] if e["tool_name"] == "browser")["value"]
    assert g == _channel_value([MATCH_SIM] * 8, 0.6)    # sustained good
    assert f == _channel_value([MATCH_SIM] * 8, 0.4)    # friction, independent

    # A tool with ONLY good evidence (no friction bank) reads full good and
    # an HONEST ABSENCE (None) for friction -- not a fabricated 0.00.
    good_only = _FakeProtos({
        "browser": {"good": [BANK_X] * 3, "friction": [],
                    "objective_friction": []}})
    lanes2 = build_lanes(reg, good_only, goal_vector=[1.0, 0.0],
                         capsules_by_tool={"browser": caps}, now=now)
    g2 = next(e for e in lanes2["good"] if e["tool_name"] == "browser")["value"]
    f2 = next(e for e in lanes2["friction"] if e["tool_name"] == "browser")["value"]
    assert g2 == _channel_value([MATCH_SIM] * 8, 0.6)
    assert f2 is None


def test_goal_and_good_reach_ready_independently():
    reg = _FakeRegistry([_row("t", 9)])
    protos = _FakeProtos({
        "t": {"good": [[1.0, 0.0]] * 3, "friction": [],
              "objective_friction": []},
    })
    caps = {"t": [{"vector": [1.0, 0.0]} for _ in range(3)]}
    lanes = build_lanes(reg, protos, goal_vector=[1.0, 0.0],
                        capsules_by_tool=caps)
    assert lanes["good"][0]["state"] == "ready"
    assert lanes["good"][0]["evidence_source"] == "good_prototypes"
    # GOAL reads capsule reference vectors, never prompt-domain banks.
    assert lanes["goal"][0]["evidence"]["source"] == "recent_capsules"
    assert lanes["goal"][0]["evidence"]["capsule_count"] == 3


def test_no_animation_fields_in_lane_entries():
    reg = _FakeRegistry([_row("a", 1)])
    lanes = build_lanes(reg, _FakeProtos(
        {"a": {"good": [[1.0, 0.0]], "friction": [[1.0, 0.0]],
               "objective_friction": []}}), goal_vector=[1.0, 0.0])
    for entries in lanes.values():
        for entry in entries:
            assert not (set(entry) & FORBIDDEN_ANIMATION_KEYS)
            json_keys = __import__("json").dumps(entry)
            # No animation/bubble FIELD names anywhere in the entry
            # (keys only — values like calls_started are live data).
            import re
            for key in FORBIDDEN_ANIMATION_KEYS:
                assert not re.search(rf'"{re.escape(key)}"\s*:', json_keys)


def test_lanes_from_rows_matches_build_lanes_ordering():
    reg = _FakeRegistry([_row("b_tool", 2), _row("a_tool", 1)])
    protos = _FakeProtos({
        "b_tool": {"good": [[1.0, 0.0]], "friction": [],
                   "objective_friction": []},
        "a_tool": {"good": [], "friction": [[0.0, 1.0]],
                   "objective_friction": []},
    })
    from pulse.matrix import build_matrix
    rows = build_matrix(reg, protos, goal_vector=[1.0, 0.0])
    from_rows = lanes_from_rows(rows)
    direct = build_lanes(reg, protos, goal_vector=[1.0, 0.0])
    for lane in ("live", "goal", "good", "friction"):
        assert [e["tool_name"] for e in from_rows[lane]] == \
               [e["tool_name"] for e in direct[lane]], lane


# --- additive envelope (dashboard) -------------------------------------------

def test_db_down_envelope(tmp_path):
    from dashboard import plugin_api as api

    api.set_db_path(tmp_path / "down.db")
    shape = api._pulse_shape()
    assert shape["schema_version"] == 2
    assert shape["lane_order"] == ["live", "goal", "good", "friction"]
    assert shape["lanes"] == {"live": [], "goal": [], "good": [],
                              "friction": []}
    assert shape["rows"] == [] and shape["available"] is False
    assert shape["columns"] == ["goal", "good", "friction", "unlabeled"]


def test_envelope_additive_rows_unchanged(tmp_path, monkeypatch):
    import engine
    from dashboard import plugin_api as api
    from storage import database

    db = tmp_path / "env.db"
    database.set_override(db)
    engine._engine = None
    eng = engine.get_engine()
    now = time.time()
    eng.on_events([
        {"type": "tool_start", "tool_name": "terminal", "ts": now},
        {"type": "tool_end", "tool_name": "terminal", "status": "ok",
         "duration_ms": 10, "ts": now + 0.1},
    ])
    eng.on_events([{"type": "user_turn", "ts": now + 0.2,
                    "user_message": "please fix the lanes test"}])
    eng.on_events([])
    monkeypatch.setattr(api, "_pulse_live_view", lambda: None)
    api.set_db_path(db)
    shape = api._pulse_shape()
    # Envelope shape.
    assert shape["schema_version"] == 2
    assert shape["lane_order"] == ["live", "goal", "good", "friction"]
    assert set(shape["lanes"]) == {"live", "goal", "good", "friction"}
    assert shape["available"] is True
    # Legacy rows are the compatibility projection, still complete.
    assert len(shape["rows"]) == 1
    row = shape["rows"][0]
    assert set(row) == {"tool_name", "tool_id", "state", "labeled", "live",
                        "goal", "good", "friction", "momentum"}
    assert shape["columns"] == ["goal", "good", "friction", "unlabeled"]
    # Every lane carries the tool. The friction lane MAY additionally
    # carry the D1-D6 additive ``user`` PSEUDO-entry (tool_id -1) when the
    # persisted F' mirror is in a D4 tier (the cross-process handoff) —
    # the tool projection under test is the non-pseudo entries.
    for lane, entries in shape["lanes"].items():
        tools = [e for e in entries if e.get("tool_id") != -1]
        assert len(tools) == 1, lane
        assert tools[0]["tool_name"] == "terminal", lane
        if lane != "friction":
            # no pseudo-entry lives outside the friction lane
            assert len(entries) == 1, lane
            assert entries[0]["rank"] == 1
            assert entries[0]["tool_name"] == "terminal"
    engine._engine = None
    database.set_override(None)


# --- Cross-dim PULSE reachability (no loss, safe encoder toggle) -----------
# Vectors are stored at their NATIVE encoder dimension (a 4-d "sketch" bank
# and an 8-d "minilm"/Tier-1 bank in this fixture). Scoring meets at the
# LOWER dim (perception.canonical.cross_dim_cosine via pulse.prototypes
# .cosine), so a foreign-dim vector is REACHABLE — the higher-res side is
# projected down at read time (no crash, no loss, no orphan). Only an absent
# goal (None) leaves a lane empty. This is the "both encoders reach the
# top-quality data at that moment" ruling.

SKETCH_SPACE = {"id": "sketch", "model_version": 1, "dim": 4}
MINILM_SPACE = {"id": "minilm", "model_version": 2, "dim": 8}


def _lane_tool(lanes, lane, tool):
    return {e["tool_name"]: e for e in lanes[lane]}[tool]


def test_vector_space_cross_dim_reachability():
    """A foreign-dim vector (an 8-d 'minilm' capsule vs a 4-d 'sketch' goal)
    is reachable — projected to the lower dim at read time — so it counts in
    scoring AND support. No crash, no loss, no orphan. Only an absent goal
    (None) leaves the lane empty."""
    reg = _FakeRegistry([_row("terminal", 1), _row("read_file", 2)])
    banks = {
        "terminal": {"good": [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0]],
                     "friction": [], "objective_friction": []},
        "read_file": {"good": [], "friction": [], "objective_friction": []},
    }
    metas = {"terminal": {"good": ("sketch", 1)}}
    protos = _FakeProtos(banks, min_labeled=3, metas=metas)
    goal_vec = [1, 0, 0, 0]  # a 4-d (sketch/fallback) goal
    capsules = {"read_file": [
        {"vector": [1, 0, 0, 0], "backend": "sketch", "model_version": 1},
        # an 8-d (Tier-1/minilm) capsule: a DIFFERENT dim than the 4-d goal.
        {"vector": [0.2] * 8, "backend": "minilm", "model_version": 2},
    ]}

    def run(space, backend=None):
        return build_lanes(reg, protos, goal_vector=goal_vec,
                           capsules_by_tool=capsules,
                           vector_space=space, goal_backend=backend)

    # The read_file goal lane falls back to its capsules: BOTH the 4-d and the
    # 8-d capsule are reachable (the 8-d is projected to 4 at read time) and
    # both count as support. No crash, no orphaned foreign-dim evidence.
    lanes = run(SKETCH_SPACE)
    gl = _lane_tool(lanes, "goal", "read_file")
    assert gl["evidence"]["capsule_count"] == 2, \
        "both the 4-d and the 8-d capsule are reachable (cross-dim)"
    assert gl["support"]["count"] == 2, "foreign-dim evidence counts too"
    assert gl["value"] is not None, "cross-dim scoring produces a value"

    # The terminal GOOD bank is all 4-d: it scores exactly (same-dim) and
    # supports; a foreign-dim bank vector added on top also reaches.
    g = _lane_tool(lanes, "good", "terminal")
    assert g["state"] == "ready" and g["support"]["count"] == 3
    banks["terminal"]["good"].append([0.1] * 8)
    lanes = run(SKETCH_SPACE)
    g = _lane_tool(lanes, "good", "terminal")
    assert g["support"]["count"] == 4, \
        "a foreign-dim bank vector contributes (cross-dim), not excluded"

    # No goal gate: even an 8-d goal reaches the 4-d store cross-dim.
    lanes = build_lanes(reg, protos, goal_vector=[0.5] * 8,
                        capsules_by_tool=capsules, vector_space=SKETCH_SPACE)
    assert _lane_tool(lanes, "goal", "read_file")["state"] != "empty", \
        "an 8-d goal reaches the 4-d store cross-dim"

    # Only an ABSENT goal (None) leaves the lane empty.
    lanes = build_lanes(reg, protos, goal_vector=None,
                        capsules_by_tool=capsules, vector_space=SKETCH_SPACE)
    assert _lane_tool(lanes, "goal", "read_file")["state"] == "empty"


def test_channel_evidence_now_cap():
    """2026-12-16: PULSE owns the NOW snapshot — a similarity channel's
    evidence is the last PULSE_CHANNEL_EVIDENCE_MAX_AGE_S (1 h) of
    capsules. Stale capsules (a tool that cooled down hours ago) must NOT
    keep its lane pinned ("infinite ones"); fresh capsules open it; a
    mixed window counts only the fresh part toward sustained; a capsule
    without a ts (lost metadata) is never hidden."""
    reg = _FakeRegistry([_row("browser", 7)])
    protos = _FakeProtos({
        "browser": {"good": [[1.0, 0.0]] * 3, "friction": [],
                    "objective_friction": []},
    })
    from pulse.matrix import _channel_value, PULSE_CHANNEL_EVIDENCE_MAX_AGE_S
    now = 1_000_000.0
    stale_age = PULSE_CHANNEL_EVIDENCE_MAX_AGE_S + 3600
    stale = [{"vector": MATCH, "ts": now - stale_age}
             for _ in range(5)]
    # All stale -> no NOW evidence -> honest absence, the lane goes out.
    gone = build_lanes(reg, protos, goal_vector=[1.0, 0.0],
                       capsules_by_tool={"browser": stale}, now=now)
    assert gone["good"][0]["value"] is None
    # Fresh sustained independent burst -> top tier open exactly as before.
    fresh = [{"vector": MATCH, "ts": now - 60.0} for _ in range(5)]
    live = build_lanes(reg, protos, goal_vector=[1.0, 0.0],
                       capsules_by_tool={"browser": fresh}, now=now)
    assert live["good"][0]["value"] == _channel_value([MATCH_SIM] * 5, 0.6)
    # Mixed: stale highs + ONE fresh high -> only the fresh counts
    # (n_high = 1, the single-spike cap applies, top tier stays closed).
    mixed = build_lanes(reg, protos, goal_vector=[1.0, 0.0],
                         capsules_by_tool={"browser": stale + fresh[:1]},
                         now=now)
    assert mixed["good"][0]["value"] == _channel_value([MATCH_SIM], 0.6)
    # Lost ts -> kept in evidence, never hidden.
    no_ts = build_lanes(reg, protos, goal_vector=[1.0, 0.0],
                        capsules_by_tool={"browser": [{"vector": MATCH}]},
                        now=now)
    assert no_ts["good"][0]["value"] == _channel_value([MATCH_SIM], 0.6)
