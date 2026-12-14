"""The anomaly percentile q (docs/13 §5, FR-SNS-04)."""

from __future__ import annotations

import hashlib

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sklearn.ensemble import IsolationForest

from delphi.sensing.anomaly import (
    AnomalyInputError,
    AnomalyModel,
    FlatForest,
    feature_matrix,
    train_anomaly,
    train_anomaly_matrix,
)
from delphi.sensing.config import AnomalyConfig, load_sensing_config

FEATURES = ("amount_log10", "hour_deviation", "count_24h")
N_TRAIN = 400


def _rows(n: int, seed: int) -> list[dict[str, float]]:
    rng = np.random.default_rng(seed)
    return [
        {
            "amount_log10": float(rng.normal(3.0, 0.4)),
            "hour_deviation": float(abs(rng.normal(0.0, 1.5))),
            "count_24h": float(rng.poisson(2)),
        }
        for _ in range(n)
    ]


@pytest.fixture(scope="module")
def config() -> AnomalyConfig:
    return load_sensing_config().anomaly


@pytest.fixture(scope="module")
def model(config: AnomalyConfig) -> AnomalyModel:
    return train_anomaly(_rows(N_TRAIN, seed=1), FEATURES, config)


def test_config_matches_the_spec(config: AnomalyConfig) -> None:
    # docs/13 §5: IsolationForest(n_estimators=200, contamination="auto", random_state=7),
    # with 10,001 quantiles of the training scores.
    assert config.n_estimators == 200
    assert config.contamination == "auto"
    assert config.random_state == 7
    assert config.n_quantiles == 10_001


def test_quantile_table_is_sorted_and_full_size(model: AnomalyModel, config: AnomalyConfig) -> None:
    assert model.quantiles.shape == (config.n_quantiles,)
    assert np.all(np.diff(model.quantiles) >= 0)


@settings(max_examples=500, deadline=None)
@given(
    a=st.floats(min_value=-2.0, max_value=2.0, allow_nan=False),
    b=st.floats(min_value=-2.0, max_value=2.0, allow_nan=False),
)
def test_q_is_monotone_in_the_score_and_in_unit_interval(
    model: AnomalyModel, a: float, b: float
) -> None:
    low, high = sorted((a, b))
    q_low, q_high = model.percentile_of_score(low), model.percentile_of_score(high)
    assert 0.0 <= q_low <= q_high <= 1.0


def test_q_extremes(model: AnomalyModel) -> None:
    assert model.percentile_of_score(float(model.quantiles[0]) - 1.0) == 0.0
    assert model.percentile_of_score(float(model.quantiles[-1]) + 1.0) == 1.0


def test_q_of_training_scores_is_roughly_uniform(model: AnomalyModel) -> None:
    rows = _rows(N_TRAIN, seed=1)
    qs = np.array([model.percentile(row) for row in rows])
    assert np.all((qs >= 0.0) & (qs <= 1.0))
    assert abs(float(np.median(qs)) - 0.5) < 0.05


def test_an_outlier_is_anomalous_and_a_typical_payment_is_not(model: AnomalyModel) -> None:
    typical = {"amount_log10": 3.0, "hour_deviation": 0.5, "count_24h": 2.0}
    outlier = {"amount_log10": 6.5, "hour_deviation": 11.0, "count_24h": 30.0}
    assert model.percentile(outlier) > 0.99
    assert model.percentile(typical) < 0.9
    assert model.score(outlier) > model.score(typical)


def test_training_is_deterministic_for_a_fixed_seed(config: AnomalyConfig) -> None:
    rows = _rows(N_TRAIN, seed=2)
    first, second = train_anomaly(rows, FEATURES, config), train_anomaly(rows, FEATURES, config)
    np.testing.assert_array_equal(first.quantiles, second.quantiles)
    probe = {"amount_log10": 4.2, "hour_deviation": 3.0, "count_24h": 5.0}
    assert first.percentile(probe) == second.percentile(probe)
    assert hashlib.sha256(first.to_bytes()).digest() == hashlib.sha256(second.to_bytes()).digest()


def test_blob_round_trip_gives_the_same_q(model: AnomalyModel) -> None:
    restored = AnomalyModel.from_bytes(model.to_bytes())
    assert restored.feature_list == model.feature_list
    assert restored.n_train == N_TRAIN
    for row in _rows(50, seed=3):
        assert restored.percentile(row) == model.percentile(row)


def test_unknown_blob_format_is_refused(model: AnomalyModel) -> None:
    import io

    import joblib

    buffer = io.BytesIO()
    joblib.dump({"format": 999}, buffer)
    with pytest.raises(ValueError, match="format"):
        AnomalyModel.from_bytes(buffer.getvalue())


def test_feature_order_comes_from_the_feature_list(model: AnomalyModel) -> None:
    row = {"count_24h": 2.0, "amount_log10": 3.0, "hour_deviation": 0.5}
    assert model.percentile(row) == model.percentile(dict(reversed(list(row.items()))))


def test_metrics(model: AnomalyModel) -> None:
    metrics = model.metrics()
    assert metrics["n_train"] == N_TRAIN
    assert metrics["score_p50"] <= metrics["score_p90"] <= metrics["score_p99"]


@pytest.mark.parametrize(
    ("row", "message"),
    [
        ({"amount_log10": 3.0, "hour_deviation": 0.5}, "missing"),
        ({"amount_log10": 3.0, "hour_deviation": 0.5, "count_24h": 1.0, "x": 0.0}, "unexpected"),
        ({"amount_log10": float("nan"), "hour_deviation": 0.5, "count_24h": 1.0}, "finite"),
    ],
)
def test_bad_features_are_refused(model: AnomalyModel, row: dict[str, float], message: str) -> None:
    with pytest.raises(AnomalyInputError, match=message):
        model.percentile(row)


@pytest.mark.parametrize(
    ("rows", "features", "message"),
    [
        ([], FEATURES, "no training"),
        (_rows(5, seed=4), (), "empty"),
        (_rows(5, seed=4), ("amount_log10", "amount_log10"), "duplicates"),
    ],
)
def test_bad_training_input_is_refused(
    config: AnomalyConfig,
    rows: list[dict[str, float]],
    features: tuple[str, ...],
    message: str,
) -> None:
    with pytest.raises(AnomalyInputError, match=message):
        train_anomaly(rows, features, config)


def test_feature_matrix_shape() -> None:
    matrix = feature_matrix(_rows(7, seed=5), FEATURES)
    assert matrix.shape == (7, 3)
    assert matrix.dtype == np.float64


# ---------------------------------------------------------------- the training job's path


def test_matrix_training_equals_row_training(config: AnomalyConfig) -> None:
    rows = _rows(N_TRAIN, seed=6)
    from_rows = train_anomaly(rows, FEATURES, config)
    from_matrix = train_anomaly_matrix(feature_matrix(rows, FEATURES), FEATURES, config)
    np.testing.assert_array_equal(from_rows.quantiles, from_matrix.quantiles)
    assert from_rows.to_bytes() == from_matrix.to_bytes()


@pytest.mark.parametrize(
    ("matrix", "features", "message"),
    [
        (np.zeros((0, 3)), FEATURES, "no training"),
        (np.zeros((5, 2)), FEATURES, "one column per feature"),
        (np.zeros(5), FEATURES, "one column per feature"),
        (np.full((5, 3), np.inf), FEATURES, "finite"),
        (np.zeros((5, 3)), (), "empty"),
        (np.zeros((5, 2)), ("a", "a"), "duplicates"),
    ],
)
def test_bad_training_matrices_are_refused(
    config: AnomalyConfig, matrix: np.ndarray, features: tuple[str, ...], message: str
) -> None:
    with pytest.raises(AnomalyInputError, match=message):
        train_anomaly_matrix(matrix, features, config)


@pytest.mark.parametrize("max_samples, max_features", [("auto", 1.0), (2, 1.0), (64, 0.5)])
def test_the_flat_forest_scores_like_score_samples(
    config: AnomalyConfig, max_samples: int | str, max_features: float
) -> None:
    """The online scorer (#92) gives sklearn's score: tiny trees (two samples), subsampled
    features, ties on a threshold (integer counts) and rows outside the training range."""
    train = feature_matrix(_rows(N_TRAIN, seed=1), FEATURES)
    forest = IsolationForest(
        n_estimators=config.n_estimators,
        max_samples=max_samples,
        max_features=max_features,
        random_state=config.random_state,
    ).fit(train)
    flat = FlatForest.of(forest)
    rows = np.vstack([train[:50], feature_matrix(_rows(150, seed=2), FEATURES) * 3.0 - 1.0])
    expected = -forest.score_samples(rows)
    got = np.array([flat.score(row) for row in rows])
    np.testing.assert_allclose(got, expected, rtol=0, atol=1e-12)


def test_the_flat_forest_matches_the_model_percentile(config: AnomalyConfig) -> None:
    model = train_anomaly(_rows(N_TRAIN, seed=3), FEATURES, config)
    flat = FlatForest.of(model.forest)
    for row in _rows(100, seed=4):
        matrix = feature_matrix([row], FEATURES)
        assert model.percentile_of_score(flat.score(matrix[0])) == model.percentile(row)


# ------------------------------------------------- out of support (ADR-0017, #359)

CHANNEL = ("amount_log10", "hour_deviation", "count_24h", "channel_UPI_COLLECT_APPROVAL")


@pytest.fixture(scope="module")
def channel_model(config: AnomalyConfig) -> AnomalyModel:
    """Trained on rows where the collect channel is never used: a constant 0 column."""
    rows = [{**row, "channel_UPI_COLLECT_APPROVAL": 0.0} for row in _rows(N_TRAIN, seed=5)]
    return train_anomaly(rows, CHANNEL, config)


def test_training_records_the_constant_columns(channel_model: AnomalyModel) -> None:
    assert channel_model.constant == ((3, 0.0),)
    assert channel_model.metrics()["n_constant_features"] == 1.0


def test_a_value_training_never_had_gets_q_1(channel_model: AnomalyModel) -> None:
    """The forest can't split on the constant column, so its own score barely moves; the
    rule gives q = 1 however typical the rest of the payment is."""
    typical = {"amount_log10": 3.0, "hour_deviation": 0.5, "count_24h": 2.0}
    seen = {**typical, "channel_UPI_COLLECT_APPROVAL": 0.0}
    unseen = {**typical, "channel_UPI_COLLECT_APPROVAL": 1.0}
    assert channel_model.percentile(seen) < 0.9
    assert channel_model.percentile_of_score(channel_model.score(unseen)) < 0.9
    assert channel_model.percentile(unseen) == 1.0


def test_every_scoring_path_applies_the_rule(channel_model: AnomalyModel) -> None:
    flat = FlatForest.of(channel_model.forest)
    rows = [
        {**row, "channel_UPI_COLLECT_APPROVAL": float(i % 2)}
        for i, row in enumerate(_rows(40, seed=6))
    ]
    matrix = feature_matrix(rows, CHANNEL)
    batch = channel_model.percentiles(matrix)
    one_by_one = [channel_model.percentile(row) for row in rows]
    flat_path = [channel_model.percentile_of_row(m, flat.score(m)) for m in matrix]
    np.testing.assert_array_equal(batch, one_by_one)
    np.testing.assert_array_equal(batch, flat_path)
    assert np.all(batch[1::2] == 1.0)


def test_a_model_with_no_constant_column_is_unchanged(model: AnomalyModel) -> None:
    assert model.constant == ()
    rows = _rows(30, seed=7)
    matrix = feature_matrix(rows, FEATURES)
    expected = [model.percentile_of_score(s) for s in model.scores(matrix)]
    np.testing.assert_array_equal(model.percentiles(matrix), expected)


def test_the_blob_keeps_the_constant_columns(channel_model: AnomalyModel) -> None:
    restored = AnomalyModel.from_bytes(channel_model.to_bytes())
    assert restored.constant == channel_model.constant


def test_a_format_1_blob_still_loads_with_no_rule(channel_model: AnomalyModel) -> None:
    """Artifacts stored before ADR-0017 keep scoring as they did until the next training."""
    import io

    import joblib

    buffer = io.BytesIO()
    joblib.dump(
        {
            "format": 1,
            "forest": channel_model.forest,
            "feature_list": list(channel_model.feature_list),
            "quantiles": channel_model.quantiles,
            "n_train": channel_model.n_train,
        },
        buffer,
    )
    legacy = AnomalyModel.from_bytes(buffer.getvalue())
    assert legacy.constant == ()
    unseen = {"amount_log10": 3.0, "hour_deviation": 0.5, "count_24h": 2.0}
    unseen["channel_UPI_COLLECT_APPROVAL"] = 1.0
    assert legacy.percentile(unseen) < 1.0
