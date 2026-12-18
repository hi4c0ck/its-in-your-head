"""Bounded GOOD / FRICTION prototype banks per tool (S4).

Rules:
- Explicit positive feedback -> GOOD label on the preceding
  interaction's capsule.
- Explicit criticism, or user-attributed execution failure -> FRICTION.
- Objective execution problems (tool errors, timeouts) are tracked
  separately as objective-friction. A tool error is NOT by itself user
  dissatisfaction and never enters the FRICTION (user) bank on its own.
- Unlabeled cells stay neutral ``learning`` until ``min_labeled``
  labeled examples exist for that tool (C4 pulse.min_labeled).
- Banks are bounded by ``cap`` (C4 pulse.prototype_cap): the oldest
  prototype is evicted first (FIFO).
"""
from __future__ import annotations

import math
import threading
import time

try:  # hermes namespaced import (gateway) vs top-level import (tests)
    from ..perception.canonical import cross_dim_cosine as _cross_dim_cosine
except ImportError:  # pragma: no cover
    try:
        from perception.canonical import (  # type: ignore[no-redef]
            cross_dim_cosine as _cross_dim_cosine)
    except ImportError:
        _cross_dim_cosine = None

try:  # honest provenance (v9): the Tier-0 sketch dim + backend identity
    try:
        from ..perception import encoder as _encoder
    except ImportError:  # pragma: no cover
        from perception import encoder as _encoder  # type: ignore[no-redef]
    _TIER0_DIM = int(getattr(_encoder, "TIER0_DIM", 256))
    _TIER0_BACKEND = getattr(_encoder, "TIER0_BACKEND", "tier-0")
    _TIER0_MODEL_VERSION = getattr(
        _encoder, "TIER0_MODEL_VERSION", "tier0-sketch-v1")
except Exception:  # pragma: no cover
    _TIER0_DIM = 256
    _TIER0_BACKEND = "tier-0"
    _TIER0_MODEL_VERSION = "tier0-sketch-v1"

# S4 task defaults (C4 keys; plugin.yaml is parent-owned — see flags).
DEFAULT_PROTOTYPE_CAP = 8
DEFAULT_MIN_LABELED = 3

OBJECTIVE_STATUSES = frozenset({"error", "timeout", "failed", "failure"})




def cosine(a, b) -> float:
    """Cosine of two PULSE vectors. Same-dim: exact cosine. Cross-dim (a
    256-d sketch vs a 384-d Tier-1 vector): the higher-res side is projected
    down to the lower dim at read time (``perception.canonical
    .cross_dim_cosine``), so a stored 384-d vector stays reachable from a
    256-d goal -- nothing is stored lossily and an encoder toggle never
    orphans the data. Empty / None: 0.0 (no signal, never an error)."""
    if a is None or b is None:
        return 0.0
    if len(a) != len(b):
        if _cross_dim_cosine is not None:
            return _cross_dim_cosine(a, b)
        return 0.0  # cross-dim module unavailable: safe no-signal fallback
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0 or nb == 0:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    return max(-1.0, min(1.0, dot / (na * nb)))


def strongest_similarity(vector, bank) -> float | None:
    """Max cosine to prototypes in ``bank``; None when the bank is empty
    (absence of evidence — never a negative score)."""
    if vector is None or not bank:
        return None
    return max(cosine(vector, proto) for proto in bank)


def strongest_similarity_indep(vector, bank, echo_guard: float = 0.999):
    """Strongest INDEPENDENT cosine to prototypes in ``bank``.

    Bank entries that are the capsule's own echo (cosine > ``echo_guard``
    to ``vector`` — the very success this call just stored, or a literal
    duplicate prompt) are excluded: a capsule must not score the evidence
    it itself produced (a tautology reads 1.0 for every tool that has a
    bank, which is the "wall of ones" degeneracy, not a reference).
    Everything below the guard stays — a genuinely similar-but-different
    prompt (0.95–0.99) is real independent evidence and is kept.

    Returns the strongest independent match, or ``None`` when the bank is
    empty or holds nothing beyond the capsule's own echo (an honest
    absence, not 0.0)."""
    if vector is None or not bank:
        return None
    cands = [cosine(vector, proto) for proto in bank]
    indep = [c for c in cands if c <= echo_guard]
    if not indep:
        return None
    return max(indep)


class PrototypeStore:
    def __init__(self, cap: int = DEFAULT_PROTOTYPE_CAP,
                 min_labeled: int = DEFAULT_MIN_LABELED,
                 goal_min_references=None,
                 good_min_samples=None,
                 user_friction_min_samples=None,
                 objective_friction_min_samples=None):
        self.cap = max(1, int(cap))
        self.min_labeled = max(1, int(min_labeled))
        # Per-category readiness minimums (PULSE Stage 2). Each falls
        # back to the legacy min_labeled when unset (None), so old
        # call sites (engine, tests) keep working unchanged.
        def _resolve(value):
            return max(1, int(value if value is not None
                              else self.min_labeled))
        self.goal_min_references = _resolve(goal_min_references)
        self.good_min_samples = _resolve(good_min_samples)
        self.user_friction_min_samples = _resolve(user_friction_min_samples)
        self.objective_friction_min_samples = _resolve(
            objective_friction_min_samples)
        self._lock = threading.Lock()
        self._banks: dict[str, dict[str, list]] = {}
        # v8 vector-space provenance, kept in lockstep with the banks:
        # one (backend, model_version) tag per (tool, label) — the
        # writer persists a tool's whole bank under one active encoder,
        # so a single tag covers the FIFO window. None = unknown space
        # (pre-v8 rows / no encoder identity available).
        self._bank_meta: dict[str, dict[str, tuple | None]] = {}
        # Cross-process bridge: tools whose banks changed since the last
        # persisted sync. The collector's hot-path feedback labels touch
        # only this in-memory set (no I/O); the metrics worker persists
        # the dirty tools on its next pass (see engine._persist_dirty_
        # prototypes / pulse.persistence.persist_tool_banks).
        self._dirty: set[str] = set()

    def _bank(self, tool: str) -> dict:
        return self._banks.setdefault(
            tool, {"good": [], "friction": [], "objective_friction": []})

    @staticmethod
    def _vector_of(capsule_or_vector):
        if isinstance(capsule_or_vector, dict):
            return capsule_or_vector.get("vector")
        return capsule_or_vector

    @staticmethod
    def _provenance_of(capsule_or_vector):
        """v8: the (backend, model_version) encoder space of the input.
        A dict capsule carries the tags the engine attached at capsule
        build time; a bare vector (or an untagged capsule) is unknown
        provenance (None) — scored on dimension match, never counted
        toward readiness support."""
        if isinstance(capsule_or_vector, dict):
            backend = capsule_or_vector.get("backend")
            model_version = capsule_or_vector.get("model_version")
            if backend is not None or model_version is not None:
                return (backend, model_version)
        return None

    # -- ingestion ---------------------------------------------------------
    def add(self, tool: str, capsule_or_vector, label: str,
            provenance: tuple | None = None, unique: bool = False):
        """Add a prototype; oldest evicted past ``cap``. Only the vector
        is stored — never the capsule text payload fields beyond it.

        ``provenance`` (v8) is a ``(backend, model_version)`` pair for
        the encoder space the vector came from; passed as None (or
        omitted) the bank's provenance stays unknown (legacy rows).
        """
        if label not in ("good", "friction", "objective_friction"):
            raise ValueError(f"unknown prototype label {label!r}")
        vec = self._vector_of(capsule_or_vector)
        if vec is None:
            return None
        vec = list(vec)
        if provenance is None:
            provenance = self._provenance_of(capsule_or_vector)
        # Honest provenance (v9): a Tier-0-dim sketch vector must never carry
        # a Tier-1 backend name. The dim is the tier's identity: when the row
        # is sketch-dim and the label is absent or claims an ONNX (Tier-1)
        # backend, force the honest Tier-0 identity. A legitimate Tier-0
        # label is left untouched.
        if len(vec) == _TIER0_DIM:
            _pb = provenance[0] if provenance else None
            if _pb in (None, "") or "onnx" in str(_pb).lower():
                provenance = (_TIER0_BACKEND, _TIER0_MODEL_VERSION)
        with self._lock:
            bank = self._bank(str(tool))
            if unique and vec in bank[label]:
                return None
            # Dedupe (measured 2026-12-05): near-identical entries add no
            # evidence — intra-bank cosine was ≈1.000, so "support 8" was
            # really support 1. The bounded FIFO must hold DIVERSE
            # prompts; a >0.98 cosine is a true duplicate for support
            # purposes (genuinely different prompts sit far below it).
            for existing in bank[label]:
                if len(existing) == len(vec) and cosine(existing, vec) > 0.98:
                    return None
            bank[label].append(vec)
            del bank[label][:-self.cap]  # FIFO eviction, keeps newest cap
            if provenance is not None:
                meta = self._bank_meta.setdefault(str(tool), {})
                meta[label] = tuple(provenance)
            self._dirty.add(str(tool))
            return vec

    def add_good(self, tool, capsule_or_vector):
        return self.add(tool, capsule_or_vector, "good")

    def add_friction(self, tool, capsule_or_vector):
        return self.add(tool, capsule_or_vector, "friction")

    def add_objective_friction(self, tool, capsule_or_vector):
        return self.add(tool, capsule_or_vector, "objective_friction")

    def record_tool_end(self, capsule: dict, relevance_vector=None,
                        provenance: tuple | None = None) -> str | None:
        """Objective problems -> objective-friction; successful calls ->
        GOOD. Neither ever writes USER friction (that stays feedback-only).
        Returns the applied label or None.

        ``relevance_vector`` is the derived vector of the PROMPT that led to
        this tool call, when the turn cache has one. It is stored in the
        bank instead of the capsule-operation vector so the rule engine
        compares prompt-to-prompt (same text domain); raw prompt text is
        never stored. On a cache miss the write is SKIPPED (returns None):
        the capsule operation vector must never enter a prompt-scored bank
        (measured 2026-12-05: 27/46 persisted entries were capsule-domain,
        intra-bank cosine ≈1.0 — evidence pollution, not evidence).
        """
        status = str(capsule.get("status") or "").lower()
        tool = str(capsule.get("tool_name") or "unknown")
        if status in OBJECTIVE_STATUSES:
            if relevance_vector is None:
                return None
            self.add(tool, relevance_vector, "objective_friction",
                     provenance=provenance)
            return "objective_friction"
        # A successful call is real behavioural evidence: the prompt that
        # led to it landed. Store the SAME prompt-derived relevance vector
        # (never the capsule operation vector) so GOOD banks become a live
        # domain model instead of waiting for a rare explicit "thanks".
        # This is the P2 status-slice model; explicit feedback adds a
        # stronger label on top of the same channel.
        if status == "ok":
            if relevance_vector is None:
                return None
            self.add(tool, relevance_vector, "good",
                     provenance=provenance)
            return "good"
        return None

    def record_feedback(self, tool: str, capsule_or_vector, text,
                        user_attributed: bool = False,
                        provenance: tuple | None = None,
                        label: str | None = None) -> str | None:
        """Caller-labeled feedback -> GOOD/FRICTION on the preceding capsule.

        The label is decided UPSTREAM by language-agnostic anchor
        scoring (owner 2026-12-14: no phrase dictionaries in any
        language). ``user_attributed`` execution failure -> FRICTION
        when no label was supplied. Returns the label applied, or None
        for neutral feedback."""
        if label is None and user_attributed:
            label = "friction"
        if label is None:
            return None
        self.add(tool, capsule_or_vector, label, provenance=provenance,
                 unique=True)
        return label

    # -- reads ---------------------------------------------------------------
    def bank(self, tool: str) -> dict:
        with self._lock:
            stored = self._banks.get(str(tool))
            if not stored:
                return {"good": [], "friction": [], "objective_friction": []}
            return {k: list(v) for k, v in stored.items()}

    def bank_meta(self, tool: str) -> dict:
        """v8: provenance per bank label — {label: (backend,
        model_version) or None}. None = unknown space (legacy vectors);
        the matrix's compatibility gate reads this before scoring and
        readiness support counts."""
        with self._lock:
            meta = self._bank_meta.get(str(tool), {})
            return {label: (tuple(value) if value is not None else None)
                    for label, value in meta.items()}

    def labeled_count(self, tool: str) -> int:
        """User-labeled examples (GOOD + FRICTION); objective-friction is
        tracked separately and does not count toward min_labeled."""
        bank = self.bank(tool)
        return len(bank["good"]) + len(bank["friction"])

    def bank_counts(self, tool: str) -> dict:
        """Independent per-bank evidence counts (never summed across
        sources: user FRICTION and objective FRICTION are separate)."""
        bank = self.bank(tool)
        return {"good": len(bank["good"]),
                "friction": len(bank["friction"]),
                "objective_friction": len(bank["objective_friction"])}

    def readiness_required(self, category: str) -> int:
        """Required evidence count for one readiness category."""
        table = {"goal": self.goal_min_references,
                 "good": self.good_min_samples,
                 "user_friction": self.user_friction_min_samples,
                 "objective_friction": self.objective_friction_min_samples}
        if category not in table:
            raise ValueError(f"unknown readiness category {category!r}")
        return table[category]

    def state(self, tool: str) -> str:
        return "ready" if self.labeled_count(tool) >= self.min_labeled \
            else "learning"

    def similarity(self, tool: str, vector, label: str) -> float | None:
        if label not in ("good", "friction", "objective_friction"):
            raise ValueError(f"unknown prototype label {label!r}")
        return strongest_similarity(vector, self.bank(tool)[label])

    def tools(self) -> list[str]:
        with self._lock:
            return sorted(self._banks)

    # -- cross-process bridge (dirty tracking, in-memory only) -------------
    def dirty_tools(self) -> set[str]:
        """Tools with bank changes since the last persisted sync."""
        with self._lock:
            return set(self._dirty)

    def mark_clean(self, tool: str) -> None:
        with self._lock:
            self._dirty.discard(str(tool))
