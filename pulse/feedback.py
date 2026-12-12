"""Deterministic explicit-feedback detection (P1 perception wiring).

Strict guardrails, no LLM, no I/O:
- short-utterance gate: only messages of at most ``MAX_WORDS`` words are
  considered; long task descriptions are never labeled.
- phrase rules only: ``FEEDBACK_RULES`` is an explicit data table of
  (label, phrase) patterns. Ordinary follow-ups, questions and unrelated
  topics match no rule and stay unlabeled (``None``).
- negative/friction patterns are checked before positive ones, so a
  mixed utterance such as "good try, still broken" is friction.
- association is bounded: only the single most recent tool capsule is
  labeled, considered only within the ``RECENT_CAPSULE_WINDOW`` most
  recent capsules across tools. Older history is never relabeled.
- fault isolation: callers wrap detection/association in try/except;
  :func:`apply_feedback` itself never raises and never logs raw text.

This module is the SINGLE SOURCE for the explicit-feedback phrase table:
``PrototypeStore.classify_feedback`` (pulse/prototypes.py) and the
hot-path detector both consume ``FEEDBACK_RULES`` through
:func:`detect_feedback`.
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

MAX_WORDS = 12
RECENT_CAPSULE_WINDOW = 2

# Explicit rule table: (label, phrase). Phrases are matched casefolded
# on word boundaries. Labels are the PrototypeStore bank labels.
FEEDBACK_RULES: list[tuple[str, str]] = [
    # NEGATIVE / FRICTION family (checked first).
    ("friction", "still broken"),
    ("friction", "still failing"),
    ("friction", "still not working"),
    ("friction", "did not work"),
    ("friction", "does not work"),
    ("friction", "doesn't work"),
    ("friction", "not working"),
    ("friction", "no it failed"),
    ("friction", "it failed"),
    ("friction", "that is wrong"),
    ("friction", "that was wrong"),
    ("friction", "this is wrong"),
    ("friction", "this was wrong"),
    ("friction", "that's wrong"),
    ("friction", "that is incorrect"),
    ("friction", "not fixed"),
    # Explicit-complaint stems merged from the former prototypes table;
    # the "frustrat" stem is expanded to full word forms so word-boundary
    # matching keeps its coverage without mid-word hits.
    ("friction", "wrong"),
    ("friction", "terrible"),
    ("friction", "horrible"),
    ("friction", "useless"),
    ("friction", "stupid"),
    ("friction", "poor"),
    ("friction", "annoying"),
    ("friction", "waste"),
    ("friction", "broken"),
    ("friction", "bad"),
    ("friction", "hate"),
    ("friction", "redo"),
    ("friction", "do it again"),
    ("friction", "do not"),
    ("friction", "don't"),
    ("friction", "stop"),
    ("friction", "failed"),
    ("friction", "frustrated"),
    ("friction", "frustrating"),
    ("friction", "frustration"),
    # Russian friction family (the owner's working language; negative
    # still checked first, so "не работает" beats "работает").
    ("friction", "не работает"),
    ("friction", "недоволен"),
    ("friction", "недовольна"),
    ("friction", "недовольны"),
    ("friction", "недовольство"),
    ("friction", "не то"),
    ("friction", "не так"),
    ("friction", "сломал"),
    ("friction", "сломано"),
    ("friction", "сломалось"),
    ("friction", "плохо"),
    ("friction", "ошибка"),
    ("friction", "ошибки"),
    ("friction", "ошибочно"),
    ("friction", "неправильно"),
    ("friction", "завис"),
    ("friction", "зависло"),
    ("friction", "зависает"),
    ("friction", "виснет"),
    ("friction", "тупит"),
    ("friction", "бесит"),
    ("friction", "херня"),
    ("friction", "хуйня"),
    ("friction", "переделай"),
    ("friction", "сделай заново"),
    ("friction", "не починил"),
    ("friction", "не исправил"),
    ("friction", "разочарован"),
    ("friction", "ужас"),
    ("friction", "ужасно"),
    ("friction", "кошмар"),
    ("friction", "бесполезно"),
    ("friction", "не понял"),
    ("friction", "стоп"),
    ("friction", "достало"),
    ("friction", "надоело"),
    ("friction", "злит"),
    # POSITIVE family.
    ("good", "thank you"),
    ("good", "thanks"),
    ("good", "thank"),
    ("good", "that worked"),
    ("good", "it worked"),
    ("good", "that fixed it"),
    ("good", "fixed it"),
    ("good", "that did it"),
    ("good", "that did the trick"),
    ("good", "good job"),
    ("good", "well done"),
    ("good", "great work"),
    ("good", "great job"),
    ("good", "nice work"),
    ("good", "nice job"),
    ("good", "spot on"),
    ("good", "perfect work"),
    ("good", "perfect job"),
    # Standalone positives (formerly prototypes-only substrings).
    ("good", "great"),
    ("good", "perfect"),
    ("good", "excellent"),
    ("good", "brilliant"),
    ("good", "awesome"),
    ("good", "fantastic"),
    ("good", "nice"),
    ("good", "works great"),
    ("good", "exactly what"),
    ("good", "love it"),
    ("good", "keep going"),
    # Russian positive family.
    ("good", "спасибо"),
    ("good", "отлично"),
    ("good", "хорошо"),
    ("good", "супер"),
    ("good", "молодец"),
    ("good", "работает"),
    ("good", "починил"),
    ("good", "исправил"),
    ("good", "то что надо"),
    ("good", "именно так"),
    ("good", "зачёт"),
    ("good", "зачет"),
    ("good", "стало лучше"),
    ("good", "понял"),
]

# Pre-compiled word-boundary patterns, negative (friction) first.
_COMPILED: list[tuple[str, re.Pattern]] = []
for _label, _phrase in FEEDBACK_RULES:
    _COMPILED.append((_label, re.compile(r"\b" + re.escape(_phrase) + r"\b")))


def detect_feedback(text) -> str | None:
    """Return 'good' | 'friction' | None from a user message.

    MAX_WORDS is a SOFT PREFIX WINDOW, not a rejection gate: only the
    first N words are scanned, because that is the part most likely to
    react to the last LLM response / tool call. A long task description
    is classified by its opening reaction; feedback appearing only after
    the window is deliberately ignored (no full-message scan).
    Deterministic and pure (no I/O, no logging of the text).
    """
    if not isinstance(text, str):
        return None
    words = text.split()
    if not words:
        return None
    t = " ".join(words[:MAX_WORDS]).casefold()
    # Negative outranks positive regardless of table position ordering
    # within a label; the table is already ordered friction-first, and
    # this two-pass scan makes that precedence explicit.
    for label in ("friction", "good"):
        for rule_label, pattern in _COMPILED:
            if rule_label != label:
                continue
            if pattern.search(t):
                return label
    return None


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
                   tools=None) -> str | None:
    """Detect feedback in ``text`` and label eligible capsules.

    Default keeps the legacy single most-recent-capsule association.
    When ``tools`` is given (the distinct tools used in the preceding
    turn), the SAME detected label and derived relevance vector are
    credited to the latest capsule of EACH listed tool. That is the
    turn-level fan-out the behaviour-alignment model needs: one reaction
    to an assistant turn reflects the tools used in that turn, not just
    whichever capsule happened to be last. Never raises, never logs text.
    """
    try:
        label = detect_feedback(text)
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
                    provenance=provenance)
            except Exception:
                logger.exception(
                    "its-in-your-head: feedback record failed")
                continue
            if got is None:
                # PrototypeStore.record_feedback re-classifies with its own
                # (broader) table; if it did not recognise this detector's
                # phrase, apply the detector's label directly so the two
                # tables cannot silently diverge into a lost label.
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
