from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import pandas as pd


LOGGER = logging.getLogger(__name__)

PROMPT_VERSION = "guest_problem_labels_v1"
PROBLEM_LABEL_COLUMNS = [
    "category",
    "severity",
    "reservation_id",
    "property_name",
    "team",
    "conversation_id",
    "first_issue_time",
    "latest_issue_time",
    "guest_sentiment",
    "issue_summary",
    "evidence_quote",
    "resolution_status",
    "recommended_follow_up",
    "ai_confidence",
]
ISSUE_CATEGORIES = {
    "access_checkin",
    "cleanliness",
    "maintenance",
    "amenities",
    "noise",
    "comfort",
    "payment_fee",
    "refund_compensation",
    "safety_security",
    "communication_delay",
    "house_rules",
    "other",
}
SEVERITY_RANK = {
    "critical": 0,
    "high": 1,
    "medium": 2,
    "low": 3,
}
RESOLUTION_STATUSES = {"unresolved", "resolved", "follow_up_needed", "unknown"}
GUEST_SENTIMENTS = {"frustrated", "upset", "confused", "worried", "uncomfortable", "neutral_negative"}


@dataclass(frozen=True)
class ConversationProblemAnalyzer:
    enabled: bool
    api_key: Optional[str]
    model: str
    max_conversation_chars: int
    client: Any = None

    def analyze(self, pairs: pd.DataFrame, cache_path: Path) -> pd.DataFrame:
        if not self.enabled:
            LOGGER.info("AI problem analysis is disabled.")
            return empty_problem_labels()
        if not self.api_key:
            LOGGER.info("Skipping AI problem analysis because GEMINI_API_KEY is not set.")
            return empty_problem_labels()
        if pairs.empty:
            return empty_problem_labels()

        cache = self._load_cache(cache_path)
        rows: list[dict[str, Any]] = []
        cache_changed = False

        for conversation in self._conversation_inputs(pairs):
            cache_key = self._cache_key(conversation["transcript_hash"])
            cached = cache.get(cache_key)
            if cached:
                issues = cached.get("issues", [])
            else:
                try:
                    issues = self._analyze_conversation(conversation)
                except Exception:
                    LOGGER.exception(
                        "Skipping AI problem analysis for reservation %s conversation %s.",
                        conversation["reservation_id"],
                        conversation["conversation_id"],
                    )
                    issues = []

                cache[cache_key] = {
                    "prompt_version": PROMPT_VERSION,
                    "model": self.model,
                    "transcript_hash": conversation["transcript_hash"],
                    "analyzed_at": datetime.now(timezone.utc).isoformat(),
                    "issues": issues,
                }
                cache_changed = True

            rows.extend(self._rows_for_issues(conversation, issues))

        if cache_changed:
            self._save_cache(cache_path, cache)

        if not rows:
            return empty_problem_labels()

        frame = pd.DataFrame(rows, columns=PROBLEM_LABEL_COLUMNS)
        frame["_severity_rank"] = frame["severity"].map(SEVERITY_RANK).fillna(99)
        frame["_latest_sort"] = _sortable_datetimes(frame["latest_issue_time"])
        frame = frame.sort_values(
            ["category", "_severity_rank", "_latest_sort", "reservation_id"],
            ascending=[True, True, False, True],
            na_position="last",
        ).drop(columns=["_severity_rank", "_latest_sort"])
        return frame.reset_index(drop=True)

    def _conversation_inputs(self, pairs: pd.DataFrame) -> list[dict[str, Any]]:
        normalized = pairs.copy()
        normalized["conversation_id"] = normalized["conversation_id"].fillna("unknown")
        normalized["reservation_id"] = normalized["reservation_id"].fillna("unknown")
        normalized["_sort_time"] = _sortable_datetimes(normalized["inquiry_time"])
        normalized = normalized.sort_values(["reservation_id", "conversation_id", "_sort_time"], na_position="last")

        conversations: list[dict[str, Any]] = []
        for (reservation_id, conversation_id), frame in normalized.groupby(["reservation_id", "conversation_id"], dropna=False):
            transcript = self._build_transcript(frame)
            transcript_hash = hashlib.sha256(transcript.encode("utf-8")).hexdigest()
            conversations.append(
                {
                    "reservation_id": str(reservation_id),
                    "conversation_id": str(conversation_id),
                    "property_name": _first_nonempty(frame.get("property_name")),
                    "team": _first_nonempty(frame.get("team")),
                    "transcript": transcript,
                    "transcript_hash": transcript_hash,
                    "fallback_first_time": _first_nonempty(frame.get("inquiry_time")),
                    "fallback_latest_time": self._latest_time(frame),
                }
            )
        return conversations

    def _build_transcript(self, frame: pd.DataFrame) -> str:
        parts: list[str] = []
        for index, row in enumerate(frame.to_dict("records"), start=1):
            parts.append(f"Exchange {index}")
            parts.append(f"Guest at {_clean(row.get('inquiry_time'))}: {_clean(row.get('inquiry_message'))}")
            response = _clean(row.get("response_message"))
            if response:
                parts.append(
                    f"Host at {_clean(row.get('response_time'))} "
                    f"({_clean(row.get('sender_name')) or _clean(row.get('sender_identifier'))}): {response}"
                )
            else:
                parts.append("Host: unanswered")
        transcript = "\n".join(parts)
        return _trim_middle(transcript, self.max_conversation_chars)

    def _latest_time(self, frame: pd.DataFrame) -> Optional[str]:
        candidates = []
        for column in ("response_time", "inquiry_time"):
            if column in frame:
                candidates.extend(_clean(value) for value in frame[column].tolist())
        candidates = [value for value in candidates if value]
        return candidates[-1] if candidates else None

    def _analyze_conversation(self, conversation: dict[str, Any]) -> list[dict[str, Any]]:
        prompt = self._prompt(conversation)
        schema = _response_schema()
        client = self.client or self._gemini_client()

        if hasattr(client, "analyze"):
            payload = client.analyze(prompt, schema)
        else:
            payload = self._call_gemini(client, prompt, schema)

        issues = payload.get("issues", []) if isinstance(payload, dict) else []
        return self._dedupe_issues(issues)

    def _prompt(self, conversation: dict[str, Any]) -> str:
        return f"""
Analyze this Hospitable guest/host conversation for places where the guest is unhappy, uncomfortable, frustrated, worried, confused in a negative way, or has an unresolved operational problem.

Return only issues that are visible from guest language or clearly implied by the conversation. Do not label ordinary neutral questions, thank-yous, routine check-in timing, or resolved happy moments as problems.

Create at most one issue per category. If repeated guest messages describe the same category, merge them into one issue and choose the strongest severity.

Allowed categories:
{", ".join(sorted(ISSUE_CATEGORIES))}

Severity:
low = minor concern or mild confusion
medium = meaningful inconvenience or dissatisfaction
high = serious guest experience problem
critical = safety/security/emergency or severe escalation

Resolution status:
resolved, unresolved, follow_up_needed, unknown

Reservation: {conversation["reservation_id"]}
Conversation: {conversation["conversation_id"]}
Property: {conversation.get("property_name") or ""}
Team: {conversation.get("team") or ""}

Transcript:
{conversation["transcript"]}
""".strip()

    def _call_gemini(self, client: Any, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        if hasattr(client, "models"):
            response = client.models.generate_content(
                model=self.model,
                contents=prompt,
                config={
                    "response_mime_type": "application/json",
                    "response_json_schema": schema,
                },
            )
            parsed = getattr(response, "parsed", None)
            if isinstance(parsed, dict):
                return parsed
            return _parse_json_payload(getattr(response, "text", ""))

        interaction = client.interactions.create(
            model=self.model,
            input=prompt,
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": schema,
            },
        )
        return _parse_json_payload(getattr(interaction, "output_text", ""))

    def _gemini_client(self) -> Any:
        try:
            from google import genai
        except ImportError as exc:
            raise RuntimeError("Install google-genai to enable Gemini AI analysis.") from exc
        return genai.Client(api_key=self.api_key)

    def _dedupe_issues(self, issues: list[Any]) -> list[dict[str, Any]]:
        best_by_category: dict[str, dict[str, Any]] = {}
        for raw_issue in issues:
            if not isinstance(raw_issue, dict):
                continue
            issue = self._normalize_issue(raw_issue)
            if not issue:
                continue
            existing = best_by_category.get(issue["category"])
            if existing is None or _issue_sort_key(issue) < _issue_sort_key(existing):
                best_by_category[issue["category"]] = issue
        return list(best_by_category.values())

    def _normalize_issue(self, issue: dict[str, Any]) -> Optional[dict[str, Any]]:
        category = str(issue.get("category") or "other").strip().lower()
        if category not in ISSUE_CATEGORIES:
            category = "other"

        severity = str(issue.get("severity") or "low").strip().lower()
        if severity not in SEVERITY_RANK:
            severity = "low"

        resolution_status = str(issue.get("resolution_status") or "unknown").strip().lower()
        if resolution_status not in RESOLUTION_STATUSES:
            resolution_status = "unknown"

        guest_sentiment = str(issue.get("guest_sentiment") or "neutral_negative").strip().lower()
        if guest_sentiment not in GUEST_SENTIMENTS:
            guest_sentiment = "neutral_negative"

        summary = _limit_text(issue.get("issue_summary"), 500)
        evidence = _limit_text(issue.get("evidence_quote"), 500)
        if not summary and not evidence:
            return None

        return {
            "category": category,
            "severity": severity,
            "first_issue_time": _limit_text(issue.get("first_issue_time"), 80),
            "latest_issue_time": _limit_text(issue.get("latest_issue_time"), 80),
            "guest_sentiment": guest_sentiment,
            "issue_summary": summary,
            "evidence_quote": evidence,
            "resolution_status": resolution_status,
            "recommended_follow_up": _limit_text(issue.get("recommended_follow_up"), 500),
            "ai_confidence": _confidence(issue.get("ai_confidence")),
        }

    def _rows_for_issues(self, conversation: dict[str, Any], issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = []
        for issue in issues:
            rows.append(
                {
                    "category": issue.get("category"),
                    "severity": issue.get("severity"),
                    "reservation_id": conversation["reservation_id"],
                    "property_name": conversation.get("property_name"),
                    "team": conversation.get("team"),
                    "conversation_id": conversation["conversation_id"],
                    "first_issue_time": issue.get("first_issue_time") or conversation.get("fallback_first_time"),
                    "latest_issue_time": issue.get("latest_issue_time") or conversation.get("fallback_latest_time"),
                    "guest_sentiment": issue.get("guest_sentiment"),
                    "issue_summary": issue.get("issue_summary"),
                    "evidence_quote": issue.get("evidence_quote"),
                    "resolution_status": issue.get("resolution_status"),
                    "recommended_follow_up": issue.get("recommended_follow_up"),
                    "ai_confidence": issue.get("ai_confidence"),
                }
            )
        return rows

    def _cache_key(self, transcript_hash: str) -> str:
        material = f"{self.model}|{PROMPT_VERSION}|{transcript_hash}"
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def _load_cache(self, cache_path: Path) -> dict[str, Any]:
        if not cache_path.exists():
            return {}
        try:
            with cache_path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError):
            LOGGER.warning("Ignoring unreadable AI issue cache: %s", cache_path)
            return {}
        if isinstance(payload, dict) and isinstance(payload.get("items"), dict):
            return payload["items"]
        return payload if isinstance(payload, dict) else {}

    def _save_cache(self, cache_path: Path, cache: dict[str, Any]) -> None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "prompt_version": PROMPT_VERSION,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "items": cache,
        }
        with cache_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)


def empty_problem_labels() -> pd.DataFrame:
    return pd.DataFrame(columns=PROBLEM_LABEL_COLUMNS)


def _response_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "issues": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "category": {"type": "string", "enum": sorted(ISSUE_CATEGORIES)},
                        "severity": {"type": "string", "enum": list(SEVERITY_RANK.keys())},
                        "first_issue_time": {"type": "string"},
                        "latest_issue_time": {"type": "string"},
                        "guest_sentiment": {"type": "string", "enum": sorted(GUEST_SENTIMENTS)},
                        "issue_summary": {"type": "string"},
                        "evidence_quote": {"type": "string"},
                        "resolution_status": {"type": "string", "enum": sorted(RESOLUTION_STATUSES)},
                        "recommended_follow_up": {"type": "string"},
                        "ai_confidence": {"type": "number"},
                    },
                    "required": [
                        "category",
                        "severity",
                        "guest_sentiment",
                        "issue_summary",
                        "evidence_quote",
                        "resolution_status",
                        "recommended_follow_up",
                        "ai_confidence",
                    ],
                },
            }
        },
        "required": ["issues"],
    }


def _parse_json_payload(text: str) -> dict[str, Any]:
    if not text:
        return {"issues": []}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise
        payload = json.loads(text[start : end + 1])
    return payload if isinstance(payload, dict) else {"issues": []}


def _trim_middle(value: str, max_chars: int) -> str:
    if max_chars <= 0 or len(value) <= max_chars:
        return value
    marker = "\n[...conversation truncated for length...]\n"
    half = max(1, (max_chars - len(marker)) // 2)
    return f"{value[:half]}{marker}{value[-half:]}"


def _first_nonempty(series: Any) -> Optional[str]:
    if series is None:
        return None
    for value in series:
        cleaned = _clean(value)
        if cleaned:
            return cleaned
    return None


def _clean(value: Any) -> str:
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def _limit_text(value: Any, max_chars: int) -> str:
    text = _clean(value)
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3].rstrip() + "..."


def _confidence(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, number))


def _sortable_datetimes(series: pd.Series) -> pd.Series:
    # Exported timestamps include display timezone abbreviations like EDT. Strip
    # them for stable sort-only parsing; the original display value is preserved.
    cleaned = series.astype(str).str.replace(r"\s(?:EDT|EST)$", "", regex=True)
    return pd.to_datetime(cleaned, errors="coerce")


def _issue_sort_key(issue: dict[str, Any]) -> tuple[int, float]:
    severity_rank = SEVERITY_RANK.get(str(issue.get("severity")), 99)
    confidence = float(issue.get("ai_confidence") or 0)
    return severity_rank, -confidence
