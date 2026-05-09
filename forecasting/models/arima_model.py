"""
ARIMA forecasting with automatic order selection by AIC.

Why AIC grid search rather than fixed orders:
  Different ONS series have different dynamics — the CPI 12-month rate is
  largely stationary, while the CPI level series has a clear trend that
  needs differencing. Hard-coding ARIMA(p,d,q) for one would overfit the
  other. AIC grid search picks orders that balance fit and parsimony,
  separately per series, with about a second of CPU per fit.

Why AIC and not BIC or AICc:
  AIC, BIC, and AICc rank candidates almost identically for monthly
  macroeconomic series (n ≈ 100–500). AIC is the statsmodels default and
  the most familiar to readers — easier to defend in an interview.

Why not pmdarima (auto_arima):
  Adds ~20 MB and a brittle Cython dependency to the Lambda zip while
  doing essentially the same grid search we do here. Re-evaluate if we
  ever need seasonal ARIMA — pmdarima's seasonal-component handling is
  noticeably better than rolling our own.
"""

from __future__ import annotations

import math
import warnings
from dataclasses import dataclass

import pandas as pd
from statsmodels.tsa.arima.model import ARIMA


@dataclass
class ForecastResult:
    """Output of a single forecast run for one series."""
    order: tuple[int, int, int]   # the (p, d, q) chosen by grid search
    aic: float
    forecast: pd.DataFrame        # columns: date, value, lower_bound, upper_bound


def fit_best_arima(
    series: pd.Series,
    *,
    max_p: int = 2,
    max_d: int = 1,
    max_q: int = 2,
):
    """
    Grid search (p, d, q) over the supplied bounds, return the lowest-AIC fit.

    `series` must be a pandas Series indexed by a DatetimeIndex with monthly
    frequency. Statsmodels infers the frequency for forecast horizons.

    Returns a tuple of (fitted_model, order). Raises ValueError if no
    combination converged — typically a sign that the input series is too
    short or too noisy to model.
    """
    if len(series) < 24:
        raise ValueError(
            f"ARIMA needs at least 24 observations for stable estimates; got {len(series)}."
        )

    best_aic = math.inf
    best_fit = None
    best_order: tuple[int, int, int] | None = None

    # statsmodels emits ConvergenceWarnings for many candidate orders during
    # the search — that's expected and noisy. Suppress here, log the chosen
    # order in the caller.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")

        for p in range(max_p + 1):
            for d in range(max_d + 1):
                for q in range(max_q + 1):
                    if (p, d, q) == (0, 0, 0):
                        continue  # degenerate — would just predict the mean
                    try:
                        model = ARIMA(series, order=(p, d, q))
                        fit = model.fit(method_kwargs={"warn_convergence": False})
                    except Exception:
                        # Common failure modes: non-invertible MA, non-stationary AR,
                        # numerical instability. Skip and keep searching.
                        continue

                    if math.isfinite(fit.aic) and fit.aic < best_aic:
                        best_aic = fit.aic
                        best_fit = fit
                        best_order = (p, d, q)

    if best_fit is None or best_order is None:
        raise ValueError(
            "No ARIMA configuration converged. "
            "The series may be too short, too noisy, or contain too many missing months."
        )

    return best_fit, best_order


def forecast_series(
    series: pd.Series,
    horizon_months: int,
    confidence_level: float = 0.95,
) -> ForecastResult:
    """
    End-to-end: fit, forecast `horizon_months` ahead, return tidy DataFrame.

    Output frame columns:
        date         — the period being forecast (first of month)
        value        — point forecast
        lower_bound  — lower end of the (1 - confidence_level)*100% interval
        upper_bound  — upper end of the same interval
    """
    if horizon_months < 1:
        raise ValueError(f"horizon_months must be >= 1, got {horizon_months}")
    if not (0 < confidence_level < 1):
        raise ValueError(f"confidence_level must be in (0, 1), got {confidence_level}")

    fit, order = fit_best_arima(series)
    alpha = 1 - confidence_level

    forecast = fit.get_forecast(steps=horizon_months)
    mean = forecast.predicted_mean
    ci = forecast.conf_int(alpha=alpha)

    # ci columns are named like "lower y" / "upper y" depending on the version
    # of statsmodels — index by position so we don't fight that.
    df = pd.DataFrame({
        "date": mean.index.to_pydatetime(),
        "value": mean.values,
        "lower_bound": ci.iloc[:, 0].values,
        "upper_bound": ci.iloc[:, 1].values,
    })
    # Normalise dates to first-of-month, drop time component.
    df["date"] = pd.to_datetime(df["date"]).dt.to_period("M").dt.to_timestamp().dt.date

    return ForecastResult(order=order, aic=float(fit.aic), forecast=df)
