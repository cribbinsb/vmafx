# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Bootstrap correlation helpers of vmaf.routine: NaN guard and seeded draws."""

from __future__ import annotations

import warnings

import numpy as np
import pandas
import pytest

from vmaf.routine import _bootstrap_correlations, _correlation_stat


def _stat(xs: list[float], ys: list[float]) -> dict:
    df = pandas.DataFrame({"x": xs, "y": ys})
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        return _correlation_stat(df, "x", "y")


@pytest.mark.parametrize(
    ("xs", "ys"),
    [
        ([1.0, 1.0, 1.0], [1.0, 2.0, 3.0]),
        ([1.0, 2.0, 3.0], [1.0, 1.0, 1.0]),
        # two distinct values per column, but x is flat over the complete rows
        ([1.0, 1.0, 2.0], [1.0, 2.0, np.nan]),
    ],
)
def test_correlation_stat_undefined_is_nan_without_warning(
    xs: list[float], ys: list[float]
) -> None:
    stat = _stat(xs, ys)
    assert np.isnan(stat["plcc"])
    assert np.isnan(stat["srocc"])


def test_correlation_stat_defined_input_is_a_number() -> None:
    stat = _stat([1.0, 2.0, 3.0], [2.0, 4.0, 6.0])
    assert stat["plcc"] == pytest.approx(1.0)
    assert stat["srocc"] == pytest.approx(1.0)


def test_bootstrap_correlations_seeded_and_leaves_global_rng_alone() -> None:
    df = pandas.DataFrame(
        {
            "groundtruth": [10.0, 20.0, 30.0, 40.0, 50.0, 60.0],
            "first_prediction": [12.0, 18.0, 35.0, 33.0, 52.0, 58.0],
            "second_prediction": [11.0, 25.0, 28.0, 45.0, 44.0, 66.0],
        }
    )
    before = np.random.get_state()
    first = _bootstrap_correlations(df, 5, 0)
    after = np.random.get_state()
    second = _bootstrap_correlations(df, 5, 0)
    assert before[0] == after[0]
    np.testing.assert_array_equal(before[1], after[1])
    assert before[2:] == after[2:]
    np.testing.assert_array_equal(first, second)
