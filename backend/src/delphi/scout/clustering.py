"""The Scout's clustering core (docs/11 §2, FR-SCT-01, FR-SCT-02): pure functions over queue
items, with no I/O. The ``RUN_SCOUT`` job loads the items and stores what this returns.

- **Feature vector per item:** each source's outcome one-hot plus a ``not_observed`` indicator;
  the doc 13 §3 ``scout`` payment features, z-scored with the means and standard deviations
  the caller gives (``RUN_SCOUT``: the run's queue and reference items); the channel one-hot;
  and the F3 stage indicators of the customer's last 24 h.
- **Clustering:** on the columns that say how the session unfolded, the outcome, channel and
  F3 columns (``FeatureSpace.clustering_columns``); the payment features describe who paid
  what, differ within one scam, and feed only the distinguishing features (ADR-0018).
  scikit-learn ``HDBSCAN`` with the KB's ``scout.min_cluster_size`` and
  ``min_samples`` (Euclidean), allowing a single cluster: a queue that holds one pattern (the
  Scout's main case, e.g. S-4's collect-refund scams) gives that one cluster, not all noise.
  In that case HDBSCAN keeps only the pattern's densest members unless a
  ``selection_epsilon`` (its ``cluster_selection_epsilon``) is given; the caller passes the
  KB's value (docs/11 §2). Noise (-1) stays in the queue.
- **Per cluster:** the top 8 distinguishing features by absolute standardised mean difference
  against the known-typology items of the same period; the outcome profile (empirical
  frequencies per observed source); draft likelihood rows, Laplace-smoothed, with ESS
  ``min(n + |O|, default_ess)``, for observed sources only (unobserved ones stay uniform, doc 06
  §2 rule 3); and the template name "Candidate pattern {n}: {top 3 features}".
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from numpy.typing import NDArray
from sklearn.cluster import HDBSCAN

NOISE = -1
TOP_FEATURES = 8  # docs/11 §2
NAME_FEATURES = 3  # the template name lists the top 3
NOT_OBSERVED = "not_observed"
Z_PREFIX = "z:"  # a payment feature's column
_EPS = 1e-9

FloatArray = NDArray[np.float64]


@dataclass(frozen=True, slots=True)
class ScoutItem:
    """One queue item (a Guardian session or a case) as the Scout sees it."""

    id: str
    outcomes: Mapping[str, str]  # source → outcome, for the sources it observed
    features: Mapping[str, float]  # the doc 13 §3 `scout` payment features, raw
    channel: str
    f3_stages: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class FeatureSpace:
    """The columns of the Scout's matrix, fixed for one run."""

    sources: Mapping[str, Sequence[str]]  # source → its outcomes (KB order)
    feature_means: Mapping[str, float]  # the scout features' means (RUN_SCOUT: the run's items)
    feature_stds: Mapping[str, float]
    channels: Sequence[str]
    f3_stages: Sequence[str]
    # source → one weight per outcome (KB order): how strongly the answer points to ∅
    # (``novelty_weights``, ADR-0019). None: every answer and ``not_observed`` count 1.
    answer_weights: Mapping[str, Sequence[float]] | None = None

    @property
    def columns(self) -> list[str]:
        cols = [f"{s}={o}" for s, outs in self.sources.items() for o in (*outs, NOT_OBSERVED)]
        cols += [f"{Z_PREFIX}{f}" for f in self.feature_means]
        cols += [f"channel={c}" for c in self.channels]
        cols += [f"f3={stage}" for stage in self.f3_stages]
        return cols

    @property
    def clustering_columns(self) -> list[int]:
        """The columns HDBSCAN clusters on: every column but the payment features (ADR-0018).
        A z-scored feature varies within one scam (each victim's age, amount, device age), and
        14 of them on S-4's victims put each one about 4 from its neighbours."""
        return [i for i, c in enumerate(self.columns) if not c.startswith(Z_PREFIX)]

    @property
    def clustering_scale(self) -> FloatArray:
        """Each clustering column's weight (ADR-0019): an answer's ``answer_weights`` entry,
        ``not_observed`` 0 (a question not asked says nothing about the scam), channel and F3
        1. Without ``answer_weights``, all 1."""
        scale: list[float] = []
        for source, outcomes in self.sources.items():
            if self.answer_weights is None:
                scale += [1.0] * (len(outcomes) + 1)
            else:
                scale += [*self.answer_weights[source], 0.0]
        scale += [1.0] * (len(self.channels) + len(self.f3_stages))
        return np.asarray(scale, dtype=np.float64)


def novelty_weights(
    sources: Mapping[str, Sequence[str]],
    likelihoods: Sequence[Mapping[str, Sequence[float]]],
    *,
    min_ratio: float,
) -> dict[str, list[float]]:
    """ADR-0019: each answer's weight, ``ln(r)`` where ``r = (1/|O|) / max_h P(o | h)`` over
    the hypotheses' likelihood rows (``likelihoods``: one mapping source → probabilities per
    hypothesis), and 0 when ``r`` is below ``min_ratio`` (the KB's
    ``scout.min_unexplained_ratio``). ∅'s row is uniform (docs/06 §2), so ``r`` is how much more
    likely the answer is under ∅ than under the hypothesis that explains it best: KB v1's
    BELIEVES_RECEIVING_MONEY (0.01 under every hypothesis) weighs ln 25; an answer a hypothesis
    explains, or nearly does, weighs 0."""
    weights: dict[str, list[float]] = {}
    for source, outcomes in sources.items():
        rows = [h[source] for h in likelihoods if source in h]
        uniform = 1.0 / len(outcomes)
        out: list[float] = []
        for i in range(len(outcomes)):
            best = max((r[i] for r in rows), default=0.0)
            ratio = uniform / best if best > 0 else 0.0
            out.append(math.log(ratio) if ratio >= min_ratio else 0.0)
        weights[source] = out
    return weights


def matrix(items: Sequence[ScoutItem], space: FeatureSpace) -> FloatArray:
    """docs/11 §2's feature vector for each item, one row each."""
    rows: list[list[float]] = []
    for item in items:
        row: list[float] = []
        for source, outcomes in space.sources.items():
            seen = item.outcomes.get(source)
            row += [1.0 if seen == o else 0.0 for o in outcomes]
            row.append(1.0 if seen is None else 0.0)
        for name, mean in space.feature_means.items():
            std = space.feature_stds.get(name, 0.0)
            value = float(item.features.get(name, mean))
            row.append((value - mean) / std if std > _EPS else 0.0)
        row += [1.0 if item.channel == c else 0.0 for c in space.channels]
        row += [1.0 if stage in item.f3_stages else 0.0 for stage in space.f3_stages]
        rows.append(row)
    return np.asarray(rows, dtype=np.float64).reshape(len(items), len(space.columns))


def cluster_labels(
    x: FloatArray, *, min_cluster_size: int, min_samples: int, selection_epsilon: float = 0.0
) -> NDArray[np.int64]:
    """HDBSCAN labels (``NOISE`` for points in no cluster). Fewer items than a cluster needs:
    all noise. ``selection_epsilon`` is HDBSCAN's ``cluster_selection_epsilon`` (0: none): with
    a single cluster, the points still in it at that distance are its members."""
    if len(x) < min_cluster_size:
        return np.full(len(x), NOISE, dtype=np.int64)
    model = HDBSCAN(
        min_cluster_size=min_cluster_size,
        min_samples=min_samples,
        metric="euclidean",
        allow_single_cluster=True,  # docs/11 §2: one pattern in the queue is one cluster
        cluster_selection_epsilon=selection_epsilon,
        copy=True,
    )
    labels: NDArray[np.int64] = model.fit_predict(x).astype(np.int64)
    return labels


def distinguishing_features(
    cluster: FloatArray, reference: FloatArray, columns: Sequence[str], top: int = TOP_FEATURES
) -> list[dict[str, float | str | bool | None]]:
    """The ``top`` columns by absolute standardised mean difference, cluster vs reference:
    (mean_c − mean_r) / sqrt((var_c + var_r) / 2).

    - A column constant in both groups at **different** values separates them perfectly (its
      pooled spread is 0, so the ratio is unbounded). It ranks first, ahead of every finite
      score (by the size of the difference among themselves, then traits the cluster has
      before traits it lacks, so the top 3 that name the cluster say what it is), and is
      reported with ``smd: None`` and ``separates: True`` (JSON has no infinity).
    - A column whose difference is float noise (``|smd|`` or ``|diff|`` within ``_EPS``) is
      left out, as is a column constant in both at the same value.
    - With no reference items there is nothing to compare against: no features.
    """
    if len(reference) == 0 or len(cluster) == 0:
        return []
    mean_c, mean_r = cluster.mean(axis=0), reference.mean(axis=0)
    pooled = np.sqrt((cluster.var(axis=0) + reference.var(axis=0)) / 2)
    diff = mean_c - mean_r
    separates = (pooled <= _EPS) & (np.abs(diff) > _EPS)
    smd = np.where(pooled > _EPS, diff / np.maximum(pooled, _EPS), 0.0)
    # Perfect separators first (score = +inf, ties by |diff|), then by |smd|; then traits the
    # cluster has (diff > 0) before those it lacks; stable by column.
    score = np.where(separates, np.inf, np.abs(smd))
    tie = np.where(separates, np.abs(diff), 0.0)
    lacks = (diff <= 0).astype(np.int64)
    order = np.lexsort((lacks, -tie, -score))
    keep = [i for i in order if separates[i] or abs(smd[i]) > _EPS]
    return [
        {
            "feature": columns[i],
            "smd": None if separates[i] else round(float(smd[i]), 4),
            "separates": bool(separates[i]),
            "cluster_mean": round(float(mean_c[i]), 4),
            "reference_mean": round(float(mean_r[i]), 4),
        }
        for i in keep[:top]
    ]


def outcome_profile(
    members: Sequence[ScoutItem], sources: Mapping[str, Sequence[str]]
) -> dict[str, dict[str, float]]:
    """For each source the cluster observed: its empirical outcome frequencies."""
    profile: dict[str, dict[str, float]] = {}
    for source, outcomes in sources.items():
        seen = Counter(m.outcomes[source] for m in members if source in m.outcomes)
        n = sum(seen.values())
        if n:
            profile[source] = {o: seen[o] / n for o in outcomes}
    return profile


def draft_likelihoods(
    members: Sequence[ScoutItem], sources: Mapping[str, Sequence[str]], *, max_ess: float
) -> dict[str, dict[str, Any]]:
    """docs/11 §2: (counts + 1) / (n + |O|), ESS = min(n + |O|, max_ess); no row for a source
    the cluster never observed (it stays uniform, doc 06 §2 rule 3)."""
    rows: dict[str, dict[str, Any]] = {}
    for source, outcomes in sources.items():
        seen = Counter(m.outcomes[source] for m in members if source in m.outcomes)
        n = sum(seen.values())
        if n == 0:
            continue
        k = len(outcomes)
        rows[source] = {
            "probs": [(seen[o] + 1) / (n + k) for o in outcomes],
            "ess": float(min(n + k, max_ess)),
        }
    return rows


def template_name(number: int, distinguishing: Sequence[Mapping[str, Any]]) -> str:
    """docs/11 §2's fallback name: "Candidate pattern {n}: {top 3 distinguishing features}"."""
    top = ", ".join(str(d["feature"]) for d in distinguishing[:NAME_FEATURES])
    return f"Candidate pattern {number}: {top}" if top else f"Candidate pattern {number}"


@dataclass(frozen=True, slots=True)
class Cluster:
    number: int
    member_ids: tuple[str, ...]
    distinguishing_features: list[dict[str, float | str | bool | None]]
    outcome_profile: dict[str, dict[str, float]]
    draft_likelihoods: dict[str, dict[str, Any]]
    suggested_name: str


@dataclass(frozen=True, slots=True)
class ScoutResult:
    clusters: tuple[Cluster, ...]
    noise_ids: tuple[str, ...] = field(default_factory=tuple)


def _weight(space: FeatureSpace, source: str, outcome: str) -> float:
    outcomes = space.sources.get(source, ())
    if space.answer_weights is None or outcome not in outcomes:
        return 0.0
    return float(space.answer_weights[source][list(outcomes).index(outcome)])


def _without_nothing_new(
    labels: NDArray[np.int64], queue: Sequence[ScoutItem], space: FeatureSpace
) -> NDArray[np.int64]:
    """ADR-0019: a cluster is a candidate only if at least half its members gave the same answer
    with a weight above 0. A cluster that shares nothing ∅ points to (sessions queued on the
    anomaly percentile alone) has nothing new to name: its members stay in the queue."""
    out = labels.copy()
    for label in set(labels.tolist()) - {NOISE}:
        members = [item for item, lab in zip(queue, labels, strict=True) if lab == label]
        new = Counter(
            (source, outcome)
            for item in members
            for source, outcome in item.outcomes.items()
            if _weight(space, source, outcome) > 0
        )
        if not new or max(new.values()) * 2 < len(members):
            out[labels == label] = NOISE
    return out


def scout(
    queue: Sequence[ScoutItem],
    reference: Sequence[ScoutItem],
    space: FeatureSpace,
    *,
    min_cluster_size: int,
    min_samples: int,
    max_ess: float,
    selection_epsilon: float = 0.0,
) -> ScoutResult:
    """One Scout run over the queue (the last ``lookback_days``), against the known-typology
    items of the same period."""
    if not queue:
        return ScoutResult(())
    x = matrix(queue, space)
    labels = cluster_labels(
        x[:, space.clustering_columns] * space.clustering_scale,
        min_cluster_size=min_cluster_size,
        min_samples=min_samples,
        selection_epsilon=selection_epsilon,
    )
    if space.answer_weights is not None:
        labels = _without_nothing_new(labels, queue, space)
    # No known-typology items in the period: nothing to compare against, so no features.
    ref = matrix(reference, space) if reference else np.zeros((0, x.shape[1]))
    columns = space.columns
    clusters = []
    for number, label in enumerate(sorted(set(labels.tolist()) - {NOISE}), start=1):
        mask = labels == label
        members = [item for item, m in zip(queue, mask, strict=True) if m]
        distinguishing = distinguishing_features(x[mask], ref, columns)
        clusters.append(
            Cluster(
                number=number,
                member_ids=tuple(m.id for m in members),
                distinguishing_features=distinguishing,
                outcome_profile=outcome_profile(members, space.sources),
                draft_likelihoods=draft_likelihoods(members, space.sources, max_ess=max_ess),
                suggested_name=template_name(number, distinguishing),
            )
        )
    noise = tuple(item.id for item, label in zip(queue, labels, strict=True) if label == NOISE)
    return ScoutResult(tuple(clusters), noise)
