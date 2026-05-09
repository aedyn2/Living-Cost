"""
Streamlit dashboard for the Living Cost pipeline.

Single-page app with tabs (Overview / CPI / Housing / Wages / Forecasts).
All data is fetched from Supabase via PostgREST using the anon key — see
db.py for the rationale.

Deployment: Render free-tier web service. See dashboard/README.md for setup.
"""

from __future__ import annotations

import streamlit as st
from charts import forecast_overlay_chart, line_chart, multi_series_chart
from db import (
    fetch_cpi,
    fetch_hpi,
    fetch_latest_forecast,
    fetch_wages,
)

# ---------------------------------------------------------------------------
# Page setup — must be the first Streamlit call.
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="UK Cost of Living",
    page_icon="📊",
    layout="wide",
)

st.title("UK Cost of Living")
st.caption(
    "Inflation, housing, and wages from the Office for National Statistics, "
    "with monthly ARIMA forecasts. "
    "Data refreshes automatically when ONS publishes a new month."
)


# ---------------------------------------------------------------------------
# Series selector helpers
#
# Picking a series_id from a dropdown of "name (id)" labels keeps the URL
# query-string-free and avoids hard-coding labels in two places.
# ---------------------------------------------------------------------------

def _series_options(df, id_col: str, name_col: str) -> dict[str, str]:
    """{"CPI All Items (D7BT)": "D7BT", ...} sorted by display name."""
    if df.empty:
        return {}
    pairs = (
        df[[id_col, name_col]]
        .drop_duplicates()
        .sort_values(name_col)
        .itertuples(index=False, name=None)
    )
    return {f"{name} ({sid})": sid for sid, name in pairs}


# ---------------------------------------------------------------------------
# Tabs
# ---------------------------------------------------------------------------

tab_overview, tab_cpi, tab_hpi, tab_wages, tab_forecast = st.tabs(
    ["Overview", "Inflation (CPI)", "Housing (HPI)", "Wages", "Forecasts"]
)

# ----- Overview ------------------------------------------------------------
with tab_overview:
    st.header("Overview")
    st.markdown(
        "Headline indicators at the most recent published month. "
        "Use the tabs above for full series and forecasts."
    )

    cpi_all = fetch_cpi()
    wages_all = fetch_wages()
    hpi_uk = fetch_hpi(region_name="United Kingdom")

    cols = st.columns(3)
    if not cpi_all.empty:
        latest_cpi = cpi_all.sort_values("date").iloc[-1]
        cols[0].metric(
            label=f"CPI — {latest_cpi['series_name']}",
            value=f"{latest_cpi['value']:.2f}",
            help=f"As of {latest_cpi['date']:%B %Y}",
        )
    if not wages_all.empty:
        latest_wages = wages_all.sort_values("date").iloc[-1]
        cols[1].metric(
            label=f"Wages — {latest_wages['series_name']}",
            value=f"£{latest_wages['value']:.2f}",
            help=f"As of {latest_wages['date']:%B %Y}",
        )
    if not hpi_uk.empty:
        latest_hpi = hpi_uk.sort_values("date").iloc[-1]
        cols[2].metric(
            label="UK avg house price",
            value=f"£{latest_hpi['average_price']:,.0f}",
            delta=(
                f"{latest_hpi['annual_change_pct']:+.1f}% YoY"
                if latest_hpi["annual_change_pct"] is not None else None
            ),
            help=f"As of {latest_hpi['date']:%B %Y}",
        )

    if not cpi_all.empty:
        st.plotly_chart(
            multi_series_chart(
                cpi_all,
                x="date", y="value", series_col="series_name",
                title="CPI — all tracked series",
                y_label="Value",
            ),
            use_container_width=True,
        )

# ----- CPI -----------------------------------------------------------------
with tab_cpi:
    st.header("Inflation")
    df = fetch_cpi()
    if df.empty:
        st.info("No CPI data yet. The pipeline runs monthly — check back after the next ONS release.")
    else:
        options = _series_options(df, "series_id", "series_name")
        choice = st.selectbox("Series", list(options.keys()), key="cpi_select")
        selected = df[df["series_id"] == options[choice]].sort_values("date")

        st.plotly_chart(
            line_chart(
                selected, x="date", y="value",
                title=f"{choice}", y_label="Value",
            ),
            use_container_width=True,
        )
        with st.expander("Raw data"):
            st.dataframe(selected, use_container_width=True, hide_index=True)

# ----- Housing -------------------------------------------------------------
with tab_hpi:
    st.header("House prices")
    df = fetch_hpi()
    if df.empty:
        st.info("No HPI data yet.")
    else:
        regions = sorted(df["region_name"].dropna().unique().tolist())
        region = st.selectbox("Region", regions, index=regions.index("United Kingdom") if "United Kingdom" in regions else 0)
        selected = df[df["region_name"] == region].sort_values("date")

        col1, col2 = st.columns(2)
        with col1:
            st.plotly_chart(
                line_chart(
                    selected, x="date", y="average_price",
                    title=f"Average price — {region}", y_label="£",
                ),
                use_container_width=True,
            )
        with col2:
            st.plotly_chart(
                line_chart(
                    selected, x="date", y="annual_change_pct",
                    title=f"Annual change — {region}", y_label="% YoY",
                ),
                use_container_width=True,
            )
        with st.expander("Raw data"):
            st.dataframe(selected, use_container_width=True, hide_index=True)

# ----- Wages ---------------------------------------------------------------
with tab_wages:
    st.header("Wages")
    df = fetch_wages()
    if df.empty:
        st.info("No wages data yet.")
    else:
        options = _series_options(df, "series_id", "series_name")
        choice = st.selectbox("Series", list(options.keys()), key="wages_select")
        selected = df[df["series_id"] == options[choice]].sort_values("date")

        st.plotly_chart(
            line_chart(
                selected, x="date", y="value",
                title=f"{choice}", y_label="£",
            ),
            use_container_width=True,
        )
        with st.expander("Raw data"):
            st.dataframe(selected, use_container_width=True, hide_index=True)

# ----- Forecasts -----------------------------------------------------------
with tab_forecast:
    st.header("Forecasts")
    st.markdown(
        "Predictions from a per-series ARIMA model fit on all available history. "
        "The shaded band is the 95% confidence interval — wider bands mean less "
        "confident predictions, not bigger predicted moves."
    )

    # Same set the forecast Lambda runs on. Hard-coded here (rather than read
    # from the forecasts table) so the dropdown still works on a fresh DB
    # before the first forecast run completes.
    FORECAST_PICKS = [
        ("cpi",   "D7BT", "cpi_observations",   "CPIH 12-mo rate"),
        ("cpi",   "D7G7", "cpi_observations",   "CPI 12-mo rate"),
        ("wages", "KAB9", "wages_observations", "Average weekly earnings — total pay"),
    ]
    labels = {f"{label} ({sid})": (ds, sid, table) for ds, sid, table, label in FORECAST_PICKS}
    choice = st.selectbox("Series", list(labels.keys()), key="forecast_select")
    dataset_id, series_id, _ = labels[choice]

    forecast_df = fetch_latest_forecast(dataset_id, series_id)
    history_df = fetch_cpi(series_id=series_id) if dataset_id == "cpi" else fetch_wages(series_id=series_id)

    if history_df.empty:
        st.info("No history yet for this series.")
    elif forecast_df.empty:
        st.warning(
            "History is loaded but no forecast has been computed yet. "
            "The forecast Lambda runs on the 26th of each month — check back then."
        )
        st.plotly_chart(
            line_chart(history_df, x="date", y="value", title=choice, y_label="Value"),
            use_container_width=True,
        )
    else:
        as_of = forecast_df["forecast_date"].iloc[0]
        as_of_str = as_of.strftime("%d %B %Y").lstrip("0") if hasattr(as_of, "strftime") else str(as_of)
        st.caption(f"Forecast computed on {as_of_str}.")
        st.plotly_chart(
            forecast_overlay_chart(
                history_df, forecast_df,
                title=choice, y_label="Value",
            ),
            use_container_width=True,
        )
        with st.expander("Forecast values"):
            st.dataframe(
                forecast_df[["target_date", "value", "lower_bound", "upper_bound", "model_name"]],
                use_container_width=True, hide_index=True,
            )
