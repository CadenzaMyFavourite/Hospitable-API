from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd


OUTLIER_MIN_SAMPLE_SIZE = 4
OUTLIER_IQR_MULTIPLIER = 1.5


@dataclass(frozen=True)
class AnalyticsSummary:
    overall: dict[str, Any]
    by_sender: pd.DataFrame
    by_reservation: pd.DataFrame
    by_source: pd.DataFrame


def calculate_analytics(pairs: pd.DataFrame) -> AnalyticsSummary:
    if pairs.empty:
        empty_group = pd.DataFrame(
            columns=[
                "group",
                "total_inquiries",
                "answered_inquiries",
                "unanswered_inquiries",
                "average_response_seconds",
                "average_response_minutes",
            ]
        )
        return AnalyticsSummary(
            overall={
                "total_inquiries": 0,
                "answered_inquiries": 0,
                "unanswered_inquiries": 0,
                "average_response_seconds": None,
                "average_response_minutes": None,
            },
            by_sender=empty_group.copy(),
            by_reservation=empty_group.copy(),
            by_source=empty_group.copy(),
        )

    answered = pairs[pairs["is_answered"] == True]  # noqa: E712
    overall = {
        "total_inquiries": int(len(pairs)),
        "answered_inquiries": int(len(answered)),
        "unanswered_inquiries": int((pairs["is_answered"] == False).sum()),  # noqa: E712
        # Outliers are trimmed only from the overall average. Group-level
        # exports keep their raw averages so each reservation remains auditable.
        "average_response_seconds": _trimmed_mean_or_none(answered["response_latency_seconds"]),
        "average_response_minutes": _trimmed_mean_or_none(answered["response_latency_minutes"]),
    }

    return AnalyticsSummary(
        overall=overall,
        by_sender=_group_summary(pairs, "sender_identifier"),
        by_reservation=_reservation_summary(pairs),
        by_source=_group_summary(pairs, "source"),
    )


def _reservation_summary(pairs: pd.DataFrame) -> pd.DataFrame:
    summary = _group_summary(pairs, "reservation_id")
    if summary.empty:
        return summary

    metadata = (
        pairs[["reservation_id", "property_id", "property_name", "api_property_name", "team"]]
        .drop_duplicates(subset=["reservation_id"])
        .rename(columns={"reservation_id": "group"})
    )
    result = summary.merge(metadata, on="group", how="left")[
        [
            "group",
            "property_id",
            "property_name",
            "api_property_name",
            "team",
            "total_inquiries",
            "answered_inquiries",
            "unanswered_inquiries",
            "average_response_seconds",
            "average_response_minutes",
        ]
    ]
    return result.sort_values(
        ["average_response_minutes", "group"],
        ascending=[False, True],
        na_position="last",
    )


def _group_summary(pairs: pd.DataFrame, column: str, sort_by_group: bool = False) -> pd.DataFrame:
    grouped = []
    for group, frame in pairs.fillna({column: "unknown"}).groupby(column, dropna=False):
        answered = frame[frame["is_answered"] == True]  # noqa: E712
        grouped.append(
            {
                "group": group,
                "total_inquiries": int(len(frame)),
                "answered_inquiries": int(len(answered)),
                "unanswered_inquiries": int((frame["is_answered"] == False).sum()),  # noqa: E712
                "average_response_seconds": _mean_or_none(answered["response_latency_seconds"]),
                "average_response_minutes": _mean_or_none(answered["response_latency_minutes"]),
            }
        )
    result = pd.DataFrame(grouped)
    if sort_by_group:
        return result.sort_values("group", ascending=True)
    return result.sort_values(["total_inquiries", "group"], ascending=[False, True])


def _mean_or_none(series: pd.Series) -> float | None:
    cleaned = pd.to_numeric(series, errors="coerce").dropna()
    if cleaned.empty:
        return None
    return float(cleaned.mean())


def _trimmed_mean_or_none(series: pd.Series) -> float | None:
    cleaned = pd.to_numeric(series, errors="coerce").dropna()
    if cleaned.empty:
        return None
    return float(_remove_outliers(cleaned).mean())


def _remove_outliers(series: pd.Series) -> pd.Series:
    if len(series) < OUTLIER_MIN_SAMPLE_SIZE:
        return series

    q1 = series.quantile(0.25)
    q3 = series.quantile(0.75)
    iqr = q3 - q1
    if iqr <= 0:
        return series

    # Standard Tukey IQR filter: exclude unusually low/high response times so
    # one extreme conversation does not dominate the average response metric.
    lower_bound = q1 - OUTLIER_IQR_MULTIPLIER * iqr
    upper_bound = q3 + OUTLIER_IQR_MULTIPLIER * iqr
    filtered = series[(series >= lower_bound) & (series <= upper_bound)]
    return filtered if not filtered.empty else series
