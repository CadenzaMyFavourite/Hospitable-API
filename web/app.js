const REFRESH_INTERVAL_MS = 60 * 60 * 1000;
const POLL_INTERVAL_MS = 20 * 1000;
const DISPLAY_TIME_ZONE = "America/Toronto";

const state = {
  data: null,
  activeTable: "reservationAnalytics",
  query: "",
};

const tableTitles = {
  reservationAnalytics: "By reservation",
  slowResponses: "Responses over 15 minutes",
  problemLabels: "Guest problems",
};

const preferredColumns = {
  reservationAnalytics: [
    "group",
    "property_name",
    "team",
    "total_inquiries",
    "answered_inquiries",
    "unanswered_inquiries",
    "average_response_minutes",
    "average_response_seconds",
  ],
  slowResponses: [
    "slow_response_label",
    "reservation_id",
    "property_name",
    "team",
    "inquiry_time",
    "response_time",
    "response_latency_minutes",
    "source",
    "inquiry_message",
    "response_message",
  ],
  problemLabels: [
    "category",
    "severity",
    "property_name",
    "team",
    "reservation_id",
    "issue_summary",
    "evidence_quote",
    "resolution_status",
    "recommended_follow_up",
    "ai_confidence",
  ],
};

const elements = {
  statusText: document.querySelector("#statusText"),
  refreshButton: document.querySelector("#refreshButton"),
  reservationCount: document.querySelector("#reservationCount"),
  slowCount: document.querySelector("#slowCount"),
  problemCount: document.querySelector("#problemCount"),
  lastUpdated: document.querySelector("#lastUpdated"),
  tabs: document.querySelectorAll(".tab"),
  searchInput: document.querySelector("#searchInput"),
  tableTitle: document.querySelector("#tableTitle"),
  slowExcelDownload: document.querySelector("#slowExcelDownload"),
  rowCount: document.querySelector("#rowCount"),
  tableHead: document.querySelector("#tableHead"),
  tableBody: document.querySelector("#tableBody"),
};

async function loadData() {
  const response = await fetch("/api/data", { cache: "no-store" });
  if (!response.ok) throw new Error(`Data request failed: ${response.status}`);
  state.data = await response.json();
  render();
}

async function refreshNow() {
  elements.refreshButton.disabled = true;
  elements.statusText.textContent = "Starting backend API refresh...";
  await fetch("/api/refresh", { method: "POST" });
  await loadData();
}

async function pollStatus() {
  const response = await fetch("/api/status", { cache: "no-store" });
  if (!response.ok) return;
  const status = await response.json();
  updateStatus(status);
  if (!status.is_refreshing) {
    await loadData();
  }
}

function updateStatus(status) {
  elements.refreshButton.disabled = Boolean(status.is_refreshing);
  if (status.is_refreshing) {
    elements.statusText.textContent = `Refreshing from Hospitable API since ${formatDate(status.last_refresh_started_at)}...`;
    return;
  }
  if (status.last_refresh_status === "failed") {
    elements.statusText.textContent = `Last API refresh failed: ${status.last_refresh_error}`;
    return;
  }
  if (status.last_refresh_finished_at) {
    elements.statusText.textContent = `Last backend API refresh finished ${formatDate(status.last_refresh_finished_at)}. Backend repulls every hour.`;
    return;
  }
  elements.statusText.textContent = "Showing current CSV files. Backend repulls from the API every hour.";
}

function render() {
  if (!state.data) return;
  const reservationRows = state.data.tables.reservationAnalytics.rows;
  const slowRows = state.data.tables.slowResponses.rows;
  const problemRows = state.data.tables.problemLabels.rows;
  const updatedAt =
    state.data.tables.problemLabels.updated_at ||
    state.data.tables.slowResponses.updated_at ||
    state.data.tables.reservationAnalytics.updated_at ||
    state.data.generated_at;

  elements.reservationCount.textContent = reservationRows.length.toLocaleString();
  elements.slowCount.textContent = slowRows.length.toLocaleString();
  elements.problemCount.textContent = problemRows.length.toLocaleString();
  elements.lastUpdated.textContent = formatDate(updatedAt);
  updateStatus(state.data.refresh);
  renderTable();
}

function renderTable() {
  const table = state.data.tables[state.activeTable];
  const preferred = preferredColumns[state.activeTable] || table.columns;
  const columns = preferred.filter((column) => table.columns.includes(column));
  const rows = filterRows(table.rows, state.query);

  elements.tableTitle.textContent = tableTitles[state.activeTable];
  elements.rowCount.textContent = `${rows.length.toLocaleString()} rows`;
  elements.slowExcelDownload.hidden = state.activeTable !== "slowResponses";
  elements.tableHead.innerHTML = "";
  elements.tableBody.innerHTML = "";

  if (!columns.length) {
    elements.tableBody.innerHTML = `<tr><td class="empty">No CSV data found yet.</td></tr>`;
    return;
  }

  const headRow = document.createElement("tr");
  columns.forEach((column) => {
    const th = document.createElement("th");
    th.textContent = humanize(column);
    headRow.appendChild(th);
  });
  elements.tableHead.appendChild(headRow);

  if (!rows.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.classList.add("empty");
    td.colSpan = columns.length;
    td.textContent = "No rows found.";
    tr.appendChild(td);
    elements.tableBody.appendChild(tr);
    return;
  }

  rows.forEach((row) => {
    const tr = document.createElement("tr");
    columns.forEach((column) => {
      const td = document.createElement("td");
      td.textContent = formatCell(row[column], column);
      if (column.includes("message") || column.includes("summary") || column.includes("quote") || column.includes("follow_up")) {
        td.classList.add("message");
      }
      if (column === "response_latency_minutes") td.classList.add("latency");
      if (column === "severity") td.classList.add(`severity-${String(row[column] || "").toLowerCase()}`);
      tr.appendChild(td);
    });
    elements.tableBody.appendChild(tr);
  });
}

function filterRows(rows, query) {
  const normalized = query.trim().toLowerCase();
  if (!normalized) return rows;
  return rows.filter((row) =>
    Object.values(row).some((value) => String(value ?? "").toLowerCase().includes(normalized)),
  );
}

function formatCell(value, column) {
  if (value === null || value === undefined || value === "") return "-";
  if (column.includes("minutes") || column.includes("seconds")) {
    const number = Number(value);
    return Number.isFinite(number) ? number.toFixed(2) : value;
  }
  if (column.endsWith("_time") || column.endsWith("_at")) {
    return formatDate(value);
  }
  return value;
}

function formatDate(value) {
  if (!value) return "-";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("en-US", {
    timeZone: DISPLAY_TIME_ZONE,
    timeZoneName: "short",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function humanize(value) {
  return value.replaceAll("_", " ");
}

elements.refreshButton.addEventListener("click", () => {
  refreshNow().catch((error) => {
    elements.statusText.textContent = error.message;
    elements.refreshButton.disabled = false;
  });
});

elements.tabs.forEach((tab) => {
  tab.addEventListener("click", () => {
    elements.tabs.forEach((item) => item.classList.remove("is-active"));
    tab.classList.add("is-active");
    state.activeTable = tab.dataset.table;
    renderTable();
  });
});

elements.searchInput.addEventListener("input", (event) => {
  state.query = event.target.value;
  renderTable();
});

loadData().catch((error) => {
  elements.statusText.textContent = error.message;
});
setInterval(refreshNow, REFRESH_INTERVAL_MS);
setInterval(pollStatus, POLL_INTERVAL_MS);
