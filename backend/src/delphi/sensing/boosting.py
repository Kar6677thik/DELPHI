"""The gradient-boosted trees both sensing classifiers use (docs/13 §4, §6, ADR-0020): XGBoost
on one CPU thread, so a training run and a prediction are deterministic.

``train_trees`` fits, ``margins``, ``probability`` and ``tree_contributions`` score, and
``dump_trees``/``load_trees`` store the booster in XGBoost's binary JSON inside an artifact blob.
XGBoost computes in float32; every result here is returned as float64 (ADR-0014).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np
import xgboost as xgb
from numpy.typing import NDArray

FloatMatrix = NDArray[np.float64]
IntArray = NDArray[np.int64]
Booster = xgb.Booster

_ONE_THREAD = 1


class ObsoleteArtifactError(ValueError):
    """An artifact stored in a format this version no longer scores with: retrain its kind."""


def _matrix(features: FloatMatrix, **info: Any) -> xgb.DMatrix:
    return xgb.DMatrix(features, nthread=_ONE_THREAD, **info)


def train_trees(
    objective: Mapping[str, Any],
    features: FloatMatrix,
    labels: IntArray,
    *,
    num_leaves: int,
    learning_rate: float,
    min_child_weight: float,
    reg_lambda: float,
    seed: int,
    rounds: int,
    weights: FloatMatrix | None = None,
    validation: tuple[FloatMatrix, IntArray] | None = None,
    patience: int | None = None,
) -> Booster:
    """Fit up to ``rounds`` rounds of leaf-wise histogram trees. With ``validation``, stop when
    its (unweighted) loss has not improved for ``patience`` rounds and keep the best one."""
    params = {
        **objective,
        "tree_method": "hist",
        "grow_policy": "lossguide",
        "max_leaves": num_leaves,
        "max_depth": 0,  # no depth limit: num_leaves bounds the tree
        "learning_rate": learning_rate,
        "min_child_weight": min_child_weight,
        "reg_lambda": reg_lambda,
        "seed": seed,
        "nthread": _ONE_THREAD,
        "verbosity": 0,
    }
    data = _matrix(features, label=labels, weight=weights)
    if validation is None:
        return xgb.train(params, data, num_boost_round=rounds)
    held_out = _matrix(validation[0], label=validation[1])
    booster = xgb.train(
        params,
        data,
        num_boost_round=rounds,
        evals=[(held_out, "validation")],
        early_stopping_rounds=patience,
        verbose_eval=False,
    )
    return booster[: booster.best_iteration + 1]


def margins(booster: Booster, features: FloatMatrix) -> FloatMatrix:
    """The raw scores before the link function: ``(rows, classes)`` for a multiclass booster."""
    return np.asarray(booster.predict(_matrix(features), output_margin=True), dtype=np.float64)


def probability(booster: Booster, features: FloatMatrix) -> FloatMatrix:
    """A binary booster's uncalibrated probability of the positive class, one per row."""
    return np.asarray(booster.predict(_matrix(features)), dtype=np.float64)


def tree_contributions(booster: Booster, features: FloatMatrix) -> FloatMatrix:
    """Each feature's share of a multiclass booster's raw scores (tree SHAP): ``(rows, classes,
    features + 1)``. The last column is the bias, and a row's shares sum to its margin."""
    return np.asarray(booster.predict(_matrix(features), pred_contribs=True), dtype=np.float64)


def total_gain(booster: Booster, feature_list: Sequence[str]) -> dict[str, float]:
    """The total loss reduction from each feature's splits; 0 for a feature never split on."""
    gain = booster.get_score(importance_type="total_gain")
    return {name: _scalar(gain.get(f"f{i}", 0.0)) for i, name in enumerate(feature_list)}


def _scalar(value: Any) -> float:
    return float(np.sum(value))


def dump_trees(booster: Booster) -> bytes:
    return bytes(booster.save_raw("ubj"))


def load_trees(raw: bytes) -> Booster:
    booster = xgb.Booster({"nthread": _ONE_THREAD})
    booster.load_model(bytearray(raw))
    return booster
