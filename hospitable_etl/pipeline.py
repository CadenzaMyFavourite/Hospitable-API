from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from hospitable_etl.ai_issue_analyzer import ConversationProblemAnalyzer, empty_problem_labels
from hospitable_etl.analytics import AnalyticsSummary, calculate_analytics
from hospitable_etl.api_client import HospitableAPIClient
from hospitable_etl.config import Settings
from hospitable_etl.message_processor import MessageProcessor
from hospitable_etl.team_mapping import TeamMapping
from hospitable_etl.utils import first_present, parse_datetime


LOGGER = logging.getLogger(__name__)
DISPLAY_TIMEZONE = ZoneInfo("America/Toronto")
DISPLAY_TIME_COLUMNS = ["inquiry_time", "response_time"]


class HospitableETLPipeline:
    def __init__(
        self,
        client: HospitableAPIClient,
        processor: MessageProcessor,
        settings: Settings,
    ) -> None:
        self.client = client
        self.processor = processor
        self.settings = settings

    @classmethod
    def from_settings(cls, settings: Settings) -> "HospitableETLPipeline":
        client = HospitableAPIClient(
            token=settings.api_token,
            base_url=settings.base_url,
            page_size=settings.page_size,
        )
        processor = MessageProcessor(
            source_include=settings.source_include,
            source_exclude=settings.source_exclude,
            guest_group_window_minutes=settings.guest_group_window_minutes,
        )
        return cls(client=client, processor=processor, settings=settings)

    def run(self) -> tuple[pd.DataFrame, AnalyticsSummary]:
        # Capture one run timestamp so the inquiry search, reservation search,
        # and message filtering all use the same 48-hour window.
        run_started_at = datetime.now(timezone.utc)
        cutoff = run_started_at - timedelta(hours=self.settings.lookback_hours)
        end_date = run_started_at.date().isoformat()
        start_date = cutoff.date().isoformat()
        LOGGER.info(
            "Fetching inquiries and messages from the last %s hours, since %s",
            self.settings.lookback_hours,
            cutoff.isoformat(),
        )

        # Hospitable requires properties[] for inquiry/reservation endpoints, so
        # the pipeline discovers property UUIDs before pulling recent activity.
        property_lookup = self._get_property_lookup()
        team_mapping = TeamMapping(self.settings.team_mapping_file)
        property_ids = sorted(property_lookup.keys())
        LOGGER.info("Using %s properties for inquiry and reservation lookup.", len(property_ids))

        inquiries = []
        for property_batch in self._property_batches(property_ids):
            inquiries.extend(self.client.get_inquiries(property_batch))
        recent_inquiries = [item for item in inquiries if self._is_recent_inquiry(item, cutoff)]

        reservations = []
        for property_id in property_ids:
            property_reservations = list(self.client.get_reservations([property_id], start_date, end_date))
            for reservation in property_reservations:
                # Preserve the requested property because reservation payloads
                # can omit property metadata or use different field names.
                reservation["_requested_property_id"] = property_id
                reservation["_requested_property_name"] = property_lookup.get(property_id)
            reservations.extend(property_reservations)
        reservation_property_lookup = self._reservation_property_lookup(reservations, property_lookup)

        reservation_ids = self._extract_reservation_ids(recent_inquiries)
        if not reservation_ids:
            LOGGER.warning(
                "Recent inquiries did not expose reservation UUIDs. "
                "Falling back to reservations endpoint for %s through %s.",
                start_date,
                end_date,
            )
            reservation_ids = self._extract_reservation_ids(reservations, allow_bare_id=True)

        reservation_ids = sorted(set(reservation_ids))
        if self.settings.max_reservations is not None:
            LOGGER.warning("Limiting run to %s reservations because MAX_RESERVATIONS is set.", self.settings.max_reservations)
            reservation_ids = reservation_ids[: self.settings.max_reservations]

        LOGGER.info("Fetched %s inquiries; %s are recent; %s unique reservations found.",
                    len(inquiries), len(recent_inquiries), len(reservation_ids))

        frames: list[pd.DataFrame] = []
        for index, reservation_id in enumerate(reservation_ids, start=1):
            LOGGER.info("Fetching messages for reservation %s (%s/%s)", reservation_id, index, len(reservation_ids))
            try:
                messages = self.client.get_reservation_messages(reservation_id)
            except Exception:
                LOGGER.exception("Skipping reservation %s after message fetch failure.", reservation_id)
                continue

            # Message endpoints can return full reservation history, so apply
            # the cutoff again before building guest/host pairs.
            frame = self.processor.build_inquiry_response_pairs(messages, message_cutoff=cutoff)
            if not frame.empty:
                frame["reservation_id"] = frame["reservation_id"].fillna(reservation_id)
                property_info = reservation_property_lookup.get(reservation_id, {})
                frame["property_id"] = frame["property_id"].fillna(property_info.get("property_id"))
                api_property_name = property_info.get("property_name")
                frame["api_property_name"] = frame["api_property_name"].fillna(api_property_name)
                frame["property_name"] = frame["property_name"].fillna(api_property_name)
                # The workbook's Internal ID values are not Hospitable UUIDs,
                # so team assignment intentionally uses property names only.
                frame["team"] = frame.apply(
                    lambda row: (
                        team_mapping.team_for(row.get("property_name"))
                        or team_mapping.team_for(row.get("api_property_name"))
                    ),
                    axis=1,
                )
                frames.append(frame)

        pairs = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=self.processor.output_columns())
        if not pairs.empty:
            pairs = pairs.sort_values(
                ["reservation_id", "property_name", "conversation_id", "inquiry_time"],
                na_position="last",
            ).reset_index(drop=True)
        analytics = calculate_analytics(pairs)
        return pairs, analytics

    def write_outputs(self, pairs: pd.DataFrame, analytics: AnalyticsSummary) -> None:
        output_dir = self.settings.output_dir
        output_dir.mkdir(parents=True, exist_ok=True)
        output_pairs = self._convert_time_columns_to_eastern(pairs)

        output_pairs.to_csv(output_dir / "inquiry_response_pairs.csv", index=False)
        output_pairs.to_json(output_dir / "inquiry_response_pairs.json", orient="records", indent=2)
        self._write_slow_responses(output_pairs, output_dir, threshold_minutes=15)
        self._write_problem_labels(output_pairs, output_dir)
        analytics.by_sender.to_csv(output_dir / "analytics_by_sender.csv", index=False)
        analytics.by_reservation.to_csv(output_dir / "analytics_by_reservation.csv", index=False)
        analytics.by_source.to_csv(output_dir / "analytics_by_source.csv", index=False)

        with (output_dir / "analytics_summary.json").open("w", encoding="utf-8") as handle:
            json.dump(analytics.overall, handle, indent=2, default=str)

        LOGGER.info("Wrote output files to %s", output_dir.resolve())

    def _write_problem_labels(self, pairs: pd.DataFrame, output_dir: Path) -> None:
        analyzer = ConversationProblemAnalyzer(
            enabled=self.settings.ai_analysis_enabled,
            api_key=self.settings.gemini_api_key,
            model=self.settings.gemini_model,
            max_conversation_chars=self.settings.ai_analysis_max_conversation_chars,
        )
        try:
            problem_labels = analyzer.analyze(pairs, output_dir / "ai_issue_cache.json")
        except Exception:
            LOGGER.exception("AI problem analysis failed. Writing empty problem-label outputs.")
            problem_labels = empty_problem_labels()

        problem_labels.to_csv(output_dir / "conversation_problem_labels.csv", index=False)
        problem_labels.to_json(
            output_dir / "conversation_problem_labels.json",
            orient="records",
            indent=2,
            force_ascii=False,
        )

    def _convert_time_columns_to_eastern(self, pairs: pd.DataFrame) -> pd.DataFrame:
        if pairs.empty:
            return pairs.copy()

        converted = pairs.copy()
        for column in DISPLAY_TIME_COLUMNS:
            if column not in converted.columns:
                continue
            timestamps = pd.to_datetime(converted[column], errors="coerce", utc=True)
            converted[column] = timestamps.dt.tz_convert(DISPLAY_TIMEZONE).dt.strftime("%Y-%m-%d %H:%M:%S %Z")
            converted.loc[timestamps.isna(), column] = None
        return converted

    def _write_slow_responses(
        self,
        pairs: pd.DataFrame,
        output_dir: Path,
        threshold_minutes: int,
    ) -> None:
        columns = [
            "reservation_id",
            "property_id",
            "property_name",
            "api_property_name",
            "team",
            "conversation_id",
            "inquiry_time",
            "response_time",
            "response_latency_minutes",
            "response_latency_seconds",
            "sender_identifier",
            "source",
            "inquiry_message",
            "response_message",
        ]
        if pairs.empty:
            pd.DataFrame(columns=columns).to_csv(output_dir / "responses_over_15_minutes.csv", index=False)
            return

        slow_responses = pairs[
            (pairs["is_answered"] == True)  # noqa: E712
            & (pd.to_numeric(pairs["response_latency_minutes"], errors="coerce") > threshold_minutes)
        ].copy()
        slow_responses["slow_response_label"] = f"response_over_{threshold_minutes}_minutes"
        slow_responses = slow_responses.sort_values(
            ["response_latency_minutes", "property_name", "reservation_id"],
            ascending=[False, True, True],
            na_position="last",
        )
        export_columns = ["slow_response_label", *columns]
        slow_responses.to_csv(output_dir / "responses_over_15_minutes.csv", columns=export_columns, index=False)

    def _get_property_lookup(self) -> dict[str, str]:
        properties = list(self.client.get_properties())
        property_lookup = {
            str(item["id"]): str(item.get("name") or item.get("public_name") or item["id"])
            for item in properties
            if item.get("id")
        }
        if self.settings.property_ids:
            selected_ids = set(self.settings.property_ids)
            property_lookup = {
                property_id: property_lookup.get(property_id, property_id)
                for property_id in selected_ids
            }
        if not property_lookup:
            raise RuntimeError("No property IDs found. Set PROPERTY_IDS in .env to continue.")
        return property_lookup

    def _property_batches(self, property_ids: list[str]) -> list[list[str]]:
        batch_size = max(1, self.settings.property_batch_size)
        return [property_ids[index : index + batch_size] for index in range(0, len(property_ids), batch_size)]

    def _is_recent_inquiry(self, inquiry: dict[str, Any], cutoff: datetime) -> bool:
        timestamp = parse_datetime(first_present(inquiry, ["inquiry_date", "created_at", "updated_at", "last_message_at"]))
        if timestamp is None:
            LOGGER.debug("Keeping inquiry without timestamp because API shape is unknown: %s", inquiry)
            return True
        return timestamp >= cutoff

    def _reservation_property_lookup(
        self,
        reservations: list[dict[str, Any]],
        property_lookup: dict[str, str],
    ) -> dict[str, dict[str, str | None]]:
        lookup: dict[str, dict[str, str | None]] = {}
        for reservation in reservations:
            reservation_id = reservation.get("id")
            if not reservation_id:
                continue
            property_id = self._extract_property_id(reservation)
            property_name = self._extract_property_name(reservation, property_id, property_lookup)
            lookup[str(reservation_id)] = {
                "property_id": property_id,
                "property_name": property_name,
            }
        return lookup

    def _extract_property_id(self, reservation: dict[str, Any]) -> str | None:
        property_id = first_present(
            reservation,
            [
                "property_id",
                "property_uuid",
                "property.id",
                "property.uuid",
                "listing.property_id",
                "listing.property.id",
                "_requested_property_id",
            ],
        )
        return str(property_id) if property_id else None

    def _extract_property_name(
        self,
        reservation: dict[str, Any],
        property_id: str | None,
        property_lookup: dict[str, str],
    ) -> str | None:
        property_name = first_present(
            reservation,
            [
                "property.name",
                "property.public_name",
                "listing.property.name",
                "listing.name",
                "listing.public_name",
                "_requested_property_name",
            ],
        )
        if property_name:
            return str(property_name)
        if property_id:
            return property_lookup.get(property_id, property_id)
        return None

    def _extract_reservation_ids(
        self,
        inquiries: list[dict[str, Any]],
        allow_bare_id: bool = False,
    ) -> list[str]:
        ids: set[str] = set()
        missing_count = 0
        for inquiry in inquiries:
            reservation_id = first_present(
                inquiry,
                [
                    "reservation_id",
                    "reservation_uuid",
                    "reservation.id",
                    "reservation.uuid",
                ],
            )
            if reservation_id is None and allow_bare_id:
                reservation_id = inquiry.get("id")
            if reservation_id is None and isinstance(inquiry.get("reservation"), dict):
                reservation_id = first_present(inquiry["reservation"], ["id", "uuid"])
            if reservation_id:
                ids.add(str(reservation_id))
            else:
                missing_count += 1
                LOGGER.debug("Could not find reservation UUID in inquiry: %s", inquiry)
        if missing_count:
            LOGGER.warning("Could not find reservation UUIDs in %s records from this API response shape.", missing_count)
        return sorted(ids)
