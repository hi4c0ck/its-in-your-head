# Gap audit 2026-12-14 — GOOD/Friction starvation + ONNX performance

Scope: docs (ARCHITECTURE/CONTRACTS/probe reports/plans) vs live profile DB
(plugin-studio, schema 12) vs code. No code changes made during this audit.

## Headline answers

1. **Friction = 0 is structural, not tuning.** Two independent feeders, both dry:
   - USER friction bank: **0 rows ever**. Fills only from the explicit-phrase
     table (`pulse/feedback.py`, <=12-word negative-first phrases). This user's
     terse imperative style essentially never emits them. By design, but the
     lane is therefore permanently empty for this user.
   - OBJECTIVE friction: 6 rows, all 2026-11-09..17, **zero writes since**,
     despite 55 error tool_ends / 14d and cumulative pulse_tools errors
     (terminal 376, skill_manage 168, execute_code 125).
     Root cause: `core/collector.py:320-322` — a `str` tool result is ALWAYS
     `status="ok"` unless the host supplies a status kwarg. Hermes tools return
     JSON strings (`{"output": ..., "exit_code": 1}`, `{"success": false}`), so
     terminal/skill errors are indistinguishable from success. Only dict
     results with an `error` key (rare tools) ever reached objective_friction.
     The Nov rows are those rare dict-shaped tools.
2. **GOOD barely moves because support never accumulates.**
   - Banks today: GOOD = 18 rows total. tier-1 era: execute_code x6 (intra-bank
     cosine ALL 1.000 — pre-dedupe duplicates of one vector), everything else x1.
     tier-0 (today): 6 tools x1 each. Readiness needs `min_labeled=3` PER TOOL;
     28 tools fragment the evidence.
   - Why stuck at 1: one shared relevance vector per turn (all tool_ends in a
     turn store the same prompt vector) + dedupe >0.98 (`pulse/prototypes.py:166`)
     + this user's short repeated prompts. Per turn, per tool: at most 1 new entry.
   - Lane value = cosine(goal EMA, bank): for the current prompt's own tool this
     is 1.0 by construction (same vector), then decays as the goal EMA moves.
     Visible motion is goal wobble, not learning.
   - Adoption gates still at paraphrase scale: good >=0.6, friction >=0.4
     (`adaptation/rules.py:46-49`), support >=3. Measured task-prompt band:
     best-of-bank ~0.1-0.42 (tier-1, probe report Dec 5); today's tier-0 capsule
     sweep max 0.338, median 0.308. **0 adoption firings ever** (108 request
     dumps Nov 6 -> Dec 5, only test-code echoes of the templates).
   - The Dec 0.1.32 lane fixed D1 (domain pollution) and D2 (dedupe) from the
     alignment probe, but D3 (threshold recalibration) was NOT done.
3. **ONNX: currently not running at all — and that is the waste.**
   - Worker is healthy standalone (measured today): ping 0.46s, first embed
     1.98s (lazy session load), then 0.01s/batch. Steady-state inference is cheap.
   - Live: tier-1 capsules stop 2026-12-12 16:55 (last standalone-gateway era).
     Today 39/39 capsules in last 2h are tier-0, while settings say
     `perception.encoder=tier-1-onnx`. No ONNX worker process exists (only 3
     python processes total). Zero "ONNX worker degraded" lines in the 97MB
     gateway-stdio.log ever.
   - Strong hypothesis (needs one child probe to confirm): in the multiplexed
     gateway the PM lookup `environment_python("its-in-your-head-onnx")` resolves
     against the default home, where that env does not exist (it exists only in
     plugin-studio/environments) -> `Tier1Failure("runtime-unavailable")` on every
     encode -> silent tier-0 fallback. `last_failure` is recorded on the backend
     (`encoder.py:166-170`) but never logged or surfaced in any route.
   - Failure-loop flaw: on the Tier1Failure path `_degraded` is never set
     (`worker_client.py:1008-1011` returns failure immediately; degraded is set
     only on death/timeout after restart). So a failing spawn is retried from
     scratch on EVERY encode: PM lookup + `check_model` sha256 of the 129MB int8
     model (`worker_client.py:760`) + reap/sweep + watchdog spawn + ping with
     `DEFAULT_TIMEOUT_S=60` (`worker_client.py:52`) blocking the caller thread.
     The 13:49 today "Plugin its-in-your-head: its plugin host did not answer
     within 60s" is consistent with a 60s ping block in the child.
   - When it did work, cost was duplication: per profile 578MB model dir
     (fp32 ~470MB + int8 ~129MB stored, default variant int8 only) + dedicated
     venv + one persistent worker process. x9 multiplexed profiles if all enable.
   - Today's actual resource consumers: multiplex gateway PID 29820
     (673MB WS / 1258MB private, ~3.5 CPU-hours since 06:28) and plugin_host_child
     PID 11380 (2839 CPU-s since 10:42). ONNX contributes 0 — it is dead weight
     on disk (578MB/model dir) plus per-encode failure overhead.

## Gap list (ranked)

| # | Gap | Evidence | Fix direction |
|---|-----|----------|---------------|
| G1 | Error status blind for str results | collector.py:320-322; 0 objective rows since Nov 17 vs 55 errors/14d | Derive status from JSON-string markers (exit_code!=0, success:false, "error" key) — status byte only, no content persisted |
| G2 | Adoption thresholds uncalibrated | rules.py:46-49 (0.6/0.4); measured band 0.1-0.42; 0 firings ever | Recalibrate from measured same-domain distributions; prefer margin gates (best-runner_up >= delta above low floor) |
| G3 | Support accumulation starves | banks x1/tool; min 3/tool; same-turn shared vector + dedupe + short prompts | Count distinct-turn evidence honestly; lower per-tool min or pool by tool category; prompt-domain band per backend (tier0 vs tier1 cosines differ) |
| G4 | Backend split-brain banks | tier1 banks 384d dead vs tier0 goal 256d; scoring excludes cross-space | On backend switch: reset/re-embed banks or tag-and-age-out; surface in /context |
| G5 | ONNX silent death in multiplex | tier1 stops Dec 12 16:55; PM env only in plugin-studio; last_failure never logged | Probe: log/surface last_failure; fix PM resolution under multiplex (per-profile env) OR decide tier0-only |
| G6 | Spawn failure loop + 60s ping block | worker_client.py:1008-1011 (no degraded on Tier1Failure), sha256 per spawn :760, timeout 60s :52 | Set degraded/backoff on Tier1Failure (retry after N min, not every encode); cache model hash; shorter ping timeout with async first-load |
| G7 | Per-profile ONNX duplication | 578MB model + venv per profile; fp32 stored unused | int8-only install; share model dir across profiles (read-only) |
| G8 | Docs/code drift | ARCH verify loop says 267 tests (actual ~794); ARCH P3 register() ~500ms fastapi import still open (ARCH:210) | Refresh ARCH numbers; lazy-import commands (deferred fix already designed in ARCH) |
| G9 | USER friction lane by-design empty | 0 rows ever; upset accumulator separate (F' window 0.23, upset_turns 0) | Owner decision: accept empty lane, or wire upset accumulator into friction evidence (derived only) |

## What the Dec 0.1.32 update actually closed (verified live)

- D1 domain pollution: banks now prompt-domain only (cache-miss skip in
  `record_tool_end`, prototypes.py:202-219); today's tier-0 writes are clean.
- D2 dedupe: >0.98 rejection in `add()` (prototypes.py:165-167).
- Persistence pipeline live: prototypes/capsules/goal ts = today; worker imports
  healthy (the Nov freeze is over).
- Drift fold, portrait overshoot cap, fire counters: in code, contracts clean.

## Suggested order for the fix session

1. G5 probe first (one log line / /context field for last_failure) — decide
   tier1-in-multiplex vs tier0-only before touching thresholds (bands differ).
2. G1 (unblocks objective friction data) — small, collector-only.
3. G6 backoff + hash cache (stops per-encode retry tax regardless of G5 outcome).
4. G2/G3 recalibration on measured same-domain prompt sweeps (needs G1 data
   flowing for friction; GOOD prompt sweep can run on existing events sketches).
5. G4/G7/G8 cleanup; G9 owner decision.
