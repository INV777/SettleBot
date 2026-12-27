"use strict";

/*
  SettleBot account and team dashboard.

  How this file is organised
  1. Invitation and password link handling
  2. Small helpers for elements, requests and messages
  3. Sign in, create, join and choose a new password
  4. Workspace tabs
  5. Startup

  API text always reaches the page through text nodes, so markup in a vendor
  name or file label is displayed as plain text.
*/

const byId = (id) => document.getElementById(id);

// ---------------------------------------------------------------------------
// 1. Invitation and password link handling
// ---------------------------------------------------------------------------

let linkCode = "";

// Keep the single-use code in memory and clear it from the address bar.
function takeLink() {
  if (!["/join", "/reset"].includes(location.pathname) || !location.hash) return;
  linkCode = location.hash.slice(1);
  history.replaceState(null, "", location.pathname);
}

takeLink();

// ---------------------------------------------------------------------------
// 2. Helpers
// ---------------------------------------------------------------------------

let session = { user: null, signup: false };

// Build an element. Strings become text nodes and "on" holds event listeners.
function el(tag, options = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(options)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") {
      node.className = value;
    } else if (key === "on") {
      for (const [event, listener] of Object.entries(value)) node.addEventListener(event, listener);
    } else {
      node.setAttribute(key, value === true ? "" : value);
    }
  }
  const present = children.flat().filter((child) => child !== null && child !== undefined && child !== false);
  node.append(...present);
  return node;
}

async function request(path, { method = "GET", body } = {}) {
  const headers = {};
  if (method !== "GET") headers["X-SettleBot"] = "1";
  if (body) headers["Content-Type"] = "application/json";

  let response;
  try {
    response = await fetch(path, {
      method,
      headers,
      body: body ? JSON.stringify(body) : undefined,
      credentials: "same-origin",
      cache: "no-store",
    });
  } catch {
    throw new Error("SettleBot could not be reached. Check your connection and try again.");
  }

  // A failed sign in also returns 401, and that message belongs in the form.
  if (response.status === 401 && path !== "/auth/login") {
    location.replace("/login#expired");
    throw new Error("Your session ended. Taking you to sign in.");
  }
  if (!response.ok) {
    const problem = await response.json().catch(() => null);
    const detail = problem && typeof problem.detail === "string" ? problem.detail : "";
    throw new Error(detail || "Something went wrong. Please try again.");
  }
  return response;
}

async function api(path, options) {
  const response = await request(path, options);
  return response.json();
}

// Show a message above the current tab.
function say(message, isError = false) {
  const status = byId("status");
  status.className = isError ? "notice" : "notice good";
  status.textContent = message;
}

// Disable a button while its task runs, then report any error.
async function withBusy(button, task, showError = (message) => say(message, true)) {
  button.disabled = true;
  try {
    await task();
  } catch (error) {
    showError(error.message);
  } finally {
    button.disabled = false;
    // Some browsers drop keyboard focus when a button is disabled.
    if (button.isConnected && document.activeElement === document.body) button.focus();
  }
}

function confirmRemoval(title, text, verb = "Remove") {
  const dialog = byId("confirm");
  byId("confirm-yes").textContent = verb;
  byId("confirm-title").textContent = title;
  byId("confirm-text").textContent = text;
  dialog.returnValue = "";
  dialog.showModal();
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "yes"), { once: true });
  });
}

const count = (value) => Number(value) || 0;
const plural = (number, word) => `${number.toLocaleString()} ${word}${number === 1 ? "" : "s"}`;
const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);

// Accept Unix seconds, Unix milliseconds or an ISO date.
function toDate(value) {
  if (value === null || value === undefined || value === "") return null;
  const number = Number(value);
  const date = Number.isFinite(number)
    ? new Date(number < 1e12 ? number * 1000 : number)
    : new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });

function timeText(value) {
  const date = toDate(value);
  if (!date) return el("span", {}, "Date unavailable");
  return el("time", { datetime: date.toISOString() }, dateFormat.format(date));
}

// Explicit roles keep table meaning when mobile CSS turns rows into blocks.
function table(name, headings, rows) {
  const head = headings.map((text) => el("th", { scope: "col", role: "columnheader" }, text));
  return el("div", { class: "box" },
    el("table", { class: "table", role: "table", "aria-label": name },
      el("thead", { role: "rowgroup" }, el("tr", { role: "row" }, head)),
      el("tbody", { role: "rowgroup" }, rows)));
}

function row(...cells) {
  return el("tr", { role: "row" }, cells.map((cell) => el("td", { role: "cell" }, cell)));
}

function emptyBox(text, link) {
  return el("div", { class: "box empty" }, el("p", {}, text), link);
}

function section(title, aside, ...content) {
  return el("section", { class: "block" },
    el("div", { class: "between" }, el("h2", {}, title), aside),
    content);
}

// ---------------------------------------------------------------------------
// 3. Sign in, create, join and choose a new password
// ---------------------------------------------------------------------------

const AUTH = {
  login: {
    title: "Welcome back",
    intro: "Sign in to open your team workspace.",
    button: "Sign in",
  },
  create: {
    title: "Create your workspace",
    intro: "You will be the owner and can invite your team next.",
    button: "Create workspace",
  },
  join: {
    title: "Join your team",
    intro: "Create an account to accept this invitation.",
    button: "Join workspace",
  },
  reset: {
    title: "Choose a new password",
    intro: "This link works once. Saving a new password signs you out everywhere else.",
    button: "Save password",
  },
};

function authMode() {
  if (location.pathname === "/join") return "join";
  if (location.pathname === "/reset") return "reset";
  return location.hash === "#create" && session.signup ? "create" : "login";
}

function drawAuth() {
  const mode = authMode();
  const copy = AUTH[mode];
  const joining = mode === "join";
  const resetting = mode === "reset";
  const signedIn = joining && Boolean(session.user);
  const missingLink = (joining || resetting) && !linkCode;

  let intro = copy.intro;
  if (missingLink) {
    intro = joining
      ? "Open the full invitation again, or ask a workspace owner for a new one."
      : "Open the full password link again. Owners and reviewers can get a new link from the server operator. Analysts and viewers can ask their workspace owner.";
  } else if (signedIn) {
    intro = `You are signed in as ${session.user.email}. Sign out to accept this invitation with another email address.`;
  }

  document.title = `${copy.title} | SettleBot`;
  byId("auth-title").textContent = copy.title;
  byId("auth-intro").textContent = intro;
  byId("auth-submit").textContent = copy.button;
  byId("auth-notice").textContent = "";
  byId("auth-form").hidden = missingLink || signedIn;
  byId("join-signout").hidden = missingLink || !signedIn;

  const { organization, email, password } = byId("auth-form").elements;
  const creating = mode === "create";
  byId("organization-field").hidden = !creating;
  organization.disabled = !creating;
  organization.required = creating;
  // The link already says whose password it is.
  byId("email-field").hidden = resetting;
  email.disabled = resetting;
  byId("forgot").hidden = mode !== "login";

  const newPassword = mode !== "login";
  password.autocomplete = newPassword ? "new-password" : "current-password";
  byId("password-hint").hidden = !newPassword;
  if (newPassword) {
    password.setAttribute("minlength", "12");
    password.setAttribute("aria-describedby", "password-hint");
  } else {
    password.removeAttribute("minlength");
    password.removeAttribute("aria-describedby");
  }

  drawAuthSwitch(mode, signedIn);
}

function drawAuthSwitch(mode, signedIn) {
  const text = byId("switch-text");
  const link = byId("switch-link");
  link.hidden = false;
  if (signedIn) {
    text.textContent = "Keep your current account?";
    link.textContent = "Open your workspace";
    link.href = "/app";
  } else if (mode !== "login") {
    text.textContent = mode === "reset" ? "Remember your password?" : "Already have an account?";
    link.textContent = "Sign in";
    link.href = "/login#signin";
  } else if (session.signup) {
    text.textContent = "New to SettleBot?";
    link.textContent = "Create a workspace";
    link.href = "/login#create";
  } else {
    text.textContent = "Need access? Ask a workspace owner for an invitation.";
    link.hidden = true;
  }
}

function submitAuth(event) {
  event.preventDefault();
  const mode = authMode();
  const fields = byId("auth-form").elements;
  const notice = byId("auth-notice");
  const body = { password: fields.password.value };
  if (mode === "reset") body.code = linkCode;
  else body.email = fields.email.value.trim();
  if (mode === "create") body.organization = fields.organization.value.trim();
  if (mode === "join") body.invitation = linkCode;
  const path = { login: "/auth/login", reset: "/auth/reset" }[mode] || "/auth/register";

  notice.textContent = "";
  withBusy(byId("auth-submit"), async () => {
    await api(path, { method: "POST", body });
    linkCode = "";
    fields.password.value = "";
    location.replace("/app");
  }, (message) => { notice.textContent = message; });
}

function signOutToJoin() {
  withBusy(byId("join-signout"), async () => {
    await api("/auth/logout", { method: "POST" });
    session.user = null;
    drawAuth();
    byId("auth-form").elements.email.focus();
  }, (message) => { byId("auth-notice").textContent = message; });
}

function openAuth() {
  const expired = location.hash === "#expired";
  drawAuth();
  if (expired) {
    byId("auth-notice").textContent = "Your session ended. Sign in to continue.";
    history.replaceState(null, "", "/login");
  }
  byId("auth-form").addEventListener("submit", submitAuth);
  byId("join-signout").addEventListener("click", signOutToJoin);
  window.addEventListener("hashchange", () => {
    takeLink();
    drawAuth();
    byId("auth-title").focus();
  });
  byId("auth").hidden = false;
}

// ---------------------------------------------------------------------------
// 4. Workspace tabs
// ---------------------------------------------------------------------------

// These checks shape the page. The server enforces every permission.
const hasRole = (...roles) => roles.includes(session.user.role);
const canStart = () => hasRole("owner", "reviewer", "analyst");
const canDecide = () => hasRole("owner", "reviewer");

const ROLE_NOTES = {
  reviewer: "Starts checks, makes decisions and views activity.",
  analyst: "Starts checks and views results.",
  viewer: "Views results and reports.",
};

// Runs --------------------------------------------------------------------

async function loadRuns() {
  const runs = await api("/app/api/runs");
  const age = (run) => toDate(run.created_at)?.getTime() || 0;
  return runs.sort((a, b) => age(b) - age(a));
}

const runLink = (run) => `/app/checks#/run/${encodeURIComponent(run.run_id)}`;
const runName = (run) => run.label || run.run_id;
const isFinished = (run) => !run.worker?.running && ["DONE", "LIMIT_REACHED"].includes(run.status);

function waitingFor(run) {
  const waiting = run.waiting || {};
  return { decide: count(waiting.decide), post: count(waiting.post), pay: count(waiting.pay) };
}

function needsAction(run) {
  const { decide, post, pay } = waitingFor(run);
  return decide + post + pay > 0;
}

function runStatus(run) {
  if (run.worker?.running) return el("span", { class: "badge" }, "Running");
  if (run.status === "DONE") return el("span", { class: "badge good" }, "Complete");
  if (run.status === "LIMIT_REACHED") return el("span", { class: "badge unsure" }, "Limit reached");
  if (run.killed_last) return el("span", { class: "badge hold" }, "Stopped");
  if (run.status === "STARTING") return el("span", { class: "badge" }, "Starting");
  if (run.status === "RUNNING") return el("span", { class: "badge unsure" }, "Interrupted");
  const other = String(run.status || "Unknown").replaceAll("_", " ").toLowerCase();
  return el("span", { class: "badge" }, capital(other));
}

function runTitle(run) {
  return [
    el("a", { class: "run", href: runLink(run) }, runName(run)),
    el("small", {}, timeText(run.created_at), `, ${plural(count(run.lines), "line")}`),
  ];
}

// Each line has one current outcome, including lines paid in an earlier check.
// Keep the same categories as the console, even after approvals change a result.
const OUTCOME_NAMES = {
  verified: ["Verified", "good"], paid: ["Paid", "good"], paid_elsewhere: ["Paid in another run", "good"],
  released: ["Released", "good"], held: ["Held", "hold"], payment_rejected: ["Payment rejected", "hold"],
  cannot_verify: ["Cannot verify", "unsure"], paying: ["Paying", "unsure"], to_check: ["To check", "unsure"],
};

function summarize(runs) {
  const totals = {};
  for (const run of runs) {
    for (const [key, value] of Object.entries(run.outcomes || {})) {
      totals[key] = (totals[key] || 0) + count(value);
    }
  }
  const groups = [];
  for (const [key, [name, color]] of Object.entries(OUTCOME_NAMES)) {
    if (totals[key]) groups.push([name, totals[key], color]);
  }
  return groups;
}

function runCounts(run) {
  const groups = summarize([run]);
  return el("div", { class: "counts" }, groups.length ? groups.map(([name, value, color]) =>
    el("span", { class: color }, `${value} ${name.toLowerCase()}`)) : "Starting");
}

function waitingCounts(run) {
  const { decide, post, pay } = waitingFor(run);
  return el("div", { class: "counts" },
    decide > 0 && el("span", { class: "unsure" }, `${decide} to decide`),
    post > 0 && el("span", {}, `${post} to post`),
    pay > 0 && el("span", {}, `${pay} to pay`));
}

function approvalTable(runs) {
  return table("Checks waiting for action", ["Check", "Waiting", "Action"], runs.map((run) => {
    const action = waitingFor(run).decide > 0 && canDecide() ? "Review" : "Open";
    return row(runTitle(run), waitingCounts(run),
      el("a", { class: "button", href: runLink(run), "aria-label": `${action} ${runName(run)}` }, action));
  }));
}

// Overview ----------------------------------------------------------------

function startButton() {
  return el("a", { class: "button primary", href: "/app/checks" },
    canStart() ? "Start a check" : "Open team checks");
}

function hero(title, text, queue = false) {
  return el("section", { class: "box hero" },
    el("div", {}, el("h2", {}, title), el("p", { class: "muted" }, text), queue
      ? el("a", { class: "button primary", href: "#approvals" }, canDecide() ? "Review queue" : "Open queue")
      : startButton()),
    el("img", { src: "/static/ledger.svg", alt: "" }));
}

function totalsBox(runs) {
  const groups = summarize(runs);
  if (!groups.length) return emptyBox("Waiting for the first results.");
  const strip = el("div", { class: "strip", "aria-hidden": "true" });
  for (const [, amount, color] of groups) {
    if (!amount) continue;
    const part = el("span", { class: color });
    part.style.flexGrow = String(amount);
    strip.append(part);
  }
  return el("div", { class: "box" }, strip,
    el("dl", { class: "rollup" }, groups.map(([name, amount, color]) =>
      el("div", { class: "metric" },
        el("dt", {}, name),
        el("dd", { class: color }, amount.toLocaleString())))));
}

function drawOverview(runs) {
  if (!runs.length) {
    return [canStart()
      ? hero("Start with your first check", "Use a fictional or recorded file. Results, approvals and reports will appear here.")
      : hero("Your team has no checks yet", "Results and reports will appear here after a teammate starts a check.")];
  }

  const decisions = runs.reduce((sum, run) => sum + waitingFor(run).decide, 0);
  const queue = runs.filter(needsAction);
  const lines = runs.reduce((sum, run) => sum + count(run.lines), 0);
  const title = decisions
    ? `${plural(decisions, "item")} waiting for a decision`
    : queue.length ? "Approved items ready to settle" : "No decisions are waiting";
  const text = decisions && !canDecide()
    ? "An owner or reviewer can make each decision from the check."
    : "Open a check to see the evidence behind every result.";

  return [
    hero(title, text, queue.length > 0),
    section("Results so far",
      el("span", { class: "muted" }, `${plural(lines, "line")} across ${plural(runs.length, "check")}`),
      totalsBox(runs)),
    section("Approval queue",
      queue.length > 3 && el("a", { href: "#approvals" }, `See all ${queue.length}`),
      queue.length ? approvalTable(queue.slice(0, 3)) : emptyBox("The queue is clear.")),
    section("Recent checks",
      el("a", { href: "#reports" }, "See all reports"),
      table("Recent checks", ["Check", "Results", "Status"],
        runs.slice(0, 5).map((run) => row(runTitle(run), runCounts(run), runStatus(run))))),
  ];
}

// Approvals ---------------------------------------------------------------

function drawApprovals(runs) {
  const queue = runs.filter(needsAction);
  if (!queue.length) {
    return [emptyBox("The queue is clear.", el("a", { href: "/app/checks" }, "Open team checks"))];
  }
  return [
    !canDecide() && el("p", { class: "muted block" }, "You can follow progress here. An owner or reviewer makes each decision."),
    approvalTable(queue),
  ].filter(Boolean);
}

// Reports -----------------------------------------------------------------

function downloadReport(run, button) {
  return withBusy(button, async () => {
    const response = await request(`/app/api/runs/${encodeURIComponent(run.run_id)}/export`);
    const url = URL.createObjectURL(await response.blob());
    const link = el("a", { href: url, download: `settlebot-${run.run_id}.csv`, hidden: true });
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    say(`Report ready for ${runName(run)}.`);
  });
}

function drawReports(runs) {
  if (!runs.length) {
    return [emptyBox("Reports appear here after your team runs a check.",
      el("a", { href: "/app/checks" }, canStart() ? "Start a check" : "Open team checks"))];
  }
  return [table("Check reports", ["Check", "Results", "Status", "Report"], runs.map((run) => {
    const report = isFinished(run)
      ? el("button", {
        type: "button",
        "aria-label": `Download CSV for ${runName(run)}`,
        on: { click: (event) => downloadReport(run, event.currentTarget) },
      }, "Download CSV")
      : el("span", { class: "muted" }, "Ready when complete");
    return row(runTitle(run), runCounts(run), runStatus(run), report);
  }))];
}

// Vendors -----------------------------------------------------------------

function field(id, label, hint, options) {
  return el("div", { class: "field" },
    el("label", { for: id }, label),
    el("input", {
      id, name: id, type: "text", required: true, autocomplete: "off", spellcheck: "false",
      "aria-describedby": `${id}-hint`, title: hint, ...options,
    }),
    el("small", { id: `${id}-hint` }, hint));
}

function vendorForm() {
  const notice = el("p", { class: "notice", role: "alert" });
  const button = el("button", { class: "primary", type: "submit" }, "Add vendor");

  const save = (event) => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(event.currentTarget));
    const body = {
      vendor_id: values.vendor_id.trim().toUpperCase(),
      name: values.vendor_name.trim(),
      domain: values.domain.trim().toLowerCase(),
      account: values.account.trim(),
      ifsc: values.ifsc.trim().toUpperCase(),
    };
    notice.textContent = "";
    withBusy(button, async () => {
      await api("/vendors", { method: "POST", body });
      say(`${body.name} was added.`);
      // Leave the page alone if another tab was opened while saving.
      if (currentTab() === "vendors") {
        await openTab({ quiet: true });
        byId("title").focus({ preventScroll: true });
      }
    }, (message) => { notice.textContent = message; });
  };

  return el("form", { class: "box padded vendor-form", on: { submit: save } },
    el("h2", {}, "Add a fictional vendor"),
    el("p", { class: "muted" }, "Use invented details only. Account numbers are masked in this directory."),
    el("div", { class: "fields" },
      field("vendor_name", "Vendor name", "Use 2 to 110 characters.",
        { minlength: 2, maxlength: 110, pattern: "[^<>]+" }),
      field("vendor_id", "Vendor ID", "Use 2 to 24 letters, numbers, hyphens or underscores.",
        { maxlength: 24, pattern: "[A-Za-z0-9][A-Za-z0-9_\\-]{1,23}", autocapitalize: "characters" }),
      field("domain", "Domain", "Enter a domain such as vendor.example.",
        { maxlength: 120, pattern: "[A-Za-z0-9][A-Za-z0-9.\\-]*\\.[A-Za-z]{2,24}", autocapitalize: "none" }),
      field("account", "Account number", "Use 6 to 20 invented digits.",
        { maxlength: 20, pattern: "[0-9]{6,20}", inputmode: "numeric" }),
      field("ifsc", "IFSC", "Use four letters, a zero, then six letters or numbers.",
        { maxlength: 11, pattern: "[A-Za-z]{4}0[A-Za-z0-9]{6}", autocapitalize: "characters" })),
    notice,
    el("div", { class: "actions" }, button));
}

// Confirm, delete, then remove the row so other work on the tab stays intact.
async function removeRecord(button, { title, text, path, done, verb }) {
  if (!(await confirmRemoval(title, text, verb))) return;
  await withBusy(button, async () => {
    await api(path, { method: "DELETE" });
    button.closest("tr")?.remove();
    say(done);
    byId("title").focus({ preventScroll: true });
  });
}

function removeButton(name, details) {
  return el("button", {
    class: "link danger",
    type: "button",
    "aria-label": `${details.verb || "Remove"} ${name}`,
    on: { click: (event) => removeRecord(event.currentTarget, details) },
  }, details.verb || "Remove");
}

function vendorAction(vendor) {
  if (vendor.sample) return el("span", { class: "badge" }, "Built-in example");
  if (!hasRole("owner")) return el("span", { class: "badge" }, "Team record");
  return removeButton(vendor.name, {
    title: `Remove ${vendor.name}?`,
    text: "Future checks will no longer use this vendor record.",
    path: `/vendors/${encodeURIComponent(vendor.id)}`,
    done: `${vendor.name} was removed.`,
  });
}

function drawVendors(vendors) {
  const list = vendors.length
    ? table("Vendor directory", ["Vendor", "Domain", "Account", "Record"], vendors.map((vendor) => row(
      [el("strong", {}, vendor.name), el("small", {}, vendor.id)],
      (vendor.domains || []).join(", ") || "Not listed",
      vendor.account || "Not listed",
      vendorAction(vendor))))
    : emptyBox("This directory is empty.");
  return hasRole("owner") ? [vendorForm(), section("Directory", null, list)] : [list];
}

// Team --------------------------------------------------------------------

// A one-time link with a copy button. The server shows each link once and keeps only its digest.
function linkResult(id, path, label, hint) {
  const url = new URL(path, location.origin).href;
  const input = el("input", { id, type: "text", readonly: true, value: url });
  const copied = el("small", { role: "status" });
  const copy = async () => {
    input.select();
    try {
      await navigator.clipboard.writeText(url);
      copied.textContent = "Link copied.";
    } catch {
      copied.textContent = "The link is selected. Copy it with your keyboard or menu.";
    }
  };
  return [
    el("label", { for: id }, label),
    el("div", { class: "copyrow" }, input, el("button", { type: "button", on: { click: copy } }, "Copy link")),
    el("small", {}, hint),
    copied,
  ];
}

function showLink(box, content) {
  box.replaceChildren(...content);
  box.hidden = false;
  box.querySelector("input").focus();
}

// Unused invitations, so a link sent to the wrong person can be withdrawn.
function waitingInvites(invites) {
  if (!invites.length) return [];
  return [section("Waiting invitations", null, table("Waiting invitations", ["Role", "Expires", "Access"],
    invites.map((invite) => row(
      el("span", { class: "badge" }, capital(invite.role)),
      timeText(invite.expires),
      removeButton(`${invite.role} invitation`, {
        verb: "Withdraw",
        title: "Withdraw this invitation?",
        text: "Its link will stop working. You can create another at any time.",
        path: `/team/invites/${encodeURIComponent(invite.id)}`,
        done: "The invitation was withdrawn.",
      })))))];
}

function inviteForm() {
  const notice = el("p", { class: "notice", role: "alert" });
  const result = el("div", { id: "invite-link", class: "field", hidden: true });
  const note = el("small", { id: "role-note" }, ROLE_NOTES.reviewer);
  const select = el("select", {
    id: "invite-role",
    "aria-describedby": "role-note",
    on: { change: () => { note.textContent = ROLE_NOTES[select.value]; } },
  }, Object.keys(ROLE_NOTES).map((role) => el("option", { value: role }, capital(role))));
  const button = el("button", { class: "primary", type: "submit" }, "Create invite link");

  const create = (event) => {
    event.preventDefault();
    notice.textContent = "";
    withBusy(button, async () => {
      const invite = await api("/team/invite", { method: "POST", body: { role: select.value } });
      showLink(result, linkResult("invite-url", invite.url, `Invitation link for one ${invite.role}`,
        "Copy it now and share it privately. It works once and expires in 24 hours."));
      byId("waiting")?.replaceChildren(...waitingInvites(await api("/team/invites")));
    },(message) => { notice.textContent = message; });
  };

  return el("section", { class: "box padded" },
    el("h2", {}, "Invite a teammate"),
    el("p", { class: "muted" }, "Create a link and share it yourself. SettleBot sends no email."),
    el("form", { class: "invite-form", on: { submit: create } },
      el("div", { class: "field" },
        el("label", { for: "invite-role" }, "Role"),
        el("div", { class: "actions" }, select, button),
        note)),
    notice,
    result);
}

function passwordLinkButton(member, box) {
  const create = (event) => withBusy(event.currentTarget, async () => {
    const link = await api(`/team/${encodeURIComponent(member.id)}/password`, { method: "POST" });
    showLink(box, linkResult("password-url", link.url, `Password link for ${link.email}`,
      "Check that they asked for it, then share it privately. It works once, expires in an hour and appears in the activity log."));
  });
  return el("button", {
    class: "link", type: "button", "aria-label": `Create a password link for ${member.email}`, on: { click: create },
  }, "Password link");
}

function drawTeam([members, invites]) {
  const box = el("div", { id: "password-link", class: "box padded field", hidden: true });
  const rows = members.map((member) => {
    const isYou = member.id === session.user.id;
    const action = member.role === "owner"
      ? el("span", { class: "muted" }, "Workspace owner")
      : el("div", { class: "actions" }, member.role === "reviewer"
        ? el("span", { class: "muted" }, "Password help comes from the server operator")
        : passwordLinkButton(member, box), removeButton(member.email, {
        title: "Remove this member?",
        text: `${member.email} will lose access immediately.`,
        path: `/team/${encodeURIComponent(member.id)}`,
        done: `${member.email} was removed.`,
      }));
    return row(
      [el("strong", {}, member.email), isYou && el("small", {}, "You")],
      el("span", { class: "badge" }, capital(member.role)),
      action);
  });
  return [inviteForm(), el("div", { id: "waiting" }, waitingInvites(invites)),
    section("Members", null, box, table("Team members", ["Member", "Role", "Access"], rows))];
}

// Account -----------------------------------------------------------------

function drawAccount() {
  const notice = el("p", { class: "notice", role: "alert" });
  const button = el("button", { class: "primary", type: "submit" }, "Change password");
  const passwordField = (id, label, options, hint) => el("div", { class: "field" },
    el("label", { for: id }, label),
    el("input", { id, name: id, type: "password", required: true, maxlength: 256, ...options }),
    hint && el("small", { id: `${id}-hint` }, hint));

  const save = (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const values = new FormData(form);
    notice.textContent = "";
    withBusy(button, async () => {
      await api("/auth/password", {
        method: "POST", body: { current: values.get("current-password"), password: values.get("new-password") },
      });
      form.reset();
      say("Your password was changed. Every other device was signed out.");
    }, (message) => { notice.textContent = message; });
  };

  return [el("section", { class: "box padded" },
    el("h2", {}, "Change your password"),
    el("p", { class: "muted" }, "This signs you out on every other device."),
    el("form", { class: "password-form", on: { submit: save } },
      // Lets a password manager save the new password under the right account.
      el("input", { type: "text", name: "username", autocomplete: "username", value: session.user.email, hidden: true, readonly: true }),
      passwordField("current-password", "Current password", { autocomplete: "current-password" }),
      passwordField("new-password", "New password",
        { autocomplete: "new-password", minlength: 12, "aria-describedby": "new-password-hint" },
        "Use at least 12 characters."),
      el("div", { class: "actions" }, button)),
    notice)];
}

// Activity ----------------------------------------------------------------

function drawActivity(events) {
  if (!events.length) return [emptyBox("Workspace activity will appear here.")];
  return [table("Workspace activity", ["Action", "Person", "When"], events.map((event) => row(
    [el("strong", {}, event.action), event.subject && el("small", {}, event.subject)],
    event.actor,
    timeText(event.at))))];
}

// Tab routing -------------------------------------------------------------

const TABS = {
  overview: {
    title: "Overview", intro: "See your team's checks and what needs attention.",
    load: loadRuns, draw: drawOverview, refresh: true,
  },
  approvals: {
    title: "Approvals", intro: "Review checks with a decision, posting or simulated payment waiting.",
    load: loadRuns, draw: drawApprovals, refresh: true,
  },
  reports: {
    title: "Reports", intro: "Open a check for its evidence, or download the results as CSV.",
    load: loadRuns, draw: drawReports, refresh: true,
  },
  vendors: {
    title: "Vendors", intro: "These fictional records are used to match your team's checks.",
    load: () => api("/vendors"), draw: drawVendors,
  },
  team: {
    title: "Team", intro: "Choose who can view, start and review checks.",
    load: () => Promise.all([api("/team"), api("/team/invites")]), draw: drawTeam, roles: ["owner"],
  },
  account: {
    title: "Account", intro: "Manage how you sign in.",
    load: async () => null, draw: drawAccount,
  },
  activity: {
    title: "Activity", intro: "See the latest 200 recorded actions in this workspace.",
    load: () => api("/activity"), draw: drawActivity, roles: ["owner", "reviewer"], refresh: true,
  },
};

const canOpen = (id) => Object.hasOwn(TABS, id) && (!TABS[id].roles || hasRole(...TABS[id].roles));

function currentTab() {
  const id = location.hash.slice(1);
  return canOpen(id) ? id : "overview";
}

let latestVisit = 0;

// A quiet load keeps the current content visible until new data arrives.
async function openTab({ quiet = false } = {}) {
  const id = currentTab();
  const tab = TABS[id];
  const view = byId("view");
  const visit = ++latestVisit;

  document.title = `${tab.title} | SettleBot`;
  byId("title").textContent = tab.title;
  byId("intro").textContent = tab.intro;
  byId("refresh").hidden = !tab.refresh;
  for (const link of byId("tabs").querySelectorAll("[data-tab]")) {
    if (link.dataset.tab === id) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }

  if (!quiet) {
    say("");
    view.replaceChildren(el("p", { class: "box empty" }, `Loading ${tab.title.toLowerCase()}`));
  }
  view.setAttribute("aria-busy", "true");

  let content;
  try {
    content = tab.draw(await tab.load());
  } catch (error) {
    content = [el("div", { class: "box empty", role: "alert" },
      el("p", {}, error.message),
      el("button", { class: "retry", type: "button", on: { click: () => openTab() } }, "Try again"))];
  }
  // Ignore a slow response if another tab was opened in the meantime.
  if (visit !== latestVisit) return;
  view.replaceChildren(...content);
  view.setAttribute("aria-busy", "false");
}

function openWorkspace() {
  const { user } = session;
  byId("monogram").textContent = (Array.from(user.name.trim())[0] || "S").toUpperCase();
  byId("org-name").textContent = user.name;
  byId("user-email").textContent = user.email;
  byId("user-role").textContent = capital(user.role);
  for (const link of byId("tabs").querySelectorAll("[data-tab]")) {
    link.hidden = !canOpen(link.dataset.tab);
  }

  byId("skip").addEventListener("click", () => byId("title").focus());
  byId("refresh").addEventListener("click", (event) => {
    say("");
    withBusy(event.currentTarget, () => openTab({ quiet: true }));
  });
  byId("signout").addEventListener("click", (event) => {
    withBusy(event.currentTarget, async () => {
      await api("/auth/logout", { method: "POST" });
      location.replace("/login");
    });
  });
  byId("confirm-no").addEventListener("click", () => byId("confirm").close(""));
  byId("confirm-yes").addEventListener("click", () => byId("confirm").close("yes"));
  window.addEventListener("hashchange", () => {
    openTab();
    byId("title").focus();
  });

  byId("workspace").hidden = false;
  openTab();
}

// ---------------------------------------------------------------------------
// 5. Startup
// ---------------------------------------------------------------------------

async function start() {
  const boot = byId("boot");
  boot.hidden = false;
  byId("boot-message").textContent = "Opening SettleBot";
  byId("boot-retry").hidden = true;

  try {
    session = await api("/auth/me");
  } catch (error) {
    byId("boot-message").textContent = error.message;
    byId("boot-retry").hidden = false;
    return;
  }

  const inWorkspace = location.pathname.startsWith("/app");
  if (inWorkspace && !session.user) {
    location.replace("/login#expired");
    return;
  }
  if (location.pathname === "/login" && session.user) {
    location.replace("/app");
    return;
  }
  boot.hidden = true;
  if (inWorkspace) openWorkspace();
  else openAuth();
}

// The Back button can restore an old page after sign out. Reload to recheck it.
window.addEventListener("pageshow", (event) => {
  if (event.persisted) location.reload();
});

byId("boot-retry").addEventListener("click", start);
start();
