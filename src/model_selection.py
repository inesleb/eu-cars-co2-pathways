"""Model selection: which model should project the EV share of sales?

The Slow scenario projects the EV share with a straight-line trend on the last five years. This module
checks that choice against alternatives with rolling-origin cross-validation, the time-series version of
cross-validation: pretend it is the end of year `origin`, fit each model on what was known then, predict
`origin + h`, and compare with what happened. Doing this for every EU-27 country and several origins gives
hundreds of out-of-sample forecasts instead of the handful the EU total alone allows.

Candidate models
    naive       the share stays at its last value
    linear      straight line on the last `window` years (the model the pipeline uses)
    loglinear   straight line on log(share): exponential growth
    logit       straight line on logit(share): S-curve extrapolated from the trend
    ridge, random_forest, gradient_boosting
                machine-learning models trained on all countries at once. Features: last share, its logit,
                last one-year change, average change over the window, horizon. Target: change in share
                from the origin to origin + h. Only examples whose target year is <= origin are used, so
                nothing from the future leaks into training.
"""
import numpy as np
import pandas as pd
from sklearn.ensemble import GradientBoostingRegressor, RandomForestRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from src import data_processing as dp
from src import model

STATISTICAL = ["naive", "linear", "loglinear", "logit"]
ML = ["ridge", "random_forest", "gradient_boosting"]
MODELS = STATISTICAL + ML
LEVEL = 0.90   # prediction-interval level checked by coverage()
EPS = 1e-4   # keeps log and logit finite for shares of exactly 0 or 1


def country_panel(eea, countries):
    """EV share of new-car sales, one column per country plus the EU-27 total ("EU27"), indexed by year."""
    panel = {c: dp.drivers(eea[eea.country == c]).ev_share for c in countries}
    panel["EU27"] = dp.drivers(eea).ev_share
    return pd.DataFrame(panel).sort_index()


def _logit(p):
    p = np.clip(p, EPS, 1 - EPS)
    return np.log(p / (1 - p))


def _line(x, y, at):
    slope, intercept = np.polyfit(x, y, 1)
    return slope * at + intercept


def statistical_forecast(history, target_year, kind):
    """Forecast `target_year` from `history` (a Series indexed by year, no gaps) with one statistical model."""
    yrs, y = history.index.to_numpy(float), history.to_numpy(float)
    if kind == "naive":
        pred = y[-1]
    elif kind == "linear":
        pred = _line(yrs, y, target_year)
    elif kind == "loglinear":
        pred = np.exp(_line(yrs, np.log(np.clip(y, EPS, None)), target_year))
    elif kind == "logit":
        pred = 1 / (1 + np.exp(-_line(yrs, _logit(y), target_year)))
    else:
        raise ValueError(f"unknown model: {kind}")
    return float(np.clip(pred, 0, 1))   # a share stays between 0 and 1


def features(history, horizon):
    """ML features from the last `window` years of one country."""
    y = history.to_numpy(float)
    return [y[-1], float(_logit(y[-1])), y[-1] - y[-2], (y[-1] - y[0]) / (len(y) - 1), horizon]


def all_examples(panel, window, horizons):
    """Every ML example the panel allows, countries only (the EU total is what we predict, not a training
    unit): features at origin o, target = share(o+h) - share(o). Returns X, y and each example's target year."""
    X, y, target_years = [], [], []
    for unit in panel.columns.drop("EU27"):
        s = panel[unit]
        for o in panel.index:
            hist = s.loc[o - window + 1:o]
            if len(hist) < window or hist.isna().any():
                continue
            for h in horizons:
                if pd.isna(s.get(o + h)):
                    continue
                X.append(features(hist, h))
                y.append(s[o + h] - s[o])
                target_years.append(o + h)
    return np.array(X), np.array(y), np.array(target_years)


def training_set(examples, origin):
    """The examples known at the end of `origin`: their target year is <= origin, so nothing leaks."""
    X, y, target_years = examples
    keep = target_years <= origin
    return X[keep], y[keep], target_years[keep]


def ml_models(seed, settings):
    return {
        "ridge": make_pipeline(StandardScaler(), Ridge(alpha=settings["ridge_alpha"])),
        "random_forest": RandomForestRegressor(n_estimators=settings["forest_trees"],
                                               min_samples_leaf=settings["min_samples_leaf"], random_state=seed),
        "gradient_boosting": GradientBoostingRegressor(n_estimators=settings["boosting_trees"], max_depth=2,
                                                       learning_rate=settings["learning_rate"],
                                                       random_state=seed),
    }


def rolling_origin_cv(panel, origins, window, horizons, last_year, seed, settings):
    """One row per unit x origin x horizon x model: predicted and actual EV share, and the error."""
    rows = []
    examples = all_examples(panel, window, horizons)
    for origin in origins:
        cases = []   # (unit, horizon, history) to forecast from this origin
        for unit in panel.columns:
            s = panel[unit]
            hist = s.loc[origin - window + 1:origin]
            if len(hist) < window or hist.isna().any():
                continue
            cases += [(unit, h, hist) for h in horizons
                      if origin + h <= last_year and pd.notna(s.get(origin + h))]
        if not cases:
            continue
        X, y, _ = training_set(examples, origin)
        X0 = np.array([features(hist, h) for _, h, hist in cases])
        ml_preds = {name: m.fit(X, y).predict(X0) for name, m in ml_models(seed, settings).items()}
        for i, (unit, h, hist) in enumerate(cases):
            t, last, actual = origin + h, hist.iloc[-1], panel.at[origin + h, unit]
            preds = {k: statistical_forecast(hist, t, k) for k in STATISTICAL}
            preds.update({k: float(np.clip(last + p[i], 0, 1)) for k, p in ml_preds.items()})
            # the 90% prediction interval the pipeline draws from (Student-t around the linear trend)
            band = model.fit_predict(pd.DataFrame({"year": hist.index, "value": hist.values}), h,
                                     "linear", LEVEL).iloc[-1]
            for k, p in preds.items():
                lo, hi = (band["lo"], band["hi"]) if k == "linear" else (np.nan, np.nan)
                rows.append({"unit": unit, "scope": "EU-27 total" if unit == "EU27" else "countries",
                             "origin": origin, "horizon": h, "target_year": t, "model": k,
                             "predicted": p, "actual": actual, "error": p - actual, "lo90": lo, "hi90": hi,
                             "inside_90": bool(lo <= actual <= hi) if k == "linear" else None})
    return pd.DataFrame(rows)


def summary(cv, used="linear"):
    """Mean absolute error, root mean squared error and bias (percentage points) per scope x model x horizon,
    with the rank of each model within its scope and horizon (1 = lowest mean absolute error)."""
    g = cv.assign(abs_err=cv.error.abs() * 100, sq_err=(cv.error * 100) ** 2, err_pp=cv.error * 100) \
          .groupby(["scope", "horizon", "model"])
    out = pd.DataFrame({
        "n_forecasts": g.size(),
        "mae_pp": g.abs_err.mean(),
        "rmse_pp": np.sqrt(g.sq_err.mean()),
        "bias_pp": g.err_pp.mean(),
    }).reset_index()
    out["rank"] = out.groupby(["scope", "horizon"]).mae_pp.rank(method="min").astype(int)
    out["used_in_pipeline"] = out.model == used
    order = {m: i for i, m in enumerate(MODELS)}
    return out.sort_values(["scope", "horizon", "rank", "model"], key=lambda c: c.map(order) if c.name == "model"
                           else c, kind="stable").reset_index(drop=True)


def coverage(cv, recent_from):
    """How often the actual EV share fell inside the linear trend's 90% prediction interval, per scope x horizon.

    A 90% interval should catch about 90% of outcomes. Two sets of origins are reported: all of them, and
    those from `recent_from` on, whose training windows already include the 2020-2021 jump, like the
    pipeline's own 2021-2025 fit. `ci_lo`/`ci_hi` give a 90% range for the rate (Beta(1 + hits, 1 + misses),
    uniform prior). Forecasts of different countries for the same year share common shocks (e.g. the 2024
    German subsidy cut), so they are not independent and this range is too narrow: a guide, not a test.
    """
    from scipy import stats
    lin = cv[cv.model == "linear"].assign(inside=lambda x: x.inside_90.astype(bool))
    parts = []
    for label, d in [("all origins", lin), (f"origins {recent_from}+", lin[lin.origin >= recent_from])]:
        g = d.groupby(["scope", "horizon"])
        out = pd.DataFrame({"n_forecasts": g.size(), "inside": g.inside.sum(),
                            "above_band": g.apply(lambda x: (x.actual > x.hi90).sum(), include_groups=False),
                            "below_band": g.apply(lambda x: (x.actual < x.lo90).sum(), include_groups=False),
                            "mean_width_pp": g.apply(lambda x: (x.hi90 - x.lo90).mean() * 100,
                                                     include_groups=False)}).reset_index()
        out.insert(0, "origins", label)
        parts.append(out)
    out = pd.concat(parts, ignore_index=True)
    out["coverage"] = out.inside / out.n_forecasts
    out["ci_lo"] = stats.beta.ppf(0.05, 1 + out.inside, 1 + out.n_forecasts - out.inside)
    out["ci_hi"] = stats.beta.ppf(0.95, 1 + out.inside, 1 + out.n_forecasts - out.inside)
    out["nominal"] = LEVEL
    return out


def calibration_factor(cv, recent_from, level=LEVEL):
    """How much the linear trend's prediction interval must be widened to catch `level` of the outcomes.

    Computed on the country forecasts from origins `recent_from` on (fits that already include the 2020-2021
    jump, like the pipeline's): the `level` quantile of |actual - centre| / half-width, all horizons pooled.
    1 means the interval is honest; it is never set below 1 (an interval is never narrowed).
    """
    d = cv[(cv.model == "linear") & (cv.scope == "countries") & (cv.origin >= recent_from)]
    centre, half = (d.hi90 + d.lo90) / 2, (d.hi90 - d.lo90) / 2
    return max(1.0, float(np.quantile(np.abs(d.actual - centre) / half, level)))


def calibrated_ranges(cfg, drv, targets, factor, horizons):
    """Rerun the trend-based scenarios with the EV-share interval widened by `factor`, next to the baseline.

    Medians stay the same by construction; the 90% interval and the share of draws meeting the target change.
    Scenarios whose EV share does not come from the trend (IEA-based, S-curve) are not affected.
    """
    from src import scenarios
    keys = [k for k, s in cfg["scenarios"].items() if s["ev_share"]["method"] == "trend"]
    rows = []
    for label, scale in [("baseline", 1.0), ("calibrated", factor)]:
        sims, _, years = scenarios.build(cfg, drv, only=keys, variant={"ev_band_scale": scale})
        for key, sim in sims.items():
            for y in horizons:
                c = sim["co2"][:, list(years).index(y)]
                target = dp.target_value(targets, y)
                rows.append({"scenario": key, "year": y, "ranges": label, "ev_band_scale": scale,
                             "median": np.median(c), "p5": np.percentile(c, 5), "p95": np.percentile(c, 95),
                             "target": target, "p_meet_in_force": np.mean(c <= target)})
    return pd.DataFrame(rows)


def run(eea, cfg):
    """Rolling-origin cross-validation of the EV-share models, as set in config.yaml (`model_selection`)."""
    ms = cfg["model_selection"]
    panel = country_panel(eea, cfg["eu27"])
    cv = rolling_origin_cv(panel, range(ms["first_origin"], cfg["years"]["base"]), ms["window"], ms["horizons"],
                           cfg["years"]["base"], cfg["seed"], ms["ml"])
    return cv, summary(cv), coverage(cv, cfg["years"]["history_start"])
