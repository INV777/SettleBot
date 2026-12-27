/* Runs a recorded sample through the demo engine and shows what it returns inside #dash.
   Nothing is requested until the visitor submits the form. All returned text is written with textContent. */
(() => {
'use strict';

const box = document.getElementById('try');
if (!box) return;

const part = name => document.getElementById('try-' + name);
const form = part('form'), runButton = part('run'), againButton = part('again');
const about = part('about'), statusLine = part('status'), errorLine = part('error'), bar = part('progress');
const results = part('results'), resultTitle = part('result-title'), fullLink = part('open');
const tiles = part('tiles'), facts = part('facts'), rowList = part('rows'), runName = part('run-id');

const API = '/demo/api/runs';
const POLL_MS = 700;
const GIVE_UP_MS = 90000;
const RUN_LABEL = 'Run sample check';

const SAMPLES = {
  'bank-lines': {
    mode: 'replay', title: 'Bank lines',
    about: 'A Swiggy card charge, an AWS charge and its duplicate, and an unknown Paytm payee.'
  },
  invoices: {
    mode: 'fixtures', title: 'Vendor invoices',
    about: 'A clean freight bill, changed bank details, a repeat invoice, an unknown vendor and two lookalike senders.'
  }
};

// Outcome names come from the engine. Each has a label and a colour tone defined in try.css.
const OUTCOMES = {
  verified: ['Verified', 'good'],
  paid: ['Paid in simulation', 'good'],
  paid_elsewhere: ['Paid in another run', 'good'],
  released: ['Released', 'good'],
  paying: ['Paying in simulation', 'unsure'],
  held: ['Held', 'warn'],
  payment_rejected: ['Payment rejected', 'stop'],
  cannot_verify: ['Cannot verify', 'unsure'],
  unknown: ['Cannot verify', 'unsure'],
  to_check: ['Checking', 'wait']
};
const WAITING = {
  decide: 'Waiting for a reviewer to decide.',
  pay: 'Ready for simulated payment.',
  post: 'Ready to post.'
};

let busy = false, currentRun = null, shownRows = new Map();

const wait = ms => new Promise(done => setTimeout(done, ms));
const count = (n, one, many) => n + ' ' + (n === 1 ? one : many);

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function setText(node, text) {
  // Live regions repeat themselves when rewritten, so unchanged text is left alone.
  if (node.textContent !== text) node.textContent = text;
}

function rupees(value, alwaysPaise) {
  if (value === null || value === undefined || value === '') return 'No amount';
  const n = Number(String(value).replace(/,/g, ''));
  if (!Number.isFinite(n)) return String(value);
  const digits = alwaysPaise || !Number.isInteger(n) ? 2 : 0;
  return new Intl.NumberFormat('en-IN', {
    style: 'currency', currency: 'INR', minimumFractionDigits: digits, maximumFractionDigits: digits
  }).format(n);
}

/* Requests */
async function request(path, options) {
  const stop = new AbortController();
  const timer = setTimeout(() => stop.abort(), 15000);
  try {
    const response = await fetch(path, {
      credentials: 'same-origin', cache: 'no-store', ...options, signal: stop.signal
    });
    const body = await response.json().catch(() => null);
    if (!response.ok || !body) {
      const problem = new Error(body && typeof body.detail === 'string' && body.detail
        ? body.detail : 'SettleBot could not complete that request. Try again in a moment.');
      problem.status = response.status;
      throw problem;
    }
    return body;
  } finally {
    clearTimeout(timer);
  }
}

function messageFor(problem) {
  return problem.status ? problem.message
    : 'SettleBot could not be reached. Check that the server is running, then try again.';
}

/* Lookalike comparison */
function align(received, known) {
  const a = [...received], b = [...known];
  if (a.length > 120 || b.length > 120) return null;
  const same = (i, j) => a[i].toLowerCase() === b[j].toLowerCase();
  const cost = Array.from({length: a.length + 1}, (_, i) =>
    Array.from({length: b.length + 1}, (_, j) => (i && j ? 0 : i + j)));
  for (let i = 1; i <= a.length; i++) {
    for (let j = 1; j <= b.length; j++) {
      cost[i][j] = Math.min(cost[i - 1][j - 1] + (same(i - 1, j - 1) ? 0 : 1),
        cost[i - 1][j] + 1, cost[i][j - 1] + 1);
    }
  }
  const steps = [];
  let i = a.length, j = b.length;
  while (i || j) {
    const match = Boolean(i && j && same(i - 1, j - 1));
    if (i && j && cost[i][j] === cost[i - 1][j - 1] + (match ? 0 : 1)) {
      i--; j--;
      steps.push({received: a[i], known: b[j], same: match});
    } else if (i && cost[i][j] === cost[i - 1][j] + 1) {
      i--;
      steps.push({received: a[i], known: '', same: false});
    } else {
      j--;
      steps.push({received: '', known: b[j], same: false});
    }
  }
  // Join neighbours, so a pair such as rn and m reads as one change.
  const segments = [];
  for (const step of steps.reverse()) {
    const last = segments[segments.length - 1];
    if (last && last.same === step.same) {
      last.received += step.received;
      last.known += step.known;
    } else segments.push({...step});
  }
  return segments;
}

function nameOf(text) {
  if ([...text].length !== 1) return '“' + text + '”';
  if (text === ' ') return 'a space';
  if (/[a-z]/.test(text)) return 'lowercase ' + text.toUpperCase();
  if (/[A-Z]/.test(text)) return 'capital ' + text;
  if (/[0-9]/.test(text)) return 'the digit ' + text;
  const code = text.codePointAt(0);
  return '“' + text + '”' + (code > 126 ? ' (Unicode U+' + code.toString(16).toUpperCase().padStart(4, '0') + ')' : '');
}

function explainChange(change, noun) {
  if (change.received && change.known) {
    return 'The received ' + noun + ' has ' + nameOf(change.received) + ' where the ' + noun +
      ' on file has ' + nameOf(change.known) + '.';
  }
  return change.received
    ? 'The received ' + noun + ' adds ' + nameOf(change.received) + '.'
    : 'The received ' + noun + ' leaves out ' + nameOf(change.known) + '.';
}

function comparisonView(comparison) {
  const received = String(comparison.received), known = String(comparison.known);
  const noun = comparison.kind === 'domain' ? 'domain' : 'name';
  const segments = align(received, known);
  const view = el('div', 'try-compare');
  const pair = el('dl');
  for (const [label, key, whole] of [['Received', 'received', received], ['On file', 'known', known]]) {
    const value = el('dd');
    if (segments) {
      for (const segment of segments) {
        if (segment[key]) value.append(segment.same ? segment[key] : el('mark', '', segment[key]));
      }
    } else value.textContent = whole;
    const group = el('div');
    group.append(el('dt', '', label), value);
    pair.append(group);
  }
  view.append(pair);
  const changes = (segments || []).filter(segment => !segment.same);
  if (changes.length > 3) view.append(el('p', '', 'The highlighted characters differ.'));
  else changes.forEach(change => view.append(el('p', '', explainChange(change, noun))));
  return view;
}

/* Results */
function isChecked(line) {
  return Boolean(line.outcome) && line.outcome !== 'to_check';
}

function verdictFor(line) {
  if (line.outcome === 'held') {
    const status = String(line.status || '');
    if (status.includes('FRAUD')) return ['Do not pay', 'stop'];
    if (status.includes('DUPLICATE')) return ['Duplicate', 'warn'];
  }
  return OUTCOMES[line.outcome || 'to_check'] || [String(line.outcome).replace(/_/g, ' '), 'unsure'];
}

function rowView(line) {
  const row = el('li', 'try-row');
  const heading = line.payee || line.description || line.sender_email || 'Line ' + line.line;
  const who = el('div', 'try-who');
  who.append(el('b', '', heading));
  const details = ['Line ' + line.line];
  if (line.description && line.description !== heading) details.push(line.description);
  if (line.invoice_no) details.push('Invoice ' + line.invoice_no);
  if (line.account) details.push('Account ' + line.account);
  who.append(el('span', '', details.join(' · ')));

  const [label, tone] = verdictFor(line);
  const verdict = el('span', 'chip try-verdict', label);
  verdict.dataset.tone = tone;
  row.append(who, el('span', 'try-amount', rupees(line.amount_inr)), verdict);
  if (!isChecked(line)) return row;

  const body = el('div', 'try-body');
  if (line.explanation) body.append(el('p', '', line.explanation));
  if (line.comparison && line.comparison.received && line.comparison.known) {
    body.append(comparisonView(line.comparison));
  }
  const missing = Array.isArray(line.missing) ? line.missing.filter(item => typeof item === 'string' && item) : [];
  if (missing.length) {
    body.append(el('p', 'try-label', 'Still needed'));
    const list = el('ul');
    missing.forEach(item => list.append(el('li', '', item)));
    body.append(list);
  }
  const notes = [];
  if (Number.isInteger(line.related_line)) notes.push('Related to line ' + line.related_line + '.');
  if (Array.isArray(line.citations) && line.citations.length) {
    notes.push(count(line.citations.length, 'saved source', 'saved sources') + ' in the full results.');
  }
  if (WAITING[line.waiting]) notes.push(WAITING[line.waiting]);
  if (notes.length) body.append(el('p', 'try-note', notes.join(' ')));
  if (body.childNodes.length) row.append(body);
  return row;
}

function showRows(lines) {
  for (const line of [...lines].sort((a, b) => a.line - b.line)) {
    const signature = JSON.stringify([line.outcome, line.status, line.payee, line.account, line.explanation,
      line.missing, line.waiting, line.comparison, line.related_line, (line.citations || []).length]);
    const old = shownRows.get(line.line);
    if (old && old.signature === signature) continue;
    const node = rowView(line);
    if (old) old.node.replaceWith(node);
    else rowList.append(node);
    shownRows.set(line.line, {signature, node});
  }
}

function show(run) {
  const lines = Array.isArray(run.lines) ? run.lines : [];
  const outcomes = run.outcomes || {}, totals = run.totals || {};
  const total = Number(run.meta && run.meta.lines) || lines.length;
  const checked = lines.filter(isChecked).length;
  const verified = outcomes.verified || 0, held = outcomes.held || 0;
  const unsure = outcomes.cannot_verify || outcomes.unknown || 0;

  const values = [['Lines checked', checked + ' of ' + total], ['Verified', verified], ['Held', held],
    ['Cannot verify', unsure]];
  for (const key of ['paid', 'paid_elsewhere', 'released', 'paying', 'payment_rejected']) {
    if (outcomes[key]) values.push([OUTCOMES[key][0], outcomes[key]]);
  }
  tiles.replaceChildren(...values.map(([label, value]) => {
    const tile = el('div');
    tile.append(el('dt', '', label), el('dd', '', value));
    return tile;
  }));

  const measured = [];
  if (Number.isFinite(totals.posted)) measured.push(count(totals.posted, 'entry posted', 'entries posted'));
  if (Number.isFinite(totals.elapsed_seconds)) measured.push(totals.elapsed_seconds.toFixed(2) + ' seconds');
  if (Number.isFinite(totals.total_cost_inr)) measured.push(rupees(totals.total_cost_inr, true) + ' run cost');
  facts.replaceChildren(...measured.map(text => el('li', '', text)));
  facts.hidden = !measured.length;

  showRows(lines);
  results.hidden = !lines.length;
  if (total) {
    bar.max = total;
    bar.value = checked;
  }
  return {total, checked, summary: count(checked, 'line checked', 'lines checked') + ', with ' + verified +
    ' verified, ' + held + ' held and ' + unsure + ' that cannot be verified.'};
}

/* Run lifecycle */
function setBusy(on) {
  busy = on;
  // aria-disabled keeps keyboard focus on the button while the run is in progress.
  runButton.setAttribute('aria-disabled', String(on));
  runButton.textContent = on ? 'Checking…' : RUN_LABEL;
  bar.hidden = !on;
  results.setAttribute('aria-busy', String(on));
}

function finish(status, problem, canCheckAgain) {
  setText(statusLine, status);
  setText(errorLine, problem || '');
  againButton.hidden = !canCheckAgain;
  setBusy(false);
}

async function follow(id) {
  setBusy(true);
  setText(errorLine, '');
  againButton.hidden = true;
  const deadline = Date.now() + GIVE_UP_MS;
  let misses = 0, idle = 0, closing = 0;

  while (Date.now() < deadline) {
    let run;
    try {
      run = await request(API + '/' + encodeURIComponent(id));
      misses = 0;
    } catch (problem) {
      const permanent = problem.status >= 400 && problem.status < 500 && problem.status !== 429;
      if (permanent) return finish('', messageFor(problem), false);
      if (++misses >= 4) return finish('', messageFor(problem), true);
      await wait(1000 * misses);
      continue;
    }

    const progress = show(run);
    const working = Boolean(run.worker && run.worker.running);
    if (run.status === 'DONE' || run.status === 'LIMIT_REACHED') {
      // Give the worker a moment to close so the last totals are included.
      if (!working || ++closing > 4) {
        return finish(run.status === 'DONE' ? 'Finished. ' + progress.summary
          : 'The run reached its limit. ' + progress.summary, '', false);
      }
    } else {
      idle = working ? 0 : idle + 1;
      if (idle >= 4) {
        return finish('', 'The run stopped before it finished. Open the full results to see its state, or start a new check.', false);
      }
      setText(statusLine, run.status === 'STARTING' || !progress.checked ? 'Starting the sample.'
        : progress.checked + ' of ' + progress.total + ' lines checked.');
    }
    await wait(POLL_MS);
  }
  finish('', 'This run is taking longer than expected. You can check again or open the full results.', true);
}

function selected() {
  const choice = form.querySelector('input[name="sample"]:checked');
  return choice && Object.hasOwn(SAMPLES, choice.value) ? choice.value : 'bank-lines';
}

function describeChoice() {
  about.textContent = SAMPLES[selected()].about;
}

async function start() {
  const key = selected(), sample = SAMPLES[key];
  setBusy(true);
  currentRun = null;
  shownRows = new Map();
  rowList.replaceChildren();
  results.hidden = true;
  fullLink.hidden = true;
  againButton.hidden = true;
  bar.removeAttribute('value');
  setText(errorLine, '');
  setText(statusLine, 'Starting the sample.');
  try {
    const made = await request(API, {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-SettleBot': '1'},
      body: JSON.stringify({sample: key, mode: sample.mode, slow: false})
    });
    if (typeof made.run_id !== 'string' || !/^[\w-]{1,80}$/.test(made.run_id)) {
      return finish('', 'SettleBot returned an unexpected run ID. Try again.', false);
    }
    currentRun = made.run_id;
  } catch (problem) {
    return finish('', messageFor(problem), false);
  }
  resultTitle.textContent = sample.title + ' results';
  runName.textContent = currentRun;
  fullLink.href = '/demo#/run/' + encodeURIComponent(currentRun);
  fullLink.hidden = false;
  await follow(currentRun);
}

function guarded(task) {
  task.catch(() => finish('', 'The results could not be displayed here. Open the full results or try again.', false));
}

form.addEventListener('change', describeChoice);
form.addEventListener('submit', event => {
  event.preventDefault();
  if (!busy) guarded(start());
});
againButton.addEventListener('click', () => {
  if (busy || !currentRun) return;
  runButton.focus({preventScroll: true});
  guarded(follow(currentRun));
});
describeChoice();
})();
