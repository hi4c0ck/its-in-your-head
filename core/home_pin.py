"""Deterministic profile-home pin for plugin storage + ONNX resolution.

Problem (2026-12-16 split-brain incident): the gateway's plugin host
CHILDREN are spawned without a ``HERMES_HOME`` env (the owner profile is
bound in the gateway via scope contextvars, which do not cross process
boundaries). Any plugin storage/model resolution in a child outside a
serving task (module load, background threads, register-time) falls to
the PLATFORM-DEFAULT home: capsules and fstate land in the default
profile's DB, the ONNX interpreter scan misses the named profile's
provisioned env, and the engine pins to the Tier-0 floor backend —
while the pane's /pulse (served by the same child) reads a different
DB than the one the gateway writes. Silent, no log line, two brains.

Fix (plugin-side, no core change): ``register(ctx)`` pins the plugin's
data home ONCE, deterministically, from ``ctx.profile_name`` via the
core ``resolve_profile_env`` (named profile -> ``<root>/profiles/<name>``
home, liveness-checked by core). All plugin DB / model / interpreter
resolution prefers the pinned home over ambient process resolution.
``ctx.profile_name`` is wire-delivered to children
(``RemotePluginContext``), so the pin works identically in the gateway
(in-process ctx) and in every spawned host child.

No pin (no profile_name on the ctx, or core resolution unavailable /
profile gone) -> ambient resolution, exactly as before. This module
never raises: pinning is an optimization, the fallback chain is the
contract.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_PINNED_HOME: Optional[Path] = None  # set once by pin_from_ctx(); None = ambient
_PINNED_SOURCE: Optional[str] = None  # "ctx:<profile>" for diagnostics
_pin_attempted = False
_RESOLVER: Optional[object] = None  # test override: callable(name) -> str home


def pin_from_ctx(ctx) -> Optional[Path]:
    """Pin the plugin data home from the register-time ctx. Idempotent.

    Returns the pinned home path, or None when the ctx carries no
    profile_name (default profile / in-process no-name ctx) or core
    resolution fails (profile deleted, core import unavailable — e.g.
    tests). Never raises: the ambient fallback chain stays intact.
    """
    global _PINNED_HOME, _PINNED_SOURCE, _pin_attempted
    if _pin_attempted:
        return _PINNED_HOME
    _pin_attempted = True
    name = getattr(ctx, "profile_name", None)
    if not name or name in ("default",):
        return None
    if _RESOLVER is not None:
        try:
            _PINNED_HOME = Path(_RESOLVER(str(name)))
            _PINNED_SOURCE = "ctx:%s" % name
            logger.info(
                "its-in-your-head: data home pinned to %s (profile %s)",
                _PINNED_HOME, name)
            return _PINNED_HOME
        except Exception:
            logger.warning(
                "its-in-your-head: profile home resolution failed for %r; "
                "storage falls back to ambient home resolution", name)
            return None
    try:
        from hermes_cli.profiles import resolve_profile_env
    except Exception:
        logger.warning(
            "its-in-your-head: home pin unavailable (hermes_cli.profiles "
            "import failed); storage falls back to ambient home resolution")
        return None
    try:
        _PINNED_HOME = Path(resolve_profile_env(str(name)))
        _PINNED_SOURCE = "ctx:%s" % name
        logger.info(
            "its-in-your-head: data home pinned to %s (profile %s)",
            _PINNED_HOME, name)
    except Exception:
        logger.warning(
            "its-in-your-head: profile home resolution failed for %r; "
            "storage falls back to ambient home resolution", name)
        return None
    return _PINNED_HOME


def pinned_home() -> Optional[Path]:
    """The pinned data home (profile directory), or None for ambient."""
    return _PINNED_HOME


def pin_source() -> Optional[str]:
    """Where the pin came from ('ctx:<profile>'), None when ambient."""
    return _PINNED_SOURCE


def set_resolver_for_tests(resolver) -> None:
    """TEST ONLY: install a callable(name) -> str home (or None to clear)."""
    global _RESOLVER
    _RESOLVER = resolver


def reset_for_tests() -> None:
    global _PINNED_HOME, _PINNED_SOURCE, _pin_attempted, _RESOLVER
    _PINNED_HOME = None
    _PINNED_SOURCE = None
    _pin_attempted = False
    _RESOLVER = None
