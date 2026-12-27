"use strict";
/* Checks: compare your own files before paying (settlebot/checks). One page draws every check from the same result: a
   headline, where the money ended up, the lines, and the rules used. Loaded before app.js, which calls showChecks; it uses
   app.js's helpers once a page is drawn. In a function of its own, so no name here can clash with one there. */
const showChecks = (() => {

const checks = { list: null, seq: 0, data: null, group: "", open: new Set(), limit: 0, sent: null };
const PAGE = 200;   // lines drawn at once; they come sorted with what needs attention first
const CHECK_ICONS = {
  truck: "M2 6h12v10H2Zm12 4h4l4 3v3h-8M7 19a2 2 0 1 0 0-4 2 2 0 0 0 0 4Zm10 0a2 2 0 1 0 0-4 2 2 0 0 0 0 4Z",
  percent: "M19 5 5 19M8 8.5a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0Zm11 7a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0Z",
  receipt: "M5 3h14v18l-3.5-2-3.5 2-3.5-2L5 21Zm3 5h8m-8 4h5",
  calendar: "M4 5h16v16H4Zm0 5h16M8 3v4m8-4v4",
  scales: "M12 4v16m-5 0h10M5 7h14M5 7l-3 7h6Zm14 0-3 7h6Z",
};

/* Returns true when the address is one of its pages, and then draws it. */
function show(hash) {
  const m = hash.match(/^#\/checks(?:\/([\w-]+))?$/);
  checks.seq++;            // an answer still on its way belongs to the page just left
  for (const a of document.querySelectorAll(".sections a")) {
    if ((a.getAttribute("href") === "#/checks") === Boolean(m)) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  if (!m) return false;
  state.runId = null;      // a run page still waiting for an answer must not draw over this one
  state.pollSeq++;
  loadChecks(m[1]);
  return true;
}

async function loadChecks(id) {
  const seq = ++checks.seq;
  Object.assign(ICONS, CHECK_ICONS);
  main.innerHTML = `<p class="muted">Loading…</p>`;
  try {
    checks.list ??= await api("/api/checks");
  } catch (x) {
    if (seq === checks.seq) main.innerHTML = `<p>${esc(x.message)}</p>`;
    return;
  }
  if (seq !== checks.seq) return;
  const check = checks.list.find((c) => c.id === id);
  if (check) { showCheck(check); return; }
  document.title = "Checks | SettleBot";
  main.innerHTML = `
    <h1>Checks</h1>
    <p class="intro">Compare your papers before you pay. A check never approves, posts or pays anything, and your files are not kept.</p>
    <ul class="check-list">${checks.list.map((c) => `
      <li class="panel"><span class="batch-icon">${icon(c.icon)}</span>
        <div><a href="#/checks/${esc(c.id)}">${esc(c.title)}</a><p>${esc(c.about)}</p></div>${icon("next")}</li>`).join("")}</ul>`;
}

function showCheck(check) {
  document.title = `${check.title} | SettleBot`;
  Object.assign(checks, { data: null, group: "", open: new Set(), sent: null, check });
  main.innerHTML = `
    <div class="crumb"><a class="back" href="#/checks">${icon("back")}All checks</a></div>
    <h1>${esc(check.title)}</h1>
    <p class="intro">${esc(check.about)}</p>
    <form id="check-form" class="check-form" novalidate>
      <fieldset><legend class="sr-only">Which files</legend>
        <div class="batches">
          <label class="batch"><input type="radio" name="files" value="sample" checked>${icon("file")}<span>Sample files</span></label>
          <label class="batch"><input type="radio" name="files" value="own">${icon("upload")}<span>Your files</span></label>
        </div></fieldset>
      <p class="hint" id="sample-hint">Everything in the samples is invented. Open them:
        ${check.files.map((f) => `<a href="${apiRoot}/api/checks/${esc(check.id)}/samples/${esc(f.key)}" download>${esc(f.label)}</a>`).join(", ")}.</p>
      <div id="own" class="panel" hidden>
        ${state.info.demo ? `<p class="privacy">This is a public demo. Use made-up details only.</p>` : ""}
        <p class="hint">Excel, CSV or text, up to ${check.max_mb} MB in all. Files are read in memory and dropped as soon as the result is ready.</p>
        <div class="own-files">${check.files.map((f) => `
          <label class="field" for="f-${esc(f.key)}"><span>${esc(f.label)}${f.required ? "" : " (optional)"}</span>
            <input type="file" id="f-${esc(f.key)}" data-check-file="${esc(f.key)}" accept=".xlsx,.xlsm,.xls,.csv,.tsv,.txt,.json">
            <small>${esc(f.about)}</small></label>`).join("")}
          <label class="field" for="as-of"><span>As of (optional)</span><input type="date" id="as-of"><small>Days are counted up to this date. Today if empty.</small></label>
        </div>
        <button class="primary" type="submit">Check my files</button>
      </div>
      <p class="form-error" id="check-error" role="alert"></p>
    </form>
    <div id="check-result"></div>`;
  const form = $("#check-form");
  form.addEventListener("change", (e) => {
    if (e.target.name !== "files") return;
    const own = e.target.value === "own";
    $("#own").hidden = !own;
    $("#sample-hint").hidden = own;
    $("#check-error").textContent = "";
    $("#check-result").innerHTML = "";
    checks.seq++;
    if (!own) runCheck({ sample: true });
  });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const seq = ++checks.seq;
    const files = {};
    try {
      for (const input of form.querySelectorAll("[data-check-file]")) {
        if (input.files[0]) files[input.dataset.checkFile] = { name: input.files[0].name, data: await base64(input.files[0]) };
      }
    } catch { $("#check-error").textContent = "A file can’t be read. It may have moved or changed. Choose it again."; return; }
    if (seq === checks.seq) runCheck({ files, as_of: $("#as-of").value || null }, true);
  });
  $("#check-result").addEventListener("click", onCheckClick);
  runCheck({ sample: true });
}

function base64(file) {
  return new Promise((done, fail) => {
    const r = new FileReader();
    r.onload = () => done(String(r.result).split(",")[1] || "");
    r.onerror = () => fail(r.error);
    r.readAsDataURL(file);
  });
}

async function runCheck(body, focus) {
  const seq = ++checks.seq, box = $("#check-result");
  $("#check-error").textContent = "";
  box.setAttribute("aria-busy", "true");
  try {
    const data = await api(`/api/checks/${checks.check.id}`, { method: "POST", body: JSON.stringify(body) });
    if (seq !== checks.seq) return;
    Object.assign(checks, { data, group: "", open: new Set(), limit: PAGE, sent: body });
    drawCheck();
    announce(data.headline);
    if (focus) $("#check-headline").focus();
  } catch (x) {
    if (seq !== checks.seq) return;
    box.innerHTML = "";
    $("#check-error").textContent = x.message;
  } finally {
    if (seq === checks.seq) box.removeAttribute("aria-busy");
  }
}

/* ---- drawing ---- */
const CHECK_SYMBOL = { good: "check", bad: "cross", warn: "help", neutral: "clock" };
const amount = (paise) => (paise < 0 ? "-" : "") + money(Math.abs(paise) / 100);
const cellText = (c) => (c.value == null || c.value === "" ? "–" : c.kind === "money" ? amount(c.value)
  : c.kind === "date" ? fmtDate(c.value) : String(c.value));
const cellHtml = (c) => `${esc(cellText(c))}${c.note ? `<small>${esc(c.note)}</small>` : ""}`;
const numeric = (kind) => (kind === "money" || kind === "number" ? "num" : "");

function gridHtml(g, cls = "") {
  return `<div class="scroll"><table class="check-grid ${cls}">${g.title && !cls ? `<caption>${esc(g.title)}</caption>` : ""}
    <thead><tr>${g.columns.map((c) => `<th scope="col" class="${numeric(c.kind)}">${esc(c.label)}</th>`).join("")}</tr></thead>
    <tbody>${g.rows.map((r) => `<tr>${r.map((c, i) => `<td class="${numeric(g.columns[i].kind)} ${c.kind === "text" ? "" : "whole"} ${c.tone ? `tint ${esc(c.tone)}` : ""}">${cellHtml(c)}</td>`).join("")}</tr>`).join("")}</tbody>
  </table></div>${g.note ? `<p class="hint">${esc(g.note)}</p>` : ""}`;
}

function lineHtml(l, i, d) {
  const open = checks.open.has(i), g = d.groups.find((x) => x.key === l.group);
  return `<tr class="check-row" data-check-row="${i}">
      ${l.cells.map((c, n) => `<td class="${numeric(d.columns[n].kind)}" data-label="${esc(d.columns[n].label)}">${n ? cellHtml(c)
    : `<button type="button" class="link expand" aria-expanded="${open}" aria-controls="c${i}">${icon("next")}<span>${esc(cellText(c))}</span></button>${c.note ? `<small>${esc(c.note)}</small>` : ""}`}</td>`).join("")}
      <td class="verdict"><span class="stamp ${g.tone}">${icon(g.icon || CHECK_SYMBOL[g.tone])}${esc(l.stamp)}</span>${l.stamp_note ? `<small>${esc(l.stamp_note)}</small>` : ""}</td>
    </tr>
    <tr class="detail" id="c${i}" ${open ? "" : "hidden"}><td colspan="${l.cells.length + 1}"><div class="detail-grid">
      <div>${l.why.map((w) => `<p>${esc(w)}</p>`).join("")}
        ${l.compare ? gridHtml(l.compare, "compare") : ""}
        ${l.next ? `<h3>What to do next</h3><p class="next">${esc(l.next)}</p>` : ""}</div>
      <dl class="facts">${l.facts.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${cellHtml(v)}</dd>`).join("")}</dl>
    </div></td></tr>`;
}

function drawCheck() {
  const d = checks.data;
  const shown = d.groups.filter((g) => g.count);
  const parts = shown.filter((g) => g.paise > 0 && !g.beside);
  const lines = d.lines.map((l, i) => [l, i]).filter(([l]) => !checks.group || l.group === checks.group);
  $("#check-result").innerHTML = `
    <section class="panel verdict-panel" aria-labelledby="check-headline">
      <p class="mode">${d.sample ? "<strong>Invented sample data</strong>" : "<strong>Your files</strong>"} · As of ${esc(fmtDate(d.as_of))}</p>
      <h2 id="check-headline" tabindex="-1">${esc(d.headline).replace(/₹[\d,.]*\d/, `<em class="${esc(d.tone)}">$&</em>`)}</h2>
      <p>${esc(d.summary)}</p>
      ${parts.length ? `<div class="share" role="img" aria-label="${esc(parts.map((g) => `${g.label}: ${amount(g.paise)}`).join("; "))}">
        ${parts.map((g) => `<i class="${g.tone}" data-share="${g.paise}"></i>`).join("")}</div>` : ""}
      <div class="shares" role="group" aria-label="Filter lines">${shown.map((g) => `
        <button type="button" data-check-group="${esc(g.key)}" aria-pressed="${checks.group === g.key}">
          <span class="result ${g.tone}">${esc(g.label)}</span>${g.paise == null ? "" : `<b>${amount(g.paise)}</b>`}
          <small>${plural(g.count, "line", "lines")}</small></button>`).join("")}</div>
    </section>
    ${d.bars ? barsHtml(d.bars) : ""}
    <section class="panel check-lines" aria-labelledby="check-lines-title">
      <div class="tally"><strong id="check-lines-title">${esc(d.lines_title)}</strong>
        <span class="breakdown">${checks.group ? `Showing ${plural(lines.length, "line", "lines")} <button type="button" class="link" data-check-group="">Show all</button>` : ""}</span>
        <button type="button" class="link" data-check-excel>Download for Excel</button></div>
      <table><thead><tr>${d.columns.map((c) => `<th scope="col" class="${numeric(c.kind)}">${esc(c.label)}</th>`).join("")}<th scope="col">Result</th></tr></thead>
        <tbody>${lines.slice(0, checks.limit).map(([l, i]) => lineHtml(l, i, d)).join("")}</tbody></table>
      ${lines.length > checks.limit ? `<p class="more-lines"><button type="button" data-check-more>Show ${plural(Math.min(PAGE, lines.length - checks.limit), "more line", "more lines")}</button> of ${lines.length - checks.limit}. The Excel file has them all.</p>` : ""}
    </section>
    ${d.grids.map((g) => `<section class="panel check-extra">${gridHtml(g)}</section>`).join("")}
    ${d.letters.length ? `<section class="panel check-extra"><h2>Messages to send</h2>
      <p class="hint">SettleBot never sends these. Read one, copy it and send it yourself.</p>
      ${d.letters.map((m, i) => `<details class="letter"><summary>${esc(m.to)}: ${esc(m.subject)}</summary>
        <pre>${esc(m.body)}</pre><button type="button" data-check-copy="${i}">Copy message</button></details>`).join("")}</section>` : ""}
    ${d.not_checked.length ? `<section class="panel check-extra"><h2>What this did not check</h2>
      <ul class="missing">${d.not_checked.map((t) => `<li>${esc(t)}</li>`).join("")}</ul></section>` : ""}
    <details class="costs"><summary>Rules used (${d.rules.length})</summary>
      <ul class="check-rules">${d.rules.map((r) => `<li><b>${esc(r.name)}: ${esc(r.value)}</b>
        <span>${esc(r.basis)}${r.basis ? ". " : ""}In force from ${esc(fmtDate(r.effective_from))}, last checked ${esc(fmtDate(r.checked_on))}.
        ${/^https:\/\//.test(r.source) ? `<a href="${esc(r.source)}" rel="noopener noreferrer" target="_blank">${esc(new URL(r.source).hostname.replace(/^www\./, ""))}</a>` : esc(r.source)}</span></li>`).join("")}</ul></details>
    <p class="hint">${esc(d.disclaimer)}</p>`;
  // Widths are set here, not in the markup, so the page works under a policy that forbids inline styles.
  for (const el of document.querySelectorAll("[data-share]")) el.style.flexGrow = el.dataset.share;
  for (const el of document.querySelectorAll("[data-width]")) el.style.width = `${el.dataset.width}%`;
}

function barsHtml(b) {
  const most = Math.max(1, ...b.bars.map((x) => Math.abs(x.paise)));
  return `<section class="panel check-extra"><h2>${esc(b.title)}</h2>${b.note ? `<p class="hint">${esc(b.note)}</p>` : ""}
    <ul class="check-bars">${b.bars.map((x) => `<li><span>${esc(x.label)}</span>
      <span class="track">${x.paise ? `<i class="${x.tone}" data-width="${(100 * Math.abs(x.paise)) / most}"></i>` : ""}</span>
      <b>${amount(x.paise)}</b><small>${esc(x.note)}</small></li>`).join("")}</ul></section>`;
}

/* ---- clicks on a result ---- */
async function onCheckClick(e) {
  const group = e.target.closest("[data-check-group]");
  if (group) {
    const key = group.dataset.checkGroup;
    checks.group = key === checks.group ? "" : key;
    checks.limit = PAGE;
    drawCheck();
    ($(`[data-check-group="${CSS.escape(key)}"]`, $(".shares")) || $("#check-headline")).focus();
    announce(checks.group ? "Lines filtered." : "Showing all lines.");
    return;
  }
  if (e.target.closest("[data-check-more]")) {
    const next = checks.limit;
    checks.limit += PAGE;
    drawCheck();
    document.querySelectorAll(".check-row .expand")[next]?.focus();
    return;
  }
  const row = e.target.closest("[data-check-row]");
  if (row && !e.target.closest("a")) {
    const i = Number(row.dataset.checkRow), now = !checks.open.has(i);
    if (now) checks.open.add(i); else checks.open.delete(i);
    $(`#c${i}`).hidden = !now;
    $(".expand", row).setAttribute("aria-expanded", String(now));
    return;
  }
  const copy = e.target.closest("[data-check-copy]");
  if (copy) {
    const m = checks.data.letters[Number(copy.dataset.checkCopy)];
    try { await navigator.clipboard.writeText(`${m.subject}\n\n${m.body}`); toast("Message copied."); }
    catch { toast("This browser didn’t allow copying. Select the text instead.", true); }
    return;
  }
  const excel = e.target.closest("[data-check-excel]");
  if (!excel) return;
  excel.disabled = true;
  try {
    const r = await fetch(`${apiRoot}/api/checks/${checks.check.id}/excel`, { method: "POST", body: JSON.stringify(checks.sent),
      headers: { "content-type": "application/json", ...(apiRoot ? { "X-SettleBot": "1" } : { "x-settlebot-owner": OWNER }) } });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `The server answered ${r.status}.`);
    const url = URL.createObjectURL(await r.blob());
    Object.assign(document.createElement("a"), { href: url, download: `settlebot-${checks.check.id}.xlsx` }).click();
    setTimeout(() => URL.revokeObjectURL(url), 10_000);
    toast("Saved as an Excel file.");
  } catch (x) { toast(x.message, true); }
  excel.disabled = false;
}

return show;
})();
