# ONNX owner A-cutover — host_child owns the Tier-1 worker

Date: 2026-12-17 · status: **A-cutover shipped, gated OFF by default** ·
destructive switch: **code complete; owner flips the key + restart-all to
verify live**

## Root cause (confirmed, live data 2026-12-17)

- The shared multiplex **gateway** (pid 7276, `hermes_cli.main … gateway run`)
  registers the plugin in-process (home-pin namespaced module) and runs the
  live perception path: hooks → `metrics.start_worker()` (daemon thread) →
  `engine.on_events` → `backend.encode` → `worker_client.get_shared_client()`
  → `Popen(onnx venv, worker.py)`. The worker is a KILL_ON_CLOSE **job member
  of the gateway**; the registry records `owner_pid = os.getpid() = 7276`.
- The gateway **churns pid on every restart/park/wake**. Each churn: old owner
  gone → reaper reaps the worker ("owner gone") → new gateway respawns → the
  re-exec'd model child (below) re-stacks. This is the "owner superseded /
  борьба за гейтвей" flap.
- Double process, wrong tracking: `Popen` returns the **launcher** 19876
  (≈3 MB, model NOT loaded) which re-execs the **real model runtime** 34056
  (≈770 MB, int8 MiniLM loaded). The registry + watchdog track **19876**, so
  the reaper/sweep manage the wrong pid; 34056 is untracked and can stack.
- **host_child** (29936/24860, `python -m hermes_cli.plugin_host_child`) is
  the stable isolated dashboard child. Per `dashboard/plugin_api.py` it is
  "no live engine / no agent half" → today it is read-only (DB/D3 fallback)
  and does **not** compute Tier-1 perception.
- stdio protocol is per-spawner (pipes belong to the Popen parent) → a second
  process **cannot attach** to another's worker. So "gateway stops spawning"
  and "host_child computes Tier-1" are inseparable: take the worker away from
  the gateway and, unless host_child computes, Tier-1 is simply lost.

## Target architecture (option A, owner-confirmed)

- **host_child = sole owner + spawner of the ONNX worker** (stable pid for the
  whole dashboard session; survives gateway restart/park → no churn).
- **gateway = Tier-0** for perception encode (does not spawn/own the worker).
- **host_child computes Tier-1 perception** (the live engine + on_events move
  to the isolated child), writes portrait/pulse to the profile DB as today.
- Registry tracks the **real** model worker (not the launcher); the reaper is
  churn-tolerant; no untracked dup stacking.

## Code touch points

1. `perception/worker_client.py` — **SHIPPED (inert-safe):**
   - `_process_role()` → `'host-child' | 'gateway' | 'direct'`.
   - `_should_own_onnx()` → True except the multiplex gateway.
   - **Owner-gate switch (A-cutover, gated OFF by default):**
     - `_owner_gate_enabled` (module global, default False) + `set_owner_gate()`
       + `owner_gate_enabled()`.
     - `_spawn()` short-circuits: `if _owner_gate_enabled and _process_role()=="gateway"`
       → `Tier1Failure("owner-not-this-process", …)` BEFORE interpreter/Popen,
       so no worker is ever spawned here; the Tier-1 failure path degrades the
       encode to Tier-0 (backoff-bounded, no flap).
     - Flipped by the live C4 key `perception.onnx_owner_gate` (default False):
       `engine._get_backend()` follows it each backend resolve via
       `set_owner_gate(bool(live.get("perception.onnx_owner_gate")))`.
     - **OFF by default = zero behaviour change = no Tier-1 loss.**
   - Tests: `tests/test_onnx_owner_role.py` (11 green: 7 role + 4 gate).
2. `perception/worker_client.py :: get_shared_client()` / `_spawn` — **gated**
   (see 1): when the owner flips `perception.onnx_owner_gate` ON, the gateway
   role no longer Popen's; host-child/direct spawn as today but should record
   the **real** worker pid (see 3) + the **stable** owner.
3. `perception/worker_client.py :: _spawn` / `_record_worker` — **SHIPPED:**
   track the real model runtime, not the launcher:
   - `_detect_model_child(launcher_pid, interpreter)` resolves the re-exec'd
     model child (the live onnx-venv worker pid that is not the Popen'd
     launcher; single-candidate only, ambiguous -> None, never raises).
   - `_record_worker(model_dir, worker_pid, model_pid=None)` tags the model
     child on the SAME registry entry (a `model_pid` field), so the sweep
     protects it and the reaper terminates it alongside the launcher.
   - `_spawn()` detects the child after the ping (model loaded) and rewrites
     the entry with `model_pid`. Sweep + reaper both now read `model_pid`.
   - Belt: job membership (inherited) still hard-kills launcher + model child
     on owner death; the reaper/sweep now cover the tagged child too.
4. `__init__.py :: register(ctx)` + `metrics.start_worker()` + engine hooks —
   **the big functional move (owner's coding session):** make the **isolated
   host child** run the live perception (on_events / encode), not the gateway.
   Concretely: the gateway persists agent events to the `events` table as
   today; the host child polls the DB for new events, runs `engine.on_events`
   (Tier-1 via its owned ONNX worker), and writes portrait/pulse to the
   profile DB. Reconcile the "no live engine / no agent half" design note +
   the home_pin split-brain guard (`__init__.py:143-148`): the child must
   resolve the owner profile's data root deterministically (home pin) so its
   ONNX env + model dir are the named profile's, not the default home.
5. `perception/worker_client.py :: _reap_stale_workers` — churn tolerance:
   - Do **not** reap a live worker solely because the owner pid changed
     (gateway restart). Reap only on (a) owner truly dead AND worker
     orphaned, or (b) same-owner prior generation, or (c) cross-owner
     split-brain (already handled by the canonical delegation, lines 54-57).
   - This removes the "superseded at every startup" flap.

## Flip procedure (owner)

1. ~~Implement the host_child live-engine (touch point 4) + real-worker
   tracking (touch point 3) + churn reaper (touch point 5)~~ — **DONE**
   (shipped gated OFF by default; see Sequence 3–6).
2. POST `/settings` `{ "settings": { "perception.onnx_owner_gate": true } }`
   (the C4 key is accepted; persisted to the durable store; the engine + the
   host-child poller + the gateway persist-only gate all live-follow it).
3. Run `restart-all` → verify the live checklist below.
4. Rollback (if Tier-1 stops populating): POST the key back to `false` +
   restart-all. The inert primitive + events-cap + A-cutover commits stay
   (safe; OFF by default).

## Sequence

1. [x] Ship inert-safe role primitive + tests.
2. [x] Ship the owner-gate switch + C4 key + engine live-follow + 4 gate
   tests (gated OFF by default = no behaviour change).
3. [x] Track the real model worker: `_detect_model_child` + `model_pid`
   registry tag; sweep protects + reaper terminates the tagged child.
   (tests: test_onnx_real_worker_tracking.py, 10 green.)
4. [x] **SHIPPED (gated OFF by default):** host-child live engine — the
   isolated host child now polls the gateway-persisted `events` table and
   feeds a live engine's `on_events` (Tier-1 via its owned ONNX worker);
   the shared gateway degrades to PERSIST-only (no double-compute); home pin
   already resolves the child's data root. New: `perception/poller.py`
   (`PerceptionPoller` — persisted high-water `id` cursor, skip-history
   bootstrap, batch-bounded, live-gate-inert, I/O-free start), the
   `events.operation` column (schema v13; the C6-safe sanitized descriptor so
   the child reconstructs the gateway's exact descriptor), `metrics`
   persist-only gate, and the `register()` host-child wiring. Tests:
   `tests/test_perception_poller.py` (7 green).
5. [x] **SHIPPED:** churn-tolerant reaper — with the stable-owner gate the
   gateway's pid churn never enters the registry (the gateway is not the
   owner), so a live stable owner's current-generation worker survives a
   reaper run. Locked by
   `test_reaper_keeps_stable_owner_current_generation`.
6. [x] `pytest` green (846 passed, 9 skipped). **Remaining: owner flips
   `perception.onnx_owner_gate` true.**
7. **Owner runs `restart-all`** → verify the live checklist below.

## Live verification (owner, after restart-all)

- ONNX registry: exactly **one** entry, `owner_pid` = a `plugin_host_child`
  pid (NOT the gateway pid), `worker_pid` = the ~770 MB model process.
- Process tree: the ONNX worker is under a host_child, not the gateway; no
  untracked second `worker.py` child.
- Logs: **no** `owner superseded` / repeated `reaped ONNX worker` lines
  across gateway restart/park cycles.
- data.db: Tier-1 portrait/pulse **still populating** (perception_available
  true, friction/goal lanes moving) — proves host_child carries Tier-1.
- `data.db` size shrinking toward ~1.5 MB (events cap, separate commit).

## Risks + rollback

- **Tier-1 silently lost** if the gateway degrades but host_child does not
  take over computation (step 4 not complete/verified). Mitigation: step 4
  must land **with** the gate (step 2), and the live checklist's
  "portrait/pulse still populating" is the tripwire. Rollback = revert the
  A switch (registry + gate + reaper) in one commit; the inert primitive and
  the events-cap commit stay (they are safe).
- Real-worker detection (step 3) is heuristic (re-exec); guard: never record
  a dead pid; fall back to the Popen'd pid.
- All of the above is **not** verifiable without the owner's restart-all; do
  not mark "done" until the live checklist passes.
