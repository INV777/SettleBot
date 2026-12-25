"use strict";
/* "Send to Tally" on a run's page (settlebot/tally.py): shows what the file holds before anyone downloads it. Loaded before
   app.js, whose helpers it uses once it is opened. */
async function showTally(runId) {
  let dlg = $("#tally");
  if (!dlg) {
    dlg = Object.assign(document.createElement("dialog"), { id: "tally" });
    dlg.setAttribute("aria-labelledby", "tally-title");
    document.body.append(dlg);
  }
  const head = `<div class="dialog-head"><h2 id="tally-title">Send to Tally</h2><form method="dialog"><button>Close</button></form></div>`;
  dlg.innerHTML = `${head}<p class="muted">Loading…</p>`;
  dlg.showModal();
  let d;
  try { d = await api(`/api/runs/${runId}/tally`); }
  catch (x) { dlg.innerHTML = `${head}<p class="form-error">${esc(x.message)}</p>`; return; }
  const n = d.vouchers.length;
  dlg.innerHTML = `${head}
    ${d.sample ? `<p class="tally-sample">This run used sample data. Its file is for trying out on a test company: every entry says so.</p>` : ""}
    <p>${n ? `This run posted ${plural(n, "entry", "entries")}. ${n === 1 ? "It goes" : "They go"} into Tally as <b>optional</b> ${n === 1 ? "voucher" : "vouchers"}, so your balances there don’t move until someone opens ${n === 1 ? "it and makes it" : "each one and makes it"} regular.`
    : "This run has no entries of its own, so there is nothing to send."}</p>
    ${n ? `<div class="scroll"><table class="tally-table"><thead><tr><th scope="col">Date</th><th scope="col">Voucher</th><th scope="col">Debit</th><th scope="col">Credit</th><th scope="col" class="num">Amount</th></tr></thead>
      <tbody>${d.vouchers.map((v) => `<tr><td>${esc(fmtDate(v.date))}</td><td>${esc(v.type)}${v.reference ? `<small>Bill ${esc(v.reference)}</small>` : `<small>Line ${v.line}</small>`}</td>
        <td>${esc(v.debit)}</td><td>${esc(v.credit)}</td><td class="num">${money(v.amount_inr)}</td></tr>`).join("")}</tbody></table></div>
      <h3>Ledgers Tally must already have</h3>
      <p class="hint">Tally refuses an entry whose ledger it can’t find. Names must match exactly. If yours differ, set them under <code>tally</code> in config.yaml.</p>
      <ul class="tally-ledgers">${d.ledgers.map((l) => `<li><b>${esc(l.name)}</b> <span class="muted">${esc(l.kind)}</span></li>`).join("")}</ul>` : ""}
    ${d.left_out.length ? `<h3>Left out</h3><ul class="missing">${d.left_out.map((l) => `<li>Line ${l.line}, ${esc(l.what)}: ${esc(l.why)}.</li>`).join("")}</ul>` : ""}
    <p class="hint">Payments aren’t in the file: they are simulated or in test mode. GST and TDS aren’t split out, so add them in Tally before you make a voucher regular.</p>
    ${n ? `<button type="button" class="primary" id="tally-download">Download for Tally ${icon("down")}</button>
      <p class="hint">In TallyPrime, press Alt+O, choose Transactions, and pick the file. Take the backup it offers. Try it on a copy of your company first.</p>` : ""}`;
  $("#tally-download")?.addEventListener("click", async (e) => {
    e.target.disabled = true;
    try { await download(`/api/runs/${runId}/tally.xml`, d.file_name); toast("Saved the file for Tally."); }
    catch (x) { toast(x.message, true); }
    e.target.disabled = false;
  });
}
