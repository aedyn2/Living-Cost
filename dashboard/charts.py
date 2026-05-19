"""
Plotly chart helpers for the dashboard.

Why Plotly over Streamlit's native st.line_chart:
  st.line_chart is fine for a single column and nothing else. Once you want
  hover details, dual axes, confidence bands, or annotations, you end up in
  Plotly anyway. Standardising on Plotly from the start keeps the chart code
  uniform and avoids a mid-project rewrite.

Why one helper per chart shape (instead of a generic `make_chart()`):
  Each chart shape (single line, multi-series, forecast overlay) wants
  different axis labels, hover formatting, and legend behaviour. A "do
  everything" helper grows a kwarg per use case until it's unreadable.
  Small focused functions are easier to maintain.
"""

from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go

# Brand-ish palette: ColorBrewer "Set1" picks, restricted to colours that
# read well on both light and dark Streamlit themes.
HISTORY_COLOR  = "#1f77b4"  # muted blue
FORECAST_COLOR = "#d62728"  # brick red
BAND_COLOR     = "rgba(214, 39, 40, 0.15)"  # forecast colour @ 15% alpha
TARGET_COLOR   = "rgba(44, 160, 44, 0.8)"   # green — reference/target lines

# Key UK economic events shown as vertical annotations on charts.
KEY_EVENTS: list[dict] = [
    {"date": "2008-09-01", "label": "2008 Financial Crisis"},
    {"date": "2016-06-01", "label": "Brexit vote"},
    {"date": "2020-03-01", "label": "COVID-19"},
    {"date": "2022-01-01", "label": "Energy crisis"},
    {"date": "2023-08-01", "label": "BoE rate peak"},
]


def _add_event_lines(fig: go.Figure, df: pd.DataFrame, x_col: str) -> None:
    """
    Add subtle vertical lines for key economic events that fall within the
    chart's data range. Keeps charts uncluttered when zoomed in.
    """
    if df.empty:
        return
    x_min = pd.to_datetime(df[x_col].min())
    x_max = pd.to_datetime(df[x_col].max())

    for event in KEY_EVENTS:
        event_date = pd.Timestamp(event["date"])
        if x_min <= event_date <= x_max:
            fig.add_vline(
                x=event_date.timestamp() * 1000,  # Plotly expects ms epoch
                line_width=1,
                line_dash="dot",
                line_color="rgba(150,150,150,0.6)",
                annotation_text=event["label"],
                annotation_position="top right",
                annotation_font_size=10,
                annotation_font_color="rgba(120,120,120,0.9)",
            )


def _apply_time_filter(df: pd.DataFrame, x_col: str, years: int | None) -> pd.DataFrame:
    """Filter dataframe to the last `years` years. None = no filter (All)."""
    if years is None or df.empty:
        return df
    cutoff = pd.Timestamp.now() - pd.DateOffset(years=years)
    return df[pd.to_datetime(df[x_col]) >= cutoff]


def line_chart(
    df: pd.DataFrame,
    *,
    x: str,
    y: str,
    title: str,
    y_label: str,
    hover_label: str | None = None,
    years: int | None = None,
    reference_line: float | None = None,
    reference_label: str | None = None,
    events: bool = True,
) -> go.Figure:
    """
    Single-series line chart with optional time filter, reference line, and
    key-event annotations.

    Parameters
    ----------
    years           : show only the last N years (None = all history)
    reference_line  : draw a horizontal reference line at this y value
    reference_label : label for the reference line (e.g. "BoE 2% target")
    events          : whether to overlay key economic event lines
    """
    plot_df = _apply_time_filter(df, x, years)

    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=plot_df[x],
        y=plot_df[y],
        mode="lines",
        name=hover_label or y_label,
        line={"color": HISTORY_COLOR, "width": 2},
        hovertemplate="%{x|%b %Y}<br>%{y:,.2f}<extra></extra>",
    ))

    if reference_line is not None:
        fig.add_hline(
            y=reference_line,
            line_dash="dash",
            line_color=TARGET_COLOR,
            line_width=1.5,
            annotation_text=reference_label or str(reference_line),
            annotation_position="bottom right",
            annotation_font_size=11,
            annotation_font_color=TARGET_COLOR,
        )

    if events:
        _add_event_lines(fig, plot_df, x)

    fig.update_layout(
        title=title,
        xaxis_title="Date",
        yaxis_title=y_label,
        margin={"l": 50, "r": 20, "t": 50, "b": 40},
        hovermode="x unified",
    )
    return fig


def multi_series_chart(
    df: pd.DataFrame,
    *,
    x: str,
    y: str,
    series_col: str,
    title: str,
    y_label: str,
    years: int | None = None,
    events: bool = True,
) -> go.Figure:
    """
    One line per distinct value of `series_col`.

    Used on the Overview tab to compare headline series at a glance.
    """
    plot_df = _apply_time_filter(df, x, years)

    fig = go.Figure()
    for series_value, group in plot_df.groupby(series_col):
        fig.add_trace(go.Scatter(
            x=group[x],
            y=group[y],
            mode="lines",
            name=str(series_value),
            hovertemplate="%{x|%b %Y}<br>%{y:,.2f}<extra>" + str(series_value) + "</extra>",
        ))

    if events:
        _add_event_lines(fig, plot_df, x)

    fig.update_layout(
        title=title,
        xaxis_title="Date",
        yaxis_title=y_label,
        margin={"l": 50, "r": 20, "t": 50, "b": 40},
        hovermode="x unified",
        legend={"orientation": "h", "y": -0.2},
    )
    return fig


def mortgage_history_chart(
    hpi_df: pd.DataFrame,
    wages_df: pd.DataFrame,
    *,
    deposit_pct: float = 10.0,
    annual_rate_pct: float = 4.5,
    term_years: int = 25,
    years: int | None = None,
    events: bool = True,
) -> go.Figure:
    """
    Historical chart: if you had bought the average UK home at each point in
    time (with the given deposit % and interest rate), what % of gross monthly
    wages would your mortgage payment have been?

    A rising line = housing becoming less affordable over time.
    Reference bands: green ≤30%, amber 30–45%, red >45%.

    Parameters
    ----------
    deposit_pct      : deposit as % of purchase price (e.g. 10 for 10%)
    annual_rate_pct  : annual mortgage interest rate (e.g. 4.5 for 4.5%)
    term_years       : repayment mortgage term in years
    """
    if hpi_df.empty or wages_df.empty:
        return go.Figure()

    hpi   = hpi_df[["date", "average_price"]].copy()
    wages = wages_df[["date", "value"]].copy()
    hpi["date"]   = pd.to_datetime(hpi["date"])
    wages["date"] = pd.to_datetime(wages["date"])

    hpi   = hpi.set_index("date")[["average_price"]].resample("MS").mean()
    wages = wages.set_index("date")[["value"]].resample("MS").mean()
    merged = hpi.join(wages, how="inner").dropna().reset_index()

    # Standard repayment mortgage formula: M = P·r(1+r)^n / ((1+r)^n − 1)
    monthly_rate = (annual_rate_pct / 100) / 12
    n_payments   = term_years * 12
    factor = (
        (monthly_rate * (1 + monthly_rate) ** n_payments)
        / ((1 + monthly_rate) ** n_payments - 1)
        if monthly_rate > 0
        else 1 / n_payments
    )

    merged["loan"]            = merged["average_price"] * (1 - deposit_pct / 100)
    merged["monthly_payment"] = merged["loan"] * factor
    merged["monthly_wages"]   = merged["value"] * 52 / 12   # weekly → monthly
    merged["pct_of_wages"]    = merged["monthly_payment"] / merged["monthly_wages"] * 100

    plot_df = _apply_time_filter(merged, "date", years)

    fig = go.Figure()

    # Reference bands.
    fig.add_hrect(y0=0,  y1=30, fillcolor="rgba(44,160,44,0.07)",  line_width=0,
                  annotation_text="Affordable (≤30%)", annotation_position="right",
                  annotation_font_size=10, annotation_font_color="green")
    fig.add_hrect(y0=30, y1=45, fillcolor="rgba(255,165,0,0.07)",  line_width=0,
                  annotation_text="Stretched (30–45%)", annotation_position="right",
                  annotation_font_size=10, annotation_font_color="orange")
    fig.add_hrect(y0=45, y1=200, fillcolor="rgba(214,39,40,0.07)", line_width=0,
                  annotation_text="Unaffordable (>45%)", annotation_position="right",
                  annotation_font_size=10, annotation_font_color="red")

    fig.add_trace(go.Scatter(
        x=plot_df["date"],
        y=plot_df["pct_of_wages"],
        mode="lines",
        name="Mortgage as % of gross wages",
        line={"color": HISTORY_COLOR, "width": 2},
        hovertemplate=(
            "%{x|%b %Y}<br>"
            "<b>%{y:.1f}%</b> of gross monthly wages<extra></extra>"
        ),
    ))

    if events:
        _add_event_lines(fig, plot_df, "date")

    fig.update_layout(
        title=(
            f"Monthly mortgage cost as % of gross wages "
            f"({deposit_pct:.0f}% deposit · {annual_rate_pct:.1f}% rate · {term_years}yr term)"
        ),
        xaxis_title="Date",
        yaxis_title="% of gross monthly wages",
        margin={"l": 50, "r": 100, "t": 60, "b": 40},
        hovermode="x unified",
    )
    return fig


def regional_bar_chart(
    df: pd.DataFrame,
    *,
    metric: str = "average_price",
    title: str = "Average house price by region (latest month)",
    y_label: str = "£",
) -> go.Figure:
    """
    Horizontal bar chart ranking all regions by the latest value of `metric`.

    Makes it immediately obvious how regions compare — e.g. London vs
    North East — without the user having to switch the dropdown repeatedly.
    """
    if df.empty:
        return go.Figure()

    df = df.copy()
    df["date"] = pd.to_datetime(df["date"])

    # Latest available month per region.
    latest = (
        df.sort_values("date")
        .groupby("region_name", as_index=False)
        .last()
    )
    latest = latest.dropna(subset=[metric])
    latest = latest.sort_values(metric, ascending=True)  # ascending → highest at top

    # Colour bars by value: green (low) → red (high) for prices;
    # flip for annual change (negative = green).
    vals = latest[metric].tolist()
    if metric == "annual_change_pct":
        colors = [
            "#d62728" if v > 5 else "#ff7f0e" if v > 0 else "#2ca02c"
            for v in vals
        ]
    else:
        # Prices: colour by quartile.
        q1, q3 = pd.Series(vals).quantile(0.25), pd.Series(vals).quantile(0.75)
        colors = [
            "#d62728" if v >= q3 else "#ff7f0e" if v >= q1 else "#2ca02c"
            for v in vals
        ]

    fig = go.Figure(go.Bar(
        x=vals,
        y=latest["region_name"].tolist(),
        orientation="h",
        marker_color=colors,
        hovertemplate=(
            "<b>%{y}</b><br>"
            + (f"£%{{x:,.0f}}" if y_label == "£" else "%{x:,.1f}%")
            + "<extra></extra>"
        ),
    ))

    fig.update_layout(
        title=title,
        xaxis_title=y_label,
        margin={"l": 160, "r": 20, "t": 50, "b": 40},
        height=420,
    )
    return fig


def cumulative_inflation_chart(
    cpi_df: pd.DataFrame,
    *,
    start_year: int,
    amount: float = 100.0,
) -> go.Figure:
    """
    Show the real value of `amount` pounds over time, starting from
    January of `start_year`, using the CPI All Items index (D7BT).

    A value of £100 in 2000 shown as ~£165 in 2024 means the same
    basket of goods that cost £100 in 2000 costs £165 today.
    """
    if cpi_df.empty:
        return go.Figure()

    df = cpi_df[cpi_df["series_id"] == "D7BT"].copy()
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date")

    # Find the index value at the start date.
    start_rows = df[df["date"].dt.year == start_year]
    if start_rows.empty:
        return go.Figure()

    base_index = start_rows.iloc[0]["value"]
    df = df[df["date"].dt.year >= start_year].copy()
    df["real_value"] = amount * (df["value"] / base_index)

    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=df["date"],
        y=df["real_value"],
        mode="lines",
        fill="tozeroy",
        fillcolor="rgba(31, 119, 180, 0.1)",
        line={"color": HISTORY_COLOR, "width": 2},
        hovertemplate="%{x|%b %Y}<br>£%{y:,.2f}<extra></extra>",
        name="Equivalent value today",
    ))

    # Reference line at the original amount.
    fig.add_hline(
        y=amount,
        line_dash="dash",
        line_color="rgba(150,150,150,0.7)",
        line_width=1.5,
        annotation_text=f"Original £{amount:,.0f}",
        annotation_position="bottom right",
        annotation_font_size=11,
    )

    fig.update_layout(
        title=f"What £{amount:,.0f} from {start_year} is worth in today's prices",
        xaxis_title="Date",
        yaxis_title="Equivalent £ (today's money)",
        margin={"l": 50, "r": 20, "t": 50, "b": 40},
        hovermode="x unified",
    )
    return fig


def dual_axis_chart(
    df_left: pd.DataFrame,
    df_right: pd.DataFrame,
    *,
    x: str,
    y_left: str,
    y_right: str,
    name_left: str,
    name_right: str,
    title: str,
    y_label_left: str,
    y_label_right: str,
    color_left: str = HISTORY_COLOR,
    color_right: str = FORECAST_COLOR,
    years: int | None = None,
    events: bool = True,
) -> go.Figure:
    """
    Two series on a shared x-axis with independent left/right y-axes.

    Used for overlaying series with very different scales — e.g. wage growth
    (£/week) against CPI 12-month rate (%) — so both lines use the full
    vertical space rather than one flattening the other.
    """
    plot_left  = _apply_time_filter(df_left,  x, years)
    plot_right = _apply_time_filter(df_right, x, years)

    fig = go.Figure()

    fig.add_trace(go.Scatter(
        x=plot_left[x],
        y=plot_left[y_left],
        name=name_left,
        mode="lines",
        line={"color": color_left, "width": 2},
        hovertemplate="%{x|%b %Y}<br>%{y:,.2f}<extra>" + name_left + "</extra>",
        yaxis="y1",
    ))

    fig.add_trace(go.Scatter(
        x=plot_right[x],
        y=plot_right[y_right],
        name=name_right,
        mode="lines",
        line={"color": color_right, "width": 2},
        hovertemplate="%{x|%b %Y}<br>%{y:,.2f}<extra>" + name_right + "</extra>",
        yaxis="y2",
    ))

    if events:
        # Use the longer series for event scoping.
        longer = plot_left if len(plot_left) >= len(plot_right) else plot_right
        _add_event_lines(fig, longer, x)

    fig.update_layout(
        title=title,
        xaxis_title="Date",
        yaxis={"title": y_label_left, "side": "left"},
        yaxis2={"title": y_label_right, "side": "right", "overlaying": "y"},
        legend={"orientation": "h", "y": -0.2},
        margin={"l": 50, "r": 60, "t": 50, "b": 40},
        hovermode="x unified",
    )
    return fig


def affordability_chart(
    hpi_df: pd.DataFrame,
    wages_df: pd.DataFrame,
    *,
    years: int | None = None,
    events: bool = True,
) -> go.Figure:
    """
    House price affordability ratio: average house price ÷ annual average wages.

    Shows how many years of gross salary it takes to buy an average home.
    A rising ratio = housing becoming less affordable.

    Wages are weekly (AWE), so annual = weekly × 52.
    Both series are aligned on the nearest month before dividing.
    """
    if hpi_df.empty or wages_df.empty:
        return go.Figure()

    hpi   = hpi_df[["date", "average_price"]].copy()
    wages = wages_df[["date", "value"]].copy()

    hpi["date"]   = pd.to_datetime(hpi["date"])
    wages["date"] = pd.to_datetime(wages["date"])

    # Select only numeric columns before resampling to avoid "mean on str" errors.
    hpi   = hpi.set_index("date")[["average_price"]].resample("MS").mean()
    wages = wages.set_index("date")[["value"]].resample("MS").mean()

    merged = hpi.join(wages, how="inner").dropna()
    merged["annual_wages"]  = merged["value"] * 52
    merged["affordability"] = merged["average_price"] / merged["annual_wages"]
    merged = merged.reset_index()

    plot_df = _apply_time_filter(merged, "date", years)

    # Colour: green when ratio ≤ 5 (broadly affordable), amber 5-8, red >8.
    def _colour(ratio: float) -> str:
        if ratio <= 5:
            return "green"
        if ratio <= 8:
            return "orange"
        return "red"

    latest_ratio = plot_df["affordability"].iloc[-1] if not plot_df.empty else None

    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=plot_df["date"],
        y=plot_df["affordability"],
        mode="lines",
        name="Affordability ratio",
        line={"color": HISTORY_COLOR, "width": 2},
        hovertemplate="%{x|%b %Y}<br>%{y:.1f}× annual salary<extra></extra>",
    ))

    # Reference bands.
    for threshold, colour, label in [
        (5,  "rgba(44,160,44,0.08)",   "Affordable (≤5×)"),
        (8,  "rgba(255,165,0,0.08)",   "Stretched (5–8×)"),
        (999,"rgba(214,39,40,0.08)",   "Crisis (>8×)"),
    ]:
        pass  # band shading handled via shapes below

    fig.add_hrect(y0=0,  y1=5,   fillcolor="rgba(44,160,44,0.07)",  line_width=0,
                  annotation_text="Affordable",  annotation_position="right",
                  annotation_font_size=10, annotation_font_color="green")
    fig.add_hrect(y0=5,  y1=8,   fillcolor="rgba(255,165,0,0.07)",  line_width=0,
                  annotation_text="Stretched",   annotation_position="right",
                  annotation_font_size=10, annotation_font_color="orange")
    fig.add_hrect(y0=8,  y1=25,  fillcolor="rgba(214,39,40,0.07)",  line_width=0,
                  annotation_text="Crisis",      annotation_position="right",
                  annotation_font_size=10, annotation_font_color="red")

    if events:
        _add_event_lines(fig, plot_df, "date")

    fig.update_layout(
        title="Housing affordability — average house price ÷ annual wages",
        xaxis_title="Date",
        yaxis_title="Years of gross salary",
        margin={"l": 50, "r": 80, "t": 50, "b": 40},
        hovermode="x unified",
    )
    return fig


def forecast_overlay_chart(
    history_df: pd.DataFrame,
    forecast_df: pd.DataFrame,
    *,
    history_x: str = "date",
    history_y: str = "value",
    forecast_x: str = "target_date",
    forecast_y: str = "value",
    title: str,
    y_label: str,
    years: int | None = 10,
) -> go.Figure:
    """
    History line + forecast line + shaded confidence band.

    The band uses the standard "draw upper, draw lower with fill='tonexty'"
    Plotly trick — there's no first-class CI band primitive.
    Defaults to showing the last 10 years of history so the forecast is
    visible without scrolling back decades.
    """
    plot_history = _apply_time_filter(history_df, history_x, years)

    fig = go.Figure()

    # 1. Historical observations.
    fig.add_trace(go.Scatter(
        x=plot_history[history_x],
        y=plot_history[history_y],
        mode="lines",
        name="History",
        line={"color": HISTORY_COLOR, "width": 2},
        hovertemplate="%{x|%b %Y}<br>%{y:,.2f}<extra></extra>",
    ))

    if not forecast_df.empty:
        # 2. Upper bound — invisible line, anchors the fill.
        fig.add_trace(go.Scatter(
            x=forecast_df[forecast_x],
            y=forecast_df["upper_bound"],
            mode="lines",
            line={"width": 0},
            showlegend=False,
            hoverinfo="skip",
        ))
        # 3. Lower bound — fills back up to the upper bound.
        fig.add_trace(go.Scatter(
            x=forecast_df[forecast_x],
            y=forecast_df["lower_bound"],
            mode="lines",
            line={"width": 0},
            fill="tonexty",
            fillcolor=BAND_COLOR,
            name="95% confidence interval",
            hoverinfo="skip",
        ))
        # 4. Point forecast on top of the band.
        fig.add_trace(go.Scatter(
            x=forecast_df[forecast_x],
            y=forecast_df[forecast_y],
            mode="lines+markers",
            name="Forecast",
            line={"color": FORECAST_COLOR, "width": 2, "dash": "dash"},
            marker={"size": 6},
            hovertemplate="%{x|%b %Y}<br>%{y:,.2f}<extra>forecast</extra>",
        ))

    fig.update_layout(
        title=title,
        xaxis_title="Date",
        yaxis_title=y_label,
        margin={"l": 50, "r": 20, "t": 50, "b": 40},
        hovermode="x unified",
        legend={"orientation": "h", "y": -0.2},
    )
    return fig
