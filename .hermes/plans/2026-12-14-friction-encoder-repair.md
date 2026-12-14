# Friction rupture + encoder canon + bank wipe — implementation plan (2026-12-14)

Owner decisions (this session):
- Friction primary source = LLM RESPONSE rupture after an unpleasant user
  message (all three signals): (a) rupture/correction anchor family scored by
  embedding over the response's first lines + reasoning, (b) semantic
  divergence response-vs-prompt, (c) correction behaviour markers
  (apology / redo / course-restart) in the response. The phrase dictionary
  (feedback.py) stays FALLBACK only.
- Encoder canon = DB `plugin_settings` (the pane UI button writes it via
  POST /settings). config.yaml is fallback only. The UI button must show the
  EFFECTIVE encoder reactively (fallback/degraded visible, not the wish).
- Tier-1 ONNX is the canonical full encoder; default operating mode =
  tier-0 sketch for analytics (resource saving). fp32 variant stays on disk
  (owner questioned deletion — do not delete).
- NO catalog PR work until owner says so.

## Lane A — bank wipe fix
- Engine.on_events: ensure_pulse_hydrated() before processing a batch that
  can persist banks (worker thread context; lazy, flag-guarded).
- pulse/persistence.persist_tool_banks: refuse delete-all when the in-memory
  bank for the tool is empty AND store not hydrated (defence in depth);
  stamp rows with per-row original ts when available is out of scope.
- Regression test: fresh engine, tool_end write, banks from DB survive.

## Lane B — encoder single source of truth (DB)
- __init__ live provider: read DB meta `plugin_settings`
  (perception.encoder) instead of ctx.config; config value = fallback when
  DB has no key. TTL-cached in engine (provider called per encode).
- Live DB: set plugin_settings perception.encoder = tier-0 (analytics mode,
  owner decision) — honest state on disk.
- GET /settings additive: `encoder_effective` (name actually resolving),
  `encoder_worker` (ok|degraded|down|n/a from worker guard_status /
  backend last_failure). Pane button label binds to effective value;
  degraded/fallback shown explicitly, poll-driven (reactive).

## Lane C — rupture friction detector (primary source)
New pure module pulse/rupture.py (deterministic, no I/O, no raw text out):
- Anchor family (embedding-scored, like upset D1): rupture narration +
  correction intent phrases (EN anchors; RU anchors added — embedded as
  texts, scored by cosine in the active space, never substring-matched).
- Correction markers: phrase patterns over the response's first lines
  (RU+EN: извини/sorry, неправильно понял/misunderstood, исправляю/fixing,
  переделываю/redoing, вы правы/you're right, не то имелось в виду...).
- Divergence: cosine(response_first_lines_vec, prompt_vec) — low divergence
  score is a supporting signal, never sufficient alone.
- Verdict: rupture_hits = anchor_hit OR marker_hit; divergence boosts
  confidence; dict feedback remains fallback path (collector, unchanged).
Engine wiring:
- _on_user_turn: when the incoming user turn scores unpleasant (upset
  immediacy step fired or dict friction), arm a rupture watch for the
  PREVIOUS turn: {prev_turn_id, prev_tools, prev_prompt_vector}.
- Response scoring on reasoning_seg (exists) + stream_end first lines:
  build first-lines vector with the active backend (one encode), score.
- On rupture: record friction (user bank) for each prev tool with the
  prev prompt vector + provenance; clear watch (one-shot, TTL by turns).
- Tests for detector pure functions + engine watch flow (fake backend).

## Lane D — ONNX economy
- Worker spawns only on actual tier-1 encode (already lazy) — with B, live
  default tier-0 means zero spawns in analytics mode.
- Worker health surfacing via Lane B status (guard_status reuse).
- fp32/in8 disk: leave both; document sizes in docs. No deletion.

## Docs
- ARCHITECTURE.md: encoder canon + effective-status section; hydration
  invariant (no persist before hydrate); friction sources (rupture primary,
  dict fallback, objective); verify-loop numbers refresh (794 tests,
  ESM gate command), P3 register-cost status re-check.
- CONTRACTS.md: C1 routes landed (remove "planned"); additive /settings
  effective-encoder keys adjudication note; friction source note.
- README: if friction/encoder described — align wording.

## Gates
- New + relevant existing tests green (pulse/upset/matrix/engine wiring,
  rupture), tools/check_contracts.py G5 clean, desktop ESM syntax gate.
- Commit + push (owner instructed: keep changes in repo). NO catalog PR.
