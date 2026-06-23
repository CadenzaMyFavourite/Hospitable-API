from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pandas as pd

from hospitable_etl.utils import first_present, nested_get, parse_datetime

SERVICE_TIMEZONE = ZoneInfo("America/Toronto")
SERVICE_DAY_START_HOUR = 7
SERVICE_OFF_START_HOUR = 3


@dataclass
class PendingInquiry:
    reservation_id: Optional[str]
    conversation_id: Optional[str]
    messages: list[str]
    inquiry_time: datetime
    last_guest_time: datetime
    source: Optional[str]
    platform: Optional[str]


class MessageProcessor:
    def __init__(
        self,
        source_include: Optional[set[str]] = None,
        source_exclude: Optional[set[str]] = None,
        guest_group_window_minutes: int = 15,
    ) -> None:
        self.source_include = source_include
        self.source_exclude = source_exclude
        self.guest_group_window = timedelta(minutes=guest_group_window_minutes)

    def build_inquiry_response_pairs(
        self,
        messages: list[dict[str, Any]],
        message_cutoff: Optional[datetime] = None,
    ) -> pd.DataFrame:
        normalized = [self._normalize_message(message) for message in messages]
        # Normalize timestamps to UTC before filtering so API values with
        # different offset formats compare correctly against the run cutoff.
        filtered = [
            message
            for message in normalized
            if (
                message["created_at"] is not None
                and self._source_allowed(message)
                and self._message_in_window(message, message_cutoff)
            )
        ]
        filtered.sort(key=lambda item: item["created_at"])

        pairs: list[dict[str, Any]] = []
        pending: list[PendingInquiry] = []

        for message in filtered:
            sender_type = str(message.get("sender_type") or "").lower()
            body = str(message.get("body") or "").strip()
            if not body:
                continue

            if sender_type == "guest":
                pending = self._merge_or_start_pending(pending, message, body)
                continue

            if sender_type == "host" and pending:
                matched_inquiries, pending = self._pop_matching_pending(pending, message)
                for matched in matched_inquiries:
                    pairs.append(self._make_pair(matched, message, body))

        for unanswered in pending:
            pairs.append(self._make_unanswered_pair(unanswered))

        return pd.DataFrame(pairs, columns=self.output_columns())

    @staticmethod
    def output_columns() -> list[str]:
        return [
            "reservation_id",
            "property_id",
            "property_name",
            "api_property_name",
            "team",
            "conversation_id",
            "inquiry_message",
            "response_message",
            "inquiry_time",
            "response_time",
            "response_latency_seconds",
            "response_latency_minutes",
            "sender_identifier",
            "sender_email",
            "sender_name",
            "source",
            "platform",
            "is_answered",
        ]

    def _normalize_message(self, message: dict[str, Any]) -> dict[str, Any]:
        sender = message.get("sender") if isinstance(message.get("sender"), dict) else {}
        return {
            "reservation_id": first_present(message, ["reservation_id", "reservation_uuid", "reservation"]),
            "conversation_id": message.get("conversation_id"),
            "sender_type": message.get("sender_type"),
            "sender_name": sender.get("full_name") or message.get("sender_name"),
            "sender_email": self._sender_email(message, sender),
            "body": message.get("body"),
            "created_at": parse_datetime(message.get("created_at")),
            "source": message.get("source"),
            "platform": message.get("platform"),
        }

    def _source_allowed(self, message: dict[str, Any]) -> bool:
        source = str(message.get("source") or message.get("platform") or "").lower()
        if self.source_include and source not in self.source_include:
            return False
        if self.source_exclude and source in self.source_exclude:
            return False
        return True

    def _message_in_window(self, message: dict[str, Any], message_cutoff: Optional[datetime]) -> bool:
        if message_cutoff is None:
            return True
        return message["created_at"] >= message_cutoff

    def _merge_or_start_pending(
        self,
        pending: list[PendingInquiry],
        message: dict[str, Any],
        body: str,
    ) -> list[PendingInquiry]:
        created_at = message["created_at"]
        last_pending = pending[-1] if pending else None
        same_conversation = last_pending and last_pending.conversation_id == message.get("conversation_id")
        close_enough = last_pending and created_at - last_pending.last_guest_time <= self.guest_group_window

        if last_pending and same_conversation and close_enough:
            last_pending.messages.append(body)
            last_pending.last_guest_time = created_at
            return pending

        pending.append(
            PendingInquiry(
                reservation_id=message.get("reservation_id"),
                conversation_id=message.get("conversation_id"),
                messages=[body],
                inquiry_time=created_at,
                last_guest_time=created_at,
                source=message.get("source"),
                platform=message.get("platform"),
            )
        )
        return pending

    def _pop_matching_pending(
        self,
        pending: list[PendingInquiry],
        response: dict[str, Any],
    ) -> tuple[list[PendingInquiry], list[PendingInquiry]]:
        response_conversation_id = response.get("conversation_id")
        if response_conversation_id:
            matched = [inquiry for inquiry in pending if inquiry.conversation_id == response_conversation_id]
            if matched:
                remaining = [inquiry for inquiry in pending if inquiry.conversation_id != response_conversation_id]
                return matched, remaining

            # Do not pair a host reply from another conversation with pending
            # guest messages just because their actual answer was cut off.
            if any(inquiry.conversation_id for inquiry in pending):
                return [], pending

        return [pending[0]], pending[1:]

    def _make_pair(self, pending: PendingInquiry, response: dict[str, Any], response_body: str) -> dict[str, Any]:
        response_time = response["created_at"]
        latency_seconds = self._response_latency_seconds(pending.inquiry_time, response_time)
        return {
            "reservation_id": pending.reservation_id or response.get("reservation_id"),
            "property_id": None,
            "property_name": None,
            "api_property_name": None,
            "team": None,
            "conversation_id": pending.conversation_id or response.get("conversation_id"),
            "inquiry_message": "\n\n".join(pending.messages),
            "response_message": response_body,
            "inquiry_time": pending.inquiry_time,
            "response_time": response_time,
            "response_latency_seconds": latency_seconds,
            "response_latency_minutes": latency_seconds / 60,
            "sender_identifier": self._host_group_identifier(response),
            "sender_email": response.get("sender_email"),
            "sender_name": response.get("sender_name"),
            "source": pending.source or response.get("source"),
            "platform": pending.platform or response.get("platform"),
            "is_answered": True,
        }

    def _response_latency_seconds(self, inquiry_time: datetime, response_time: datetime) -> float:
        if self._is_off_hours(response_time):
            # Business rule: host replies between 3:00 AM and 6:59 AM Eastern
            # count as 0 because customer service answered before working hours.
            return 0.0

        effective_inquiry_time = self._effective_inquiry_time(inquiry_time)
        return max(0.0, (response_time - effective_inquiry_time).total_seconds())

    def _effective_inquiry_time(self, inquiry_time: datetime) -> datetime:
        if self._is_off_hours(inquiry_time):
            # Business rule: early-morning guest messages start the response
            # clock at 7:00 AM Eastern instead of their actual arrival time.
            local_time = inquiry_time.astimezone(SERVICE_TIMEZONE)
            adjusted_local_time = local_time.replace(
                hour=SERVICE_DAY_START_HOUR,
                minute=0,
                second=0,
                microsecond=0,
            )
            return adjusted_local_time.astimezone(inquiry_time.tzinfo)
        return inquiry_time

    def _is_off_hours(self, timestamp: datetime) -> bool:
        local_time = timestamp.astimezone(SERVICE_TIMEZONE)
        return SERVICE_OFF_START_HOUR <= local_time.hour < SERVICE_DAY_START_HOUR

    def _make_unanswered_pair(self, pending: PendingInquiry) -> dict[str, Any]:
        return {
            "reservation_id": pending.reservation_id,
            "property_id": None,
            "property_name": None,
            "api_property_name": None,
            "team": None,
            "conversation_id": pending.conversation_id,
            "inquiry_message": "\n\n".join(pending.messages),
            "response_message": None,
            "inquiry_time": pending.inquiry_time,
            "response_time": None,
            "response_latency_seconds": None,
            "response_latency_minutes": None,
            "sender_identifier": "unanswered",
            "sender_email": None,
            "sender_name": "unanswered",
            "source": pending.source,
            "platform": pending.platform,
            "is_answered": False,
        }

    def _sender_email(self, message: dict[str, Any], sender: dict[str, Any]) -> Optional[str]:
        email = (
            sender.get("email")
            or sender.get("email_address")
            or sender.get("primary_email")
            or message.get("sender_email")
            or nested_get(message, "sender.email")
            or nested_get(message, "sender.email_address")
        )
        return str(email).strip().lower() if email else None

    def _host_group_identifier(self, response: dict[str, Any]) -> str:
        email = response.get("sender_email")
        if email:
            return str(email).strip().lower()

        full_name = response.get("sender_name")
        if full_name:
            return str(full_name)

        source = response.get("source") or response.get("platform")
        conversation_id = response.get("conversation_id")
        if source:
            return f"host_account:{source}"
        if conversation_id:
            return f"host_account:conversation:{conversation_id}"
        return "host_account:unknown"
