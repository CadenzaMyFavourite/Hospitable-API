from __future__ import annotations

import logging
import time
from typing import Any, Iterator, Optional
from urllib.parse import urljoin

import requests


LOGGER = logging.getLogger(__name__)


class HospitableAPIError(RuntimeError):
    pass


class HospitableAPIClient:
    def __init__(
        self,
        token: str,
        base_url: str,
        page_size: int = 100,
        timeout_seconds: int = 30,
        max_retries: int = 5,
        backoff_seconds: float = 1.0,
    ) -> None:
        self.base_url = base_url.rstrip("/") + "/"
        self.page_size = page_size
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self.session = requests.Session()
        authorization = token if token.lower().startswith("bearer ") else f"Bearer {token}"
        self.session.headers.update(
            {
                "Authorization": authorization,
                "Accept": "application/json",
                "User-Agent": "hospitable-cs-analytics-etl/1.0",
            }
        )

    def get_properties(self) -> Iterator[dict[str, Any]]:
        yield from self._paginate("properties")

    def get_inquiries(self, property_ids: list[str]) -> Iterator[dict[str, Any]]:
        yield from self._paginate("inquiries", self._properties_params(property_ids))

    def get_reservations(
        self,
        property_ids: list[str],
        start_date: str,
        end_date: str,
    ) -> Iterator[dict[str, Any]]:
        params = self._properties_params(property_ids)
        params.extend([("start_date", start_date), ("end_date", end_date)])
        yield from self._paginate("reservations", params)

    def get_reservation_messages(self, reservation_uuid: str) -> list[dict[str, Any]]:
        return list(self._paginate(f"reservations/{reservation_uuid}/messages"))

    def _paginate(
        self,
        path_or_url: str,
        params: Optional[list[tuple[str, Any]]] = None,
    ) -> Iterator[dict[str, Any]]:
        page = 1
        next_url: Optional[str] = None
        params = list(params or [])

        while True:
            request_params = None if next_url else [*params, ("page", page), ("per_page", self.page_size)]
            payload = self._request_json(next_url or path_or_url, request_params)
            data = payload.get("data", payload if isinstance(payload, list) else [])
            if not isinstance(data, list):
                raise HospitableAPIError(f"Expected list data from {path_or_url}, got {type(data).__name__}.")

            for item in data:
                if isinstance(item, dict):
                    yield item

            if not data:
                break

            extracted_next_url = self._extract_next_url(payload)
            if extracted_next_url:
                # When filters are present, keep sending our original params and
                # advance page manually so the properties[] filter is preserved.
                page += 1
                next_url = extracted_next_url if not params else None
                continue

            meta = payload.get("meta", {}) if isinstance(payload, dict) else {}
            last_page = meta.get("last_page") or meta.get("total_pages")
            current_page = meta.get("current_page") or page
            if last_page and int(current_page) < int(last_page):
                page += 1
                continue

            # If the API ignores page parameters and does not return pagination metadata,
            # stop after the first page to avoid looping over duplicate data forever.
            if not last_page:
                break

            break

    def _request_json(
        self,
        path_or_url: str,
        params: Optional[list[tuple[str, Any]]] = None,
    ) -> dict[str, Any]:
        url = path_or_url if path_or_url.startswith("http") else urljoin(self.base_url, path_or_url)
        last_error: Optional[Exception] = None

        for attempt in range(1, self.max_retries + 1):
            try:
                response = self.session.get(url, params=params, timeout=self.timeout_seconds)
                if response.status_code == 429:
                    # Respect API rate limiting and retry instead of failing the
                    # whole ETL run on temporary throttling.
                    self._sleep_for_rate_limit(response, attempt)
                    continue
                if 500 <= response.status_code < 600:
                    self._sleep_with_backoff(attempt)
                    continue
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict):
                    return {"data": payload}
                return payload
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                LOGGER.warning(
                    "API request failed on attempt %s/%s for %s with status %s: %s",
                    attempt,
                    self.max_retries,
                    url.split("?")[0],
                    status_code or "unknown",
                    type(exc).__name__,
                )
                if attempt < self.max_retries:
                    self._sleep_with_backoff(attempt)

        raise HospitableAPIError(f"Failed request after {self.max_retries} attempts: {url}") from last_error

    def _properties_params(self, property_ids: list[str]) -> list[tuple[str, Any]]:
        return [("properties[]", property_id) for property_id in property_ids]

    def _sleep_for_rate_limit(self, response: requests.Response, attempt: int) -> None:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                sleep_seconds = float(retry_after)
            except ValueError:
                sleep_seconds = self.backoff_seconds * attempt
        else:
            sleep_seconds = self.backoff_seconds * (2 ** (attempt - 1))
        LOGGER.warning("Rate limited by API. Sleeping %.1f seconds.", sleep_seconds)
        time.sleep(sleep_seconds)

    def _sleep_with_backoff(self, attempt: int) -> None:
        time.sleep(self.backoff_seconds * (2 ** (attempt - 1)))

    def _extract_next_url(self, payload: dict[str, Any]) -> Optional[str]:
        links = payload.get("links", {})
        if isinstance(links, dict) and links.get("next"):
            return str(links["next"])

        meta = payload.get("meta", {})
        if isinstance(meta, dict):
            next_url = meta.get("next") or meta.get("next_page_url")
            if next_url:
                return str(next_url)
        return None
