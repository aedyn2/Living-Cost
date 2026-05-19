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
