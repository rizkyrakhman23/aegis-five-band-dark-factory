(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const tokenInput = $("token"), openButton = $("open"), refreshButton = $("refresh");
  const ecosystem = $("ecosystem"), search = $("search"), asOf = $("as-of");
  const fleet = $("fleet"), list = $("exposures"), status = $("status");
  const empty = $("empty"), more = $("more"), errorHost = $("error-host");
  const ROWS = 50;
  const MIN_BUSY_MS = 1300;  // a re-read keeps its "Loading" notice up this long, so it can be seen
  const MESSAGES = {
    unknown: "That token is not recognised.",
    forbidden: "That token is not the ops token.",
    ecosystem: "That ecosystem is not one of plain, wren, heron or crane.",
    as_of: "That day is not one the service can show.",
  };
  let latest = 0;        // the newest request: older answers are ignored
  let attempted = false; // once the token has been tried, a filter change reads again
  let rows = [], sortKey = "";

  const setStatus = (text, busy) => {
    status.textContent = text;
    status.classList.toggle("busy", Boolean(busy));
    fleet.classList.toggle("loading", Boolean(busy));
    fleet.setAttribute("aria-busy", busy ? "true" : "false");
    document.body.classList.toggle("is-loading", Boolean(busy));
  };
  const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const clearError = () => { errorHost.textContent = ""; };
  const showError = (message) => {
    clearError();
    const box = document.createElement("div");
    box.setAttribute("data-testid", "dashboard-error");
    box.setAttribute("role", "alert");
    box.textContent = message;
    errorHost.appendChild(box);
  };
  const hideFleet = () => {
    fleet.hidden = true;
    list.textContent = "";
    for (const id of ["k-day", "k-open", "k-overdue", "k-exploited", "k-risk"]) $(id).textContent = "";
    rows = [];
  };
  const stateOf = (row) => (row.exploited ? "exploited" : row.overdue ? "overdue" : "open");
  const STATE_RANK = { exploited: 0, overdue: 1, open: 2 };

  const cell = (testid, label, text, className) => {
    const span = document.createElement("span");
    if (testid) span.setAttribute("data-testid", testid);
    span.setAttribute("data-label", label);
    if (className) span.className = className;
    span.textContent = text;
    return span;
  };

  const render = () => {
    const needle = search.value.trim().toLowerCase();
    let shown = rows.map((row) => ({ row, state: stateOf(row) }));
    if (needle) {
      shown = shown.filter(({ row, state }) =>
        [row.deployment_id, row.advisory_id, row.ecosystem, row.package, row.version, (row.via || []).join(" "), state]
          .join(" ").toLowerCase().includes(needle));
    }
    if (sortKey === "due") shown.sort((a, b) => a.row.fix_by - b.row.fix_by);
    if (sortKey === "state") shown.sort((a, b) => STATE_RANK[a.state] - STATE_RANK[b.state]);
    const fragment = document.createDocumentFragment();
    for (const { row, state } of shown) {
      const base = `exposure-${row.deployment_id}/${row.advisory_id}`;
      const line = document.createElement("div");
      line.className = "row";
      line.setAttribute("data-testid", base);
      line.appendChild(cell(null, "Deployment", row.deployment_id));
      line.appendChild(cell(null, "Advisory", row.advisory_id));
      line.appendChild(cell(`${base}-package`, "Package", `${row.ecosystem} ${row.package}`, "mono"));
      line.appendChild(cell(`${base}-version`, "Version", row.version, "mono"));
      line.appendChild(cell(`${base}-via`, "Via", (row.via || []).join(", ") || "none", "mono"));
      line.appendChild(cell(`${base}-due`, "Due", String(row.fix_by), "due"));
      line.appendChild(cell(`${base}-accepted`, "Accepted", row.accepted_until === null || row.accepted_until === undefined ? "no" : `until ${row.accepted_until}`));
      const holder = cell(null, "State", "");
      const badge = document.createElement("span");
      badge.className = `badge ${state}`;
      badge.setAttribute("data-testid", `${base}-state`);
      badge.textContent = state;
      holder.appendChild(badge);
      line.appendChild(holder);
      fragment.appendChild(line);
    }
    list.textContent = "";
    list.appendChild(fragment);
    empty.hidden = shown.length > 0;
    empty.textContent = rows.length && !shown.length
      ? "No rows match the search."
      : ecosystem.value ? `No open ${ecosystem.value} exposures.` : "No open exposures.";
    more.hidden = rows.length < ROWS;
    more.textContent = `Showing the first ${ROWS} exposures in server order.`;
  };

  const show = (data) => {
    const s = data.summary;
    $("k-day").textContent = String(s.day);
    $("k-open").textContent = String(s.open_exposures);
    $("k-overdue").textContent = String(s.overdue);
    $("k-exploited").textContent = String(s.exploited_open);
    $("k-risk").textContent = String(s.risk);
    rows = data.exposures;
    fleet.hidden = false;
    render();
  };

  const load = async () => {
    const mine = ++latest;
    attempted = true;
    const token = tokenInput.value.trim();
    clearError();
    const began = performance.now();
    const rereading = !fleet.hidden;
    setStatus(rereading ? "Loading the fleet again…" : "Loading the fleet…", true);
    openButton.disabled = refreshButton.disabled = true;
    try {
      if (/[^\x21-\x7e]/.test(token)) {
        throw Object.assign(new Error("token"), { reason: "unknown" });
      }
      const response = await fetch(`/dashboard/data?ecosystem=${encodeURIComponent(ecosystem.value)}` +
        (asOf.value.trim() ? `&as_of=${encodeURIComponent(asOf.value.trim())}` : ""), {
        headers: { Authorization: `Bearer ${token}` }, cache: "no-store",
      });
      const data = await response.json();
      const lingering = MIN_BUSY_MS - (performance.now() - began);
      if (rereading && lingering > 0) await pause(lingering);
      if (mine !== latest) return;
      if (!data.ok) throw Object.assign(new Error(data.reason), { reason: data.reason });
      show(data);
      setStatus(`Fleet as of day ${data.summary.day}. Read ${new Date().toLocaleTimeString()}.`, false);
    } catch (error) {
      if (mine !== latest) return;
      hideFleet();
      if (error.reason) {
        showError(MESSAGES[error.reason] || MESSAGES.unknown);
        setStatus("The fleet is not shown.", false);
      } else {
        setStatus("Could not reach the service. Press Refresh to try again.", false);
      }
    } finally {
      if (mine === latest) openButton.disabled = refreshButton.disabled = false;
    }
  };

  $("connect").addEventListener("submit", (event) => { event.preventDefault(); load(); });
  refreshButton.addEventListener("click", load);
  ecosystem.addEventListener("change", () => { if (attempted) load(); });
  search.addEventListener("input", render);
  for (const button of document.querySelectorAll("[data-sort]")) {
    button.addEventListener("click", () => {
      sortKey = button.getAttribute("data-sort");
      for (const other of document.querySelectorAll("[data-sort]")) other.classList.toggle("on", other === button);
      render();
    });
  }
})();
