# ONNX shared daemon (Option S) — binding fix within the Hermes multiplex

Date: 2026-12-17 · status: **SHIPPED + live-E2E verified (owner-confirmed G1–G3 + control surface)**
Supersedes the per-profile host_child A-cutover tail (poller + `events.operation` v13) — see the
"Rollback" section: we **supersede, do not destructively delete** (privacy invariant + reaper kept).
This also closes the open A-cutover points: G1 tremor-survival + clean-close and G3 compactness are
delivered by the WMI-spawned shared daemon; the 4/6 "continue" items are folded in here.

## Decision
One **shared ONNX daemon** (one model load) + **named-pipe IPC**, owned/stable within the
Hermes multiplex, replacing "one worker per profile". Shared **compute** only; all
**state stays per-profile**. Owner confirmed all open items.

## Guarantees (owner-confirmed)
- **G1 — one process, survives tremors, closes on general exit.**
  - Daemon spawned via **WMI `Win32_Process.Create`** → parent = WMI provider host
    (NOT the gateway) → **not a member of the gateway's KILL_ON_CLOSE job** → gateway
    crash/respawn does **not** kill it (tremor survival).
  - Daemon's `SessionId` = **the interactive `user` Windows logon session** (same as the
    gateway), **not** Session 0. ⇒ on logoff/shutdown/reboot the OS kills it (general
    exit). **Verify on first run: `Win32_Process.SessionId` of daemon == gateway's and
    != 0; if 0 → re-spawn with the user token.**
  - One instance guaranteed: registry + **file lock** arbitrate first-spawn;
    **launch-tag** (model sha | runtime) replaces stale, never duplicates a live one.
  - **Hard:** session end → OS kill. **Backstops:** explicit `{"op":"shutdown"}` over
    the pipe (Stop control / app-exit hook) + **idle self-exit 10 min** (no clients →
    exit + unlink pipe).
- **G2 — per-profile preserved.** Shared = exactly the ONNX model + encoder (compute).
  Each profile keeps its own activity pool, signal level, colors, and portrait/metric
  snapshots in its own `data.db`. Flow: profile gathers **its** pool → sends **text** to
  the shared daemon → gets **vector** → computes/stores **its** state in **its** `data.db`.
  The daemon is **stateless** (holds the model, not per-profile state).
- **G3 — compact, non-interfering.** One model on disk (not N) and one in RAM (not N);
  daemon is stateless ⇒ zero per-profile data bloat; per-profile tables keep their caps.
  Isolation: daemon is a separate process ⇒ **a model crash never takes down the
  gateway/host_child**; on daemon failure Tier-1 degrades to Tier-0 (no crash, bounded
  backoff).

## Confirmed parameters
1. `SessionId` = interactive `user` session (= gateway's); verify != 0 at spawn.
2. idle self-exit = **10 min** (no warm-spawn; on return the first Tier-1 event lazily
   respawns the daemon, ~2–6 s one-time model reload ⇒ brief Tier-0 blip, no state loss).
3. Shared global model dir **inside the Hermes tree**:
   `C:\Users\user\AppData\Local\hermes\plugin-data\its-in-your-head\models\`
   (one physical copy; per-profile `models/` resolves here via junction/fallback;
   registry + pipe live in the same global dir). Not a system service, not ProgramData.

## Architecture
- **Daemon** (`onnx-worker/worker.py` + new `--pipe` mode): loads the shared model ONCE,
  listens on a **named pipe** `\\.\pipe\iwyh-onnx` (multi-client; `ctypes`
  `CreateNamedPipeW`, `PIPE_REJECT_PULL...` instances; per-client threads), serves the
  existing JSON-line protocol over the pipe. Idle 10 min → exit + unlink.
- **Spawn** (new `perception/daemon_spawn.py`): **WMI `Win32_Process.Create`**
  (PowerShell `Invoke-CimMethod` — no extra Python dep). First client spawns under a
  **file lock** in the global dir; losers connect. Records `daemon-<pid>.json`
  (pid, session, model sha, launch-tag, started) in the global registry.
- **Client** (`perception/worker_client.py` → new `OnnxDaemonClient`): connect to the
  pipe; if absent, trigger the guarded spawn (WMI) then connect. All profiles' Tier-1
  = lightweight clients. No per-profile Popen/stdout/stderr.
- **Engine** (`engine.py`): `perception.onnx_shared_daemon` key (default **OFF** =
  current stdio behaviour). When ON, the encoder uses `OnnxDaemonClient` (shared daemon)
  instead of the per-process stdio worker. Tier-1 → Tier-0 fallback on daemon absence.

## Control surface (owner-requested)
Dashboard routes + pane buttons for the daemon:
- `GET /api/plugins/its-in-your-head/onnx-status` →
  `{state: running|idle-exited|crashed|offline|not-started, pid, session, model_sha,
  clients, last_error, launch_tag}`.
- `POST /onnx-control` → `{action: stop|start|restart|reconnect|force-respawn}`.
  - **Stop** = clean `{"op":"shutdown"}`.
  - **Reconnect / Force-respawn** = for the "crashed and did NOT auto-recover" case
    (model missing/corrupt/interpreter): surface a visible **"ONNX offline"** indicator
    + diagnostics + reconnect button. Normal idle-exit shows "idle", not an error.

## Rollback (the per-profile A-cutover tail) — DECISION: supersede, do NOT destructively delete
The shared-daemon key is the new authoritative switch and makes the host-child
ownership path inert, so we do NOT delete the A-cutover tail. Rationale:
- **KEEP** `events.operation` column (schema v13) + the C6-safe operation
  sanitizer — it is a *privacy invariant* (`test_operation_sanitizer_privacy.py`
  asserts the column holds only the sanitized descriptor), orthogonal to the
  ONNX binding. Deleting it would lose a shipped privacy guarantee.
- **KEEP** the churn-tolerant reaper + real-worker tracking (`model_pid` /
  `_detect_model_child`) — orthogonal and still useful for the legacy stdio
  worker path; it is a no-op when no per-profile workers exist.
- **SUPPORTED-INERT** `perception/poller.py` host-child live-engine — the stable
  host child no longer *owns* the ONNX model once `onnx_shared_daemon` is ON
  (Tier-1 routes through the shared daemon, not a host-child worker). It stays
  gated OFF by default; a later cleanup pass may delete it once the shared
  daemon is proven live. No deletion now = no test churn, fully inert-safe.

## Shipped (this session)
- `onnx-worker/pipe_server.py` — multi-client Win32 named-pipe server (16
  instances, newline-framed JSON, idle self-exit, clean stop). The
  "Extra data" shutdown framing bug is fixed (accumulate a full `\n`-terminated
  line; never block-join pending ConnectNamedPipe on stop).
- `perception/pipe_client.py` — reusable client (CreateFileW + PIPE_BUSY
  retry + newline framing), transport-agnostic.
- `perception/daemon_spawn.py` — WMI `Win32_Process.Create` spawn (PowerShell
  `Invoke-CimMethod`, no new dep) + cross-process `msvcrt` file lock +
  `daemon.json` registry + `ensure_daemon()` guarded first-spawn +
  `daemon_status()` / `daemon_control(stop|start|restart|reconnect)`.
- `onnx-worker/worker.py` — `--pipe NAME --idle-exit MIN` transport mode.
- `perception/worker_client.py` — `OnnxDaemonClient` (+ process singleton
  `get_shared_daemon_client()`), returns the same `EmbedResult` shape as the
  stdio client; any daemon failure degrades to a Tier-1 failure (Tier-0).
- `engine.py` — `perception.onnx_shared_daemon` live key + `shared_daemon_live()`;
  `_get_backend()` routes Tier-1 through the daemon client when the key is ON.
- `core/settings.py` + `dashboard/plugin_api._settings_defaults()` — the new C4
  key (default False) registered in both (mirror test stays green).
- `dashboard/plugin_api.py` — control surface: `GET /onnx-status` (state +
  `shared_daemon_enabled` + `crashed`/`needs_reconnect` flags) and
  `POST /onnx-control` `{stop|start|restart|reconnect}` (blocking work runs
  off the host-child loop via `asyncio.to_thread`).
- `tests/test_shared_onnx_daemon.py` — 7 tests (framing regression,
  shutdown-stops-server, spawn command-line shape, inert status, settings key,
  engine live-switch, client singleton). All green; full suite 853 passed / 9
  skipped.

## Live E2E verified (this machine)
`onnx-worker/_daemon_e2e.py`: WMI spawn → named-pipe connect → ping → embed
(dim 384) → a SECOND concurrent client embeds → `daemon_status()` reports
`state=running, session=1` (user session, G1 confirmed live) → `stop` → pipe
gone. One model, N clients, clean stop.

## Owner stop attribution (stop-reason diagnostic, 2026-12-19)
`pipe_server.run()` exits `code=13` for **any** clean stop — idle, shutdown-op,
or an external `stop()` all share `_Server.stop()`, so `13` alone is ambiguous.
To make each owner stop attributable, `pipe_server` now records the **first**
stop reason + the requesting client PID (`GetNamedPipeClientProcessId` on a
shutdown-op) and logs `run: stop reason=<idle-watchdog|shutdown-request|
external-stop>` at the first setter and `run: exit code=13 stop_reason=…
client_pid=…` at exit. Those log writes are **gated to the production
`iwyh-onnx` pipe**, so test instances (`iwyh-test-*`) stay out of the shared log.
**Finding (owners 26768 + 31184):** production owner deaths are
`idle-watchdog (idle>=600s)` — the **by-design 10-min idle self-exit** (see
Guarantee G1), NOT an external shutdown loop; the only `shutdown-request` lines
in the log are test-origin. The transient 4–6 min short-lived owners were the
gateway-restart churn window, since settled.

## Single-owner early claim (named-mutex guard, 2026-12-19)
The `pipe_already_served` probe in `worker.py main()` has a TOCTOU window in a
**simultaneous-spawn burst**: two WMI spawners can both read "not served" before
either binds, and both would then run the expensive `verify_manifest` before the
pipe's `FILE_FLAG_FIRST_PIPE_INSTANCE` (kept as the final independent arbiter)
rejects the loser at bind time. To close that **pre-model-I/O** window,
`worker.py` now claims a **`Global\` named mutex** (`Global\iwyh-onnx-<pipe>`)
**before** `Worker()` / `verify_manifest()`:
- Keyed by the **pipe identity** (not the model hash) — the pipe *is* the
  ownership identity; no model-file I/O happens to build the name.
- **First creator owns** it for the process lifetime (module-global handle);
  every later contender sees `ERROR_ALREADY_EXISTS` → `"duplicate"` → exits
  before any model I/O. Process death releases the claim (OS closes the handle
  → the mutex is destroyed), so a replacement claims fresh.
- `CreateMutex` returns nothing / access-denied → `"claim-failed"` → **fail
  closed** (never proceed into model verification unguarded).
- `FILE_FLAG_FIRST_PIPE_INSTANCE` remains the independent final arbiter at bind
  time, so the mutex is a redundant safety layer, not the sole guarantee.
- **Test:** `test_owner_lock_multiprocess_barrier` launches N workers
  simultaneously and asserts **exactly one** enters the claim (`"owner"`) and
  N-1 exit (`"duplicate"`), plus that a fresh process re-claims after the holder
  dies. Windows-gated (`@_SKIP_NO_WIN`), runs on the `windows-latest` CI legs.

**Documented security trade-off (accepted):** the claim uses a `Global\` mutex
with a **World (WD) `MUTEX_ALL_ACCESS`** DACL (SDDL
`D:(A;;0x1F0001;;;WD)`) so a cross-session / cross-identity WMI spawner can open
the existing mutex and cleanly observe `ERROR_ALREADY_EXISTS`. The consequence:
a **different local user** can pre-create `Global\iwyh-onnx-...` and block this
worker (local DoS surface). We deliberately do **not** narrow the grant to the
spawner+worker identities — that would turn a cross-identity duplicate into an
access-denial and reopen the visibility problem — the accepted posture is
fail-closed: a blocked claim means *no owner starts* (bounded, retried next idle
cycle), never *two owners run* (the G2 two-holder RAM hazard this guard
prevents). See `worker.py:_owner_lock_dacl` for the full note.

## Spawner-level in-flight reservation (two-level design, 2026-12-19)
The worker guard above stops a duplicate that **slips through**, but the
flapping driver is on the **spawner** side: several `ensure_daemon` requests
arrive in the burst window where no owner is bound yet, and each re-spawns.
The fix is a **two-level** defense:

1. **Spawner-level coalescing (the atomic reservation).** `_acquire_or_spawn`
   reserves ONE in-flight spawn: the registry is written **the moment** the WMI
   spawn returns, and the coalesce decision is now `coalesce = fresh and
   reg_pid != 0` — a valid entry still inside the startup-grace window is
   coalesced onto (WAIT), *even while the worker has not materialized / claimed
   the owner slot yet*. Only a **stale** entry (age ≥ grace) or an
   absent/pid-0 registry spawns. This is what collapses a burst of N concurrent
   requests into exactly one `Popen`; the file lock serializes the writers so
   the first writer's fresh entry is visible to every later spawner.
   - A **named-mutex probe before spawn was tried and rejected** for the
     reservation: `A checks (no owner) → B checks (no owner) → both spawn` is
     the *same* check-then-act TOCTOU moved to the spawner side. The
     in-flight registry write is synchronous + under the lock, so it does not
     have that gap.
2. **Worker-level owner mutex (independent last line).** The `Global\`
   mutex guard stays as the last line: if two owners *do* slip through (e.g. a
   stale-entry respawn races a still-alive winner), the second exits before
   model I/O rather than becoming a second model-holder.

**Proof (tests, both green):**
- `test_acquire_or_spawn_inflight_reservation` — unit: a fresh in-flight entry
  coalesces (WAIT, no spawn); a stale entry and a pid-0 registry spawn.
- `test_inflight_reservation_concurrent_cross_process` — the actual race: 5
  real spawner **processes**, no owner, the first spawn **delayed 1 s past its
  claim**, running the real `_acquire_or_spawn` under the real file lock with a
  marker-recording fake spawn. Asserts **exactly one** spawn fires; the other
  4 coalesce onto the in-flight entry and WAIT. Windows-gated.

**Activation:** the fix lives in `daemon_spawn.py`; the running gateway holds
the old module, so it takes effect on a **clean plugin start / restart** (new
process loads the new spawner). The pre-existing wedged extras are only
**final cleanup** *after* the new code is live — not the fix itself (manual
count-restoration to 1 does not stand in for the coalescing).

## Remaining manual steps (owner)
1. Flip `perception.onnx_shared_daemon=true` (POST `/settings` or
   `/onnx-control {action:start}`) and restart-all.
2. Verify `GET /onnx-status` → `state=running`, `session=1`, one daemon pid.
3. Pane buttons: Stop (`/onnx-control stop`), "ONNX offline" crash indicator
   (`crashed` flag), Reconnect (`/onnx-control reconnect`).
4. ~~Follow-up (separate, non-blocking): junction per-profile `models/` to the
   global shared copy to remove the 118 MB disk duplication~~ — **RESOLVED as a
   non-issue**: `hermes\plugin-data\its-in-your-head` was ALREADY a junction to
   `profiles\plugin-studio\plugin-data\its-in-your-head` (one physical copy, no
   duplication to remove). During that de-dup attempt the single model dir was
   deleted; both variants (int8 + fp32) were re-downloaded byte-exact via the
   pinned manifest-verified `download_tier1_model` (`onnx-worker/_recover_model.py`),
   and the daemon E2E re-verified green. No further action.
