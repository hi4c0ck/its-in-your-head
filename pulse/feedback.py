"""Explicit-feedback ASSOCIATION (P1 perception wiring) — no detection.

Owner decision 2026-12-14: NO phrase dictionaries in any language. The
label for an explicit-feedback association is decided UPSTREAM by
language-agnostic anchor scoring (the upset anchor family in
``pulse.upset``: any-language text scored by cosine in the multilingual
encoder space) and passed in as ``label``. This module only associates
that label with recent tool capsules:

- association is bounded: only the most recent tool capsule(s) are
  labeled, within ``RECENT_CAPSULE_WINDOW`` most recent capsules across
  tools (or the latest capsule of each listed preceding-turn tool).
  Older history is never relabeled.
- fault isolation: callers wrap association in try/except;
  :func:`apply_feedback` itself never raises and never logs raw text.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

RECENT_CAPSULE_WINDOW = 2


def _recent_capsules(capsules_by_tool, window=RECENT_CAPSULE_WINDOW):
    """Flatten capsules to [(seq, ts, tool, capsule)] sorted oldest->newest.

    Ordering is by capsule ``ts`` when present, with insertion sequence
    as the tie-breaker (capsule lists are appended oldest-first). Only
    capsules carrying a vector can be labeled; vector-less entries are
    skipped rather than counted toward the window.
    """
    if not isinstance(capsules_by_tool, dict):
        return []
    flat = []
    seq = 0
    for tool, caps in capsules_by_tool.items():
        if not isinstance(caps, (list, tuple)):
            continue
        for cap in caps:
            seq += 1
            if not isinstance(cap, dict):
                continue
            if cap.get("vector") is None:
                continue
            try:
                ts = float(cap.get("ts") or 0.0)
            except (TypeError, ValueError):
                ts = 0.0
            flat.append((ts, seq, str(cap.get("tool_name") or tool),
                         cap))
    flat.sort(key=lambda item: (item[0], item[1]))
    if window is None:
        return flat
    return flat[-max(1, int(window)):] if flat else []


def apply_feedback(store, capsules_by_tool, text,
                   relevance_vector=None,
                   provenance: tuple | None = None,
                   tools=None,
                   label: str | None = None) -> str | None:
    """Credit ``label`` to eligible capsules.

    ``label`` is REQUIRED from the caller (anchor-scored upstream; this
    module never classifies text itself). Default keeps the legacy
    single most-recent-capsule association. When ``tools`` is given (the
    distinct tools used in the preceding turn), the SAME label and
    derived relevance vector are credited to the latest capsule of EACH
    listed tool. Never raises, never logs text.
    """
    try:
        if label is None or store is None:
            return None
        if tools is None:
            recent = _recent_capsules(capsules_by_tool)
            targets = [recent[-1]] if recent else []
        else:
            flat = _recent_capsules(capsules_by_tool, window=None)
            targets = []
            seen = set()
            for tool in tools:
                name = str(tool)
                if name in seen:
                    continue
                seen.add(name)
                matches = [row for row in flat if row[2] == name]
                if matches:
                    targets.append(matches[-1])
        applied = None
        for _ts, _seq, tool, capsule in targets:
            try:
                got = store.record_feedback(
                    tool,
                    capsule if relevance_vector is None else relevance_vector,
                    text,
                    provenance=provenance,
                    label=label)
            except Exception:
                logger.exception(
                    "its-in-your-head: feedback record failed")
                continue
            if got is None:
                # The store declined the record (dedupe/bounds): apply
                # the caller's label directly so a known label is never
                # silently lost between the two layers.
                try:
                    store.add(tool,
                              capsule if relevance_vector is None
                              else relevance_vector,
                              label, provenance=provenance, unique=True)
                    got = label
                except Exception:
                    logger.exception(
                        "its-in-your-head: feedback add failed")
                    continue
            if applied is None:
                applied = got
        return applied
    except Exception:
        logger.exception("its-in-your-head: feedback association failed")
        return None
