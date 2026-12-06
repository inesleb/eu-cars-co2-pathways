"""Checks for the rolling-origin cross-validation of the EV-share models (src/model_selection.py)."""
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from src import data_processing as dp
from src import model_selection as ms

ROOT = Path(__file__).parents[1]


@pytest.fixture(scope="module")
def cfg():
    c = yaml.safe_load((ROOT / "config.yaml").read_text())
    c["paths"] = {k: ROOT / v for k, v in c["paths"].items()}
    return c


@pytest.fixture(scope="module")
def eea(cfg):
    return dp.load_eea(cfg["paths"]["eea"], cfg["eu27"])


@pytest.fixture(scope="module")
def result(eea, cfg):
    return ms.run(eea, cfg)


def test_statistical_forecasts():
    line = pd.Series([0.10, 0.12, 0.14, 0.16, 0.18], index=range(2021, 2026))
    assert ms.statistical_forecast(line, 2027, "linear") == pytest.approx(0.22)
    assert ms.statistical_forecast(line, 2027, "naive") == pytest.approx(0.18)
    steep = pd.Series([0.5, 0.7, 0.9, 0.95, 0.99], index=range(2021, 2026))
    for kind in ms.STATISTICAL:   # a share never leaves [0, 1]
        assert 0 <= ms.statistical_forecast(steep, 2030, kind) <= 1


def test_no_future_data_in_training(eea, cfg):
    s = cfg["model_selection"]
    panel = ms.country_panel(eea, cfg["eu27"])
    examples = ms.all_examples(panel, s["window"], s["horizons"])
    for origin in range(s["first_origin"], cfg["years"]["base"]):
        X, y, target_years = ms.training_set(examples, origin)
        assert len(y) > 0 and target_years.max() <= origin
    assert "EU27" in panel.columns and len(panel.columns) == 28


def test_cv_rows_are_consistent(result, eea, cfg):
    cv = result[0]
    panel = ms.country_panel(eea, cfg["eu27"])
    assert set(cv.model) == set(ms.MODELS)
    assert (cv.target_year == cv.origin + cv.horizon).all() and cv.target_year.max() <= cfg["years"]["base"]
    assert np.allclose(cv.error, cv.predicted - cv.actual)
    actual = [panel.at[t, u] for t, u in zip(cv.target_year, cv.unit)]
    assert np.allclose(cv.actual, actual)
    # every model is scored on exactly the same forecasts
    n = cv.groupby(["scope", "horizon", "model"]).size().unstack()
    assert (n.nunique(axis=1) == 1).all()


def test_linear_trend_is_among_the_best_for_countries(result):
    # the result the paper reports: on the country panel, the pipeline's straight line ranks first or second
    # at every horizon, ahead of random forest, gradient boosting, exponential and S-curve extrapolation
    summary = result[1]
    linear = summary[(summary.scope == "countries") & summary.used_in_pipeline]
    assert len(linear) == 3 and (linear["rank"] <= 2).all()


def test_cv_is_deterministic(eea, cfg, result):
    again = ms.run(eea, cfg)[1]
    pd.testing.assert_frame_equal(result[1], again)


def test_coverage_counts_add_up(result, cfg):
    cv, _, cov = result
    lin = cv[cv.model == "linear"]
    assert (lin.lo90 <= lin.hi90).all() and cv[cv.model != "linear"].lo90.isna().all()
    assert (cov.inside + cov.above_band + cov.below_band == cov.n_forecasts).all()
    assert cov.coverage.between(0, 1).all() and (cov.ci_lo <= cov.coverage).all() and (cov.coverage <= cov.ci_hi).all()
    recent = cov[cov.origins == f"origins {cfg['years']['history_start']}+"]
    assert recent.n_forecasts.sum() == (lin.origin >= cfg["years"]["history_start"]).sum()


def test_calibrated_ranges(result, cfg, eea):
    cv = result[0]
    factor = ms.calibration_factor(cv, cfg["years"]["history_start"])
    assert factor >= 1
    targets = dp.load_targets(cfg["paths"]["targets"])
    small = {**cfg, "n_draws": 2000}
    out = ms.calibrated_ranges(small, dp.drivers(eea), targets, factor, [2030]).set_index("ranges")
    base, cal = out.loc["baseline"], out.loc["calibrated"]
    assert set(out.scenario) == {"slow"}   # only the trend-based scenario is affected
    assert abs(cal["median"] - base["median"]) < 1.0                       # same centre
    assert cal["p5"] < base["p5"] and cal["p95"] > base["p95"]            # wider band
