"""
Supabase read client for the dashboard.

Why direct REST instead of supabase-py:
  We only ever do anonymous SELECTs against four tables. PostgREST exposes
  exactly that as a plain HTTPS endpoint; bringing in supabase-py would mean
  ~30 MB of extra deps (gotrue, postgrest, realtime, storage3, httpx) for no
  feature we use.

Why anon key, not service-role:
  RLS in schema.sql grants public SELECT to the `anon` role on every table
  the dashboard reads. The anon key is publishable by design — Supabase docs
  explicitly say it's safe to ship in client-side code. We still keep it in
  an env var so we can rotate it without redeploying source.

Caching:
  Every query is wrapped in @st.cache_data. The TTL (default 1 hour) keeps
  Supabase request volume polite — we publish monthly, so re-fetching every
  page-view would be wasteful. Streamlit's cache is per-process; on Render
  free tier the dyno cold-starts after 15 min idle and the cache resets,
  which is fine.

Error handling:
  _request() raises DataFetchError on any failure (missing config, network
  error, non-2xx response). Callers in app.py catch it and show a friendly
  st.error banner rather than letting the whole page crash.
"""

from __future__ import annotations

import os
from typing import Any

import pandas as pd
import requests
import streamlit as st

CACHE_TTL_SECONDS = 60 * 60  # 1 hour — data updates monthly

# Supabase/PostgREST caps responses at 1000 rows by default. All three
# observation tables are well under 20 000 rows even at full history, so
# requesting 20 000 is a safe ceiling that avoids silent truncation.
_MAX_ROWS = 20_000


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class DataFetchError(Exception):
    """
    Raised when a Supabase fetch fails for any reason.

    Carries a short user-facing message (shown in st.error) and an optional
    longer detail string for the expander.
    """
    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.detail = detail


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _config() -> tuple[str, str]:
    """
    Read the Supabase REST URL and anon key from env vars.
    Raises DataFetchError with setup instructions if either is missing.
    """
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_ANON_KEY")
    if not url or not key:
        raise DataFetchError(
            "Dashboard is not configured — Supabase credentials missing.",
            detail=(
                "SUPABASE_URL and SUPABASE_ANON_KEY must be set as environment "
                "variables. On Render: Dashboard → Environment → Add environment variable."
            ),
        )
    return url.rstrip("/"), key


def _build_url(base: str, table: str) -> str:
    """PostgREST exposes each table at /rest/v1/<table>."""
    return f"{base}/rest/v1/{table}"


def _build_params(
    *,
    select: str,
    order: str | None = None,
    filters: dict[str, str] | None = None,
    limit: int | None = None,
) -> dict[str, str]:
    """
    Build a PostgREST query string.

    PostgREST filter syntax is `<column>=<op>.<value>`, e.g. series_id=eq.D7BT.
    We restrict callers to passing already-formed `op.value` strings so we
    don't have to teach this helper about every operator.
    """
    params: dict[str, str] = {"select": select}
    if order:
        params["order"] = order
    if limit is not None:
        params["limit"] = str(limit)
    if filters:
        for column, op_value in filters.items():
            params[column] = op_value
    return params


def _request(table: str, params: dict[str, str]) -> list[dict[str, Any]]:
    """
    Make a GET request to PostgREST.
    Raises DataFetchError on any failure so callers always get a typed error.
    """
    try:
        base, key = _config()
    except DataFetchError:
        raise

    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
    }

    try:
        response = requests.get(
            _build_url(base, table),
            params=params,
            headers=headers,
            timeout=15,
        )
    except requests.exceptions.ConnectionError as exc:
        raise DataFetchError(
            "Could not connect to the database — check your internet connection.",
            detail=f"Connection error while fetching table '{table}'.",
        ) from exc
    except requests.exceptions.Timeout as exc:
        raise DataFetchError(
            "The database request timed out — Supabase may be under load.",
            detail=f"Timeout after 15 s fetching table '{table}'.",
        ) from exc
    except requests.exceptions.RequestException as exc:
        raise DataFetchError(
            "An unexpected network error occurred.",
            detail=str(exc),
        ) from exc

    if response.status_code == 401:
        raise DataFetchError(
            "Authentication failed — the Supabase anon key may be invalid or expired.",
            detail=f"HTTP 401 on table '{table}'. Rotate SUPABASE_ANON_KEY in Render.",
        )
    if response.status_code == 404:
        raise DataFetchError(
            f"Table '{table}' not found — the database schema may need to be re-applied.",
            detail=f"HTTP 404 on {_build_url(base, table)}.",
        )
    if not response.ok:
        raise DataFetchError(
            f"Database returned an error (HTTP {response.status_code}).",
            detail=response.text[:400],
        )

    return response.json()


# ---------------------------------------------------------------------------
# DataFrame helpers
# ---------------------------------------------------------------------------

OBS_COLUMNS_CPI   = ["date", "series_id", "series_name", "value", "period_type", "ons_title"]
OBS_COLUMNS_HPI   = ["date", "region_name", "average_price", "index", "monthly_change_pct", "annual_change_pct"]
OBS_COLUMNS_WAGES = ["date", "series_id", "series_name", "value", "period_type"]
FORECAST_COLUMNS  = ["dataset_id", "series_id", "forecast_date", "target_date", "value", "lower_bound", "upper_bound", "model_name"]

# Empty sentinel frames — returned on fetch failure so chart code never
# has to handle None. Columns match the real schema so .empty checks work.
_EMPTY: dict[str, pd.DataFrame] = {
    "cpi":      pd.DataFrame(columns=OBS_COLUMNS_CPI),
    "hpi":      pd.DataFrame(columns=OBS_COLUMNS_HPI),
    "wages":    pd.DataFrame(columns=OBS_COLUMNS_WAGES),
    "forecast": pd.DataFrame(columns=FORECAST_COLUMNS),
}


def _to_frame(rows: list[dict], columns: list[str], date_columns: list[str]) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=columns)
    for col in date_columns:
        if col in df.columns:
            df[col] = pd.to_datetime(df[col], errors="coerce")
    return df


# ---------------------------------------------------------------------------
# Public fetch functions
#
# Each raises DataFetchError on failure — callers in app.py are responsible
# for catching it and displaying a friendly st.error banner.
# show_spinner is enabled so users see feedback on cold cache loads.
# ---------------------------------------------------------------------------

@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner="Loading inflation data…")
def fetch_cpi(series_id: str | None = None) -> pd.DataFrame:
    filters = {"series_id": f"eq.{series_id}"} if series_id else None
    rows = _request("cpi_observations", _build_params(
        select=",".join(OBS_COLUMNS_CPI), order="date.asc",
        filters=filters, limit=_MAX_ROWS,
    ))
    return _to_frame(rows, OBS_COLUMNS_CPI, ["date"])


@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner="Loading house price data…")
def fetch_hpi(region_name: str | None = None) -> pd.DataFrame:
    filters = {"region_name": f"eq.{region_name}"} if region_name else None
    rows = _request("hpi_observations", _build_params(
        select=",".join(OBS_COLUMNS_HPI), order="date.asc",
        filters=filters, limit=_MAX_ROWS,
    ))
    return _to_frame(rows, OBS_COLUMNS_HPI, ["date"])


@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner="Loading wages data…")
def fetch_wages(series_id: str | None = None) -> pd.DataFrame:
    filters = {"series_id": f"eq.{series_id}"} if series_id else None
    rows = _request("wages_observations", _build_params(
        select=",".join(OBS_COLUMNS_WAGES), order="date.asc",
        filters=filters, limit=_MAX_ROWS,
    ))
    return _to_frame(rows, OBS_COLUMNS_WAGES, ["date"])


@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner="Loading forecast data…")
def fetch_latest_forecast(dataset_id: str, series_id: str) -> pd.DataFrame:
    """
    Return only the most recent forecast run for one series.

    The forecasts table keeps every historical run (so we can plot how
    predictions evolved over time). For the default chart we want the latest
    set of predictions only, found by filtering on the max forecast_date.
    """
    rows = _request("forecasts", _build_params(
        select=",".join(FORECAST_COLUMNS),
        filters={"dataset_id": f"eq.{dataset_id}", "series_id": f"eq.{series_id}"},
        order="forecast_date.desc,target_date.asc",
    ))
    df = _to_frame(rows, FORECAST_COLUMNS, ["forecast_date", "target_date"])
    if df.empty:
        return df
    latest = df["forecast_date"].max()
    return df[df["forecast_date"] == latest].sort_values("target_date").reset_index(drop=True)


# ---------------------------------------------------------------------------
# Safe wrappers
#
# Used in app.py wherever a fetch failure should silently return empty data
# (e.g. sidebar region list) rather than propagating an exception.
# ---------------------------------------------------------------------------

def safe_fetch_hpi(region_name: str | None = None) -> tuple[pd.DataFrame, str | None]:
    """Returns (dataframe, error_message). error_message is None on success."""
    try:
        return fetch_hpi(region_name), None
    except DataFetchError as exc:
        return _EMPTY["hpi"], str(exc)


def safe_fetch_cpi(series_id: str | None = None) -> tuple[pd.DataFrame, str | None]:
    try:
        return fetch_cpi(series_id), None
    except DataFetchError as exc:
        return _EMPTY["cpi"], str(exc)


def safe_fetch_wages(series_id: str | None = None) -> tuple[pd.DataFrame, str | None]:
    try:
        return fetch_wages(series_id), None
    except DataFetchError as exc:
        return _EMPTY["wages"], str(exc)


def safe_fetch_latest_forecast(dataset_id: str, series_id: str) -> tuple[pd.DataFrame, str | None]:
    try:
        return fetch_latest_forecast(dataset_id, series_id), None
    except DataFetchError as exc:
        return _EMPTY["forecast"], str(exc)
