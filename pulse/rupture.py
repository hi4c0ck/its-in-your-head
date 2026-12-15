"""LLM-response rupture detector (Lane C primary friction source, 2026-12-14).

Owner model: the friction lane's primary evidence is the LLM's OWN
response after an unpleasant user message — in its reasoning (and first
lines) it acknowledges the rupture between its previous course and what
the user asked for ("you're right", "my mistake", "я ошибся"). That
acknowledgment credits the PREVIOUS turn's tools with user friction.

Three deterministic signals, no LLM invocation, no raw text stored or
logged (callers pass transient in-memory text; only the verdict and
derived numbers leave this module):

- correction markers: a bounded phrase table (EN+RU) over the response
  text — backend-independent, works in Tier-0 and Tier-1 alike;
- rupture anchors: an anchor family scored by cosine in the ACTIVE
  embedding space (like upset D1) — language-agnostic in Tier-1;
- divergence: cosine(response, previous prompt) as a SUPPORTING signal
  only — never sufficient alone.

Verdict: rupture = marker_hit OR anchor >= ANCHOR_HIT
         OR (anchor >= ANCHOR_WEAK AND divergence < DIVERGENCE_MAX).

The explicit-feedback association (engine immediacy, score-gated) is
the secondary path for direct user reactions; this module is the
primary source because it reads the assistant's own acknowledgment, not
the user's phrasing. Markers are the tier-0 deterministic layer: with
no embedding backend carrying cross-lingual semantics (sketch space),
the marker OR-path still recognizes EN/RU acknowledgments.
"""
from __future__ import annotations

import logging
import math
import re

logger = logging.getLogger(__name__)

# Correction / rupture-acknowledgment markers (word-boundary, casefolded).
CORRECTION_MARKERS: tuple[str, ...] = (
    # EN — acknowledgment + correction intent in the assistant's voice.
    "you're right", "you are right", "the user is right",
    "my mistake", "i was wrong", "i made a mistake",
    "i misunderstood", "wrong approach",
    "let me fix", "let me correct", "i'll fix", "i will fix",
    "that went wrong", "course correct",
    # RU — same family in the owner's working language.
    "ты прав", "вы правы", "моя ошибка", "я ошибся", "ошибся",
    "неправильно понял", "не так понял",
    "понял проблему", "понял ошибку",
    "исправлю", "переделаю", "давай исправлю",
    "неверный подход", "была ошибка", "извини",
)

# Rupture anchor family (embedded as texts; scored by cosine in the
# active space — never substring-matched).
RUPTURE_ANCHORS: tuple[str, ...] = (
    "the user is right and I made a mistake",
    "I was wrong, the user is correct",
    "my previous approach was wrong",
    "I misunderstood what the user asked",
    "the user is frustrated because my answer was wrong",
    "I need to correct my mistake",
    "that went wrong and I should fix it",
    "the user pointed out an error in my work",
    "я ошибся, пользователь прав",
    "моя предыдущая ошибка",
    "я неправильно понял задачу",
    "пользователь прав, надо исправить",
    "мой подход был неверным",
    "извини, это была моя ошибка",
)

ANCHOR_HIT = 0.55       # anchor cosine alone is a rupture verdict
ANCHOR_WEAK = 0.45      # weak anchor + low divergence corroborates
DIVERGENCE_MAX = 0.20   # response far from previous prompt = topic rupture
MARKER_SCAN_CHARS = 6000
ENCODE_CHARS = 1000

_MARKER_RE = [
    re.compile(r"\b" + re.escape(p) + r"\b") for p in CORRECTION_MARKERS
]

_anchor_cache: dict = {}


def detect_marker(text) -> bool:
    """True when the response text carries a correction/rupture marker."""
    if not isinstance(text, str) or not text.strip():
        return False
    snippet = text[:MARKER_SCAN_CHARS].casefold()
    return any(p.search(snippet) for p in _MARKER_RE)


def _cosine(a, b) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _anchor_vectors(backend):
    """Anchor vectors for the active backend, cached per (name, version)."""
    key = (getattr(backend, "name", "?"),
           getattr(backend, "model_version", "?"))
    hit = _anchor_cache.get(key)
    if hit is not None:
        return hit
    try:
        vecs = backend.encode(list(RUPTURE_ANCHORS))
    except Exception:
        logger.exception("its-in-your-head: rupture anchor encode failed")
        return None
    vecs = [list(v) for v in vecs if v]
    if len(vecs) != len(RUPTURE_ANCHORS):
        return None
    if len(_anchor_cache) > 4:
        _anchor_cache.clear()
    _anchor_cache[key] = vecs
    return vecs


def evaluate(text, backend=None, prompt_vector=None) -> dict:
    """Score one response/reasoning text for rupture.

    Returns {"marker": bool, "anchor": float|None,
    "divergence": float|None, "rupture": bool}. Pure verdict — the
    caller decides what to credit; no text leaves this module.
    """
    marker = detect_marker(text)
    anchor = None
    divergence = None
    if backend is not None and isinstance(text, str) and text.strip():
        try:
            anchors = _anchor_vectors(backend)
            (vec,) = backend.encode([text[:ENCODE_CHARS]])
            if vec and anchors and all(len(v) == len(vec) for v in anchors):
                anchor = max(_cosine(vec, a) for a in anchors)
                if prompt_vector and len(prompt_vector) == len(vec):
                    divergence = _cosine(vec, list(prompt_vector))
        except Exception:
            logger.exception("its-in-your-head: rupture scoring failed")
    rupture = bool(
        marker
        or (anchor is not None and anchor >= ANCHOR_HIT)
        or (anchor is not None and anchor >= ANCHOR_WEAK
            and divergence is not None and divergence < DIVERGENCE_MAX)
    )
    return {"marker": marker, "anchor": anchor,
            "divergence": divergence, "rupture": rupture}
