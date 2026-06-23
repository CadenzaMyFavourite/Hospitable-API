# Hospitable Customer Service Analytics ETL

Production-oriented Python ETL for Hospitable Public API customer service response-time analytics.

## What It Does

1. Fetches inquiries from `GET /v2/inquiries`.
2. Keeps inquiries and messages from the last `LOOKBACK_HOURS` hours.
3. Extracts and deduplicates reservation UUIDs.
4. Fetches messages from `GET /v2/reservations/{uuid}/messages`.
5. Sorts messages chronologically.
6. Treats guest messages as inquiries and the next host message as the response.
7. Exports inquiry-response pairs and analytics summaries.
8. Optionally labels guest problem conversations with Google Gemini.

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit `.env` and set your Hospitable token. The value may be either the raw token or the full `Bearer ...` header value:

```text
HOSPITABLE_API_TOKEN=123
```

## Run

```powershell
python API.py
```

Outputs are written to `output/`:

- `inquiry_response_pairs.csv`
- `inquiry_response_pairs.json`
- `responses_over_15_minutes.csv`
- `analytics_summary.json`
- `analytics_by_sender.csv`
- `analytics_by_reservation.csv`
- `analytics_by_source.csv`
- `conversation_problem_labels.csv`
- `conversation_problem_labels.json`
- `ai_issue_cache.json`

To enable Gemini problem labeling, create a Google AI Studio API key and set:

```text
GEMINI_API_KEY=your-key
AI_ANALYSIS_ENABLED=true
GEMINI_MODEL=gemini-3.5-flash
AI_ANALYSIS_MAX_CONVERSATION_CHARS=12000
```

If `GEMINI_API_KEY` is blank or `AI_ANALYSIS_ENABLED=false`, the ETL still runs and writes empty problem-label outputs.

By default the ETL auto-discovers all properties through `/v2/properties`, because Hospitable requires `properties[]` when calling `/v2/inquiries` and `/v2/reservations`. To limit the run, set:

```text
PROPERTY_IDS=property-uuid-1,property-uuid-2
```

Large portfolios are queried in batches with `PROPERTY_BATCH_SIZE` so request URLs stay within API/server limits.

For a quick smoke test on a large portfolio, set:

```text
MAX_RESERVATIONS=25
```

## Dashboard

Run the local dashboard:

```powershell
python dashboard_server.py
```

Then open:

```text
http://127.0.0.1:8050
```

The dashboard displays:

- `analytics_by_reservation.csv`
- `responses_over_15_minutes.csv`
- `conversation_problem_labels.csv`

The `Over 15 min` tab includes a `Download Excel` button that downloads the slow-response table as an `.xlsx` workbook.

It refreshes every hour by asking the backend to repull fresh data from the Hospitable API and rewrite the output files. Use the `Refresh now` button to start an immediate backend API refresh.

To kick off an API refresh as soon as the dashboard starts:

```powershell
python dashboard_server.py --refresh-on-start
```

## Output Table

`inquiry_response_pairs` includes:

- `reservation_id`
- `property_id`
- `property_name`
- `api_property_name`
- `team`
- `conversation_id`
- `inquiry_message`
- `response_message`
- `inquiry_time`
- `response_time`
- `response_latency_seconds`
- `response_latency_minutes`
- `sender_identifier`
- `sender_email`
- `sender_name`
- `source`
- `platform`
- `is_answered`

`responses_over_15_minutes.csv` includes answered inquiry-response pairs where `response_latency_minutes` is greater than 15, labeled with `slow_response_label` and including `property_name`, inquiry time, response time, and latency.
If `TEAM_MAPPING_FILE` is set, or `data/listing_id_internal_name.csv` exists, this file also includes `team` from the mapping file's `Team` column.

`conversation_problem_labels.csv` includes AI-labeled guest experience problems, grouped as one row per issue category per conversation. It includes `category`, `severity`, reservation/property/team metadata, issue timing, summary, evidence quote, resolution status, recommended follow-up, and confidence.

## Notes

- Reservation requests include the required `properties[]` filter. The ETL stores the Hospitable API property UUID and API property name on inquiry-response rows and in `analytics_by_reservation.csv`.
- Team lookup uses `data/listing_id_internal_name.csv` by default and matches by `Listing Internal Name`; workbook internal IDs are not treated as Hospitable property UUIDs.
- Customer-service response time pauses for the overnight off-work window. Inquiries received from 3:00 AM through 6:59 AM Eastern start counting at 7:00 AM Eastern, and host responses sent from 3:00 AM through 6:59 AM Eastern count as `0` response time.
- `analytics_by_reservation.csv` is sorted by `average_response_minutes` descending, with the highest average response time on top.
- Overall average response time excludes outliers using a 1.5x IQR filter when there are at least four answered responses. Reservation, sender, and source averages use raw response times.
- `responses_over_15_minutes.csv` is sorted by `response_latency_minutes` descending, with the slowest individual response on top.
- API timestamps are converted from UTC to Eastern time (`America/Toronto`, shown as EDT during daylight saving time) before CSV export and dashboard display.
- Inquiry-response pairs are sorted by `reservation_id`, then `property_name`, then `conversation_id`, then inquiry time.
- Sender analytics use email first only if Hospitable provides it. If no email exists, the pipeline falls back to `sender.full_name`, then `host_account:{source}`, then conversation-based grouping, then `host_account:unknown`.
- Consecutive guest messages within `GUEST_GROUP_WINDOW_MINUTES` are treated as one inquiry batch.
- API pagination supports common `links.next`, `meta.next`, and `meta.current_page` / `meta.last_page` response shapes.
- If `/v2/inquiries` does not expose reservation UUIDs, the pipeline falls back to `/v2/reservations` for the same property/date window so message analytics can still run.
- Gemini issue analysis sends full conversation text to Google when enabled. Results are cached by model, prompt version, and transcript hash in `ai_issue_cache.json` to reduce repeat free-tier API calls.
- For a future database, replace or extend `HospitableETLPipeline.write_outputs()` with inserts/upserts while keeping the processor and analytics modules unchanged.
