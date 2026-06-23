from __future__ import annotations

import argparse
import csv
import json
import logging
import threading
import time
from io import BytesIO
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from hospitable_etl.config import Settings
from hospitable_etl.pipeline import HospitableETLPipeline
from hospitable_etl.utils import configure_logging


LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "web"
REFRESH_INTERVAL_SECONDS = 60 * 60
DISPLAY_TIMEZONE = ZoneInfo("America/Toronto")


class RefreshState:
    def __init__(self) -> None:
        # Manual refreshes and the hourly scheduler run on separate threads, so
        # every refresh status read/write goes through this lock.
        self.lock = threading.Lock()
        self.is_refreshing = False
        self.last_refresh_started_at: str | None = None
        self.last_refresh_finished_at: str | None = None
        self.last_refresh_status = "not_started"
        self.last_refresh_error: str | None = None

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "is_refreshing": self.is_refreshing,
                "last_refresh_started_at": self.last_refresh_started_at,
                "last_refresh_finished_at": self.last_refresh_finished_at,
                "last_refresh_status": self.last_refresh_status,
                "last_refresh_error": self.last_refresh_error,
            }

    def start(self) -> bool:
        with self.lock:
            if self.is_refreshing:
                return False
            self.is_refreshing = True
            self.last_refresh_started_at = _now_iso()
            self.last_refresh_status = "running"
            self.last_refresh_error = None
            return True

    def finish(self, error: Exception | None = None) -> None:
        with self.lock:
            self.is_refreshing = False
            self.last_refresh_finished_at = _now_iso()
            self.last_refresh_status = "failed" if error else "succeeded"
            self.last_refresh_error = str(error) if error else None


STATE = RefreshState()


class DashboardHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in {"/", "/index.html"}:
            self._send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
            return
        if path == "/styles.css":
            self._send_file(STATIC_DIR / "styles.css", "text/css; charset=utf-8")
            return
        if path == "/app.js":
            self._send_file(STATIC_DIR / "app.js", "text/javascript; charset=utf-8")
            return
        if path == "/api/data":
            self._send_json(_dashboard_payload())
            return
        if path == "/api/status":
            self._send_json(STATE.snapshot())
            return
        if path == "/api/download/slow-responses.xlsx":
            self._send_slow_responses_xlsx()
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/refresh":
            started = start_refresh_thread(reason="manual")
            self._send_json({"started": started, **STATE.snapshot()})
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def log_message(self, format: str, *args: Any) -> None:
        LOGGER.info("%s - %s", self.client_address[0], format % args)

    def _send_file(self, path: Path, content_type: str) -> None:
        if not path.exists():
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        body = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_slow_responses_xlsx(self) -> None:
        output_dir = Settings.from_env().output_dir
        slow_path = output_dir / "responses_over_15_minutes.csv"
        if not slow_path.exists():
            _create_slow_response_export(output_dir)

        body = _build_slow_responses_xlsx(slow_path)
        filename = f"responses_over_15_minutes_{datetime.now(DISPLAY_TIMEZONE):%Y%m%d_%H%M%S}.xlsx"
        self.send_response(HTTPStatus.OK)
        self.send_header(
            "Content-Type",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Hospitable analytics dashboard.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8050)
    parser.add_argument(
        "--refresh-on-start",
        action="store_true",
        help="Kick off an ETL refresh as soon as the dashboard starts.",
    )
    args = parser.parse_args()

    load_dotenv()
    settings = Settings.from_env()
    configure_logging(settings.log_level)

    if args.refresh_on_start:
        start_refresh_thread(reason="startup")

    scheduler = threading.Thread(target=_hourly_scheduler, daemon=True)
    scheduler.start()

    server = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    LOGGER.info("Dashboard running at http://%s:%s", args.host, args.port)
    server.serve_forever()


def start_refresh_thread(reason: str) -> bool:
    if not STATE.start():
        return False

    # Keep API refreshes out of the request thread so the dashboard stays responsive.
    thread = threading.Thread(target=_run_refresh, args=(reason,), daemon=True)
    thread.start()
    return True


def _hourly_scheduler() -> None:
    while True:
        time.sleep(REFRESH_INTERVAL_SECONDS)
        start_refresh_thread(reason="scheduled")


def _run_refresh(reason: str) -> None:
    try:
        LOGGER.info("Starting %s ETL refresh.", reason)
        load_dotenv()
        settings = Settings.from_env()
        pipeline = HospitableETLPipeline.from_settings(settings)
        pairs, analytics = pipeline.run()
        pipeline.write_outputs(pairs, analytics)
        LOGGER.info("Finished %s ETL refresh.", reason)
        STATE.finish()
    except Exception as exc:
        LOGGER.exception("ETL refresh failed.")
        STATE.finish(exc)


def _dashboard_payload() -> dict[str, Any]:
    output_dir = Settings.from_env().output_dir
    reservation_path = output_dir / "analytics_by_reservation.csv"
    slow_path = output_dir / "responses_over_15_minutes.csv"
    problem_path = output_dir / "conversation_problem_labels.csv"

    if not slow_path.exists():
        _create_slow_response_export(output_dir)
    if not problem_path.exists():
        _create_problem_labels_export(output_dir)

    return {
        "generated_at": _now_iso(),
        "refresh": STATE.snapshot(),
        "tables": {
            "reservationAnalytics": _read_csv(reservation_path),
            "slowResponses": _read_csv(slow_path),
            "problemLabels": _read_csv(problem_path),
        },
        "files": {
            "reservationAnalytics": str(reservation_path.resolve()),
            "slowResponses": str(slow_path.resolve()),
            "problemLabels": str(problem_path.resolve()),
        },
    }


def _create_slow_response_export(output_dir: Path) -> None:
    # Backfill the dashboard's slow-response CSV for older output directories
    # that only contain the full inquiry_response_pairs export.
    pairs_path = output_dir / "inquiry_response_pairs.csv"
    slow_path = output_dir / "responses_over_15_minutes.csv"
    columns = [
        "slow_response_label",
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

    if not pairs_path.exists():
        _write_csv(slow_path, [], columns)
        return

    rows = []
    for row in _read_csv(pairs_path)["rows"]:
        try:
            latency_minutes = float(row.get("response_latency_minutes") or 0)
        except ValueError:
            latency_minutes = 0
        if str(row.get("is_answered")).lower() == "true" and latency_minutes > 15:
            rows.append({"slow_response_label": "response_over_15_minutes", **row})

    rows.sort(key=lambda item: (item.get("property_name") or "", item.get("reservation_id") or "", -float(item.get("response_latency_minutes") or 0)))
    _write_csv(slow_path, rows, columns)


def _create_problem_labels_export(output_dir: Path) -> None:
    columns = [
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
    _write_csv(output_dir / "conversation_problem_labels.csv", [], columns)


def _read_csv(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"columns": [], "rows": [], "exists": False, "path": str(path.resolve())}

    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        return {
            "columns": reader.fieldnames or [],
            "rows": rows,
            "exists": True,
            "path": str(path.resolve()),
            "updated_at": datetime.fromtimestamp(path.stat().st_mtime, DISPLAY_TIMEZONE).isoformat(),
        }


def _write_csv(path: Path, rows: list[dict[str, Any]], columns: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _build_slow_responses_xlsx(path: Path) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    table = _read_csv(path)
    columns = table["columns"]
    rows = table["rows"]

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Over 15 min"

    sheet.append(columns)
    for row in rows:
        sheet.append([_excel_cell_value(row.get(column), column) for column in columns])

    if columns:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        header_fill = PatternFill("solid", fgColor="E6F4F1")
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="115E59")
            cell.fill = header_fill

    # Make downloaded workbooks usable immediately without manual resizing.
    for index, column in enumerate(columns, start=1):
        values = [str(column), *(str(row.get(column, "")) for row in rows[:200])]
        width = min(max(max((len(value) for value in values), default=10) + 2, 12), 55)
        sheet.column_dimensions[get_column_letter(index)].width = width

    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _excel_cell_value(value: Any, column: str) -> Any:
    if value in (None, ""):
        return None
    if column in {"response_latency_minutes", "response_latency_seconds"}:
        try:
            return float(value)
        except (TypeError, ValueError):
            return value
    return value


def _now_iso() -> str:
    return datetime.now(DISPLAY_TIMEZONE).isoformat()


if __name__ == "__main__":
    main()
