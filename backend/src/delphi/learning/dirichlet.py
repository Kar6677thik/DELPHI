"""The learning run's likelihood update (docs/12 §2, FR-LRN-01/02, #120): pure functions.

For each labelled subject with hypothesis h* and each completed observation (source a,
outcome o) where a has a row for h*::

    α_new[a][h*][o] = decay · α_old[a][h*][o] + w

then the row's total is held in the validator's [2, ``max_ess``] and every α floored, together:
an α below the floor is set to it and the rest of the total is shared among the others in
proportion, repeated until none is below. The floor is docs/12's 0.01, raised to the KB's
probability floor times the row's total where that is higher (``PROB_FLOOR``). So the row's ESS
stays within the validator's bounds and no probability falls below the floor: the validator
accepts every learned row. The knobs are checked when ``LearningParams`` is built, so a bad one
fails loudly instead.

The held-out log loss scores the last ``holdout_share`` of the labelled subjects by time, which
the update never sees: the mean −ln P(h* | observations) under a KB, from each subject's stored
prior components (docs/12 §2). Lower is better.

The job that gathers subjects from the database, stores the CANDIDATE version and its report,
and records the contributions is ``delphi.learning.run`` (#120 part B).
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

import numpy as np

from delphi.engine import CompiledProfile, build_prior
from delphi.engine.belief import update as bayes_update
from delphi.kb.model import UNEXPLAINED, KnowledgeBase, LikelihoodRow
from delphi.kb.validate import ALPHA_FLOOR, ESS_MAX, ESS_MIN, PROB_FLOOR

_MARGIN = 1 + 1e-9  # the floor's margin: probs × ESS rounds back to at least the floor
_TINY = 1e-300  # a log of exactly 0 is -inf: a belief that rules h* out costs this much


@dataclass(frozen=True, slots=True)
class LearningParams:
    """docs/12 §2's knobs (``DELPHI_LEARNING_*`` settings, docs/23 §4)."""

    decay: float = 1.0  # 1.0: no forgetting; 0.98 for drift experiments
    max_ess: float = 500.0
    holdout_share: float = 0.2
    # w per label source (docs/12 §2: 1.0 for all, configurable); a source not listed gets 1.0
    weights: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """A bad knob fails here, not as a candidate the KB validator refuses."""
        for name in ("decay", "max_ess", "holdout_share"):
            if not math.isfinite(getattr(self, name)):
                raise ValueError(f"{name} must be finite, not {getattr(self, name)}")
        if not 0 < self.decay <= 1:
            raise ValueError(f"decay must be in (0, 1], not {self.decay}")
        if not ESS_MIN <= self.max_ess <= ESS_MAX:
            raise ValueError(f"max_ess must be in [{ESS_MIN}, {ESS_MAX}], not {self.max_ess}")
        if not 0 <= self.holdout_share < 1:
            raise ValueError(f"holdout_share must be in [0, 1), not {self.holdout_share}")
        bad = {k: w for k, w in self.weights.items() if not (math.isfinite(w) and w > 0)}
        if bad:
            raise ValueError(f"label-source weights must be finite and above 0: {bad}")

    def weight(self, label_source: str) -> float:
        return self.weights.get(label_source, 1.0)


@dataclass(frozen=True, slots=True)
class LabelledSubject:
    """A session or case with a label, its completed observations in order, and what its
    prior was built from (``None`` when it had none: it is then not scored)."""

    subject_type: str
    subject_id: UUID
    hypothesis: str
    label_source: str
    at: datetime  # when it was observed: the hold-out takes the latest
    observations: tuple[tuple[str, str], ...]  # (source, outcome)
    p_model: Mapping[str, float] | None = None
    anomaly_percentile: float | None = None


@dataclass(frozen=True, slots=True)
class RowChange:
    source: str
    hypothesis: str
    old_mean: tuple[float, ...]
    new_mean: tuple[float, ...]
    kl_bits: float  # KL(new ‖ old) between the two means
    observations_added: int


@dataclass(frozen=True, slots=True)
class Update:
    kb: KnowledgeBase
    changes: tuple[RowChange, ...]  # every row that changed, largest KL first
    subjects: int
    observations: int
    # (subject type, subject id, source) of every observation the update counted; one it
    # skipped (no row for the hypothesis, an unknown outcome) is not here
    accepted: tuple[tuple[str, UUID, str], ...] = ()


def split_holdout(
    subjects: Sequence[LabelledSubject], share: float
) -> tuple[list[LabelledSubject], list[LabelledSubject]]:
    """(train, held out): the last ``share`` of the subjects by time are held out."""
    ordered = sorted(subjects, key=lambda s: (s.at, str(s.subject_id)))
    held = math.floor(len(ordered) * share)
    cut = len(ordered) - held
    return ordered[:cut], ordered[cut:]


def _total(alpha: np.ndarray, max_ess: float) -> float:
    return min(max(float(alpha.sum()), ESS_MIN), max_ess)


def _capped_and_floored(alpha: np.ndarray, max_ess: float) -> np.ndarray:
    """``alpha`` with its total held in the validator's [ESS_MIN, ``max_ess``] and every entry
    at least the floor, the total kept: floored entries are pinned and the others share what is
    left in proportion."""
    total = _total(alpha, max_ess)
    floor = max(ALPHA_FLOOR, PROB_FLOOR * total) * _MARGIN
    if floor * len(alpha) >= total:  # needs 200+ outcomes at the ESS floor: a flat row
        flat: np.ndarray = np.full(len(alpha), total / len(alpha))
        return flat
    pinned = np.zeros(len(alpha), dtype=bool)
    while True:
        free = total - floor * int(pinned.sum())
        rest = np.where(pinned, 0.0, alpha)
        out = np.where(pinned, floor, rest * (free / float(rest.sum())))
        low = ~pinned & (out < floor)
        if not low.any():
            return out
        pinned |= low


def _kl_bits(p: np.ndarray, q: np.ndarray) -> float:
    return float(np.sum(p * (np.log2(p) - np.log2(q))))


def update(kb: KnowledgeBase, train: Sequence[LabelledSubject], params: LearningParams) -> Update:
    """docs/12 §2's Dirichlet update of ``kb``'s likelihood rows from ``train``."""
    counts: dict[tuple[str, str], np.ndarray] = {}
    added: dict[tuple[str, str], int] = defaultdict(int)
    used = 0
    accepted: list[tuple[str, UUID, str]] = []
    for subject in train:
        h = subject.hypothesis
        if h == UNEXPLAINED or h not in kb.hypotheses:
            continue  # UNEXPLAINED is never a label (docs/12 §2)
        rows = kb.hypotheses[h].likelihoods
        for source, outcome in subject.observations:
            src = kb.sources.get(source)
            if source not in rows or src is None or outcome not in src.outcomes:
                continue
            key = (source, h)
            if key not in counts:
                counts[key] = np.zeros(len(src.outcomes))
            with np.errstate(over="ignore"):  # an overflow is caught below, as a non-finite row
                counts[key][src.outcomes.index(outcome)] += params.weight(subject.label_source)
            added[key] += 1
            used += 1
            accepted.append((subject.subject_type, subject.subject_id, source))
    hypotheses = dict(kb.hypotheses)
    changes: list[RowChange] = []
    for (source, h), c in counts.items():
        old = kb.hypotheses[h].likelihoods[source]
        with np.errstate(over="ignore"):
            raw = params.decay * np.asarray(old.alpha, dtype=np.float64) + c
        if not np.isfinite(raw).all():
            raise ValueError(f"the {source} row of {h} overflowed: lower the label weights")
        ess = _total(raw, params.max_ess)
        alpha = _capped_and_floored(raw, params.max_ess)
        probs = alpha / ess
        row = LikelihoodRow(probs=tuple(float(p) for p in probs), ess=ess)
        hyp = hypotheses[h]
        hypotheses[h] = hyp.model_copy(update={"likelihoods": {**hyp.likelihoods, source: row}})
        old_mean = np.asarray(old.probs, dtype=np.float64)
        changes.append(
            RowChange(
                source,
                h,
                tuple(float(p) for p in old_mean),
                row.probs,
                _kl_bits(probs, old_mean),
                added[(source, h)],
            )
        )
    changes.sort(key=lambda r: (-r.kl_bits, r.source, r.hypothesis))
    subjects = sum(
        1 for s in train if s.hypothesis in kb.hypotheses and s.hypothesis != UNEXPLAINED
    )
    return Update(
        kb.model_copy(update={"hypotheses": hypotheses}),
        tuple(changes),
        subjects,
        used,
        tuple(accepted),
    )


def log_loss(
    subjects: Sequence[LabelledSubject],
    profile_for: Callable[[LabelledSubject], CompiledProfile | None],
) -> float | None:
    """Mean −ln P(h* | observations) from each subject's stored prior components (docs/12 §2).
    A subject without a prior, or whose profile lacks its hypothesis, is not scored; None
    when none is."""
    losses: list[float] = []
    for subject in subjects:
        profile = profile_for(subject)
        if (
            profile is None
            or subject.p_model is None
            or subject.anomaly_percentile is None
            or subject.hypothesis not in profile.hypotheses
        ):
            continue
        belief = build_prior(profile, dict(subject.p_model), float(subject.anomaly_percentile))
        for source, outcome in subject.observations:
            src = profile.sources.get(source)
            if src is None or outcome not in src.outcomes:
                continue
            belief = bayes_update(belief, src.likelihood[src.outcomes.index(outcome)])
        p = float(belief[profile.hypotheses.index(subject.hypothesis)])
        losses.append(-math.log(max(p, _TINY)))
    return sum(losses) / len(losses) if losses else None
