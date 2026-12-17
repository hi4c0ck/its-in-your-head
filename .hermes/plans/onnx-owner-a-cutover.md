# ONNX owner A-cutover — host_child owns the Tier-1 worker

Date: 2026-12-17 · status: **mapped + key primitive shipped (inert-safe)** ·
destructive switch: **ready to execute on owner go, needs restart-all to verify**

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
   - `_should_own_onnx()` → True except for the multiplex gateway.
   - Tests: `tests/test_onnx_owner_role.py` (7 green).
2. `perception/worker_client.py :: get_shared_client()` — **A switch (destructive):**
   - At spawn time, if `_process_role() == "gateway"`: do **not** Popen.
     Raise `Tier1Failure("owner-not-this-process", …)` so
     `OnnxMiniLMBackend._get_client()` → `fallback_to_tier0` degrades that
     encode to Tier-0 (the Tier-0 fallback already exists).
   - If `_process_role() in ("host-child", "direct")`: spawn as today, but
     record the **real** worker pid (see 4) and the **stable** owner.
3. `perception/worker_client.py :: _spawn` / `_record_worker` — track the real
   model runtime, not the launcher:
   - After `Popen`, resolve the actual model-loading child (the re-exec'd
     grandchild / the child whose image is the onnx venv python and whose
     RSS grows) and record **that** pid in the registry + point the watchdog
     + job membership at it. (Fallback: keep the Popen'd pid if the re-exec
     cannot be detected — never record a dead pid.)
   - Belt: job membership + watchdog must target the real worker so a hard
     kill of the owner still reaps the 770 MB model process, not just the
     3 MB launcher.
4. `__init__.py :: register(ctx)` + `metrics.start_worker()` + engine hooks —
   **the big move:** make the **isolated host child** run the live perception
   (on_events / encode), not the gateway. Concretely:
   - Gate the gateway's perception computation so it does not Tier-1 encode
     (Tier-0 only); let the isolated child own the metrics worker + engine
     on_events that feeds the ONNX worker.
   - Reconcile with the "no live engine / no agent half" design note and the
     home_pin split-brain guard (`__init__.py:143-148`): the child must
     resolve the owner profile's data root deterministically (home pin) so its
     ONNX env + model dir are the named profile's, not the default home.
5. `perception/worker_client.py :: _reap_stale_workers` — churn tolerance:
   - Do **not** reap a live worker solely because the owner pid changed
     (gateway restart). Reap only on (a) owner truly dead AND worker
     orphaned, or (b) same-owner prior generation, or (c) cross-owner
     split-brain (the two-module case, already handled by the canonical
     delegation at lines 54-57). This removes the "superseded at every
     startup" flap.

## Sequence

1. [x] Ship inert-safe role primitive + tests. (done, this commit)
2. [ ] Implement `get_shared_client` gate (gateway → Tier-1Failure → Tier-0).
3. [ ] Track the real model worker (registry + watchdog + job membership).
4. [ ] Move live perception (metrics worker + on_events) to the isolated
   host child; gateway degrades to Tier-0. Reconcile home-pin data-root.
5. [ ] Churn-tolerant reaper.
6. [ ] `pytest` green; unit-level owner-role + registry tests.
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
