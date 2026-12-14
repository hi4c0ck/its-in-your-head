# MiniLM post-call alignment — research report (2026-12-05)

Question: how should the MiniLM post-call analysis (`handle_post_tool_call` →
capsule encode → prototype banks → goal/good/friction lanes) be aligned so
that goal, good and friction vectors actually compare in one geometry?

All numbers below are measured from the live profile DB
(`plugin-data/its-in-your-head/data.db`, 50,083 events / ~12k tool calls,
Nov 8 → Dec 5) and the repo code at HEAD. Rules applied: measured rows over
adjectives; instantiations over templates; unproven stays unproven.

## TLDR

1. **The banks are not prompt-domain.** 27/46 stored tier-1 prototype vectors
   are *byte-identical* to stored capsule (operation-domain) vectors.
   Intra-bank pairwise cosine ≈ 0.96–1.000: each bank is one operation text
   repeated up to the 8-slot FIFO cap. The relevance-domain fix exists in
   code (commit `faf5e7e`, 2026-11-18) but the persisted banks predate it —
   and persistence froze 2026-11-19 (see freeze note), so the fix never
   reached the DB.
2. **The thresholds are calibrated for the wrong task.** 0.6 (good) / 0.4
   (friction) are paraphrase-pair similarities. Task-prompt-to-prompt
   cosines on this workload live at 0.1–0.42 (goal↔bank best-of-bank:
   0.078–0.422 across 16 tools). Measured result: **zero adoption injections
   in 108 request dumps across the whole test period**; replay of
   `evaluate_rules` on the live goal fires nothing.
3. **Mean-centering / anisotropy is a measured non-fix.** ||mean|| = 0.641
   (13× isotropic 0.048) confirms the MiniLM cone, but subtracting the mean
   leaves probe accuracy identical (capsule top-1 42.6% → 42.6%; bank
   leave-one-out 55.0% → 55.0%) and *degrades* goal↔bank (patch 0.239→0.007).
   Domain + threshold scale are the binding constraints, not the cone.
4. **128-token truncation is minor here.** Manifest `max_sequence_length:
   128`; 14% of the user's turns exceed ~700 chars (median turn = 113
   chars). Head capture matches this user's task-first style. Low priority.

## The post-call path today (code map)

| step | where | what is encoded |
|---|---|---|
| user turn | `engine._on_user_turn` (~1270) | `backend.encode([user_message])` → turn cache (`_prompt_vectors`, bounded 34) + goal EMA (`update_objective`) |
| tool end | `engine._on_tool_end` (1134–1189) | `pulse.handle_post_tool_call` → capsule text `"{tool} {operation} {status} {bucket}"` (activity_encoder.py:99) → 1 ONNX encode |
| bank write | `prototypes.record_tool_end` (177–211) | ok→good, error→objective_friction; stores the **relevance (prompt) vector if cache hit, else the capsule vector** (`:209` fallback); FIFO cap 8/tool |
| feedback write | `prototypes.record_feedback` (213–226) via collector | explicit phrase → good/friction with the turn's prompt vector shared across the turn's tools |
| lane score | `pulse/matrix.py` (mirrored in dashboard) | cosine(goal EMA, own bank) + support; bubbles on hysteresis-gated transitions |
| adoption gate | `adaptation/rules.evaluate_rules` (injection.py:112) | fresh prompt vector vs per-tool banks; good ≥0.6 & support ≥3; friction ≥0.4; ≤1 instruction/turn |

MiniLM facts (from the installed manifest, not memory): 384-d, 12 layers,
mean pooling with attention mask, L2-normalized, `max_sequence_length=128`,
multilingual XLM-R tokenizer (vocab 250,037). All 441 stored tier-1 vectors
measure norm exactly 1.000.

## Measured geometry

| quantity | value |
|---|---|
| anisotropy ||mean|| (441 tier-1 vectors) | **0.641** (isotropic ≈ 0.048) |
| intra-bank pairwise cosine, good | patch 0.985 · terminal 0.957 · execute_code 1.000 · read_file 1.000 |
| bank entries byte-identical to a capsule vector | **27/46 (59%)** |
| goal↔good-bank best cosine (16 tools) | 0.078–0.422; support≥3 tools: 0.109–0.239 |
| capsule-domain vs prompt-domain entries, goal cosine | 0.223 vs 0.179 (same band — domain is not the whole story) |
| capsule↔capsule cosine | within-tool mean 0.828 (p5 −0.022) · cross-tool mean 0.337 (p95 0.631) |
| capsule probe → best bank tool (top-1) | 42.6% raw = 42.6% mean-centered |
| bank leave-one-out top-1 (prompt↔prompt) | 55.0% raw = 55.0% centered |
| capsules crossing good ≥0.6 vs a support≥3 bank | 109/403 (27%); ≥0.5: 38%; ≥0.4: 72% |
| turn length | median 113 chars · p90 2,020 · 14% > 700 chars (n=568) |
| adoption firings (108 dumps, Nov 6→Dec 5) | **0 instantiated** (3 template strings are test-code echoes) |

Interpretation of the three defects:

- **D1 — domain pollution.** Banks should be prompt-domain (record_tool_end
  docstring says so, prototypes.py:183-187), but 59% of persisted entries are
  operation-domain capsule vectors — the `:209` fallback (`add_good(tool,
  capsule)`) fires whenever the turn cache misses, and every pre-fix entry
  predates the relevance path. Cross-domain cosines (goal↔capsule entries,
  mean 0.223) sit in the same low band as same-domain ones — so D1 alone
  doesn't explain starvation; D3 does.
- **D2 — degeneracy.** Intra-bank ≈1.0 means the 8-slot FIFO stores one
  operation text up to 8 times. "Support 8" is really support 1. Best-cosine
  to such a bank is cosine to a single centroid — noisy and uninformative.
- **D3 — threshold scale + query dilution.** (a) 0.6/0.4 are paraphrase
  similarities; this workload's task-prompt cosines live at 0.1–0.42, so
  gates almost never pass regardless of domain. (b) The GOAL lane scores
  against an EMA objective (update_objective), which drifts toward the
  prompt centroid and compresses cosines further; the adoption gate scores
  the fresh prompt (better) but against degenerate banks (D2).

## Freeze context (prerequisite, from the prior inspection)

Bank/capsule persistence stopped 2026-11-19 (prototypes last ts 07:06,
capsules 01:18, `pulse_operations` 0 rows) while events/portrait/patterns/
goal stayed live; zero errors logged on the tool_end path. Timeline:
relevance fix `faf5e7e` Nov 18 09:44 → strict descriptor trust-gate
`c2d6d31` Nov 19 01:09 → capsule freeze 01:18 → bank freeze 07:06. Root
cause still unproven (needs a live child probe — see prior report). Until
persistence resumes, every alignment fix below is moot: nothing new enters
the banks.

## Alignment plan (ranked, for the coding session)

1. **Unfreeze tool_end persistence, then purge/replace the frozen banks.**
   The 27 capsule-identical entries and the degenerate duplicates should be
   evicted once fresh prompt-domain entries flow; banks re-fill from live
   traffic within days at current call rates (~190 ok calls/day).
2. **Prompt-domain-only good/friction; kill the capsule fallback.**
   `record_tool_end:209` — on cache miss, encode the turn's user message
   from the event payload (present at feed time; scrubbed only after
   persist+feed, metrics.py:433-436) instead of falling back to the capsule
   vector. Keep capsule vectors exclusively in `pulse_capsules` and the
   objective_friction bank (operation health is genuinely operation-domain).
3. **Dedupe on add.** Reject a new bank vector with cosine > 0.98 to any
   existing entry in that bank (prototypes.add). Turns support counts into
   real evidence and frees FIFO slots for diverse prompts. Measured basis:
   current intra-bank ≈ 1.0.
4. **Domain-tagged provenance.** Extend the v8 `(backend, model_version)`
   tuple with the text domain (`:prompt` / `:op`). The readiness gate
   already keys on provenance (`_provenance_of`, prototypes.py:125-136) —
   make prompt queries score only prompt-tagged entries, capsule queries
   only op-tagged ones. Note: all 47 tier-1 bank rows currently carry
   `model_version=NULL` and `_pulse_vector_space()` hardcodes
   `"model_version": None` — provenance is coarser than the design intends.
5. **Margin-based adoption gate + recalibrated floors.** Replace absolute
   0.6/0.4 with: best-tool cosine ≥ floor (start ~0.25, from the measured
   0.1–0.42 task band) AND best−runner-up margin ≥ δ (start ~0.05–0.1).
   Basis: leave-one-out top-1 is only 55% overall, but the high-margin
   subset is where precision lives; absolute thresholds at paraphrase scale
   measure nothing on task prompts. Calibrate δ from the LOO margin
   distribution once prompt-domain banks have ≥3 diverse entries/tool.
6. **Post-call composite capsule (operation-domain only).** Enrich the
   capsule text within the privacy schema: operation descriptor + status +
   result-arity class (`result_type`/`result_chars` already ride the event).
   This sharpens objective-friction/ops banks (capsule↔capsule within-tool
   0.83 vs cross-tool 0.34 already separates) without touching prompt-domain
   preference banks. Do **not** mix prompt text into the capsule string.
7. **Lane queries: fresh prompt alongside EMA goal.** Score GOOD/FRICTION
   lanes against the last-turn prompt vector (already cached) in addition
   to the EMA objective; display both. The injection gate already uses the
   fresh prompt — lanes should match the gate's geometry or users will keep
   reading empty lanes while the gate (post-fix) fires.

Explicitly **not** recommended (measured): global mean-centering
(all-but-the-top) — zero accuracy change, worse goal alignment; raising
min_samples — support is already the binding gate at cap 8 with duplicates;
chunk-pooling for truncation — only 14% of turns truncate, head capture fits
this user's style; revisit only if long-form prompts become dominant.

## Unproven / open

- Freeze root cause (prior report's probe plan stands).
- Whether the 19 non-capsule-matching entries are truly prompt-domain:
  exact-match proves the 27; the 19's goal-cosines (0.179) don't separate
  them from capsule entries, so their domain is asserted by code path, not
  by measurement.
- The 42.6% capsule-probe top-1 despite 0.83 within-tool cosine: banks are
  ≤8 near-identical centroids; single-capsule outliers (p5 −0.022) flip
  argmax. Needs the dedupe fix before re-measurement means anything.
- Multilingual mixing (RU/EN) effects on cosine scale: unmeasured; the
  prompt vectors themselves are not persisted with text, so this needs a
  live encode probe, not DB archaeology.
