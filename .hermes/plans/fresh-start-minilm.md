# Fresh-start migration: MiniLM by default, clean out-of-the-box connect

## Goal
The plugin should work out-of-the-box on connect under the new light scenario:
- **MiniLM (Tier-1 ONNX) is the default encoder** (was Tier-0).
- **Shared ONNX daemon is ON by default** (one process, one model, survives
  gateway churn) — warmed on connect so the first event encodes immediately.
- **Clean data**: legacy Tier-0 pulse reference banks (dups, zero vectors,
  NULL model_version) are wiped so the A+B echo-free good/friction channels
  build a real reference from ONNX-encoded events, not from stale noise.

## Parts

### 1. Code defaults (non-destructive)
`core/settings.py`:
- `perception.encoder`: `tier-0` -> `tier-1-onnx`.
- `perception.onnx_shared_daemon`: `False` -> `True`.
Rationale: a profile with no DB override gets MiniLM + shared daemon.
Existing profile DBs that pin tier-0 are migrated by Part 3.

### 2. Connect-time daemon warm-up (non-destructive)
`__init__.py::register()`: add `_maybe_warm_onnx_daemon()` — a detached
daemon thread that, when `perception.encoder == tier-1-onnx` AND
`onnx_shared_daemon` is on, calls `perception.daemon_spawn.ensure_daemon()`
(guarded WMI spawn + model load). register() stays I/O-free on its own path
(the thread is where I/O happens, same precedent as `metrics.start_worker()`).
Result: on connect the model is loaded in the background; first encode is fast.

### 3. Fresh-start data migration (DESTRUCTIVE — needs "go")
`tools/fresh_start_minilm.py` (dry-run default, `--apply` writes):
- Backup the profile DB (shutil copy next to it).
- Wipe legacy pulse reference + evidence: `pulse_prototypes`,
  `pulse_capsules`, `pulse_operations`, `pulse_goal`, `pulse_goal_history`,
  `pulse_tools` (full clean pulse reset). The ONNX model dir is NOT touched
  (it is the shared asset, not legacy data).
- Authoritative settings: set the profile-DB `plugin_settings` JSON to
  `perception.encoder=tier-1-onnx`, `perception.onnx_shared_daemon=true`.
- Idempotent; per-profile (run once per profile DB).

### 4. Tests
- Defaults: encoder==tier-1-onnx, onnx_shared_daemon==True in DEFAULTS.
- Warm-up: register() with MiniLM+daemon starts the thread and calls
  ensure_daemon (mocked); with tier-0 or daemon-off it does not.
- Migration: dry-run reports would-wipe counts + would-set settings without
  touching the DB; --apply wipes + writes (against a temp DB copy).

## Out of scope (this pass)
- C (rank/percentile calibration of the reference) — parked, user-skeptical.
- Syncing the stale default-profile `plugins/` copy (separate cleanup).
- Pushing CI / restarting host-child (deploy step, after "go").

## Deploy (after "go")
1. Run `tools/fresh_start_minilm.py --apply` on the active profile DB.
2. Restart host-children (gateway auto-respawns ~30s) so the new defaults +
   warm-up + clean data take effect.
3. Push the commit + verify CI green.
