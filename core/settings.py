"""C4 settings keys, read via the plugin ctx config API.

Verified API (hermes_cli/plugins.py): ctx.get_config(key, default) reads
the plugin's config subtree. If the ctx in use does not expose it
(plain test doubles), DEFAULTS apply — no API is invented here.
"""
import logging

logger = logging.getLogger(__name__)

# C4 keys (land with S5; adaptation.enabled defaults false).
DEFAULTS = {
    "perception.enabled": True,
    "observation.reasoning": True,
    "observation.retain_days": 14,
    "pulse.prototype_cap": 8,
    "pulse.min_labeled": 3,
    # Per-category readiness minimums (PULSE Stage 2). None = unset;
    # each falls back to pulse.min_labeled (backwards compat).
    "pulse.goal_min_references": None,
    "pulse.good_min_samples": None,
    "pulse.user_friction_min_samples": None,
    "pulse.objective_friction_min_samples": None,
    "pulse.thresholds.goal": 0.8,
    "pulse.thresholds.good": 0.6,
    "pulse.thresholds.friction": 0.4,
    "adaptation.enabled": False,
    "adaptation.rules": [],
    # S2 adjudication 2026-11-06: values tier-0 | tier-1-onnx.
    # Fresh-start 2026-12-17: MiniLM (tier-1-onnx) is the DEFAULT encoder so a
    # newly-connected profile is out-of-the-box on the semantic domain. A
    # profile that explicitly persists tier-0 keeps it (authoritative DB wins).
    "perception.encoder": "tier-1-onnx",
    # A-cutover owner gate (2026-12-17): when True, the shared multiplex
    # gateway must NOT spawn/own the ONNX worker (its pid churns -> the
    # 'owner superseded' flap); the stable isolated host child owns it and
    # the gateway's Tier-1 encode degrades to Tier-0. Default False =
    # current behaviour. See .hermes/plans/onnx-owner-a-cutover.md.
    "perception.onnx_owner_gate": False,
    # Shared ONNX daemon (Option S, 2026-12-17): when True, Tier-1 embeds go
    # to the single shared ONNX daemon (one WMI-spawned process, one model
    # load, serves every profile over its named pipe; survives gateway
    # churn) instead of the per-process stdio worker.
    # Fresh-start 2026-12-17: ON by default so a MiniLM default profile is
    # out-of-the-box on the shared daemon; connect-time warm-up (see
    # __init__._maybe_warm_onnx_daemon) loads the model so the first encode
    # is fast. Explicit False in a profile DB keeps the legacy per-process
    # worker. See .hermes/plans/onnx-shared-daemon.md + fresh-start-minilm.md.
    "perception.onnx_shared_daemon": True,
    # D3 upscale route B (manual injection): extra bank patterns, each an
    # object {name: str, prompt: [str, ...], agent: [str, ...]}.
    "perception.custom_patterns": [],
    # D3 upscale route A (context): reinforce agent anchors on strong
    # paired observations; minimum amplification to qualify.
    "perception.reinforce": True,
    "perception.reinforce_min_amplification": 0.15,
    # Pane UI preferences (portrait surface). The profile-DB user-data
    # store is the durable source of truth (survives renderer-localStorage
    # wipes/quarantine); the pane mirrors them to ctx.storage for instant
    # cold reads. portrait.template must stay a registered drawing-template
    # id (the pane validates against its registry on read and write).
    "portrait.template": "neutral-pencil",
    "portrait.ink": False,
}


def load(ctx) -> dict:
    """Snapshot all C4 keys from ctx.get_config (fall back to DEFAULTS
    when the ctx has no config API)."""
    out = dict(DEFAULTS)
    get = getattr(ctx, "get_config", None)
    if not callable(get):
        return out
    for key, default in DEFAULTS.items():
        try:
            out[key] = get(key, default)
        except Exception:
            logger.exception("its-in-your-head: settings read failed for %s", key)
    return out


def get(snapshot: dict, key: str):
    return snapshot.get(key, DEFAULTS.get(key))


_READINESS_KEYS = (("pulse.goal_min_references", "goal"),
                   ("pulse.good_min_samples", "good"),
                   ("pulse.user_friction_min_samples", "user_friction"),
                   ("pulse.objective_friction_min_samples",
                    "objective_friction"))


def readiness_thresholds(snapshot: dict | None) -> dict:
    """Resolved per-category readiness minimums.

    Each of pulse.goal_min_references / pulse.good_min_samples /
    pulse.user_friction_min_samples /
    pulse.objective_friction_min_samples falls back to the legacy
    pulse.min_labeled when unset (None/absent), preserving backwards
    compatibility for snapshots taken before Stage 2 keys existed.
    """
    s = snapshot or {}
    legacy = s.get("pulse.min_labeled")
    legacy = int(legacy) if legacy is not None else int(
        DEFAULTS["pulse.min_labeled"])
    out = {}
    for key, name in _READINESS_KEYS:
        value = s.get(key)
        out[name] = int(value) if value is not None else legacy
    return out
