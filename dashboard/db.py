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
"""

from __future__ import annotations

import os
from typing import Any

import pandas as pd
import requests
import streamlit as st

CACHE_TTL_SECONDS = 60 * 60  # 1 hour — data updates monthly


def _config() -> tuple[str, str]:
    """
    Read the Supabase REST URL and anon key from env vars.

    Fail loudly at first use if either is missing — silent fallback to a stale
    cache or empty data would mask the misconfiguration on Render.
    """
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_ANON_KEY")
    if not url or not key:
        raise RuntimeError(
            "SUPABASE_URL and SUPABASE_ANON_KEY must be set. "
            "On Render, configure them under Environment → Environment Variables."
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
    base, key = _config()
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        # PostgREST uses Accept-Profile to pick a schema; the public one is the default.
        "Accept": "application/json",
    }
    response = requests.get(_build_url(base, table), params=params, headers=headers, timeout=15)
    response.raise_for_status()
    return response.json()


# ---------------------------------------------------------------------------
# Typed query helpers
#
# Each returns a tidy DataFrame. Empty results return an empty frame with the
# expected columns so chart code doesn't have to special-case "no data yet".
# ---------------------------------------------------------------------------

OBS_COLUMNS_CPI   = ["date", "series_id", "series_name", "value", "period_type", "ons_title"]
OBS_COLUMNS_HPI   = ["date", "region_name", "average_price", "index", "monthly_change_pct", "annual_change_pct"]
OBS_COLUMNS_WAGES = ["date", "series_id", "series_name", "value", "period_type"]
FORECAST_COLUMNS  = ["dataset_id", "series_id", "forecast_date", "target_date", "value", "lower_bound", "upper_bound", "model_name"]


def _to_frame(rows: list[dict], columns: list[str], date_columns: list[str]) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=columns)
    for col in date_columns:
        if col in df.columns:
            df[col] = pd.to_datetime(df[col], errors="coerce")
    return df


# Supabase/PostgREST caps responses at 1000 rows by default. All three
# observation tables are well under 20 000 rows even at full history, so
# requesting 20 000 is a safe ceiling that avoids silent truncation.
_MAX_ROWS = 20_000


@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner=False)
def fetch_cpi(series_id: str | None = None) -> pd.DataFrame:
    filters = {"series_id": f"eq.{series_id}"} if series_id else None
    rows = _request("cpi_observations", _build_params(
        select=",".join(OBS_COLUMNS_CPI), order="date.asc",
        filters=filters, limit=_MAX_ROWS,
    ))
    return _to_frame(rows, OBS_COLUMNS_CPI, ["date"])


@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner=False)
def fetch_hpi(region_name: str | None = None) -> pd.DataFrame:
    filters = {"region_name": f"eq.{region_name}"} if region_name else None
    rows = _request("hpi_observations", _build_params(
        select=",".join(OBS_COLUMNS_HPI), order="date.asc",
        filters=filters, limit=_MAX_ROWS,
    ))
    return _to_frame(rows, OBS_COLUMNS_HPI, ["date"])


@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner=False)
def fetch_wages(series_id: str | None = None) -> pd.DataFrame:
    filters = {"series_id": f"eq.{series_id}"} if series_id else None
    rows = _request("wages_observations", _build_params(
        select=",".join(OBS_COLUMNS_WAGES), order="date.asc",
        filters=filters, limit=_MAX_ROWS,
    ))
    return _to_frame(rows, OBS_COLUMNS_WAGES, ["date"])


@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner=False)
def fetch_latest_forecast(dataset_id: str, series_id: str) -> pd.DataFrame:
    """
    Return only the most recent forecast run for one series.

    The forecasts table keeps every historical run (so we can plot how
    predictions evolved over time). For the default chart we want the latest
    set of predictions only, found by filtering on the max forecast_date.

    We do this client-side instead of with a window-function view because
    the table is small (<1k rows/year) and Supabase's free tier discourages
    custom views.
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
