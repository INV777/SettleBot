"use strict";
/* SettleBot console. Plain JS, no build step: reads the JSON API and redraws when data changes. */

const $ = (sel, el = document) => el.querySelector(sel);
const main = $("#main");
// The CLI serves the console at /. The website adds two isolated API prefixes.
const team = location.pathname === "/app/checks";
const guest = /^\/demo\/?$/.test(location.pathname);
const apiRoot = team ? "/app" : guest ? "/demo" : "";
let member = null;
const state = { pollSeq: 0, info: null, timer: null, runId: null, lastJson: "", expanded: new Set(), stamps: new Map(), busy: false,
  imp: null, impChoices: {}, impPending: null, impSeq: 0 };

const inr = new Intl.NumberFormat("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const money = (n) => (n == null ? "–" : "₹" + inr.format(n));
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
const MODE_NAMES = { replay: "Recorded responses", fixtures: "Test fixtures", live: "Live" };
/* Plain names for sources come from the server (/api/info), the same ones a line's explanation uses. */
const sourceName = (s) => (state.info && state.info.source_labels && state.info.source_labels[s]) || s;
/* So do the names of steps (the checks, the crash panel, the list of calls) and of the calls the cost ledger records. */
const stepName = (s) => (state.info && state.info.step_labels && state.info.step_labels[s]) || s;
const callName = (o) => (state.info && state.info.call_labels && state.info.call_labels[o])
  || String(o || "").replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());  // a call with no name yet (a test fails)
const PROVIDER_NAMES = { crustdata: "Crustdata", "crustdata-replay": "Crustdata (replay)", anthropic: "Claude",
  fake: "Test fixture", razorpay: "Razorpay (test mode)" };
const providerName = (p, step) => (p === "fake" && step === "pay" ? "Simulated payments" : PROVIDER_NAMES[p] || p);
/* "0.2 credits", "1 credit", "1 call" (the account holder check counts calls), "1,840 tokens". */
const unitsText = (n, unit) => {
  if (!n) return "";
  const shown = n.toLocaleString("en-IN", { maximumFractionDigits: 4 });  // singular by what is shown, not the raw number
  return shown === "1" && unit && unit.endsWith("s") ? `1 ${unit.slice(0, -1)}` : `${shown} ${unit || ""}`.trim();
};

function fmtDate(d) {
  if (!d) return "";
  const t = new Date(d.length === 10 ? d + "T00:00:00" : d);
  return isNaN(t) ? d : t.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });
}
function fmtWhen(d) {
  if (!d) return "";
  const t = new Date(d);
  if (isNaN(t)) return d;
  return d.length <= 10 ? fmtDate(d) : t.toLocaleString("en-GB", { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" });
}

/* A random id kept in this browser. In the public demo, runs from your own file are shown only to it. */
const OWNER = (() => {
  if (apiRoot) return null; // The portal owns session identity in an HttpOnly cookie.
  const fresh = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
  try {
    let t = localStorage.getItem("settlebot.owner");
    if (!t) { t = fresh(); localStorage.setItem("settlebot.owner", t); }
    return t;
  } catch { state.storageBlocked = true; return fresh(); }
})();

async function api(path, opts = {}) {
  const guard = apiRoot ? { "X-SettleBot": "1" } : { "x-settlebot-owner": OWNER };
  const headers = { "content-type": "application/json", ...guard, ...(opts.headers || {}) };
  const r = await fetch(apiRoot + path, { ...opts, headers });
  if (team && r.status === 401) location.replace("/login");
  let body = null;
  try { body = await r.json(); } catch { /* empty body */ }
  if (!r.ok) {
    const d = body && body.detail;
    if (!apiRoot && r.status === 401 && path !== "/api/session") showSignIn();  // signin.js
    throw Object.assign(new Error(typeof d === "string" ? d : Array.isArray(d) ? d.map((x) => x.msg).join("; ")
      : `The server answered ${r.status}.`), { status: r.status });
  }
  return body;
}

/* A file goes through fetch, not a plain link, so a private run's owner header goes with it. */
async function download(path, name) {
  const r = await fetch(apiRoot + path, { headers: apiRoot ? {} : { "x-settlebot-owner": OWNER } });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `The server answered ${r.status}.`);
  const url = URL.createObjectURL(await r.blob());
  const a = Object.assign(document.createElement("a"), { href: url, download: name });
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

let toastTimer;
function announce(msg) {
  const region = $("#announcement");
  if (region.textContent !== msg) region.textContent = msg;
}

function toast(msg, isError = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.toggle("is-error", isError);
  t.classList.add("is-on");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("is-on"), isError ? 6000 : 3000);
}

/* ---- approver name (kept in this browser only) ---- */
const approverInput = $("#approver");
const identity = $("#identity");
if (!apiRoot) {
  try { approverInput.value = localStorage.getItem("settlebot.approver") || ""; } catch { /* storage blocked */ }
}
approverInput.addEventListener("input", () => {
  if (apiRoot) return;
  try { localStorage.setItem("settlebot.approver", approverInput.value.trim()); } catch { /* storage blocked */ }
});
function approverName() {
  if (member) return member.email;
  const name = approverInput.value.trim();
  if (!name) {
    approverInput.focus();
    toast("Type your name in “Approving as” first. It is recorded with the decision.", true);
  }
  return name;
}

/* ---- routing ---- */
function stopPolling() { clearTimeout(state.timer); state.timer = null; }
function route() {
  if (!state.info) return;  // signed out: signin.js has the page
  stopPolling();
  state.impSeq++;
  state.costsOpen = false;
  state.stamps.clear();
  state.run = null;
  state.focusAfter = null;
  state.evidenceSeq = (state.evidenceSeq || 0) + 1;
  if ($("#evidence").open) $("#evidence").close();
  window.scrollTo(0, 0);
  state.lastJson = "";
  if (showChecks(location.hash)) return;  // checks.js
  const m = location.hash.match(/^#\/run\/([\w-]+)/);
  if (m) showRun(m[1]); else showHome();
}
window.addEventListener("hashchange", route);

/* ================= home: start a run + recent runs ================= */
/* Simple stroked symbols kept local so the console also works without a network. */
const ICONS = {
  bank: "M2 9l10-6 10 6H2Zm3 3v6m7-6v6m7-6v6M2 21h20",
  invoices: "M5 3h14v18l-3.5-2-3.5 2-3.5-2L5 21Zm4 5h6m-6 4h4",
  upload: "M12 16V3m-5 5 5-5 5 5M4 15v5h16v-5",
  arrow: "M4 12h16m-6-6 6 6-6 6",
  back: "M20 12H4m6-6-6 6 6 6",
  next: "m9 6 6 6-6 6",
  check: "m5 12 4 4 10-10",
  cross: "m6 6 12 12M18 6 6 18",
  held: "M9 7v10m6-10v10",
  help: "M9 9a3 3 0 1 1 5 2.2c-1 .8-2 1-2 2.4m0 3.4v.1",
  search: "M17 17l4 4M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0Z",
  clock: "M12 6v6l4 2M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0Z",
  down: "m6 9 6 6 6-6",
  file: "M5 3h9l5 5v13H5Zm9 0v6h5M9 13h6m-6 4h4",
  restart: "M4 10a8 8 0 1 1 1 7M4 4v6h6",
  shield: "m12 2 8 3v6c0 5-4 9-8 11-4-2-8-6-8-11V5Zm-4 9 3 3 5-5",
};
function icon(name) {
  return `<svg aria-hidden="true" viewBox="0 0 24 24"><path d="${ICONS[name]}"/></svg>`;
}

const batchNames = { "bank-lines": "Bank statement", invoices: "Freight invoices", upload: "Upload file" };
function sampleTitle(label) {
  const match = Object.entries(state.info.samples).find(([, s]) => s.title === label);
  return (match && batchNames[match[0]]) || label;
}

function sourceHint(mode) {
  if (mode === "replay") return "Crustdata recordings cover only the payees in the bank sample.";
  if (mode === "fixtures") return "Fictional vendors and bank details for testing invoice holds.";
  return state.info.modes[mode].about;
}

async function showHome() {
  state.runId = null;
  state.imp = null;
  state.impChoices = {};
  state.impPending = null;
  state.runs = [];
  state.limit = 6;
  document.title = "SettleBot console";
  const info = state.info;
  const samples = [...Object.entries(info.samples), ["upload", { title: "Upload file" }]];
  const choices = samples.map(([key, s], i) => `
    <label class="batch">
      <input type="radio" name="batch" value="${esc(key)}" data-mode="${esc(s.mode || "")}" ${i === 0 ? "checked" : ""}>
      ${icon(key === "bank-lines" ? "bank" : key === "upload" ? "upload" : "invoices")}
      <span>${esc(batchNames[key] || s.title)}</span>
    </label>`).join("");
  main.innerHTML = `
    <section class="start panel" aria-labelledby="start-title">
      <form id="start" novalidate>
        <h1 id="start-title">Start a run</h1>
        <p class="intro">Check bank lines and invoices before approving payments.</p>
        <fieldset aria-describedby="batch-hint">
          <legend class="sr-only">Choose a batch</legend>
          <div class="batches">${choices}</div>
        </fieldset>
        <p class="hint" id="batch-hint"></p>
        <div id="upload" hidden>
          <label for="file" class="field">Choose a file up to ${info.upload_max_mb} MB</label>
          <input type="file" id="file" accept=".xlsx,.xlsm,.xls,.csv,.tsv,.txt,.json">
          ${team ? `<p class="privacy">Use fictional data only. Completed runs are saved to your team workspace.</p>` :
            info.demo ? `<p class="privacy">Use fictional bank details only. ${state.storageBlocked ? "Storage is blocked. Reloading this tab will lose access to the run." : "Only this browser can open the run."} ${guest ? "Runs expire with this one-hour demo session." : "Uploaded runs expire after an hour."}</p>` : ""}
          ${info.sample_files?.length ? `<div class="samples">Try a sample
          ${info.sample_files.map((f) => `<a href="${apiRoot}/api/sample-files/${encodeURIComponent(f.name)}" download title="${esc(f.title)}">${esc(f.name.startsWith("invoice") ? "Bills" : "Statement")} (.${esc(f.name.split(".").pop())})</a>`).join("")}</div>` : ""}
        </div>
        <div class="settings">
          <label class="field" for="mode"><span>Data source</span>
            <select name="mode" id="mode" aria-describedby="mode-hint">
              ${Object.entries(info.modes).map(([key, m]) => `<option value="${esc(key)}" ${m.available ? "" : "disabled"}>${esc(MODE_NAMES[key])}${m.available ? "" : info.demo ? " (unavailable in demo)" : " (needs API key)"}</option>`).join("")}
            </select>
          </label>
          <label class="slow"><input type="checkbox" role="switch" id="slow" aria-describedby="speed-hint" checked>
            <span>Slow motion</span></label>
        </div>
        <p class="hint" id="mode-hint"></p>
        <p class="form-error" id="start-error" role="alert"></p>
        <div class="launch">
          <button class="primary" type="submit" id="start-button">Start run</button>
          <span class="hint" id="speed-hint"></span>
        </div>
      </form>
      <div class="art" aria-hidden="true"><img src="/static/ledger.svg" alt="" width="560" height="380"></div>
    </section>
    <section class="import panel" id="import" aria-labelledby="import-title" hidden></section>
    <section class="review panel" id="holds" aria-labelledby="holds-title" hidden></section>
    <section aria-labelledby="runs-title" class="history">
      <div class="section-head">
        <h2 id="runs-title" tabindex="-1">Recent runs</h2>
        <div class="filters">
          <label class="search">${icon("search")}<input type="search" id="search" aria-label="Search runs" placeholder="Search runs"></label>
          <select id="filter" aria-label="Filter by status">
            <option value="all">All runs</option><option value="review">Needs review</option>
            <option value="active">In progress</option><option value="stopped">Stopped</option>
          </select>
        </div>
      </div>
      ${info.demo ? `<p class="hint shared">${team ? "Shared within your team. All payments are simulated." : guest ? "Only this browser can see your runs. Your demo session lasts one hour." : "Sample runs are shared with other visitors."}</p>` : ""}
      <div id="runs" class="panel"><p class="empty">Loading runs…</p></div>
      <button id="more" hidden>Show more runs</button>
    </section>`;
  const form = $("#start");
  if (member?.role === "viewer") {
    form.closest("section").hidden = true;
    $("#runs-title").textContent = "Run history";
  }
  const mode = $("#mode");
  const update = (pickMode) => {
    const batch = $('input[name="batch"]:checked').value;
    const sample = info.samples[batch];
    const upload = batch === "upload";
    $("#upload").hidden = !upload;
    $("#import").hidden = !upload || !$("#import").hasChildNodes();
    $("#batch-hint").textContent = upload
      ? "Preview an Excel, CSV or text export, or run a JSON batch directly."
      : sample.about;
    if (pickMode && sample && info.modes[sample.mode]?.available) mode.value = sample.mode;
    $("#mode-hint").textContent = sourceHint(mode.value);
    $("#slow").disabled = mode.value === "live";
    $(".slow").hidden = mode.value === "live";
    $("#speed-hint").textContent = !$("#slow").disabled && $("#slow").checked
      ? "Watch each check and try crash recovery." : "Checks will run at full speed.";
    $("#start-error").textContent = "";
    replayNote();
    startLabel();
  };
  form.addEventListener("change", (e) => {
    if (["batch", "mode", "slow"].includes(e.target.name || e.target.id)) update(e.target.name === "batch");
  });
  $("#file").addEventListener("change", () => {
    const f = $("#file").files[0];
    if (f && !/\.json$/i.test(f.name)) uploadFile(f);
    else clearImport();
  });
  $("#import").addEventListener("change", changeImport);
  $("#import").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-use-mode]");
    if (!b || !info.modes[b.dataset.useMode]?.available) return;
    mode.value = b.dataset.useMode;
    update(false);
    toast(`Data source changed to ${MODE_NAMES[mode.value]}.`);
    $("#import button.primary")?.focus();
  });
  if (member?.role !== "viewer") {
    update(true);
    form.addEventListener("submit", startRun);
  }
  for (const input of [$("#search"), $("#filter")]) {
    input.addEventListener("input", () => { state.limit = 6; renderHistory(); });
  }
  $("#more").addEventListener("click", () => { state.limit += 12; renderHistory(); });
  state.lastHolds = "";
  loadHolds();
  loadRuns();
}

/* ---- vendors a re-check has put on hold: the same list, and the same record of who cleared it, as `main.py holds` ---- */
async function loadHolds() {
  const box = $("#holds");
  if (!box) return;
  let data;
  try { data = await api("/api/holds"); } catch { return; /* the list of runs says when the server can't be reached */ }
  const json = JSON.stringify(data);
  if (!box.isConnected || json === state.lastHolds || box.querySelector("input:focus")) return;
  // A typed reason is about the holds that were on the page. When a vendor's holds have changed, it is dropped and the
  // row says so, or the reason given for one hold would clear another that nobody read.
  const ids = (v) => v.holds.map((h) => h.hold_id).join(",");
  const before = new Map([...box.querySelectorAll("[data-clear]")].map((b) => [b.dataset.clear, b.dataset.holds]));
  const typed = new Map([...box.querySelectorAll("[data-hold-reason]")].map((i) => [i.dataset.holdReason, i.value]));
  const changed = (v) => before.has(v.vendor_id) && before.get(v.vendor_id) !== ids(v);
  const reason = (v) => (changed(v) ? "" : typed.get(v.vendor_id) || "");
  state.lastHolds = json;
  box.hidden = !data.vendors.length;
  box.innerHTML = `
    <div class="section-head"><h2 id="holds-title" tabindex="-1">Vendors on hold</h2>${data.can_clear ? '<div id="signer"></div>' : ""}</div>
    <p class="hint">A re-check found a change. Their invoices are not paid until a person clears the hold.</p>
    <ul class="queue">${data.vendors.map((v) => `<li>
      <div><p><b>${esc(v.name || v.vendor_id)}</b> <span class="result ${v.do_not_pay ? "bad" : "warn"}">${v.do_not_pay ? "Do not pay" : "A person checks"}</span></p>
        ${v.holds.map((h) => `<p class="small muted">${esc(h.reason)}</p>`).join("")}
        ${changed(v) ? '<p class="small"><b>These holds have just changed.</b> Read them again before you clear them.</p>' : ""}</div>
      ${data.can_clear ? `<div class="actions">
        <input aria-label="How you checked ${esc(v.name || v.vendor_id)}" placeholder="How did you check?" data-hold-reason="${esc(v.vendor_id)}" maxlength="300" value="${esc(reason(v))}">
        <button data-clear="${esc(v.vendor_id)}" data-holds="${ids(v)}">Clear hold</button></div>` : ""}</li>`).join("")}</ul>`;
  if ($("#signer")) { $("#signer").append(identity); identity.hidden = false; }
  const news = data.vendors.filter(changed).map((v) => v.name || v.vendor_id);
  if (news.length) announce(`The holds on ${news.join(", ")} have changed. Read them again before you clear them.`);
}

async function clearHold(btn) {
  const name = approverName();
  if (!name) return;
  const vendor = btn.dataset.clear;
  const reason = main.querySelector(`[data-hold-reason="${CSS.escape(vendor)}"]`);
  if (!reason.value.trim()) {
    reason.focus();
    toast("Say how you checked with the vendor. It is recorded with your name.", true);
    return;
  }
  btn.disabled = true;
  // Move focus only if it is still where the click left it: the person may be typing about another vendor by now.
  const focus = (el) => { if ([btn, document.body, null].includes(document.activeElement)) (el || main).focus(); };
  try {
    await api("/api/holds/clear", { method: "POST", body: JSON.stringify({
      vendor_id: vendor, holds: btn.dataset.holds.split(",").map(Number), approver: name, reason: reason.value }) });
    toast("Hold cleared. Approved invoices can be paid. Ones a run already held stay held in that run.");
    focus($("#runs-title"));
  } catch (x) {
    toast(x.message, true);
    focus($("#holds-title"));
  }
  btn.disabled = false;
  loadHolds();
}

/* ---- your own file: upload, show what was read, let the person correct it ---- */
const KIND_NAMES = { bank_line: "A bank statement", invoice: "A list of bills" };
const AMOUNT_MODES = { debit_column: "Separate money-out and money-in columns", drcr: "One amount column with a Dr/Cr marker",
  signed: "One amount column, minus means money out", signed_card: "One amount column, minus means money in (card statement)", unsigned: "One amount column, all money out" };
const BILL_SIDES = { bills_ask: "Choose…", bills_cr: "Cr or unmarked (a supplier’s account)", bills_dr: "Dr or unmarked (a purchase register)" };

function clearImport() {
  state.imp = null;
  state.impChoices = {};
  state.impPending = null;
  state.impSeq++;
  const box = $("#import");
  if (box) { box.removeAttribute("aria-busy"); box.hidden = true; box.innerHTML = ""; }
  startLabel();
}

function startLabel() {
  const btn = $("#start-button");
  if (!btn) return;
  const upload = document.querySelector('input[name="batch"][value="upload"]:checked');
  const imp = upload && state.imp;
  const title = imp && imp.line_count && !imp.problems.length ? `Start run with ${plural(imp.line_count, "line", "lines")}` : "Start run";
  btn.innerHTML = title + icon("arrow");
  btn.disabled = state.busy || Boolean(upload && $("#file").files[0] && !/\.json$/i.test($("#file").files[0].name) &&
    (!imp || imp.problems.length || !imp.line_count || $("#import").matches("[aria-busy]")));
}

async function uploadFile(f) {
  clearImport();
  const box = $("#import");
  const seq = state.impSeq;
  const maxMb = state.info.upload_max_mb || 2;
  box.hidden = false;
  if (f.size > maxMb * 1_000_000) {
    box.innerHTML = `<h2 id="import-title">${esc(f.name)}</h2><p class="form-error">Files up to ${maxMb} MB can be read here.
      This one is ${(f.size / 1_000_000).toFixed(1)} MB. Export a shorter date range and try again.</p>`;
    return;
  }
  box.innerHTML = `<h2 id="import-title">Reading ${esc(f.name)}…</h2>`;
  try {
    const imp = await api(`/api/imports?filename=${encodeURIComponent(f.name)}`, {
      method: "POST", body: f, headers: { "content-type": "application/octet-stream" } });
    if (seq !== state.impSeq) return;
    state.imp = imp;
    renderImport();
    if (!box.hidden) $("#import-title").focus();
  } catch (x) {
    if (seq !== state.impSeq) return;
    box.innerHTML = `<h2 id="import-title">${esc(f.name)}</h2><p class="form-error">${esc(x.message)}</p>`;
  }
  startLabel();
}

async function changeImport(e) {
  // A copy, kept only once the server has accepted it: one wrong row number must not fail every later change. A second
  // change made while the first is still being read builds on it (impPending).
  const t = e.target, c = { ...(state.impPending || state.impChoices) }, imp = state.imp;
  if (!imp || !t.name) return;
  const resetColumns = () => { delete c.mapping; delete c.amount_mode; };
  if (t.name === "kind") { c.kind = t.value; resetColumns(); }
  else if (t.name === "sheet") { c.sheet = t.value; delete c.header_row; delete c.day_first; resetColumns(); }
  else if (t.name === "header_row") {
    const n = parseInt(t.value, 10);
    if (isNaN(n) || n < 0) return;
    c.header_row = n; resetColumns();
  }
  else if (t.name === "day_first") c.day_first = t.value === "1";
  else if (t.name === "amount_mode") c.amount_mode = t.value;
  else if (t.name.startsWith("map:")) c.mapping = { ...imp.mapping, [t.name.slice(4)]: t.value === "" ? null : Number(t.value) };
  else return;
  state.impPending = c;
  const seq = ++state.impSeq, focusId = t.id;
  $("#import").setAttribute("aria-busy", "true");
  $("#import button.primary").disabled = true;
  startLabel();
  try {
    const next = await api(`/api/imports/${imp.import_id}/preview`, { method: "POST", body: JSON.stringify(c) });
    if (seq !== state.impSeq) return;
    state.imp = next;
    state.impChoices = c;
    state.impPending = null;
    renderImport();
  } catch (x) {
    if (seq !== state.impSeq) return;
    state.impPending = null;
    renderImport(`${x.message} The last reading is still shown; nothing was changed.`);
    $("#import").removeAttribute("aria-busy");
  }
  const el = focusId && document.getElementById(focusId);
  if (el) el.focus();
  startLabel();
}

function importSummary(imp) {
  const what = imp.kind === "invoice" ? plural(imp.line_count, "bill", "bills")
    : plural(imp.line_count, "payment going out", "payments going out");
  const where = imp.sheets.length > 1 ? ` on the sheet “${imp.sheet}”` : "";
  const head = imp.header_row ? `, under the column names on row ${imp.header_row}` : ", in a table with no column names";
  const left = Object.values(imp.skipped_by_reason || {}).reduce((a, b) => a + b, 0);
  return `Found ${what}${where}${head}.${left ? ` ${plural(left, "other row was", "other rows were")} left out; they’re listed below.` : ""}`;
}

function columnOptions(imp, chosen) {
  return `<option value="">Not in this file</option>` + imp.columns.map((col) =>
    `<option value="${col.index}" ${chosen === col.index ? "selected" : ""}>${esc(col.letter)}: ${esc(col.header)}${col.sample && col.sample !== col.header ? ` (${esc(col.sample)})` : ""}</option>`).join("");
}

function previewTable(imp) {
  const rows = imp.lines;
  if (!rows.length) return `<p class="muted">No lines to show yet.</p>`;
  const more = imp.line_count > rows.length ? ` Showing the first ${rows.length} of ${imp.line_count}.` : "";
  if (imp.kind === "invoice") {
    return `<table class="ledger preview">
      <caption>How each bill will be read.${more}</caption>
      <thead><tr><th scope="col">Row</th><th scope="col">Invoice</th><th scope="col">Vendor</th><th scope="col">Date</th>
        <th scope="col" class="num">Amount</th><th scope="col">Pay to</th></tr></thead>
      <tbody>${rows.map((l) => `<tr><td class="line-no">${l.source.row}</td><td>${esc(l.invoice_no || "–")}</td>
        <td>${esc(l.description || "")}${l.vendor_id ? `<br><span class="small muted">${esc(l.vendor_id)}</span>` : `<br><span class="small muted">No vendor ID</span>`}${l.gstin ? `<br><span class="small muted">GSTIN ${esc(l.gstin)}</span>` : ""}</td>
        <td>${esc(fmtDate(l.date))}</td><td class="num">${money(l.amount_inr)}</td>
        <td class="small">${l.bank_account ? `${esc(l.bank_account.account || "")}${l.bank_account.ifsc ? `, ${esc(l.bank_account.ifsc)}` : ""}` : "–"}</td></tr>`).join("")}</tbody>
    </table>`;
  }
  return `<table class="ledger preview">
    <caption>How each line will be read. Only money going out is checked.${more}</caption>
    <thead><tr><th scope="col">Row</th><th scope="col">Date</th><th scope="col">Description</th>
      <th scope="col" class="num">Amount out</th><th scope="col">Reference</th></tr></thead>
    <tbody>${rows.map((l) => `<tr><td class="line-no">${l.source.row}</td><td>${esc(fmtDate(l.date))}</td>
      <td class="desc">${esc(l.description)}</td><td class="num">${money(l.amount_inr)}</td>
      <td class="small">${esc(l.reference || "")}</td></tr>`).join("")}</tbody>
  </table>`;
}

function renderImport(error) {
  const imp = state.imp, box = $("#import");
  const id = (s) => `imp-${s}`;
  const sel = (name, label, options, hint = "") => `<label class="field" for="${id(name)}"><span>${esc(label)}</span>
    <select id="${id(name)}" name="${name}">${options}</select>${hint ? `<small>${hint}</small>` : ""}</label>`;
  const opts = (pairs, current) => pairs.map(([v, t]) => `<option value="${esc(v)}" ${String(current) === String(v) ? "selected" : ""}>${esc(t)}</option>`).join("");
  const skipped = imp.skipped || [];
  const skippedTotal = Object.values(imp.skipped_by_reason || {}).reduce((a, b) => a + b, 0);
  box.hidden = !$('input[name="batch"][value="upload"]').checked;
  box.removeAttribute("aria-busy");
  box.innerHTML = `
    <h2 id="import-title" tabindex="-1">What SettleBot read from ${esc(imp.filename)}</h2>
    <p class="import-summary">${esc(importSummary(imp))}</p>
    ${imp.notes.length ? `<ul class="import-notes">${imp.notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : ""}
    ${imp.problems.length ? `<div class="import-problems" role="alert"><p><strong>Before this can run:</strong></p>
      <ul>${imp.problems.map((p) => `<li>${esc(p)}</li>`).join("")}</ul></div>` : ""}
    ${error ? `<p class="form-error" role="alert">${esc(error)}</p>` : ""}
    <div class="import-grid">
      <div>
        <h3>The file</h3>
        <div class="fields">
          ${sel("kind", "This file is", opts(Object.entries(KIND_NAMES), imp.kind))}
          ${imp.sheets.length > 1 ? sel("sheet", "Sheet", opts(imp.sheets.map((s) => [s.name, `${s.name} (${plural(s.rows, "row", "rows")})`]), imp.sheet)) : ""}
          <label class="field" for="${id("header_row")}"><span>Column names are on row</span>
            <input type="number" id="${id("header_row")}" name="header_row" min="0" step="1" inputmode="numeric" value="${imp.header_row ?? 0}">
            <small>0 if the table has no column names.</small></label>
          ${imp.mapping.date != null ? sel("day_first", "A date like 03/04 means", opts([["1", "3 April"], ["0", "March 4"]], imp.day_first ? "1" : "0"),
            imp.day_first_certain ? "" : "Every date here could be read either way. Check one you know.") : ""}
          ${imp.kind === "bank_line" ? sel("amount_mode", "Money going out is shown as", opts([...(imp.amount_mode === "ask_out" ? [["ask_out", "Choose…"]] : []), ...Object.entries(AMOUNT_MODES)], imp.amount_mode)) : ""}
          ${imp.kind === "invoice" && imp.amount_mode ? sel("amount_mode", "The bills are the rows marked", opts(Object.entries(BILL_SIDES), imp.amount_mode)) : ""}
        </div>
      </div>
      <div>
        <h3>Columns</h3>
        <div class="fields fields--map">
          ${imp.fields.map((f) => sel(`map:${f.field}`, f.label, columnOptions(imp, imp.mapping[f.field]))).join("")}
        </div>
      </div>
    </div>
    <div class="scroll">${previewTable(imp)}</div>
    ${skipped.length ? `<details class="skipped"><summary>Rows left out (${skippedTotal})${skippedTotal > skipped.length ? `, first ${skipped.length} shown` : ""}</summary>
      <ul>${skipped.map((r) => `<li><span class="line-no">Row ${r.row}</span> ${esc(r.reason)}${r.text ? `: <span class="muted">${esc(r.text)}</span>` : ""}</li>`).join("")}</ul></details>` : ""}
    <p class="import-replay" id="replay-note" hidden></p>
    ${team ? `<p class="small muted import-demo">Checks use recorded or fictional responses. Your team can see completed runs.</p>` :
      state.info.demo ? `<p class="small muted import-demo">In this demo nothing is looked up live, because live lookups cost money.
      Lines that aren’t in the recorded responses will come back as “cannot verify”: that is SettleBot refusing to guess.
      Runs from your file can be opened only in this browser and are deleted after ${(state.info.private_hours || 1) === 1 ? "an hour" : `${state.info.private_hours} hours`}.</p>` : ""}
    <p><button class="primary" type="submit" form="start" ${imp.problems.length || !imp.line_count ? "disabled" : ""}>${imp.problems.length || !imp.line_count ? "Start run" : `Start run with ${plural(imp.line_count, "line", "lines")}`}</button></p>`;
  replayNote();
}

/* With "Recorded responses" chosen, say before the run which lines it can't check: nothing was recorded for their
   payees (imp.not_recorded, worked out by the server), so they would not be looked up and can't be verified. The
   console's own sample list of bills is one: its vendors are in the test fixtures, not the recordings. */
function replayNote() {
  const el = $("#replay-note"), imp = state.imp;
  if (!el || !imp) return;
  const mode = $("#mode");
  const upload = document.querySelector('input[name="batch"][value="upload"]:checked');
  const gap = imp.not_recorded || {};
  const show = Boolean(upload && mode && mode.value === "replay" && gap.lines && imp.line_count && !imp.problems.length);
  el.hidden = !show;
  if (!show) { el.innerHTML = ""; return; }
  const [one, many] = imp.kind === "invoice" ? ["bill", "bills"] : ["line", "lines"];
  const names = gap.examples.map((p) => `“${esc(p)}”`);
  if (gap.other_payees) names.push("other payees in this file");
  const who = names.length > 1 ? `${names.slice(0, -1).join(", ")} or ${names[names.length - 1]}` : names[0];
  const head = gap.lines === imp.line_count
    ? (imp.line_count === 1 ? `This ${one} can’t be looked up in the recorded responses.` : `None of these ${plural(imp.line_count, one, many)} can be looked up in the recorded responses.`)
    : `${gap.lines} of these ${plural(imp.line_count, one, many)} can’t be looked up in the recorded responses.`;
  const fixtures = imp.kind === "invoice" ? ` Test fixtures check bills against SettleBot’s invented vendors instead (the sample list of bills is made for them).
    <button type="button" data-use-mode="fixtures">Use test fixtures</button>` : "";
  const live = state.info.modes.live && state.info.modes.live.available ? " Live looks each payee up." : "";
  el.innerHTML = `<strong>${head}</strong> Nothing was recorded for ${who}, so ${gap.lines === 1 ? "it" : "they"} can’t be verified that way.
    The recordings cover only the sample bank lines’ payees.${fixtures}${live}`;
}

async function startRun(e) {
  e.preventDefault();
  if (state.busy) return;
  const form = e.target;
  const err = $("#start-error");
  err.textContent = "";
  const batch = form.querySelector('input[name="batch"]:checked').value;
  const mode = $("#mode").value;
  const body = { mode, slow: mode !== "live" && $("#slow").checked };
  const f = $("#file").files[0];
  if (batch === "upload" && f && !/\.json$/i.test(f.name)) {
    if ($("#import").matches("[aria-busy]")) { err.textContent = "Wait for a valid preview before starting."; return; }
    if (!state.imp) { err.textContent = "SettleBot couldn’t read that file. Choose another, or pick one of the samples."; return; }
    if (state.imp.problems.length) { err.textContent = "Fix the choices under “What SettleBot read” first."; return; }
    body.import_id = state.imp.import_id;
    body.choices = state.impChoices;
  } else if (batch === "upload") {
    if (!f) { err.textContent = "Choose a file, or pick one of the samples."; return; }
    try {
      const data = JSON.parse(await f.text());
      body.lines = Array.isArray(data) ? data : (data.lines || data.items || data.bank_lines || data.invoices);
      if (!Array.isArray(body.lines)) throw new Error("expected a list of lines");
      body.label = f.name.replace(/\.json$/i, "");
    } catch (x) {
      err.textContent = "Couldn’t read the JSON batch. Check the file format and include an array of bank lines or invoices.";
      return;
    }
  } else {
    body.sample = batch;
  }
  state.busy = true;
  startLabel();
  $("#start-button").textContent = "Starting…";
  try {
    const r = await api("/api/runs", { method: "POST", body: JSON.stringify(body) });
    announce("Run started.");
    location.hash = `#/run/${r.run_id}`;
  } catch (x) {
    err.textContent = x.message;
  } finally {
    state.busy = false;
    startLabel();
  }
}

/* Where a run's lines ended up, after checking and after people's decisions and payments: one outcome per line,
   counted by the server (_run_outcomes in app.py). */
const OUTCOME_WORDS = [["paid", "paid", "paid"], ["paid_elsewhere", "paid in another run", "paid in other runs"],
  ["verified", "verified", "verified"], ["released", "released", "released"],
  ["held", "held", "held"], ["payment_rejected", "payment rejected", "payments rejected"],
  ["cannot_verify", "cannot verify", "cannot verify"], ["paying", "paying", "paying"],
  ["to_check", "still to check", "still to check"]];
function resultText(o) {
  return OUTCOME_WORDS.filter(([k]) => o[k]).map(([k, one, many]) => plural(o[k], one, many)).join(", ") || "Starting";
}
/* The same things as the run page's "Waiting for you": decisions, and approved items "Pay approved invoices" settles. */
function waitingText(w) {
  const parts = [];
  if (w.decide) parts.push(plural(w.decide, "decision", "decisions"));
  if (w.pay) parts.push(plural(w.pay, "invoice to pay", "invoices to pay"));
  if (w.post) parts.push(plural(w.post, "release to post", "releases to post"));
  return parts.length ? `Waiting for you: ${parts.join(", ")}` : "";
}
function workerText(r) {
  if (r.worker.running) return r.worker.kind === "settle" ? "Paying" : "Checking";
  if (r.status === "RUNNING" || r.status === "STARTING") return "Stopped mid-run";
  if ((r.payments_in_flight || []).length) return "Stopped mid-payment";
  return r.status === "LIMIT_REACHED" ? "Stopped at a limit" : "Finished";
}

const tone = (key) => ({
  verified: "good", released: "good", held: "bad", payment_rejected: "bad",
  cannot_verify: "warn", paid: "good", paid_elsewhere: "good",
})[key] || "neutral";

function outcomeList(o) {
  return OUTCOME_WORDS.filter(([k]) => o[k]).map(([k, one, many]) =>
    `<span class="result ${tone(k)}">${plural(o[k], one, many)}</span>`).join("") || "Starting";
}

function statusLabel(status, waiting) {
  return status === "Finished" && waiting ? "Checks complete" : status;
}

function renderHistory() {
  const filter = $("#filter").value;
  const q = $("#search").value.trim().toLowerCase();
  const runs = state.runs.filter((r) => {
    const waiting = waitingText(r.waiting || {});
    if (filter === "review" && !waiting) return false;
    if (filter === "active" && !r.worker.running) return false;
    if (filter === "stopped" && !workerText(r).startsWith("Stopped")) return false;
    return [sampleTitle(r.label), r.label, r.run_id, MODE_NAMES[r.mode], resultText(r.outcomes || {}), waiting,
      statusLabel(workerText(r), waiting)].join(" ").toLowerCase().includes(q);
  });
  const box = $("#runs");
  const focused = box.contains(document.activeElement) && document.activeElement.getAttribute("href");
  $("#more").hidden = runs.length <= state.limit;
  if (!runs.length) {
    box.innerHTML = `<p class="empty">${state.runs.length ? "No matching runs. Try a different name or status." :
      "No runs yet. Start with the bank statement to see the checks."}</p>`;
    return;
  }
  box.innerHTML = `
    <table class="ledger runs" aria-label="Recent runs">
      <thead><tr><th scope="col">Batch</th><th scope="col">Started</th><th scope="col">Outcomes</th><th scope="col">Worker</th><th scope="col"><span class="sr-only">Open</span></th></tr></thead>
      <tbody>${runs.slice(0, state.limit).map((r) => {
        const waiting = waitingText(r.waiting || {});
        const status = workerText(r);
        const label = statusLabel(status, waiting);
        return `<tr>
          <td><div class="run-name"><span class="batch-icon">${icon(r.source || r.private ? "file" : r.mode === "fixtures" ? "invoices" : "bank")}</span>
            <div><a href="#/run/${esc(r.run_id)}">${esc(sampleTitle(r.label))}</a>
            <small>${esc(MODE_NAMES[r.mode])} · ${plural(r.lines, "line", "lines")}${r.private ? " · Private" : ""}</small></div></div></td>
          <td class="when">${esc(fmtWhen(r.created_at))}</td>
          <td class="outcomes"><div>${outcomeList(r.outcomes || {})}</div>
            ${waiting ? `<small>${esc(waiting)}</small>` : ""}</td>
          <td class="status"><span class="${r.worker.running ? "neutral" : status === "Finished" ? "good" : "warn"}">
            ${icon(r.worker.running ? "clock" : status === "Finished" ? "check" : "restart")}${esc(label)}</span></td>
          <td class="end">${icon("next")}</td>
        </tr>`;
      }).join("")}</tbody>
    </table>`;
  if (focused) [...box.querySelectorAll("a")].find((a) => a.getAttribute("href") === focused)?.focus({ preventScroll: true });
}

async function loadRuns() {
  const box = $("#runs");
  if (!box) return;
  try {
    const runs = await api("/api/runs");
    if (!box.isConnected) return;
    const json = JSON.stringify(runs);
    if (json !== state.lastJson) {
      state.lastJson = json;
      state.runs = runs;
      renderHistory();
    }
  } catch (x) {
    if (!box.isConnected) return;
    if (!state.runs.length) box.innerHTML = `<p class="empty">Couldn’t load recent runs. Retrying…</p>`;
    toast(x.message, true);
  }
  loadHolds();
  state.timer = setTimeout(loadRuns, 3000);
}

/* ================= run page ================= */
async function showRun(runId) {
  state.runId = runId;
  state.offline = false;
  state.reasons = new Map();
  state.outcome = "";
  state.expanded = new Set();
  main.innerHTML = `<p class="muted">Loading run…</p>`;
  main.focus();
  poll();
}

async function poll() {
  const runId = state.runId;
  const seq = ++state.pollSeq;
  if (!runId) return;
  let data;
  try {
    data = await api(`/api/runs/${runId}`);
  } catch (x) {
    if (runId !== state.runId || seq !== state.pollSeq) return;
    if (x.status === 404) {
      main.innerHTML = `<p><a class="back" href="#/">All runs</a></p><p>${esc(x.message)}</p>`;
      return;
    }
    // The connection dropped or the console is restarting: what is on the page, and anything half typed, stays.
    if (!state.offline) toast("Can’t reach SettleBot. This page may be out of date. Reconnecting…", true);
    state.offline = true;
    if (!state.lastJson) main.innerHTML = `<p><a class="back" href="#/">All runs</a></p><p>Couldn’t load this run. Retrying…</p>`;
    state.timer = setTimeout(poll, 3000);
    return;
  }
  if (runId !== state.runId || seq !== state.pollSeq) return;
  if (state.offline) toast("Connected again.");
  state.offline = false;
  const json = JSON.stringify(data);
  if (json !== state.lastJson) {
    // A refresh must not dismiss an approver’s on-screen keyboard mid-entry.
    // Bring the changed run back into view on the next poll after editing.
    if (main.querySelector(".review input:focus") && state.lastJson) {
      state.timer = setTimeout(poll, 750);
      return;
    }
    state.lastJson = json;
    state.run = data;
    renderRun(data);
  }
  const live = data.worker.running || data.status === "STARTING";
  state.timer = setTimeout(poll, live ? 600 : 4000);
}

/* A line's stamp says where it ended up (l.outcome, worked out by the server as the list of runs counts it), not
   only the verdict from checking: a verified invoice a person refused to pay, or whose vendor a re-check has put on
   hold, will not be paid, so it doesn't say "Verified". */
function stampFor(l) {
  const p = l.payment;
  if (p && p.status === "CREATED") return { word: "Paid", note: p.provider === "fake" ? "simulated provider" : "Razorpay test" };
  // The same invoice, paid (or being paid) by another run: this run never pays it.
  const o = l.paid_in;
  if (o) return o.status === "CREATED" ? { word: "Paid", note: "in another run" }
    : { word: "Paying", note: "in another run" };
  if (l.outcome === "held" && l.vendor_hold) return { word: "Held", note: "vendor re-check" };
  if (p && p.problem) return p.problem.refused ? { word: "Not paid", note: "refused by the provider" }
    : { word: "Paying", note: "not confirmed" };
  if (p && p.status === "IN_FLIGHT") return { word: "Paying", note: "order being placed" };
  if (l.outcome === "payment_rejected") {
    const no = l.approvals.filter((a) => a.action === "PAY" && a.decision === "REJECT");
    const by = [...new Set(no.map((a) => a.approver))].join(", ");
    return { word: "Rejected", note: `payment${by ? `, by ${by}` : ""}${no.length && no.every((a) => a.run_id) ? " in another run" : ""}` };
  }
  switch (l.status) {
    case "VERIFIED": return { word: "Verified", note: l.posted_entry ? "posted" : l.posted_in ? "posted in another run" : "" };
    case "HELD_DUPLICATE":
      if (l.posted_entry) return { word: "Released", note: "posted after approval" };
      if (l.posted_in) return { word: "Released", note: "in another run" };
      return { word: "Held", note: `duplicate of line ${l.related_line}` };
    case "HELD_FRAUD": return { word: "Held", note: "do not pay" };
    case "CANNOT_VERIFY": return { word: "Cannot verify", note: "not posted" };
    default: return null;
  }
}

function stampHtml(l, data) {
  const s = stampFor(l);
  if (!s) {
    const started = l.steps.some((step) => step.status === "STARTED");
    const label = data.worker.running ? (started ? "Checking…" : "Waiting") : (started ? "Interrupted" : "Not checked yet");
    return `<span class="checking">${label}</span>`;
  }
  const key = `${data.meta.run_id}:${l.line}`;
  const sig = s.word + s.note;
  const prev = state.stamps.get(key);
  state.stamps.set(key, sig);
  const isNew = prev !== undefined && prev !== sig;
  const type = tone(l.outcome);
  const symbol = { good: "check", bad: l.outcome === "held" ? "held" : "cross", warn: "help", neutral: "clock" }[type];
  return `<span class="stamp ${type} ${isNew ? "is-new" : ""}">${icon(symbol)}${esc(s.word)}</span>${s.note ? `<small>${esc(s.note)}</small>` : ""}`;
}

/* The payee column. A released duplicate has no payee of its own (a held duplicate carries none), yet it is in the
   books under the payee and account of the line it repeats, so it shows those and says whose they are. */
function payeeHtml(l) {
  if (l.payee) return `${esc(l.payee)}${l.account ? `<br><span class="small muted">${esc(l.account)}</span>` : ""}`;
  const p = l.posted_to;
  if (p && (p.payee || p.account)) {
    const note = [p.account, l.related_line && `same as line ${l.related_line}`].filter(Boolean).join(", ");
    return `${p.payee ? `${esc(p.payee)}<br>` : ""}<span class="small muted">${esc(note)}</span>`;
  }
  return `<span class="muted">–</span>`;
}

function stepsHtml(l) {
  const label = l.steps.map((s) => `${stepName(s.step)}: ${s.status === "DONE" ? "done" : s.status === "STARTED" ? "in progress" : "waiting"}${s.attempts > 1 ? `, redone after a crash` : ""}`).join("; ");
  return `<span class="steps" role="img" aria-label="${esc(label)}" title="${esc(label)}">${l.steps.map((s) =>
    `<i class="${s.status === "DONE" ? "done" : s.status === "STARTED" ? "started" : ""} ${s.attempts > 1 ? "redone" : ""}"></i>`).join("")}</span>`;
}

/* The server supplies the original pair. Highlight only the changed span, including
   the different character in two visually similar vendor names or sender domains. */
function comparisonHtml(pair) {
  if (!pair) return "";
  const received = Array.from(String(pair.received));
  const known = Array.from(String(pair.known));
  const length = Math.min(received.length, known.length);
  let start = 0, end = 0;
  while (start < length && received[start] === known[start]) start++;
  while (end < length - start && received.at(-end - 1) === known.at(-end - 1)) end++;
  if (start === received.length && start === known.length) return "";
  const changed = (chars) => esc(chars.slice(start, chars.length - end).join("")) || "no character";
  const diff = (chars) => {
    const stop = chars.length - end;
    return esc(chars.slice(0, start).join("")) +
      `<mark>${esc(chars.slice(start, stop).join(""))}</mark>` + esc(chars.slice(stop).join(""));
  };
  return `<div class="comparison">
    <span class="sr-only">Different characters. Received ${changed(received)}. On file ${changed(known)}.</span>
    <span>${pair.kind === "domain" ? "Sender" : "Invoice"}</span><code>${diff(received)}</code>
    <span>On file</span><code>${diff(known)}</code>
  </div>`;
}

/* What a person does about a line SettleBot stopped at. Nothing else on the page can move a "cannot verify" or a
   "do not pay" line, so without this it was a dead end. A line goes in a file of its own to be checked again: a
   corrected copy of the whole file is a new file, so running it would post the other lines a second time. */
function nextStep(l, running) {
  if (running || !l.explanation) return "";
  const again = `put this ${l.invoice_no || l.vendor_id ? "invoice" : "line"} in a new file on its own and run that`;
  const missing = l.missing || [];
  if (l.status === "HELD_FRAUD") {
    return `Don’t pay this. Contact the vendor through a number or address you already have, never one from this invoice. If the new details turn out to be right, update your vendor records, then ${again}.`;
  }
  if (l.status === "HELD_DUPLICATE" && l.waiting === "decide") {
    return `Compare it with line ${l.related_line}. Reject it if it is the same one again. Release it if it is separate${l.invoice_no ? ". A released invoice is posted to the books, but never paid here" : ", which posts it to the books"}.`;
  }
  if (l.status !== "CANNOT_VERIFY") return "";
  if (missing.some((m) => /^(cost|time) limit reached/.test(m))) return `This line was not checked. Raise the limit in config.yaml, then ${again}.`;
  if (l.explanation.startsWith("Not looked up")) return "The recorded responses can’t check this payee. A live run can.";
  return l.invoice_no || l.vendor_id
    ? `Settle the point above with the vendor, through a contact you already have. Correct the invoice or your vendor records, then ${again}. This run won’t pay it.`
    : "Find out who was paid, from the receipt or whoever made the payment, and book it in your accounts yourself. This run won’t post it.";
}

function detailHtml(l, running) {
  const cites = (l.citations || []).map((c, i) => `
    <figure class="cite">
      <blockquote>“${esc(c.field_or_passage)}”</blockquote>
      <p>${esc(sourceName(c.source))}${c.field ? `, field <code>${esc(c.field)}</code>` : ""}. Retrieved ${esc(fmtWhen(c.retrieved_at))}${c.record_date ? `; record dated ${esc(fmtDate(c.record_date))}` : ""}.
        <button type="button" class="link" data-evidence="${esc(c.evidence_id)}" data-line="${l.line}" data-cite="${i}">Show the stored response</button></p>
    </figure>`).join("");
  const facts = [];
  if (l.invoice_no) facts.push(["Invoice", l.invoice_no]);
  if (l.vendor_id) facts.push(["Vendor", l.vendor_id]);
  if (l.gstin) facts.push(["GSTIN", l.gstin]);
  // A list of bills often has no account name column: then "Pay to" starts with the account, not with ", account".
  if (l.bank_account) facts.push(["Pay to", [l.bank_account.name, l.bank_account.account && `account ${l.bank_account.account}`,
    l.bank_account.ifsc && `IFSC ${l.bank_account.ifsc}`].filter(Boolean).join(", ")]);
  if (l.sender_email) facts.push(["Sent from", l.sender_email]);
  if (l.account) facts.push(["Account", l.account]);
  // A released duplicate: posted under the line it repeats, not under anything looked up for this line.
  else if (l.posted_to) facts.push(["Posted to", [l.posted_to.payee, l.posted_to.account].filter(Boolean).join(", ") +
    (l.related_line ? `: the payee and account of line ${l.related_line}, which this line repeats` : "")]);
  if (l.posted_entry) facts.push(["Journal entry", l.posted_entry]);
  else if (l.posted_in) facts.push(["Journal entry", `${l.posted_in.entry_id}, made by ${otherRun(l.posted_in)}. It is the same line of the same file, so this run doesn’t post it again.`]);
  // What the hold means for this line: only a line it holds (outcome "held") waits for a person to clear it. A paid
  // line was paid before the hold, and a rejected payment is not paid whatever happens to the hold.
  if (l.vendor_hold) facts.push(["Vendor on hold", l.outcome !== "held" ? l.vendor_hold
    : l.payment ? `${l.vendor_hold} No new payment is sent until a person clears the hold. This payment was started before the hold, so the order may already be with the provider; it is looked up there, never sent again.`
    : `${l.vendor_hold} No payment is sent until a person clears the hold.`]);
  for (const a of l.approvals || []) facts.push([a.decision === "APPROVE" ? "Approved" : "Rejected", `${a.action === "PAY" ? "payment" : "release"} by ${a.approver}, ${fmtWhen(a.decided_at)}${a.reason ? `: ${a.reason}` : ""}${a.run_id ? `${/[.!?]$/.test(a.reason || "") ? "" : "."} That was in another run of the same file, and it holds here too. To pay this invoice, correct it and upload the new file.` : ""}`]);
  // A release that is approved (nothing left to decide, none rejected) yet not ready to post, once checking is over:
  // settling posts a release against the line it duplicates, and that line was not verified.
  const release = (l.approvals || []).filter((a) => a.action === "RELEASE_HOLD");
  if (!running && l.status === "HELD_DUPLICATE" && !l.posted_entry && !l.posted_in && !l.waiting && release.some((a) => a.decision === "APPROVE") &&
      !release.some((a) => a.decision === "REJECT"))
    facts.push(["Not posted", `Line ${l.related_line}, which this line repeats, has not been verified. A release is posted only under the payee and account of a verified line.`]);
  if (l.payment && l.payment.problem) facts.push(["Payment problem", l.payment.problem.text]);
  if (l.payment) facts.push(["Payment", `${l.payment.status === "CREATED" ? "order placed" : l.payment.status.toLowerCase()} with ${l.payment.provider === "fake" ? "the simulated provider" : l.payment.provider}, order ${l.payment.provider_id || "pending"}, receipt ${l.payment.receipt}`]);
  else if (l.paid_in) facts.push(["Payment", paidInText(l.paid_in)]);
  return `
    <div class="detail-grid">
      <div>
        ${comparisonHtml(l.comparison)}
        <p class="why">${esc(l.explanation || "Not decided yet.")}</p>
        ${l.missing && l.missing.length ? `<h3>What’s missing</h3><ul class="missing">${l.missing.map((m) => `<li>${esc(m)}</li>`).join("")}</ul>` : ""}
        ${nextStep(l, running) ? `<h3>What to do next</h3><p class="next">${esc(nextStep(l, running))}</p>` : ""}
        ${cites ? `<h3>Evidence</h3>${cites}` : ""}
      </div>
      <dl class="facts">${facts.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>
    </div>`;
}

/* The run that paid or posted a line before this one, named only when this browser may open it (the server leaves run_id
   empty otherwise). */
const otherRun = (o) => (o.run_id ? `run “${o.label || o.run_id}”${o.created_at ? `, started ${fmtWhen(o.created_at)}` : ""}` : "another run");

/* An invoice another run paid or started paying, from the same file or another one. */
function paidInText(o) {
  const run = otherRun(o);
  const by = o.provider === "fake" ? "the simulated provider" : o.provider === "razorpay" ? "Razorpay in test mode" : o.provider;
  const what = o.status === "CREATED"
    ? `Paid by ${run}, with ${by}: order ${o.provider_id || "pending"}, receipt ${o.receipt}.`
    : `Payment started by ${run}, with ${by}, and not confirmed yet (receipt ${o.receipt}). Resuming that run's payment finishes it, asking the provider first.`;
  return `${what} It is the same invoice (vendor and invoice number), and an invoice is paid at most once, so this run never pays it and asks no one to approve it.`;
}

const times = (n) => (n === 1 ? "once" : n === 2 ? "twice" : `${n} times`);

/* Approved but not yet settled: invoices to pay and released duplicates to post, exactly the ones "Pay approved
   invoices" (and a resumed payment worker) would pay or post, as the server works them out. An approved payment that
   someone else rejected, a held vendor's invoice (nothing new is sent for it), or the release of a line that duplicates
   one that was not verified is never paid or posted, so it is not offered. */
function readyToSettle(data) {
  return data.lines.filter((l) => l.waiting === "pay" || l.waiting === "post");
}

/* Something happened twice. Orders are counted at the provider after paying, so this catches a real double payment. */
function problemHtml(data) {
  const t = data.totals;
  if (!t || data.worker.running) return "";
  // Counting comes last in a payment run, so a crash can cut it off. "Pay approved invoices" does it too when shown.
  const uncounted = !t.payments_not_counted ? "" : `<div class="worker"><p>${plural(t.payments_not_counted, "payment has", "payments have")} not been checked for a second order at the provider yet.</p>
    ${readyToSettle(data).length || (data.recovery || {}).can_resume ? "" : `<button class="primary" data-act="settle">Check payments</button>`}</div>`;
  if (!(t.posted_twice || t.paid_twice)) return uncounted;
  const twice = data.lines.filter((l) => l.payment && l.payment.orders > 1);
  const out = [];
  if (twice.length) out.push(`The provider has more than one order for ${twice.map((l) => `line ${l.line} (${l.payment.orders} orders, receipt ${esc(l.payment.receipt)})`).join(", ")}. Check with the provider before anything else is paid.`);
  if (t.posted_twice) out.push(`${plural(t.posted_twice, "line was", "lines were")} posted to the books twice.`);
  return `<div class="worker is-crashed" role="alert"><p><b>Problem found.</b> ${out.join(" ")}</p></div>${uncounted}`;
}

/* After a crash: what the resumed worker had to redo. While it is still running, only say what it has redone so
   far; "nothing was cut off" can only be known once it has finished. */
function recoveryText(m, t, running) {
  const redone = t ? t.steps_redone_after_crash : 0;
  const adopted = t ? t.orders_adopted_after_crash : 0;
  let out = `Crashed ${times(m.kills)}${m.resumes ? " and resumed" : ""}. `;
  if (redone) out += `${plural(redone, "step was", "steps were")} cut off and redone from saved state. `;
  else if (!running) out += "No step was cut off mid-way, so no step had to be redone. ";
  if (adopted) out += `${plural(adopted, "payment order", "payment orders")} placed just before a crash ${adopted === 1 ? "was" : "were"} found at the provider and adopted, not placed again. `;
  // A problem has its own message (problemHtml), with or without a crash.
  if (t && !running && !t.posted_twice && !t.paid_twice) {
    out += t.payments_not_counted ? "No duplicate postings detected." : "No duplicate postings or payments detected.";
  }
  return out;
}

/* Payments the provider refused or never confirmed, that a payment run would try again. */
const paymentProblems = (data) => data.lines.filter((l) => l.payment && l.payment.problem
  && ((data.recovery || {}).payments_in_flight || []).includes(l.line));

/* Stopped and not resumed yet: what the crash cut off, which is what resuming will redo. */
function cutOffText(data) {
  const rec = data.recovery || {};
  const steps = rec.cut_off_steps || [], problems = paymentProblems(data);
  const pays = (rec.payments_in_flight || []).filter((no) => !problems.some((l) => l.line === no));
  let out = "";
  if (steps.length) {
    const which = steps.map((s) => `“${esc(stepName(s.step))}” on line ${s.line}`).join(", ");
    out += `Resume to repeat ${which}. Completed steps stay saved. `;
  } else if (data.status === "RUNNING") {
    out += "Resume to continue from the next step. ";
  }
  if (pays.length) {
    out += pays.length === 1
      ? `The payment for line ${pays[0]} was cut off after it was started and before the provider’s answer was recorded. Resuming asks the provider about it first and records the order if one was already placed, so it is not paid twice. `
      : `The payments for lines ${pays.join(", ")} were cut off after they were started and before the provider’s answers were recorded. Resuming asks the provider about each first and records the order if one was already placed, so none is paid twice. `;
  }
  for (const l of problems.slice(0, 3)) {
    const why = esc(l.payment.problem.text.replace(/\.$/, ""));
    out += l.payment.problem.refused ? `The provider refused the payment for line ${l.line}: ${why}. No order was placed. `
      : `The payment for line ${l.line} isn’t confirmed: ${why}. `;
  }
  if (problems.length > 3) out += `${plural(problems.length - 3, "more payment has", "more payments have")} a problem; open each line to see it. `;
  if (problems.length) out += "Trying again asks the provider first, so nothing is paid twice. ";
  if (pays.length || problems.length) {
    const others = readyToSettle(data).length;
    if (others) out += `It also settles the ${plural(others, "other approved item", "other approved items")} waiting below, as “Pay approved invoices” would. `;
  }
  return out;
}

function workerHtml(data) {
  const w = data.worker, m = data.meta, t = data.totals, rec = data.recovery || {};
  // A worker that exited with an error (not one you crashed) leaves its log on the page.
  const failed = w.exit_code && w.exit_code !== 0 && w.exit_code !== 6 && !m.killed_last;  // 6: payment problems, which the page names
  if (w.running) {
    const doing = w.kind === "settle" ? "Settling approved items." : "Checking lines.";
    // Started from a terminal, or by a console that was itself killed. This console can see it, but not stop it.
    if (w.ours === false) {
      return `<div class="worker is-running"><p><span class="pulse" aria-hidden="true"></span><b>${doing}</b> This worker was started outside this console, from a terminal or before the console restarted. No second one can start meanwhile. If a terminal is waiting for an answer, answer it there.</p></div>`;
    }
    return `<div class="worker is-running"><p><span class="pulse" aria-hidden="true"></span><b>${doing}</b> ${m.kills ? recoveryText(m, t, true) : "Crash the worker to test recovery from the last saved step."}</p>
      <button class="danger" data-act="kill">Crash the worker</button></div>`;
  }
  if (rec.can_resume) {
    // A crash while paying leaves the run itself finished; what is left is a payment that was started and never
    // recorded. The resume button then restarts the payment worker, which asks the provider before paying.
    const paying = data.status !== "RUNNING" && data.status !== "STARTING" && (rec.payments_in_flight || []).length > 0;
    const why = m.killed_last ? ` after ${plural(m.kills, "crash", "crashes")}` : "";
    const problem = paying && !why && paymentProblems(data).length === rec.payments_in_flight.length;
    return `<div class="worker is-crashed"><p><b>${problem ? "Not everything was paid" : paying ? "Payment interrupted" : "Worker stopped"}${why}.</b> ${cutOffText(data)}</p>
      <button class="primary" data-act="resume" data-paying="${paying ? "1" : ""}">${problem ? "Try again" : paying ? "Resume paying" : "Resume run"}</button>
      ${failed && data.log ? `<pre class="json">${esc(data.log)}</pre>` : ""}</div>`;
  }
  const recovery = m.kills ? " " + recoveryText(m, t, false) : "";
  return `<div class="worker ${m.kills ? "recovered" : ""}">${icon(m.kills ? "restart" : "clock")}<p>${data.status === "LIMIT_REACHED" ? "Stopped at a cost or time limit; the remaining lines were left unverified." : `Finished in ${durationText(t.elapsed_seconds)}.`}${recovery}</p>
    ${failed ? `<pre class="json">${esc(data.log)}</pre>` : ""}</div>`;
}

/* Recorded and fixture runs check a batch in a few hundredths of a second, which one decimal place showed as "0.0 s". */
const durationText = (s) => (s < 0.1 ? "under 0.1 s" : `${s.toFixed(1)} s`);

/* The counts at the top of a run's page: where its lines ended up (data.outcomes, counted by the same server function
   as the list of runs), so they agree with the list and with each line's stamp. They used to count the verdicts from
   checking, so a run read "1 verified" next to a line stamped "Rejected", and an invoice stayed "verified" once paid.
   Only outcomes some line has are shown, in the list's order and words. */
function tallyHtml(data) {
  const o = data.outcomes || {}, t = data.totals;
  return `<div class="tally">
    <strong>${plural(data.lines.length, "line", "lines")}</strong>
    <div class="breakdown" role="group" aria-label="Filter lines by outcome">
      ${OUTCOME_WORDS.filter(([k]) => o[k]).map(([k, one, many]) =>
        `<button type="button" data-outcome="${k}" class="result ${tone(k)}" aria-pressed="${state.outcome === k}"
          title="Filter by outcome">${plural(o[k], one, many)}</button>`).join("")}
    </div>
    <span>${t.posted} posted</span>
    <span>Run cost ${money(t.total_cost_inr)}${t.replay ? " (replay)" : ""}</span>
  </div>`;
}

/* Keep keyboard focus and an approver’s draft reason through worker refreshes. */
function preserveFocus() {
  const active = document.activeElement;
  if (!main.contains(active) || active === main) return () => {};
  const key = (el) => [el.tagName, el.id, el.className, ...Object.values(el.dataset)].join("|");
  const before = key(active);
  const selection = active.tagName === "INPUT" ? [active.selectionStart, active.selectionEnd] : null;
  return () => {
    const next = [...main.querySelectorAll("input, button, summary, a")].find((el) => key(el) === before);
    if (!next) return;
    next.focus({ preventScroll: true });
    if (selection) next.setSelectionRange(...selection);
  };
}

function renderRun(data) {
  const m = data.meta, t = data.totals, ue = data.unit_economics;
  const restore = preserveFocus();
  const title = sampleTitle(m.label);
  document.title = `${title} | SettleBot`;
  const modeAbout = sourceHint(m.mode);
  const lines = data.lines;
  if (!data.outcomes[state.outcome]) state.outcome = "";
  const approvedUnpaid = readyToSettle(data);
  const hasPayment = approvedUnpaid.some((l) => l.waiting === "pay");
  const hasRelease = approvedUnpaid.some((l) => l.waiting === "post");
  const settleLabel = hasPayment ? (hasRelease ? "Pay invoices and post releases" : "Pay approved invoices") : "Post released lines";
  const finished = !data.worker.running && (data.status === "DONE" || data.status === "LIMIT_REACHED");
  const lineFor = (no) => lines.find((l) => l.line === no);

  main.innerHTML = `
    <div class="crumb"><a class="back" href="#/">${icon("back")}All runs</a>
      <span>Run ${esc(m.run_id)}${m.started_by ? `, started by ${esc(m.started_by)}` : ""}</span>
      ${apiRoot && finished && lines.length ? `<a class="report" href="${apiRoot}/api/runs/${encodeURIComponent(m.run_id)}/export" download>Export CSV</a>` : ""}</div>
    <div class="run-head">
      <h1>${esc(title)}</h1>
      ${data.pending.length || approvedUnpaid.length ? `<button type="button" id="review">Waiting for you (${data.pending.length + approvedUnpaid.length}) ${icon("down")}</button>` : ""}
    </div>
    <p class="mode"><strong>${esc(MODE_NAMES[m.mode])}</strong> · ${esc(modeAbout)}${m.slow ? (finished ? " Ran in slow motion." : " Slow motion is on.") : ""}</p>
    ${m.source ? `<p class="mode">Read from ${esc(m.source.file)}${m.source.sheet && m.source.sheet !== m.source.file ? `, sheet “${esc(m.source.sheet)}”` : ""}${m.source.header_row ? `, column names on row ${m.source.header_row}` : ""}.
      ${m.source.money_in_left_out ? `${plural(m.source.money_in_left_out, "incoming payment was", "incoming payments were")} left out. ` : ""}The uploaded file itself was not kept.</p>` : ""}
    ${guest ? `<p class="mode">Only this browser can open this one-hour demo.</p>` : m.private ? `<p class="mode">Only this browser can open this run. It will be deleted at ${esc(new Date(m.deleted_after_ts * 1000).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" }))}.</p>` : ""}
    <section class="run-panel panel" aria-label="Run results">
    ${t ? tallyHtml(data) : ""}
    ${problemHtml(data)}${workerHtml(data)}
    <div id="filtered" hidden><span id="filter-count"></span>
      <button type="button" class="link" data-outcome="">Show all lines</button>
    </div>
    <table class="ledger lines">
      <caption class="small muted">Open a description to see the reason and its sources.${lines.some((l) => l.steps.some((s) => s.attempts > 1)) ? " An outlined check marks a step retried after the crash." : ""}
        <span class="run-links"><button type="button" class="link" data-act="excel">Download all lines for Excel</button>
        <button type="button" class="link" data-act="tally">Send to Tally</button></span></caption>
      <thead><tr><th scope="col">Line</th><th scope="col" class="col-date">Date</th><th scope="col">Description</th>
        <th scope="col" class="num">Amount</th><th scope="col" class="col-steps">Checks</th><th scope="col">Verdict</th><th scope="col">Payee</th></tr></thead>
      <tbody>${lines.map((l) => {
        const open = state.expanded.has(l.line);
        return `
        <tr class="row" data-result="${esc(l.outcome)}">
          <td class="line-no">${l.line}</td>
          <td class="col-date">${esc(fmtDate(l.date))}</td>
          <td class="desc"><button class="open" data-line="${l.line}" aria-expanded="${open}" aria-controls="d${l.line}">${icon("next")}<span>${esc(l.description || `Line ${l.line}`)}</span></button>
            ${l.invoice_no ? `<small>Invoice ${esc(l.invoice_no)}${l.vendor_id ? `, vendor ${esc(l.vendor_id)}` : ""}</small>` : `<small>Bank line</small>`}</td>
          <td class="num">${money(l.amount_inr)}</td>
          <td class="col-steps">${stepsHtml(l)}</td>
          <td class="col-verdict">${stampHtml(l, data)}</td>
          <td class="col-payee">${payeeHtml(l)}</td>
        </tr>
        <tr class="detail" id="d${l.line}" ${open ? "" : "hidden"}><td colspan="7">${detailHtml(l, data.worker.running)}</td></tr>`;
      }).join("")}</tbody>
    </table>
    </section>

    ${data.pending.length || approvedUnpaid.length ? `
      <section class="review panel" aria-labelledby="review-title">
        <div class="section-head">
          <h2 id="review-title" tabindex="-1">Waiting for you</h2>
          ${data.pending.length ? '<div id="signer"></div>' : ""}
        </div>
      ${team ? `<p class="hint">${["owner","reviewer"].includes(member.role) ? "Your signed-in identity is recorded with each decision." : "A reviewer or owner can make decisions."}</p>` :
        state.info.demo && data.pending.length ? `<p class="hint">Use a fictional name. ${guest || m.private ? "This run is private to your browser." : "Other visitors can see decisions on this sample."}</p>` : ""}
      ${data.pending.length ? `<ul class="queue">${data.pending.map((p) => {
        const l = lineFor(p.line);
        const yes = p.have.filter((h) => h.decision === "APPROVE").map((h) => h.approver);
        // Settling posts a release under the payee and account of the line it repeats, and only when that line was
        // verified. The server works out which (posts_to); say it before anyone approves.
        const t = p.posts_to;
        const to = t ? ` to ${[t.account, t.payee && `payee ${t.payee}`].filter(Boolean).join(", ")}` : "";
        const what = p.action === "PAY" ? `Pay ${money(p.amount_inr)} to ${l.payee || l.description}`
          : t ? `Possible duplicate of line ${l.related_line}. Releasing it posts ${money(p.amount_inr)}${to}`
          : `Possible duplicate of line ${l.related_line} (${money(p.amount_inr)}). Releasing it cannot post a journal entry until that line is verified`;
        return `<li>
          <div><p><b>Line ${p.line}.</b> ${esc(what)}.</p>
            <p class="small muted">Needs ${plural(p.need, "approval", "different approvers")}${yes.length ? `; approved so far by ${esc(yes.join(", "))}` : ""}.</p>
            ${p.tds ? `<p class="small tds"><b>${esc(p.tds.head)}</b> ${esc(p.tds.why)}</p>` : ""}</div>
          <div class="actions">
            <input aria-label="Reason for line ${p.line} (optional)" placeholder="Reason (optional)" data-reason="${p.line}-${p.action}" maxlength="300" value="${esc(state.reasons.get(`${p.line}-${p.action}`))}">
            <button class="approve" data-act="decide" data-line="${p.line}" data-action="${p.action}" data-approve="1">${p.action === "PAY" ? "Approve payment" : "Release hold"}</button>
            <button data-act="decide" data-line="${p.line}" data-action="${p.action}" data-approve="0">Reject</button>
          </div></li>`;
      }).join("")}</ul>` : ""}
      ${approvedUnpaid.length ? `<p>${plural(approvedUnpaid.length, "approved item is", "approved items are")} ready.
        ${hasRelease ? "Released duplicates are posted to the ledger only." : ""}
        ${hasPayment ? `Payments go to ${m.pay_provider === "fake" ? "a simulated provider. No money moves." : "Razorpay in test mode."}` : ""}</p>
        <button class="primary" data-act="settle" ${finished ? "" : "disabled"}>${settleLabel}</button>` : ""}</section>` : ""}

    <details class="costs" id="costs">
      <summary>What this run cost</summary>
      ${ue ? `<dl class="economics">
        <div><dt>Spent on this run</dt><dd>${money(ue.measured_cost_inr)}</dd></div>
        ${ue.replay ? `<div><dt>Same calls live, estimated</dt><dd>${money(ue.live_cost_estimate_inr)}</dd></div>` : ""}
        <div><dt>Our price per finished line</dt><dd>${money(ue.price_inr_per_line)}</dd></div>
        <div><dt>Charged for this run</dt><dd>${money(ue.revenue_inr)}</dd></div>
        <div><dt>Outsourced AP, per invoice</dt><dd>${ue.benchmark_inr_per_line ? money(ue.benchmark_inr_per_line) : "–"}</dd></div>
        <div><dt>Margin${ue.replay ? " at live cost" : ""}</dt><dd>${ue.margin_pct == null ? "–" : ue.margin_pct + "%"}</dd></div>
      </dl>
      <p class="small muted">Each verified bank line is charged once per run when posted. An invoice is charged when paid. So far, ${ue.finished_lines} of ${ue.lines} lines qualify${ue.not_charged_yet ? `, and ${plural(ue.not_charged_yet, "line isn’t", "lines aren’t")} finished yet` : ""}.${ue.paid_in_other_runs ? ` ${plural(ue.paid_in_other_runs, "line was", "lines were")} already paid or posted by another run, so not charged here.` : ""}${testChargesText(ue)} Benchmark: <a href="${esc(ue.benchmark_source_url)}">Pazy’s guide to AP outsourcing in India</a>, low end of ₹50–80 per invoice.</p>` : ""}
      <div id="calls"><p class="muted small">Open this section to load every call this run made.</p></div>
    </details>`;

  if (member && member.role !== "owner") {
    main.querySelectorAll("[data-act=kill],[data-act=resume]").forEach(b => b.remove());
  }
  if (member && !["owner","reviewer"].includes(member.role)) {
    main.querySelectorAll("[data-act=decide],[data-act=settle],[data-reason],#signer").forEach(b => b.remove());
  }
  if ($("#signer")) {
    $("#signer").append(identity);
    identity.hidden = false;
  }
  $("#review")?.addEventListener("click", () => {
    $("#review-title").focus({ preventScroll: true });
    $(".review").scrollIntoView({ block: "start" });
  });
  if (state.outcome) filterLines(state.outcome);
  restore();
  if (state.focusAfter) {
    $(state.focusAfter)?.focus({ preventScroll: true });
    state.focusAfter = null;
  }
  const costs = $("#costs");
  if (state.costsOpen) costs.open = true;
  costs.addEventListener("toggle", () => { if (!costs.isConnected) return; state.costsOpen = costs.open; if (costs.open) loadCalls(); });
}

/* Which of the charges above are test charges, in words that agree with the count: "That charge is a test charge"
   for one, not "All of them are". */
function testChargesText(ue) {
  const n = ue.test_charges, of = ue.finished_lines;
  if (!n) return "";
  const why = "from recorded or fixture data or a simulated payment";
  if (n >= of) return n === 1 ? ` That charge is a test charge, ${why}, and is never invoiced.`
    : ` ${n === 2 ? "Both" : `All ${n}`} charges are test charges, ${why}, and are never invoiced.`;
  return n === 1 ? ` 1 of the ${of} charges is a test charge, ${why}, and is never invoiced.`
    : ` ${n} of the ${of} charges are test charges, ${why}, and are never invoiced.`;
}

async function loadCalls() {
  const box = $("#calls");
  if (!box) return;
  try {
    const rows = await api(`/api/runs/${state.runId}/ledger`);
    box.innerHTML = rows.length ? `<div class="scroll"><table class="calls">
      <thead><tr><th scope="col">Line</th><th scope="col">Step</th><th scope="col">Provider</th><th scope="col">Call</th>
        <th scope="col" class="num">Units</th><th scope="col" class="num">Cost</th><th scope="col">Result</th></tr></thead>
      <tbody>${rows.map((r) => `<tr><td>${r.line ?? "–"}</td><td>${esc(r.step ? stepName(r.step) : "")}${r.attempt > 1 ? ` (try ${r.attempt})` : ""}</td>
        <td>${esc(providerName(r.provider, r.step))}</td><td>${esc(callName(r.op))}</td>
        <td class="num">${esc(unitsText(r.units, r.unit_type))}</td><td class="num">${money(r.cost_inr)}</td>
        <td>${r.cache_hit ? "reused, not paid again" : r.ok ? "ok" : esc(r.detail || "failed")}</td></tr>`).join("")}</tbody></table></div>`
      : `<p class="muted small">No calls yet.</p>`;
  } catch (x) {
    box.innerHTML = `<p class="small">${esc(x.message)}</p>`;
  }
}

/* ---- stored response viewer: highlights the cited field and passage ---- */
const norm = (s) => String(s).replace(/\s+/g, " ").trim().toLowerCase();
function jsonHtml(value, field, passage) {
  let found = 0;
  const mark = (str, path) => {
    const quoted = JSON.stringify(str);
    const hit = (!field || path === field) && passage && norm(passage) && norm(str).includes(norm(passage));
    if (!hit) return esc(quoted);
    found += 1;
    return `<mark${found === 1 ? ' id="hit"' : ""}>${esc(quoted)}</mark>`;
  };
  const walk = (v, path, ind) => {
    const pad = "  ".repeat(ind);
    if (Array.isArray(v)) {
      if (!v.length) return "[]";
      return "[\n" + v.map((x, i) => pad + "  " + walk(x, `${path}[${i}]`, ind + 1)).join(",\n") + "\n" + pad + "]";
    }
    if (v && typeof v === "object") {
      const keys = Object.keys(v);
      if (!keys.length) return "{}";
      return "{\n" + keys.map((k) => `${pad}  <span class="json-key">${esc(JSON.stringify(k))}</span>: ${walk(v[k], path ? `${path}.${k}` : k, ind + 1)}`).join(",\n") + "\n" + pad + "}";
    }
    if (typeof v === "string") return mark(v, path);
    return esc(JSON.stringify(v));
  };
  const html = walk(value, "", 0);
  return { html, found };
}

async function showEvidence(btn) {
  const dlg = $("#evidence");
  const box = $("#evidence-body");
  const seq = ++state.evidenceSeq;
  const line = state.run?.lines.find((l) => String(l.line) === btn.dataset.line);
  const cite = line?.citations[Number(btn.dataset.cite)];
  if (!cite) return;
  dlg.addEventListener("close", () => {
    if (seq !== state.evidenceSeq || btn.isConnected) return;
    const original = [...main.querySelectorAll("button[data-evidence]")].find((el) =>
      ["evidence", "line", "cite"].every((k) => el.dataset[k] === btn.dataset[k]));
    original?.focus({ preventScroll: true });
  }, { once: true });
  box.innerHTML = `<p class="muted">Loading…</p>`;
  dlg.showModal();
  try {
    const ev = await api(`/api/runs/${state.runId}/evidence/${btn.dataset.evidence}`);
    if (seq !== state.evidenceSeq || !dlg.open) return;
    let parsed;
    try { parsed = JSON.parse(ev.body); } catch { parsed = ev.body; }
    const { html, found } = jsonHtml(parsed, cite.field, cite.field_or_passage);
    const inField = cite.field ? `the field <code>${esc(cite.field)}</code>` : "this response";
    box.innerHTML = `
      <p class="small muted">${esc(sourceName(ev.source))} · ${esc(fmtWhen(ev.retrieved_at))} · SHA-256 <code>${esc(ev.body_sha256.slice(0, 16))}…</code></p>
      <p class="${found ? "found" : "warn"}">${found ? `${icon("shield")}<span>Quote matched in ${inField}.</span>` : "Couldn’t locate the quoted text in the cited field. Review the stored response below."}</p>
      <pre class="json" tabindex="0">${html}</pre>`;
    const hit = $("#hit", box);
    if (hit) hit.scrollIntoView({ block: "center" });
  } catch (x) {
    if (seq === state.evidenceSeq) box.innerHTML = `<p>${esc(x.message)}</p>`;
  }
}

function filterLines(outcome) {
  state.outcome = outcome;
  let shown = 0;
  for (const row of main.querySelectorAll(".lines .row")) {
    const visible = !outcome || row.dataset.result === outcome;
    row.hidden = !visible;
    const expanded = $(".open", row).getAttribute("aria-expanded") === "true";
    row.nextElementSibling.hidden = !visible || !expanded;
    if (visible) shown++;
  }
  for (const btn of main.querySelectorAll(".breakdown button")) {
    btn.setAttribute("aria-pressed", String(btn.dataset.outcome === outcome));
  }
  $("#filtered").hidden = !outcome;
  $("#filter-count").textContent = outcome ? `Showing ${plural(shown, "matching line", "matching lines")}` : "";
}

/* ---- clicks on the run page ---- */
main.addEventListener("input", (e) => {
  if (e.target.dataset.reason) state.reasons.set(e.target.dataset.reason, e.target.value);
});
main.addEventListener("click", async (e) => {
  const filter = e.target.closest("[data-outcome]");
  if (filter) {
    const pressed = $(".breakdown [aria-pressed=true]");
    filterLines(filter.dataset.outcome === state.outcome ? "" : filter.dataset.outcome);
    announce(state.outcome ? $("#filter-count").textContent : "Showing all lines.");
    if (!filter.dataset.outcome) pressed?.focus();
    return;
  }
  const open = e.target.closest("button.open") || e.target.closest(".lines tr.row")?.querySelector("button.open");
  if (open) {
    const no = Number(open.dataset.line);
    const row = $(`#d${no}`);
    const now = !state.expanded.has(no);
    if (now) state.expanded.add(no); else state.expanded.delete(no);
    row.hidden = !now;
    open.setAttribute("aria-expanded", String(now));
    return;
  }
  const ev = e.target.closest("button[data-evidence]");
  if (ev) { showEvidence(ev); return; }
  const clear = e.target.closest("button[data-clear]");
  if (clear) { clearHold(clear); return; }
  const btn = e.target.closest("button[data-act]");
  if (!btn || state.busy) return;
  const runId = state.runId;
  state.busy = true;
  btn.disabled = true;
  try {
    if (btn.dataset.act === "kill") {
      const r = await api(`/api/runs/${runId}/kill`, { method: "POST" });
      announce(`Worker stopped after ${plural(r.kills, "crash", "crashes")}. Resume to continue.`);
    } else if (btn.dataset.act === "resume") {
      await api(`/api/runs/${runId}/resume`, { method: "POST" });
      announce(btn.dataset.paying === "1" ? "Paying resumed. The provider is asked first." : "Run resumed.");
    } else if (btn.dataset.act === "settle") {
      await api(`/api/runs/${runId}/settle`, { method: "POST" });
      announce("Settling approved items.");
    } else if (btn.dataset.act === "excel") {
      await download(`/api/runs/${runId}/results.xlsx`, `settlebot-${runId}.xlsx`);
      toast("Results saved as an Excel file.");
    } else if (btn.dataset.act === "tally") {
      await showTally(runId);  // tally.js
    } else if (btn.dataset.act === "decide") {
      const name = approverName();
      if (!name) return;
      const approve = btn.dataset.approve === "1";
      const reasonEl = main.querySelector(`[data-reason="${btn.dataset.line}-${btn.dataset.action}"]`);
      const r = await api(`/api/runs/${runId}/decisions`, { method: "POST", body: JSON.stringify({
        line: Number(btn.dataset.line), action: btn.dataset.action, approve, approver: team ? "" : name,
        reason: reasonEl ? reasonEl.value : null }) });
      const paying = btn.dataset.action === "PAY";
      toast(!approve ? (paying ? "Payment rejected." : "Release rejected. The duplicate stays on hold.")
        : r.state === "APPROVED" ? (paying ? "Payment approved." : "Release approved.")
        : `Your approval is saved. Needs ${plural(r.need - r.approvals, "more approval", "more approvals")}.`);
    }
    if (runId !== state.runId) return;
    if (btn.dataset.act === "kill") state.focusAfter = '[data-act="resume"]';
    stopPolling();
    state.lastJson = "";
    poll();
  } catch (x) {
    toast(x.message, true);
  } finally {
    state.busy = false;
    btn.disabled = false;
  }
});

/* ---- start: once signin.js, which loads after this file, is there too ---- */
document.addEventListener("DOMContentLoaded", async () => {
  try {
    if (team) {
      member = (await (await fetch("/auth/me")).json()).user;
      if (!member) return location.replace("/login");
      approverInput.maxLength = 254;
      approverInput.value = member.email;
      approverInput.readOnly = true;
    }
    if (!apiRoot && !(await loadSession())) return;
    state.info = await api("/api/info");
  } catch (x) {
    if (x.status === 401) return;
    main.innerHTML = `<p>The console could not reach its server: ${esc(x.message)}</p>`;
    return;
  }
  $("#demo-note").hidden = !state.info.demo;
  if (apiRoot) {
    document.body.classList.add("portal");
    $(".wordmark").href = "/";
    const link = $("a.source");
    link.href = "/app";
    link.textContent = team ? "Workspace" : "Sign in";
    link.removeAttribute("aria-label");
    $(".foot").innerHTML = '<span>SettleBot</span><a href="/">Home</a><a href="/docs">User guide</a>'
      + (team ? "" : '<a href="/demo/challenge">Catch the wrong payment</a>');
    $("#demo-label").textContent = team ? "Team checks" : "Private demo";
    $(".demo-info").setAttribute("aria-label", $("#demo-label").textContent + " details");
    $("#demo-details").innerHTML = team
      ? `<strong>${esc(member.name)}</strong><p>${esc(member.email)} · ${esc(member.role)}</p><p>Team members share this workspace. Use only test data. Lookups use recordings or fixtures and payments are simulated.</p>`
      : "<strong>Private demo</strong><p>Only this browser can access these sample runs. They expire after one hour. Use fictional data. No money moves.</p>";
  }
  if (state.info.demo) approverInput.placeholder = "Fictional name";
  route();
});
