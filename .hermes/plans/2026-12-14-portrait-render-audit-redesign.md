# Portrait render audit + redesign (2026-12-14)

Scope: how the final portrait image is built in the live pane
(`desktop/plugin.js` + `desktop/portrait-engine.mjs`), measured costs,
vulnerabilities/drift, and a phased redesign so further portrait work
lands on one live path instead of three.

Companion: `PORTRAIT-AUTHORING.md` (template contract — still valid for
the engine), `MOVEMENT-CONTRACT.md` (stages 1–5, engine-level DONE).

## What actually renders today (the three truths)

1. **Live pane (both compact dock AND expanded studio): brick canvas.**
   `IyhPortraitCompact` and `IyhPortraitStudio` both mount only
   `<canvas>` driven by `useIyhBrickCanvas` (12 fps rAF throttle):
   per-frame `iiyhBrickCanvasDraw(ctx, w, h, frame, seed, cov,
   focusShift)` over a coverage grid rasterized ONCE per
   template/invert change from `buildPortraitSvg({}, {clock: 0})` —
   the REST template drawing, no live data. Live axes/portrait data
   never reach the visible image; only template choice + INK invert +
   shimmer/focus-shift/glitch animation move pixels.
2. **Dead SVG path:** `buildIyhPortraitMarkup` (buildPortraitSvg +
   `applyBrickMaskToSvg` brick-rect string) has **zero callers** in
   plugin.js. The whole live-apply machinery (pane poll clock,
   movementFor/expressionFor/partTransforms per poll) feeds this dead
   path, and the tuner's pixel acceptance validates it.
3. **Engine source of truth** (`portrait-engine.mjs`, spliced into
   plugin.js by `tools/build-inline-engine.mjs`): pure, deterministic,
   well-escaped — but see V1: it had silently diverged from the
   shipped inline copy.

## Measured costs (2026-12-14, node bench on this machine)

| Path | Cost |
|---|---|
| `buildPortraitSvg` compact (3 templates) | 0.25–0.44 ms/build, 5.0–11.7 KB, ~31–77 elements |
| `buildPortraitSvg` studio | 0.24–0.52 ms/build, ~10–12 KB, ~73–79 elements |
| `iiyhJBrickRects` (dead SVG brick string) | **5.64 ms/call, 335 KB string, 4136 `<rect>`** |
| Canvas frame (studio, pool=1) | full 214×240 grid scan (51,360 cells, `pow` per lit brick) + ~3.5k fillRects @12fps |
| Canvas frame (compact 48px) | LOD pool up to 6 → ~1.4k pooled cells @12fps |
| Rasterize coverage (template/invert switch) | Image decode + 720×760 getImageData + 51k-cell reduce, one-time tens of ms |
| Polls (all `refetchIntervalInBackground: true`) | /portrait 850 ms, /pulse 2 s, /metrics+/drift 5 s — forever, incl. backgrounded dock (correlates with plugin_host_child CPU burn) |

Engine string-building is NOT a problem. The costs are: duplicated
canvas loops (strip always mounted + studio when expanded), full-grid
scans per frame, and unconditional background polling.

## Vulnerabilities / defects

- **V1 — source-of-truth drift (fixed 2026-12-14, gate added).**
  Inline copy in shipped plugin.js had spec-§5 geometry
  (`deviation = 2V−1`, confidence never folded in; fix c11bb42,
  v0.1.23) while `portrait-engine.mjs` kept `deviation * c`
  (Stage-1 aa07d80). Editing the wrong side shipped the wrong
  geometry; NO CI gate caught it (no portrait suites, no drift check
  in CI). Fixed: `.mjs` aligned to spec, rebuild is a no-op,
  tuner regenerated, CI now runs the drift gate + every
  `test_desktop_*.mjs` suite.
- **V2 — live data does not reach the visible portrait.** Coverage is
  rasterized from `{}` rest data; `buildPortraitSvg` live calls are
  dead. Any future portrait-data fix lands on path (2) and changes
  nothing on screen — the exact class of the Dec-12 "old portrait"
  complaint. Tests pin the dead path's determinism/motion while the
  live path (canvas) has no equivalent axis-reactivity tests.
- **V3 — security posture is otherwise sound, keep it that way.**
  Engine: `esc()` whitelists ids to `[A-Za-z0-9_-]{≤48}`, `cssColor`
  accepts only `#rgb/#rrggbb` else fallback, `xmlText` escapes text,
  numeric formatter `f()` toFixed(2). Rasterize loads SVG via
  `<img>` (script-free context) ✓. `dangerouslySetInnerHTML` used
  once (hidden atlas defs, internal constants). Residual risks:
  `buildPortraitSvg` THROWS on unknown template id (rasterize
  catches → baked fallback ✓; any future direct caller must catch);
  `template.render` is arbitrary code by design (same trust domain);
  selected-template id is settings-DB-controlled — keep the
  catch-all fallback path when adding new callers.
- **V4 — frame-loop leaks/perf.** Canvas loops clean up correctly
  (cancel rAF + RO disconnect ✓), rAF auto-pauses when the tab is
  hidden ✓. But: two independent loops (compact + studio) can run
  simultaneously; each rescans its grid every frame even when
  coverage/seed/frame-bucket unchanged; `secs = frame/60` in
  `iiyhBrickCanvasDraw` assumes 60 fps while frames advance at
  12 fps → dither drift oscillation runs 5× slower than its
  constants intend (50–70 s periods instead of 10–14 s).
- **V5 — poll waste.** Portrait poll at 850 ms with
  `refetchIntervalInBackground: true` recomputes /portrait in the
  dashboard child forever. The clock-advance design needs the poll,
  but only while the pane is visible; React Query already pauses
  on window blur — backgrounded-but-visible dock tabs still pay.
- **V6 — duplication/sync burden.** 426 KB single-file pane; engine
  block (~103 KB) duplicated into tuner HTML (regenerated 2026-12-14,
  sha ccf077f33c67); brick block incl. baked coverage duplicated
  across 4 live copies — the Nov-11-stale-copy incident class.
  Any pane change must sync all copies + rebuild inline + regen
  tuner (PORTRAIT-AUTHORING §9 gates) — easy to miss one.
- **V7 — dead-code gravity.** `buildIyhPortraitMarkup`,
  `applyBrickMaskToSvg`, `iiyhJBrickRects` (335 KB string builder),
  `portraitDataUrl` have no live callers. They still get edited,
  tested, and can regress silently — or be mistaken for the live
  path by the next editor (as nearly happened in this audit).

## Target design (phased, each phase independently shippable)

### Phase 0 — integrity (DONE 2026-12-14)
- `.mjs` aligned to spec geometry; rebuild no-op; tuner regenerated.
- CI: drift gate (`build-inline-engine` + `git diff --exit-code`)
  + all `test_desktop_*.mjs` suites.
- Gate: CI green; strip pin re-baselined with reason comment.

### Phase 1 — one live path, explicit
Decide the brick aesthetic stays (owner-locked J field). Make the
canvas THE portrait renderer in code structure, not by accident:
- Delete `buildIyhPortraitMarkup`/`applyBrickMaskToSvg`/
  `iiyhJBrickRects`/`portraitDataUrl` from the pane (keep engine
  builders — rasterize still needs `buildPortraitSvg`), OR keep
  them behind a named `IYH_SVG_PORTRAIT` flag defaulting off for
  one release. No silent dead code either way.
- Move brick canvas code into a named block with its own START/END
  markers (like PORTCLOCK) so tests can extract+pin it.
- Fix `secs = frame/60` → use real elapsed ms/1000.
- Single frame director: one rAF loop service shared by compact +
  studio canvases (register/unregister), pause-all on
  `document.hidden`, skip draw when (frame, seed, coverage,
  modulation) unchanged since last presented frame.
- Gate: existing suites green; new unit pins for director
  pause/dirty-skip (extracted-block style like portrait_clock).

### Phase 2 — live signal into bricks (analytic modulation)
Keep per-template coverage (static silhouette). Feed live data by
modulating bricks analytically — no re-raster per poll:
- At rasterize time also rasterize (or derive from template defs)
  per-part region masks: gaze/brow/mouth/head/shoulder bounding
  boxes in cell coordinates (template parts already declare
  regions in viewBox units — reuse them).
- Per poll, compute `expressionFor(model, template)` once in the
  pane (already pure/deterministic) and pass a compact modulation
  vector to the draw: per-region gain (1 + k·channel), drift
  amplitude ∝ signalStrength, focus-shift weighting ∝ friction
  evidence. Rest data → modulation = identity → byte-identical
  rest field (rest invariance preserved).
- Cost: one engine `buildPortraitModel`+`expressionFor` per poll
  (~0.3 ms measured class) + per-cell gain lookup from a small
  region-id grid (precomputed Uint8Array, no per-frame geometry).
- Tests: determinism (same poll sequence → same frames), rest
  invariance (neutral data → baseline field), channel→region gain
  direction, 48px visibility re-measure via tuner (extended to
  canvas raster, not only SVG).
- Alternative considered: periodic re-raster per poll (Image
  decode + 720×760 reduce ≈ tens of ms @0.85 s cadence) — rejected
  as default; keep as possible studio-only enhancement behind flag.

### Phase 3 — optional studio fidelity
If owner wants the line drawing back in the expanded view:
revive SVG studio ONLY there (compact stays bricks), gated by the
Phase-1 flag, with `iiyhJBrickRects` either deleted (pure SVG) or
capped (pool ≥2 → ≤~1k rects). The 335 KB/4136-rect string at
850 ms cadence is not shippable as-is.

## Non-goals
- No new perception machinery (controls derive only from existing
  six axes + confidence — PORTRAIT-AUTHORING §10 stays).
- No catalog/version moves in these phases.
- No renderer rewrite to canvas-2D paths / WebGL — brick field is
  the locked aesthetic; the fix is plumbing + scheduling.

## Adaptation observation (2026-12-14)
Live DB has NO `adaptation_stats` meta key: zero persisted injections
ever. Behavior unchanged by the Dec-14 lanes (new backend code loads
at gateway/plugin restart; relevance-attach is in-memory only and
rules scoring ignores unknown capsule keys). After restart, watch
`meta.adaptation_stats` — the first fires, if any, will come from
banks finally accumulating (Lane A) under tier-0 thresholds whose
adoption gates (0.6/0.4) remain uncalibrated (known G2 follow-up).

## Update 2026-12-14 (evening): new BG + volume shipped

Owner report: the left moving panel degraded into stretched noise after
~1.5 min. Root cause: the two-panel ground slid value-noise fields along
+X only with amplitude = half the grid, `secs = frame/60` at 12 fps
stretched periods 5x, and fractional sampling smeared features.

Shipped instead (live canvas path only; engine untouched):
- **Unified ordered-dither BG, no positional slide.** Pattern is a pure
  function of cell coords (static forever): FAR = coarse 4x4-cell hash
  blocks, NEAR = fine Bayer-4; only thresholds breathe (antiphase sine,
  real seconds — `secs = frame/(IYH_BRICK_FPS||12)` fixes the old
  `frame/60` bug — 18 s / 7 s). Parallax depth now reads from antiphase
  shimmer + volume, not motion. Verified numerically (node bench, fake
  ctx): corner ground Jaccard 0.91 between t=0 and t=300 s; no NaN at
  frame 120000 (~2.8 h).
- **Volume via distance field.** Rasterize now also returns a depth grid:
  exterior flood from the border over non-line cells; interior BFS
  distance-to-nearest-line, normalized (center = 255). Draw: interior
  bricks light by deterministic speckle (`hash < grade*0.9`) with alpha
  `step7(0.15 + 0.6*grade^1.3)` — center dense+bright, rim sparse+dim,
  no fill. Bench: center mean alpha 0.40 vs rim 0.33 (rim far sparser).
  Baked fallback carries depth=null (void interior) until the template
  raster resolves, same as coverage today.
- Tunables: `IYH_J.groundAmp`, speckle seed +55, grade curve inline in
  the VOLUME branch; BG breathing periods inline (`brFar`/`brNear`).

Still open from Phase 1: dead SVG path removal (`buildIyhPortraitMarkup`
family + now-unused `iihyJNoise`/`iihyJWave` helpers in the pane) and the
single frame director (compact+studio still run separate rAF loops).
Deliberately not bundled into this batch (visual acceptance first).

Owner feedback same evening: pure breathing read as "no movement" (the
old offset existed so time is seen flowing), and v1 volume read as noise
without region separation or face emphasis. v2 (same day):
- Visible time flow: bounded INTEGER cell offsets (sine-quantized,
  FAR +-5 cells/44 s, NEAR +-3/19 s, antiphase) + a traveling diagonal
  sheen band (9 s). Pattern always sampled at whole cells = crisp, and
  ping-pong = nothing accumulates. Bench: corner Jaccard t0 vs t+10 s
  0.69 (motion visible), t+300 s 0.83 (bounded/returning).
- Volume RINGS: depth grade quantized to 5 rings with discrete alpha
  [0,.30,.48,.66,.85] and Bayer density — topographic region separation
  instead of speckle. Plus FACE CORE in `iihyJDepthField`: radial falloff
  around the deepest interior point (medial center) lifts the face area.
  Bench: depth center 255 vs rim 72; center mean alpha 0.57 vs rim 0.32.

Owner v3 same evening: "move stronger — feel a universe falling away
behind us" (DarkSynth-at-work immersion) and "you inverted my idea: the
face must carry LESS tone, exactly the opposite". v3:
- Endless INTEGER drift: FAR 1.4 cells/s, NEAR 3.1 cells/s diagonal
  (2.2x parallax), sheen strengthened. Safe forever: pure hash sampling
  at integer coords (the old failure was fractional sampling, not motion).
  Bench: corner Jaccard t0 vs +10 s 0.73, no NaN at frame 120000.
- INVERTED volume: depth byte = interior TONE grade = 255*(1-grade) —
  0 at face core, 255 at rim; rings on tone (rim dense+bright, center
  faint), interior ground suppressed toward the core (35%). Bench:
  depth center tone 0 vs rim 183; center mean alpha 0.13 vs rim 0.65.

Owner v5: diagonal sweep read as aggressive VERTICAL stripes (irritating
over long work) — back to the file's HORIZONTAL aurora ribbons; plus the
v4 face zone was wrong at the features (ellipse cut brow ends/mouth
corners; deepest-point anchor jumps to pockets between strokes).
- BG v5: two horizontal sine ribbons (centers roll across rows in
  opposite phases, asymmetric falloff sharp-front/soft-tail) shaped by
  counter-drifting noise under the pendulum. No diagonal sweep stripes.
- FACE ZONE v5: feature strokes = line components that never touch the
  exterior (silhouette outline is one touching component — dilation
  tricks failed on stroke thickness); central-band components union into
  a bbox expanded by margin, SUPERELLIPSE shape, whitening only inside
  the silhouette. Template zone (when present) unions on top; without
  one, features alone define the zone (fallback ellipse abandoned there
  because its anchor inflates to the whole silhouette). Bench: brow-eye
  gap whitened, mouth corner whitened, rim/exterior not; suites green.

Owner v4 (with pixel-aurora-playground attached): "start over" — BG must
be a SHARP oncoming counter-parallax (two layers at different speeds +
reverse pullback with shading, not a plain flow); face center maximally
whitened (least effects, features readable), outer parts (hair/body)
noisier for volume. Note: an aurora attempt from the interrupted turn was
found uncommitted in the tree; merged with the face-ellipse fix into one
coherent v4 (previous depth encoding 1..255 superseded).
- BG = owner's aurora adapted to the pooled grid: bricks STATIC; two
  value-noise subfields counter-drift under one bounded pendulum
  (dOffX/dOffY, opposite signs/shear = встречный параллакс), two ribbon
  bands sweep the diagonal in OPPOSITE directions each with a dim wake
  trailing its front (обратная оттяжка: shade *= 1-0.45*wake), grain tile
  steps every 0.62 s, faint base field 0.055 so voids never go empty.
  Motion is light rolling between fixed cells (step7) — nothing slides,
  nothing smears. Pendulum pace tsA = secs*0.45 (sharper than the
  example's 0.28 default).
- FACE WHITENING: iihyJDepthField now also returns a face mask — ellipse
  around the deepest interior point of the UPPER 55% of the silhouette
  bbox (head/face above shoulders). Inside: NO ground, NO volume — only
  feature line bricks render. Outside contour interior: inverted tone
  rings + coreFade ground suppression toward the core. Bench: face
  center 0 rects (was alpha 0.13 mean), rim tone 183 retained; suites
  green; rects stable ~5.3k across frames 0..120000, all finite.

Owner v5 (e468f37): diagonal sweep read as aggressive VERTICAL stripes —
back to the file's HORIZONTAL aurora ribbons; face zone bug: ellipse cut
brow ends/mouth corners and the deepest-point anchor jumped to pockets
between strokes. Feature zone from interior line components never
touching exterior (= eyes/brows/nose/mouth), superellipse, interior-only.

Owner v6 (b2dabca): (1) iihyJNoise Math.floor — `x|0` truncation sampled
wrong cells at negative coords (left-edge first-blocks overlap/clamp
artifact under dOffX<0). (2) Aurora ribbon bases MIGRATE over full height
(travel +-42% pm, antiphase) at lowered gains + per-column gain
(heterogeneous, Matrix-like). (3) Face zone = feature-stroke bbox ALONE
(template head/jaw boxes whitened hair too; outer parts keep tone).

Data-highlight (50d7bb4): partGrid from template part regions
(head/jaw/shoulders/hair_mass) at rasterize; per-poll activity from
engine partTransforms magnitude (normalized /6, smoothed 0.08/frame);
lit bricks of active parts glow up to +60% alpha. Bench on/off
0.214 vs 0.198 mean alpha.

Ink=false shadow (455cb91): inverted graphite moves the dark ink to
primary lines (eyes/mouth/brows live in the main contour there). Aurora
ground x0.35 + volume rings x0.5 (still migrating = animated shadow,
never removed); lit contour bricks get visibility floor 0.4 x1.08 so
features survive above the damped field.
