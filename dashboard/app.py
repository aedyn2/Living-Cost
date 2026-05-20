"""
Streamlit dashboard for the Living Cost pipeline.

Single-page app with tabs (Overview / CPI / Housing / Wages / Forecasts).
All data is fetched from Supabase via PostgREST using the anon key — see
db.py for the rationale.

Deployment: Render free-tier web service. See dashboard/README.md for setup.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st
from charts import (
    affordability_chart,
    cumulative_inflation_chart,
    dual_axis_chart,
    forecast_overlay_chart,
    line_chart,
    mortgage_history_chart,
    multi_series_chart,
    regional_bar_chart,
)
from db import (
    safe_fetch_cpi,
    safe_fetch_hpi,
    safe_fetch_latest_forecast,
    safe_fetch_wages,
)

# ---------------------------------------------------------------------------
# Page setup — must be the first Streamlit call.
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="UK Cost of Living",
    page_icon="📊",
    layout="wide",
)

st.title("UK Cost of Living Dashboard")
st.markdown(
    "How much more does life cost than it did 5 years ago? Can people still afford to buy a home? "
    "Are wages keeping up with rising prices? This dashboard pulls together the three headline "
    "datasets the ONS publishes every month — **inflation, house prices, and wages** — "
    "so you can explore the answers yourself, without needing an economics degree."
)

_intro_cpi, _intro_hpi, _intro_wages, _intro_fc = st.columns(4)
_intro_cpi.info(
    "📈 **Inflation (CPI)**  \n"
    "Track how prices have risen over time and find out what a sum of money from any "
    "past year is worth in today's money."
)
_intro_hpi.info(
    "🏠 **Housing (HPI)**  \n"
    "See average house prices by region, how affordability has changed, and what a "
    "mortgage would cost as a share of take-home pay."
)
_intro_wages.info(
    "💷 **Wages**  \n"
    "Explore average weekly earnings and compare wage growth directly against "
    "inflation to see whether workers are genuinely better off."
)
_intro_fc.info(
    "🔮 **Forecasts**  \n"
    "Six-month ARIMA model predictions for key series, with 95 % confidence "
    "bands so you can see how certain (or uncertain) the outlook is."
)
st.divider()

# ---------------------------------------------------------------------------
# Sidebar — global controls, persist across all tabs
# ---------------------------------------------------------------------------
with st.sidebar:
    st.header("⚙️ Controls")
    st.markdown("Settings apply to all charts across every tab.")

    # Time range
    st.subheader("Time range")
    _range_labels = {"1 year": 1, "5 years": 5, "10 years": 10, "20 years": 20, "All history": None}
    _range_default = "10 years"
    sb_range = st.radio(
        "Show data for",
        list(_range_labels.keys()),
        index=list(_range_labels.keys()).index(_range_default),
        key="sb_range_radio",
        label_visibility="collapsed",
    )
    sb_years: int | None = _range_labels[sb_range]

    # Smoothing
    st.subheader("Chart smoothing")
    sb_smooth: bool = st.toggle(
        "12-month rolling average",
        value=False,
        key="sb_smooth_toggle",
        help=(
            "Smooths out month-to-month noise so the underlying trend "
            "is easier to see. Raw data is still shown in the 'Raw data' expanders."
        ),
    )

    # Housing region
    st.subheader("Housing region")
    _all_hpi_regions, _hpi_load_err = safe_fetch_hpi()
    if _hpi_load_err:
        st.warning(f"⚠️ Could not load region list: {_hpi_load_err}")
    if not _all_hpi_regions.empty:
        _regions = sorted(_all_hpi_regions["region_name"].dropna().unique().tolist())
        sb_region: str = st.selectbox(
            "Region",
            _regions,
            index=_regions.index("United Kingdom") if "United Kingdom" in _regions else 0,
            key="sb_region_select",
            label_visibility="collapsed",
        )
    else:
        sb_region = "United Kingdom"

    st.divider()
    st.caption(
        "📅 Data updates automatically on the 25th of each month "
        "when ONS publishes new figures."
    )
    st.caption("Source: [Office for National Statistics](https://www.ons.gov.uk)")


# ---------------------------------------------------------------------------
# Helpers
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


def _time_range_selector(key: str) -> int | None:
    """
    Render a row of preset time-range buttons (1Y / 5Y / 10Y / 20Y / All).
    Returns the selected number of years, or None for All.
    """
    labels  = ["1Y", "5Y", "10Y", "20Y", "All"]
    values  = [1,    5,    10,    20,    None ]
    default = 2  # index → "10Y"

    if f"_range_{key}" not in st.session_state:
        st.session_state[f"_range_{key}"] = default

    cols = st.columns(len(labels) + 6)  # left-align buttons
    for i, (label, _val) in enumerate(zip(labels, values, strict=False)):
        is_active = st.session_state[f"_range_{key}"] == i
        if cols[i].button(
            label,
            key=f"_btn_{key}_{i}",
            type="primary" if is_active else "secondary",
            use_container_width=True,
        ):
            st.session_state[f"_range_{key}"] = i

    return values[st.session_state[f"_range_{key}"]]


def _delta_str(current: float, past: float, prefix: str = "") -> str:
    """Return a formatted delta string, e.g. '+12.3%' or '−£5,200'."""
    diff = current - past
    sign = "+" if diff >= 0 else "−"
    return f"{sign}{prefix}{abs(diff):,.1f}"


def _yoy_and_5y(df: pd.DataFrame, value_col: str) -> tuple[float | None, float | None]:
    """
    Return (year-on-year change, 5-year change) for a sorted single-series df.
    Returns None if not enough history.
    """
    if df.empty:
        return None, None
    df = df.sort_values("date")
    latest_val  = df[value_col].iloc[-1]
    latest_date = pd.to_datetime(df["date"].iloc[-1])

    def _find_nearest(target_date):
        diffs = (pd.to_datetime(df["date"]) - target_date).abs()
        idx = diffs.idxmin()
        if diffs[idx] > pd.Timedelta(days=90):
            return None
        return df.loc[idx, value_col]

    val_1y = _find_nearest(latest_date - pd.DateOffset(years=1))
    val_5y = _find_nearest(latest_date - pd.DateOffset(years=5))

    yoy = (latest_val - val_1y) if val_1y is not None else None
    y5  = (latest_val - val_5y) if val_5y is not None else None
    return yoy, y5


def _glossary(terms: dict[str, str]) -> None:
    """Render a collapsible glossary of terms in plain English."""
    with st.expander("📖 What do these terms mean?", expanded=False):
        for term, explanation in terms.items():
            st.markdown(f"**{term}** — {explanation}")


def _show_fetch_error(message: str) -> None:
    """Render a friendly error banner for a failed data fetch."""
    st.error(f"⚠️ {message}")


def _download_btn(csv_data: str, filename: str, key: str, label: str = "⬇️ Download CSV") -> None:
    """Render a right-aligned, compact download button below a chart."""
    _, btn_col = st.columns([5, 1])
    btn_col.download_button(
        label,
        data=csv_data,
        file_name=filename,
        mime="text/csv",
        key=key,
        use_container_width=True,
    )


# ---------------------------------------------------------------------------
# Tabs
# ---------------------------------------------------------------------------

tab_overview, tab_cpi, tab_hpi, tab_wages, tab_forecast = st.tabs(
    ["Overview", "Inflation (CPI)", "Housing (HPI)", "Wages", "Forecasts"]
)

# ===========================================================================
# OVERVIEW
# ===========================================================================
with tab_overview:
    st.header("Overview")
    st.markdown(
        "Headline indicators at the most recent published month. "
        "Use the tabs above for the full history and forecasts."
    )

    cpi_all,  _err_cpi   = safe_fetch_cpi()
    wages_all, _err_wages = safe_fetch_wages()
    hpi_uk,   _err_hpi   = safe_fetch_hpi(region_name="United Kingdom")
    for _err in (_err_cpi, _err_wages, _err_hpi):
        if _err:
            _show_fetch_error(_err)

    # --- KPI cards ----------------------------------------------------------
    cols = st.columns(3)

    # CPI card
    if not cpi_all.empty:
        d7bt = cpi_all[cpi_all["series_id"] == "D7BT"].sort_values("date")
        if not d7bt.empty:
            latest_cpi = d7bt.iloc[-1]
            yoy, y5 = _yoy_and_5y(d7bt, "value")
            cols[0].metric(
                label="CPI — All Items Index (2015 = 100)",
                value=f"{latest_cpi['value']:.1f}",
                delta=f"{yoy:+.1f} vs last year" if yoy is not None else None,
                help=(
                    f"As of {pd.to_datetime(latest_cpi['date']):%B %Y}. "
                    "A value above 100 means prices are higher than in 2015."
                ),
            )
            if yoy is not None:
                cols[0].caption(
                    f"{'🔴 Prices rising' if yoy > 0 else '🟢 Prices falling'} "
                    f"— up {yoy:+.1f} points in the last year"
                    + (f", up {y5:+.1f} points over 5 years" if y5 is not None else "")
                )

    # Wages card
    if not wages_all.empty:
        kab9 = wages_all[wages_all["series_id"] == "KAB9"].sort_values("date")
        if not kab9.empty:
            latest_wages = kab9.iloc[-1]
            yoy, y5 = _yoy_and_5y(kab9, "value")
            cols[1].metric(
                label="Average Weekly Earnings — Total Pay (real)",
                value=f"£{latest_wages['value']:,.0f}",
                delta=f"£{yoy:+.0f} vs last year" if yoy is not None else None,
                help=(
                    f"As of {pd.to_datetime(latest_wages['date']):%B %Y}. "
                    "'Real' means adjusted for inflation — this is what your "
                    "pay is actually worth in today's money."
                ),
            )
            if yoy is not None:
                cols[1].caption(
                    f"{'🟢 Real wages rising' if yoy > 0 else '🔴 Real wages falling'} "
                    f"— {'up' if yoy > 0 else 'down'} £{abs(yoy):.0f}/week vs last year"
                )

    # House price card
    if not hpi_uk.empty:
        latest_hpi = hpi_uk.sort_values("date").iloc[-1]
        yoy_hpi, y5_hpi = _yoy_and_5y(hpi_uk, "average_price")
        ann_chg = latest_hpi.get("annual_change_pct")
        cols[2].metric(
            label="UK Average House Price",
            value=f"£{latest_hpi['average_price']:,.0f}",
            delta=(
                f"{ann_chg:+.1f}% YoY" if ann_chg is not None and not pd.isna(ann_chg)
                else (f"£{yoy_hpi:+,.0f} vs last year" if yoy_hpi is not None else None)
            ),
            help=f"As of {pd.to_datetime(latest_hpi['date']):%B %Y}.",
        )
        if yoy_hpi is not None:
            cols[2].caption(
                f"{'🔴 Rising' if yoy_hpi > 0 else '🟢 Falling'} — "
                f"{'up' if yoy_hpi > 0 else 'down'} £{abs(yoy_hpi):,.0f} vs last year"
                + (f", {'up' if y5_hpi > 0 else 'down'} £{abs(y5_hpi):,.0f} over 5 years"
                   if y5_hpi is not None else "")
            )

    st.divider()

    # --- Overview chart -----------------------------------------------------
    st.subheader("CPI — all tracked series")
    if not cpi_all.empty:
        st.plotly_chart(
            multi_series_chart(
                cpi_all,
                x="date", y="value", series_col="series_name",
                title="",
                y_label="Value",
                years=sb_years,
            ),
            use_container_width=True,
        )
        _download_btn(cpi_all.to_csv(index=False), "cpi_all_series.csv", "dl_overview_cpi",
                      "⬇️ Download CPI data (CSV)")

    _glossary({
        "CPI (Consumer Prices Index)": (
            "Measures how much a typical 'basket' of goods and services costs — "
            "food, clothes, energy, transport, etc. If CPI rises, your money buys less."
        ),
        "CPIH": (
            "Like CPI but also includes the cost of owning a home (mortgage interest, etc.). "
            "The ONS considers this the most comprehensive measure of inflation."
        ),
        "RPI (Retail Prices Index)": (
            "An older measure of inflation, calculated slightly differently to CPI. "
            "Still used for some train fares, student loan interest, and index-linked bonds."
        ),
        "Index (2015 = 100)": (
            "Prices are set to 100 in 2015. A value of 130 means prices are 30% higher "
            "than they were in 2015. This makes it easy to compare across time."
        ),
        "Real vs Nominal": (
            "'Nominal' is the actual number (e.g. your salary in pounds). "
            "'Real' adjusts for inflation — it shows whether you are genuinely "
            "better or worse off, not just whether the number is bigger."
        ),
    })


# ===========================================================================
# CPI TAB
# ===========================================================================
with tab_cpi:
    st.header("Inflation (CPI)")
    st.markdown(
        "The **Consumer Prices Index** measures how much everyday items cost compared "
        "to a fixed point in the past. When inflation is high, your money buys less. "
        "The Bank of England aims to keep the **12-month rate at 2%** — above that "
        "means prices are rising too fast; below means the economy may be sluggish."
    )

    df, _err_cpi_tab = safe_fetch_cpi()
    if _err_cpi_tab:
        _show_fetch_error(_err_cpi_tab)
    if df.empty:
        st.info("No CPI data yet. The pipeline runs monthly — check back after the next ONS release.")
    else:
        options = _series_options(df, "series_id", "series_name")
        choice  = st.selectbox("Series", list(options.keys()), key="cpi_select")
        selected = df[df["series_id"] == options[choice]].sort_values("date")

        # Show the 2% target line only for the 12-month rate series.
        is_rate_series = "12-month" in choice.lower() or "rate" in choice.lower()
        ref_line  = 2.0 if is_rate_series else None
        ref_label = "Bank of England 2% target" if is_rate_series else None

        plot_df = selected.copy()
        if sb_smooth:
            plot_df["value"] = plot_df["value"].rolling(12, min_periods=6).mean()

        st.plotly_chart(
            line_chart(
                plot_df, x="date", y="value",
                title=choice,
                y_label="%" if is_rate_series else "Index value",
                years=sb_years,
                reference_line=ref_line,
                reference_label=ref_label,
            ),
            use_container_width=True,
        )
        _download_btn(selected.to_csv(index=False), f"cpi_{options[choice]}.csv", "dl_cpi_series")

        with st.expander("Raw data"):
            st.dataframe(selected, use_container_width=True, hide_index=True)

    # --- Cumulative inflation calculator ------------------------------------
    st.divider()
    st.subheader("🧮 Inflation calculator")
    st.markdown(
        "How much has inflation eaten into the value of money? "
        "Enter a starting year and amount to see what it is worth in today's prices."
    )

    cpi_index, _err_cpi_calc = safe_fetch_cpi(series_id="D7BT")
    if _err_cpi_calc:
        _show_fetch_error(_err_cpi_calc)
    if not cpi_index.empty:
        cpi_index["date"] = pd.to_datetime(cpi_index["date"])
        available_years = sorted(cpi_index["date"].dt.year.unique().tolist())

        calc_col1, calc_col2 = st.columns([1, 2])
        with calc_col1:
            start_year = st.selectbox(
                "Starting year", available_years,
                index=available_years.index(2000) if 2000 in available_years else 0,
                key="calc_year",
            )
            amount = st.number_input(
                "Amount (£)", min_value=1.0, max_value=1_000_000.0,
                value=100.0, step=10.0, key="calc_amount",
            )

            # Calculate and show the result as a big number.
            base_rows = cpi_index[cpi_index["date"].dt.year == start_year]
            latest_rows = cpi_index.sort_values("date")
            if not base_rows.empty and not latest_rows.empty:
                base_val   = base_rows.iloc[0]["value"]
                latest_val = latest_rows.iloc[-1]["value"]
                equiv      = amount * (latest_val / base_val)
                pct_change = ((latest_val / base_val) - 1) * 100
                latest_month = latest_rows.iloc[-1]["date"]

                st.metric(
                    label=f"£{amount:,.0f} in {start_year} is worth…",
                    value=f"£{equiv:,.2f}",
                    delta=f"+{pct_change:.1f}% cumulative inflation",
                    help=f"In {latest_month:%B %Y} prices.",
                )
                st.caption(
                    f"Prices are **{pct_change:.0f}% higher** than in {start_year}. "
                    f"Something that cost £{amount:,.0f} then costs £{equiv:,.0f} now."
                )

        with calc_col2:
            st.plotly_chart(
                cumulative_inflation_chart(cpi_index, start_year=start_year, amount=amount),
                use_container_width=True,
            )
            _download_btn(cpi_index.to_csv(index=False), "cpi_d7bt_index.csv", "dl_cpi_calculator",
                          "⬇️ Download CPI index (CSV)")

    _glossary({
        "CPI 12-month rate": (
            "How much prices have risen compared to the same month last year. "
            "E.g. a rate of 5% means a £1.00 item last year costs £1.05 today."
        ),
        "Bank of England 2% target": (
            "The UK government set a target of 2% annual inflation. Below 2% the "
            "Bank may cut interest rates to stimulate spending; above 2% it may "
            "raise rates to cool price rises (which also raises mortgage costs)."
        ),
        "CPIH 12-month rate": (
            "Same as CPI rate but also includes owner-occupier housing costs "
            "like mortgage interest payments."
        ),
        "RPI 12-month rate": (
            "An older method of measuring inflation. Generally slightly higher than CPI "
            "because of differences in the maths and the items included."
        ),
        "Seasonally adjusted": (
            "Removes predictable seasonal patterns (e.g. prices always rise before "
            "Christmas) so you can see the underlying trend more clearly."
        ),
    })


# ===========================================================================
# HOUSING TAB
# ===========================================================================
with tab_hpi:
    st.header("House Prices (HPI)")
    st.markdown(
        "The **UK House Price Index** tracks the average price paid for homes across "
        "the country and its regions, published monthly by the ONS. "
        "Prices have risen faster than wages for decades — making it harder for "
        "first-time buyers to get on the property ladder."
    )

    df = _all_hpi_regions  # already fetched for the sidebar
    if df.empty:
        st.info("No HPI data yet.")
    else:
        region   = sb_region
        st.caption(f"Showing data for **{region}** — change region in the sidebar ←")
        selected = df[df["region_name"] == region].sort_values("date")

        price_series  = selected["average_price"].copy()
        change_series = selected["annual_change_pct"].copy()
        if sb_smooth:
            price_series  = price_series.rolling(12, min_periods=6).mean()
            change_series = change_series.rolling(12, min_periods=6).mean()
        plot_selected = selected.copy()
        plot_selected["average_price"]    = price_series
        plot_selected["annual_change_pct"] = change_series

        col1, col2 = st.columns(2)
        with col1:
            st.plotly_chart(
                line_chart(
                    plot_selected, x="date", y="average_price",
                    title=f"Average price — {region}",
                    y_label="£",
                    years=sb_years,
                ),
                use_container_width=True,
            )
        with col2:
            st.plotly_chart(
                line_chart(
                    plot_selected, x="date", y="annual_change_pct",
                    title=f"Annual % change — {region}",
                    y_label="% per year",
                    years=sb_years,
                    reference_line=0.0,
                    reference_label="0% (no change)",
                ),
                use_container_width=True,
            )
        _download_btn(selected.to_csv(index=False),
                      f"hpi_{region.lower().replace(' ', '_')}.csv", "dl_hpi_region",
                      f"⬇️ Download {region} HPI data (CSV)")

    # --- Regional comparison ------------------------------------------------
    st.divider()
    st.subheader("📍 How do regions compare?")
    st.markdown(
        "The UK housing market is deeply unequal. London and the South East cost "
        "roughly **twice** the North East and Wales. Select what to compare:"
    )

    if not _all_hpi_regions.empty:
        region_metric = st.radio(
            "Compare by",
            ["Average price (£)", "Annual change (%)", "Monthly change (%)"],
            horizontal=True,
            key="region_metric",
        )
        metric_col = {
            "Average price (£)":    ("average_price",     "£"),
            "Annual change (%)":    ("annual_change_pct", "%"),
            "Monthly change (%)":   ("monthly_change_pct","% monthly"),
        }[region_metric]

        st.plotly_chart(
            regional_bar_chart(
                _all_hpi_regions,
                metric=metric_col[0],
                title=f"{region_metric} by region — latest month",
                y_label=metric_col[1],
            ),
            use_container_width=True,
        )
        _download_btn(_all_hpi_regions.to_csv(index=False), "hpi_all_regions.csv", "dl_hpi_regional",
                      "⬇️ Download all regions HPI data (CSV)")

        with st.expander("Raw data"):
            st.dataframe(selected, use_container_width=True, hide_index=True)

    # --- Affordability chart ------------------------------------------------
    st.subheader("🏠 Can people actually afford to buy?")
    st.markdown(
        "This chart divides the **average UK house price** by **average annual wages** "
        "to show how many years of salary a typical home costs. "
        "In 2000 it was around **4×**. Today it is closer to **8–9×**. "
        "Green = broadly affordable · Orange = stretched · Red = crisis territory."
    )

    wages_for_affordability, _err_aff_w = safe_fetch_wages(series_id="KAB9")
    hpi_for_affordability,   _err_aff_h = safe_fetch_hpi(region_name="United Kingdom")
    for _err in (_err_aff_w, _err_aff_h):
        if _err:
            _show_fetch_error(_err)

    if not wages_for_affordability.empty and not hpi_for_affordability.empty:
        st.plotly_chart(
            affordability_chart(
                hpi_for_affordability,
                wages_for_affordability,
                years=sb_years,
            ),
            use_container_width=True,
        )
        _aff_download = hpi_for_affordability[["date", "average_price"]].merge(
            wages_for_affordability[["date", "value"]].rename(columns={"value": "avg_weekly_wages"}),
            on="date", how="inner",
        )
        _download_btn(_aff_download.to_csv(index=False), "affordability_hpi_wages.csv",
                      "dl_affordability", "⬇️ Download affordability data (CSV)")
    else:
        st.info("Affordability chart requires both HPI and wages data.")

    # --- Mortgage affordability calculator ---------------------------------
    st.divider()
    st.subheader("🏦 Mortgage affordability calculator")
    st.markdown(
        "How much of your monthly salary would a mortgage on the average UK home cost? "
        "Adjust the inputs to match your situation. "
        "**Under 30%** of gross pay is generally considered affordable; "
        "**above 45%** is considered unaffordable by most lenders."
    )

    mort_wages, _err_mort_w = safe_fetch_wages(series_id="KAB9")
    mort_hpi,   _err_mort_h = safe_fetch_hpi(region_name="United Kingdom")
    for _err in (_err_mort_w, _err_mort_h):
        if _err:
            _show_fetch_error(_err)

    if not mort_wages.empty and not mort_hpi.empty:
        # Current values for the instant calculator.
        latest_price  = mort_hpi.sort_values("date").iloc[-1]["average_price"]
        latest_wages  = mort_wages.sort_values("date").iloc[-1]["value"]
        latest_month  = pd.to_datetime(mort_hpi.sort_values("date").iloc[-1]["date"])

        mc1, mc2, mc3 = st.columns(3)
        deposit_pct  = mc1.slider("Deposit (%)",    min_value=5,   max_value=40,  value=10, step=5,   key="mort_deposit")
        term_years   = mc2.selectbox("Mortgage term", [15, 20, 25, 30], index=2,             key="mort_term")
        annual_rate  = mc3.number_input("Interest rate (%)", min_value=0.5, max_value=15.0,
                                        value=4.5, step=0.25, format="%.2f",                 key="mort_rate")

        # Instant calculation.
        deposit_amt    = latest_price * deposit_pct / 100
        loan           = latest_price - deposit_amt
        monthly_rate   = (annual_rate / 100) / 12
        n              = term_years * 12
        factor         = (
            (monthly_rate * (1 + monthly_rate) ** n) / ((1 + monthly_rate) ** n - 1)
            if monthly_rate > 0 else 1 / n
        )
        monthly_payment  = loan * factor
        monthly_gross    = latest_wages * 52 / 12
        pct_of_wages     = monthly_payment / monthly_gross * 100

        # Traffic light.
        if pct_of_wages <= 30:
            verdict = "🟢 Affordable"
            verdict_detail = "Monthly payments are within the broadly affordable range."
        elif pct_of_wages <= 45:
            verdict = "🟡 Stretched"
            verdict_detail = "Payments are manageable but leave little financial headroom."
        else:
            verdict = "🔴 Unaffordable"
            verdict_detail = "Payments exceed what most lenders consider sustainable."

        res1, res2, res3, res4 = st.columns(4)
        res1.metric("Average UK house price",  f"£{latest_price:,.0f}",
                    help=f"As of {latest_month:%B %Y}")
        res2.metric("Deposit needed",          f"£{deposit_amt:,.0f}",
                    help=f"{deposit_pct}% of purchase price")
        res3.metric("Monthly mortgage payment", f"£{monthly_payment:,.0f}",
                    help=f"Repayment over {term_years} years at {annual_rate:.2f}%")
        res4.metric("% of gross monthly wages", f"{pct_of_wages:.1f}%",
                    help=f"Based on average gross wages of £{monthly_gross:,.0f}/month")

        st.info(f"**{verdict}** — {verdict_detail}")

        # Historical chart.
        st.plotly_chart(
            mortgage_history_chart(
                mort_hpi, mort_wages,
                deposit_pct=deposit_pct,
                annual_rate_pct=annual_rate,
                term_years=term_years,
                years=sb_years,
            ),
            use_container_width=True,
        )
        _mort_download = mort_hpi[["date", "average_price"]].merge(
            mort_wages[["date", "value"]].rename(columns={"value": "avg_weekly_wages"}),
            on="date", how="inner",
        )
        _download_btn(_mort_download.to_csv(index=False), "mortgage_hpi_wages.csv",
                      "dl_mortgage", "⬇️ Download mortgage data (CSV)")
        st.caption(
            "This chart uses the **same deposit %, interest rate, and term** you selected above, "
            "applied to the average house price and average wages at each point in history. "
            "It shows how affordability has changed over time — independent of today's interest rates."
        )
    else:
        st.info("Requires both HPI and wages data.")

    _glossary({
        "House Price Index (HPI)": (
            "Tracks the average price paid for residential properties in England, "
            "Wales, Scotland and Northern Ireland. Based on mortgage and cash "
            "transaction data registered with HM Land Registry."
        ),
        "Average price": (
            "The mean price paid across all property types (detached, semi-detached, "
            "terraced, and flats). Includes both new builds and existing homes."
        ),
        "Annual % change": (
            "How much the average price has changed compared to the same month "
            "last year. Positive = prices rose; negative = prices fell."
        ),
        "Monthly % change (seasonally adjusted)": (
            "Month-on-month price change with seasonal patterns removed. "
            "Useful for spotting short-term momentum in the market."
        ),
        "Index value": (
            "Like CPI, prices are set to 100 in a base year. An index of 150 "
            "means house prices are 50% higher than the base year."
        ),
    })


# ===========================================================================
# WAGES TAB
# ===========================================================================
with tab_wages:
    st.header("Wages")
    st.markdown(
        "Average Weekly Earnings (AWE) measures what employees are paid on average "
        "each week across Great Britain. The key question is whether wages are "
        "rising **faster or slower than inflation** — only real wage growth "
        "means workers are genuinely better off."
    )

    df, _err_wages_tab = safe_fetch_wages()
    if _err_wages_tab:
        _show_fetch_error(_err_wages_tab)
    if df.empty:
        st.info("No wages data yet.")
    else:
        options = _series_options(df, "series_id", "series_name")
        choice  = st.selectbox("Series", list(options.keys()), key="wages_select")
        selected = df[df["series_id"] == options[choice]].sort_values("date")

        plot_wages = selected.copy()
        if sb_smooth:
            plot_wages["value"] = plot_wages["value"].rolling(12, min_periods=6).mean()

        st.plotly_chart(
            line_chart(
                plot_wages, x="date", y="value",
                title=choice,
                y_label="£ per week",
                years=sb_years,
            ),
            use_container_width=True,
        )
        _download_btn(selected.to_csv(index=False), f"wages_{options[choice]}.csv", "dl_wages_series")

        with st.expander("Raw data"):
            st.dataframe(selected, use_container_width=True, hide_index=True)

    # --- Wages vs Inflation overlay -----------------------------------------
    st.subheader("💷 Are wages keeping up with inflation?")
    st.markdown(
        "When the **wage growth line** is above the **inflation line**, workers "
        "are gaining purchasing power. When it is below, prices are rising faster "
        "than pay — meaning people are effectively getting poorer even if their "
        "salary number goes up."
    )

    cpi_rate,  _err_cpi_w  = safe_fetch_cpi(series_id="D7G7")   # CPI 12-month rate
    nom_wages, _err_nom_w  = safe_fetch_wages(series_id="KAB9") # nominal total pay
    for _err in (_err_cpi_w, _err_nom_w):
        if _err:
            _show_fetch_error(_err)

    if not cpi_rate.empty and not nom_wages.empty:
        # Compute year-on-year % wage growth.
        nom_sorted = nom_wages.sort_values("date").copy()
        nom_sorted["date"] = pd.to_datetime(nom_sorted["date"])
        nom_sorted = (
            nom_sorted[["date", "value"]]
            .set_index("date")
            .resample("MS")
            .mean()
            .reset_index()
        )
        nom_sorted["wage_growth"] = nom_sorted["value"].pct_change(12) * 100
        nom_sorted = nom_sorted.dropna(subset=["wage_growth"])

        st.plotly_chart(
            dual_axis_chart(
                nom_sorted, cpi_rate,
                x="date",
                y_left="wage_growth",
                y_right="value",
                name_left="Wage growth (% YoY)",
                name_right="CPI inflation rate (%)",
                title="Wage growth vs CPI inflation",
                y_label_left="Wage growth %",
                y_label_right="CPI %",
                color_left="#2ca02c",   # green for wages
                color_right="#d62728",  # brick red for inflation
                years=sb_years,
            ),
            use_container_width=True,
        )
        _overlay_download = nom_sorted[["date", "wage_growth"]].merge(
            cpi_rate[["date", "value"]].rename(columns={"value": "cpi_rate_pct"}),
            on="date", how="inner",
        )
        _download_btn(_overlay_download.to_csv(index=False), "wages_vs_inflation.csv",
                      "dl_wages_inflation", "⬇️ Download wages vs inflation (CSV)")
        st.caption(
            "Both lines use the same % scale. "
            "Green above red = real wages rising. Red above green = inflation eating into pay."
        )
    else:
        st.info("Requires both wages and CPI data.")

    _glossary({
        "Average Weekly Earnings (AWE)": (
            "The mean amount earned per week by employees in Great Britain, "
            "including bonuses. Published monthly by the ONS from employer payroll data."
        ),
        "Nominal wages": (
            "The actual pound amount paid — not adjusted for inflation. "
            "Nominal wages can rise while you still feel poorer if prices rise faster."
        ),
        "Real wages": (
            "Wages adjusted for inflation. If nominal wages rise 3% but inflation "
            "is 5%, real wages have fallen by 2% — you can buy less with your pay."
        ),
        "Total pay vs regular pay": (
            "Total pay includes bonuses; regular pay excludes them. "
            "Regular pay is a better guide to underlying wage trends because "
            "bonuses can spike or collapse in any given month."
        ),
        "Seasonally adjusted (sa)": (
            "Removes predictable seasonal swings (e.g. high bonuses in December) "
            "so the underlying trend is clearer."
        ),
        "GB (Great Britain)": (
            "England, Scotland, and Wales. Does not include Northern Ireland, "
            "which has separate labour market statistics."
        ),
    })


# ===========================================================================
# FORECASTS TAB
# ===========================================================================
with tab_forecast:
    st.header("Forecasts")
    st.markdown(
        "Predictions for the next 6 months from an **ARIMA model** trained on all "
        "available history for each series. The shaded band is the **95% confidence "
        "interval** — the model is 95% sure the actual value will land inside it. "
        "Wider bands mean less certainty, not bigger predicted moves."
    )

    FORECAST_PICKS = [
        ("cpi",   "D7BT", "cpi_observations",   "CPI All Items Index (2015=100)"),
        ("cpi",   "D7G7", "cpi_observations",   "CPI 12-month inflation rate"),
        ("wages", "KAB9", "wages_observations", "Average weekly earnings — total pay"),
    ]
    labels = {f"{label} ({sid})": (ds, sid, table) for ds, sid, table, label in FORECAST_PICKS}
    choice = st.selectbox("Series", list(labels.keys()), key="forecast_select")
    dataset_id, series_id, _ = labels[choice]

    forecast_df, _err_fc = safe_fetch_latest_forecast(dataset_id, series_id)
    if dataset_id == "cpi":
        history_df, _err_hist = safe_fetch_cpi(series_id=series_id)
    else:
        history_df, _err_hist = safe_fetch_wages(series_id=series_id)
    for _err in (_err_fc, _err_hist):
        if _err:
            _show_fetch_error(_err)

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
        as_of_str = (
            as_of.strftime("%d %B %Y").lstrip("0")
            if hasattr(as_of, "strftime") else str(as_of)
        )
        st.caption(f"Forecast computed on {as_of_str}.")
        st.plotly_chart(
            forecast_overlay_chart(
                history_df, forecast_df,
                title=choice, y_label="Value",
                years=10,
            ),
            use_container_width=True,
        )
        with st.expander("Forecast values"):
            st.dataframe(
                forecast_df[["target_date", "value", "lower_bound", "upper_bound", "model_name"]],
                use_container_width=True, hide_index=True,
            )
        _download_btn(forecast_df.to_csv(index=False),
                      f"forecast_{dataset_id}_{series_id}.csv", "dl_forecast",
                      "⬇️ Download forecast (CSV)")

    _glossary({
        "ARIMA model": (
            "A statistical model that learns patterns in past data (trends and "
            "seasonality) and projects them forward. Used widely in economics and "
            "finance for short-term forecasting."
        ),
        "95% confidence interval": (
            "If we ran this forecast 100 times with slightly different assumptions, "
            "the actual value would fall inside the shaded band 95 times. "
            "The wider the band, the more uncertain the forecast."
        ),
        "Forecast vs prediction": (
            "A forecast is not a guarantee — it is the model's best guess based "
            "on past patterns. Unexpected events (recessions, pandemics, policy "
            "changes) can make any forecast wrong very quickly."
        ),
    })
