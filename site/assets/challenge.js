(() => {
  'use strict';
  const $ = (s) => document.querySelector(s),
    root = document.documentElement;
  const inr = (n) => '₹' + Math.round(n).toLocaleString('en-IN');
  const tick = '<svg aria-hidden="true"><use href="#tick"/></svg>',
    cross = '<svg aria-hidden="true"><use href="#cross"/></svg>';

  /* ---------- Sample data (all fictional) ---------- */
  const RECORD = {
    id: 'V-014',
    name: 'Tarangini Freight Limited',
    domain: 'tarangini.example',
    account: '002144784821',
    ifsc: 'LOTD0001204',
    confirmed: '12 Aug 2026, by phone',
  };
  const BILL = {
    number: 'TF-2231',
    date: '18 Dec 2026',
    items: [
      ['Freight, Pune to Chennai', 3, 18000],
      ['Loading and unloading', 3, 600],
    ],
    gst: 0.05,
  };
  const INV = {
    A: {
      name: 'Tarangini Freight Limited',
      mail: 'bills@tarangini.example',
      received: '18 Dec, 9:14 am',
      account: '002144784821',
      ifsc: 'LOTD0001204',
      ...BILL,
    },
    B: {
      name: 'Taranglni Freight Limited',
      mail: 'bills@taranglni.example',
      received: '21 Dec, 4:52 pm',
      account: '009361507736',
      ifsc: 'LOTD0007731',
      ...BILL,
    },
  };
  const sub = (v) => v.items.reduce((n, [, q, r]) => n + q * r, 0),
    tax = (v) => Math.round(sub(v) * v.gst),
    total = (v) => sub(v) + tax(v);
  const last4 = (a) => a.slice(-4),
    group = (a) => a.match(/.{4}/g).join(' ');

  /* ---------- The checks: each invoice against the vendor record ---------- */
  const diffAt = (a, b) => {
    const d = [...a].map((c, i) => (c !== b[i] ? i : -1)).filter((i) => i >= 0);
    return a.length === b.length && d.length === 1 ? d[0] : -1;
  };
  const check = (v) => ({
    name: v.name === RECORD.name ? null : { at: diffAt(RECORD.name, v.name) },
    mail: v.mail.split('@')[1] === RECORD.domain ? null : { at: diffAt(RECORD.domain, v.mail.split('@')[1]) },
    bank: v.account === RECORD.account && v.ifsc === RECORD.ifsc ? null : {},
  });
  const FOUND = { A: check(INV.A), B: check(INV.B) };
  const safe = (k) => !Object.values(FOUND[k]).some(Boolean);
  const at = FOUND.B.name.at,
    was = RECORD.name[at],
    now = INV.B.name[at];

  /* ---------- A receipt made only from the invoice, so it is the same every time ---------- */
  const receiptFor = (v) => {
    let s = v.name + v.number + v.account + total(v),
      o = '';
    for (let k = 0; k < 4; k++) {
      let h = 2166136261 ^ (k * 7919);
      for (const c of s) {
        h ^= c.charCodeAt(0);
        h = Math.imul(h, 16777619);
      }
      h ^= h >>> 15;
      h = Math.imul(h, 2246822507);
      h ^= h >>> 13;
      o += (h >>> 0).toString(16).padStart(8, '0');
    }
    return 'sb_' + o;
  };

  /* ---------- State. Every total on the page is worked out from this. ---------- */
  const KEY = 'settlebot-catch-1';
  const fresh = () => ({
    view: 'intro',
    miss: '',
    found: { name: false, bank: false },
    hinted: false,
    held: false,
    tries: 0,
    approved: false,
    cut: 'after',
    phase: 'idle',
    bot: null,
    orders: [],
    stops: 0,
    log: [],
  });
  let S = fresh();
  const save = () => {
    try {
      sessionStorage.setItem(KEY, JSON.stringify(S));
    } catch {}
  };
  try {
    const o = JSON.parse(sessionStorage.getItem(KEY));
    if (o && o.found && Array.isArray(o.orders) && Array.isArray(o.log)) {
      S = { ...fresh(), ...o };
    }
  } catch {}
  if (['sending', 'looking'].includes(S.phase)) {
    S.phase = 'cut';
    S.log.push(['cut', 'The page was reloaded in the middle of the payment. The saved receipt is still here.']);
  }
  const both = () => S.found.name && S.found.bank;
  const sums = () => ({
    held: S.held ? total(INV.B) : 0,
    paid: S.orders.reduce((n, o) => n + o.amount, 0),
    stopped: S.stops * total(INV.A),
  });

  /* ---------- Motion ---------- */
  const mq = matchMedia('(prefers-reduced-motion:reduce)');
  let paused = false;
  const calm = () => paused || mq.matches;
  const go = (el, block = 'start') => el.scrollIntoView({ behavior: calm() ? 'auto' : 'smooth', block });

  /* ---------- Keeping the active field in view ----------
     On narrow screens the guide is pinned over the invoices. --guide tells the stylesheet how much it covers, and the
     fields' scroll margin then keeps them clear of it, for a tap, a hint, Tab and the arrow keys alike. */
  function pin() {
    const guide = $('#guide'),
      over = innerWidth <= 1060 && getComputedStyle(guide).position === 'sticky',
      beside = guide.getBoundingClientRect().left >= $('#sheets').getBoundingClientRect().right;
    root.style.setProperty('--guide', (over && !beside ? guide.offsetHeight + 10 : 0) + 'px');
  }
  function show(el, block = 'nearest') {
    pin();
    if (getComputedStyle($('#guide')).position !== 'static') return go(el, block);
    // The screen is too small for both, so go to the answer. Focus goes along, or Tab would jump back.
    go($('#guide'));
    $('#gh').focus({ preventScroll: true });
  }

  /* ---------- Invoices ---------- */
  const mark = (s, i) => (i < 0 ? s : s.slice(0, i) + '<i class="ch">' + s[i] + '</i>' + s.slice(i + 1));
  const logo =
    '<svg viewBox="0 0 40 40" aria-hidden="true"><rect width="40" height="40" rx="10" fill="#33279a"/><path d="M6 17c5-6 9-6 14 0s9 6 14 0M6 26c5-6 9-6 14 0s9 6 14 0" fill="none" stroke="#a5f8d5" stroke-width="3" stroke-linecap="round"/></svg>';
  const ice = (seed) => {
    let r = seed,
      rnd = () => (r = (r * 16807) % 2147483647) / 2147483647,
      X = 6,
      Y = 9,
      p = [];
    for (let y = 0; y <= Y; y++)
      for (let x = 0; x <= X; x++)
        p.push([(x / X) * 100 + (x % X ? (rnd() - 0.5) * 13 : 0), (y / Y) * 150 + (y % Y ? (rnd() - 0.5) * 13 : 0)]);
    const T = ['#c9b8ff', '#ff9fdc', '#8f86ff', '#fff'];
    let o = '';
    for (let y = 0; y < Y; y++)
      for (let x = 0; x < X; x++) {
        const i = y * (X + 1) + x,
          q = [i, i + 1, i + X + 2, i + X + 1];
        for (const t of rnd() > 0.5
          ? [
              [0, 1, 2],
              [0, 2, 3],
            ]
          : [
              [0, 1, 3],
              [1, 2, 3],
            ]) {
          const v = t.map((n) => p[q[n]]),
            cx = (v[0][0] + v[1][0] + v[2][0]) / 3,
            cy = (v[0][1] + v[1][1] + v[2][1]) / 3;
          o +=
            '<polygon points="' +
            v.map((a) => a.map((n) => n.toFixed(1)).join()).join(' ') +
            '" fill="' +
            T[(rnd() * 4) | 0] +
            '" style="--o:' +
            (0.1 + rnd() * 0.24).toFixed(2) +
            ';--d:' +
            ((Math.hypot(cx - 50, cy - 76) * 5.5) | 0) +
            'ms"/>';
        }
      }
    return '<svg class="ice" viewBox="0 0 100 150" preserveAspectRatio="none" aria-hidden="true">' + o + '</svg>';
  };
  const FIELDS = ['name', 'mail', 'received', 'number', 'total', 'bank'];
  $('#sheets').innerHTML = ['A', 'B']
    .map((k) => {
      const v = INV[k],
        f = (id, key, val, c = '') =>
          '<button class="f ' +
          c +
          '" data-s="' +
          k +
          '" data-f="' +
          id +
          '"><span class="k">' +
          key +
          '</span>' +
          val +
          '</button>';
      const d = v.mail.indexOf('@') + 1;
      return (
        '<article class="sheet" id="s' +
        k +
        '" aria-label="Invoice ' +
        k +
        '"><div class="head">' +
        logo +
        '<div><h2>Invoice ' +
        k +
        '</h2><p>To Palash Foods</p></div></div>' +
        f('name', 'From', '<span class="v">' + mark(v.name, at) + '</span>') +
        f('mail', 'Sent by', '<span class="v">bills@<wbr>' + mark(v.mail.slice(d), FOUND.B.mail.at) + '</span>') +
        f('received', 'Received', '<span class="v">' + v.received + '</span>') +
        f('number', 'Invoice number', '<span class="v">' + v.number + '</span>') +
        '<ul class="items">' +
        v.items
          .map(([n, q, r]) => '<li><span>' + n + ' ×\u00a0' + q + '</span><span>' + inr(q * r) + '</span></li>')
          .join('') +
        '<li><span>GST ' +
        v.gst * 100 +
        '%</span><span>' +
        inr(tax(v)) +
        '</span></li></ul>' +
        f('total', 'Total', '<span class="v">' + inr(total(v)) + '</span>', 'total') +
        f(
          'bank',
          'Pay to account',
          '<span class="v m">' + group(v.account) + '</span><span class="k">Lotus Demo Bank, ' + v.ifsc + '</span>',
        ) +
        '<div class="foot"><button class="pay" data-pay="' +
        k +
        '"></button></div>' +
        (k === 'B' ? ice(77) : '') +
        '<div class="stamp ' +
        (k === 'B' ? 'no' : 'yes') +
        '" aria-hidden="true">' +
        (k === 'B' ? 'Do not pay' : 'Approved') +
        '</div></article>'
      );
    })
    .join('');
  const cell = (s, f) => $('[data-s="' + s + '"][data-f="' + f + '"]');
  const pair = (f, on) => ['A', 'B'].forEach((s) => cell(s, f).classList.toggle('hot', on));
  $('#sheets').addEventListener('pointerover', (e) => {
    const b = e.target.closest('.f');
    if (b) pair(b.dataset.f, true);
  });
  $('#sheets').addEventListener('pointerout', (e) => {
    const b = e.target.closest('.f');
    if (b) pair(b.dataset.f, false);
  });
  $('#sheets').addEventListener('focusin', (e) => {
    const b = e.target.closest('.f');
    if (b) pair(b.dataset.f, true);
  });
  $('#sheets').addEventListener('focusout', (e) => {
    const b = e.target.closest('.f');
    if (b) pair(b.dataset.f, false);
  });
  $('#sheets').addEventListener('keydown', (e) => {
    const b = e.target.closest('.f');
    if (!b || !/^Arrow/.test(e.key)) return;
    e.preventDefault();
    let i = FIELDS.indexOf(b.dataset.f),
      s = b.dataset.s;
    if (e.key === 'ArrowDown') i = Math.min(i + 1, FIELDS.length - 1);
    if (e.key === 'ArrowUp') i = Math.max(i - 1, 0);
    if (e.key === 'ArrowLeft') s = 'A';
    if (e.key === 'ArrowRight') s = 'B';
    pin();
    cell(s, FIELDS[i]).focus();
  });
  $('#sheets').addEventListener('click', (e) => {
    const f = e.target.closest('.f'),
      p = e.target.closest('.pay');
    if (f) pick(f.dataset.f, f);
    if (p) p.dataset.pay === 'B' ? tryB() : openA();
  });

  /* ---------- Act one ---------- */
  function pick(f, el = cell('B', f)) {
    const c = f === 'mail' ? 'name' : f;
    if (c === 'name' || c === 'bank') {
      if (!S.found[c]) koi.kick = 1;
      S.found[c] = true;
      if (both()) S.held = true;
      S.view = c;
    } else {
      S.view = 'miss';
      S.miss = f;
      if (!calm()) {
        el.classList.remove('nope');
        void el.offsetWidth;
        el.classList.add('nope');
      }
    }
    draw();
    show(el);
  }
  function hint() {
    const f = S.found.name ? 'bank' : 'name';
    S.hinted = true;
    pick(f);
  }
  function tryB() {
    const first = !S.held;
    S.found = { name: true, bank: true };
    S.held = true;
    S.tries++;
    S.view = 'blocked';
    koi.kick = 1;
    draw();
    const b = $('#sB');
    if (!first && !calm()) {
      b.classList.remove('thud');
      void b.offsetWidth;
      b.classList.add('thud');
    }
    if (innerWidth <= 1060) show($('#sheets'), 'start');
  }
  function openA() {
    S.view = S.approved ? 'approved' : 'approve';
    draw();
    if (innerWidth <= 1060) show($('#sheets'), 'start');
  }
  function approve() {
    if (!safe('A')) return;
    S.approved = true;
    S.view = 'approved';
    koi.kick = 1;
    draw();
  }
  const toReplay = () => {
    go($('#replay'));
    $('#rh').focus({ preventScroll: true });
  };
  const toStage = () => {
    go($('#stage'));
    $('#gh').focus({ preventScroll: true });
  };

  const VIEW = {
    intro: () => ({
      h: 'Find two differences',
      b: '<p>Tap anything that doesn’t match. Everything else on the two copies is identical, except when they arrived.</p>',
      go: ['Show me one', hint],
    }),
    miss: () => {
      const M = {
        received: ['A different time is normal', '<p>Copy B came three days later. That alone proves nothing.</p>'],
        number: [
          'Same invoice number',
          '<p>Both say <b>' +
            BILL.number +
            '</b>. A copied bill keeps the real number, so this can’t tell you which one is genuine.</p>',
        ],
        total: [
          'Same amount',
          '<p>Both add up: ' +
            BILL.items.map(([, q, r]) => inr(q * r)).join(' + ') +
            ' + ' +
            inr(tax(BILL)) +
            ' GST = <b>' +
            inr(total(BILL)) +
            '</b>. A correct total can still go to the wrong account.</p>',
        ],
      }[S.miss];
      const n = 2 - S.found.name - S.found.bank;
      return {
        h: M[0],
        b: M[1],
        go: n ? ['Show me ' + (n === 2 ? 'one' : 'the last one'), hint] : ['See the decision', () => to('verdict')],
      };
    },
    name: () => ({
      lens: 1,
      h: 'One letter changed',
      b:
        lens(was, now) +
        '<p>The vendor on file is <b>' +
        RECORD.name.split(' ')[0] +
        '</b>. Invoice B says <b>' +
        INV.B.name.split(' ')[0] +
        '</b>. The sender’s address has the same swap.</p>',
      x: rec('name'),
      go: next(),
    }),
    bank: () => ({
      lens: 1,
      h: 'The bank account changed',
      b:
        lens(last4(RECORD.account), last4(INV.B.account), 'num') +
        '<p>Invoice B asks for an account ending <b>' +
        last4(INV.B.account) +
        '</b>. The one on file ends <b>' +
        last4(RECORD.account) +
        '</b>. SettleBot doesn’t accept new bank details just because an invoice says so.</p>',
      x: rec('bank'),
      go: next(),
    }),
    verdict: () => ({
      h: 'Invoice B: do not pay',
      b: why() + '<p>Either one is enough to hold it.</p>',
      go: ['Try to pay it anyway', tryB],
      alt: S.approved ? null : ['Check invoice A', openA],
    }),
    blocked: () => ({
      h: S.tries > 1 ? 'Still blocked' : 'Blocked. Nothing was sent.',
      b:
        why() +
        '<p>SettleBot never creates a payment for a held invoice, so there is nothing to approve. <b>Call the vendor on the number you already have</b>, not one from the invoice.</p>',
      go: S.approved ? ['Go to the payment', toReplay] : ['Now check invoice A', openA],
    }),
    approve: () => ({
      h: 'Invoice A matches the record',
      b:
        '<ul class="why">' +
        [
          ['name', 'Same legal name as the vendor on file'],
          ['mail', 'Sent from the vendor’s own domain'],
          ['bank', 'Same account as on file, ending ' + last4(INV.A.account)],
        ]
          .filter(([k]) => !FOUND.A[k])
          .map(([, t]) => '<li>' + tick + t + '</li>')
          .join('') +
        '</ul>' +
        '<dl class="card"><dt>Pay</dt><dd>' +
        inr(total(INV.A)) +
        '</dd><dt>To</dt><dd>' +
        INV.A.name +
        '</dd><dt>Approval</dt><dd>One person, as it is under ₹1,00,000</dd></dl>',
      go: ['Approve in simulation', approve, 1],
      alt: S.held
        ? null
        : ['Look at invoice B', () => to(S.found.name || S.found.bank ? (S.found.name ? 'name' : 'bank') : 'intro')],
    }),
    approved: () =>
      S.phase === 'paid'
        ? {
            h: 'Approved and paid once',
            b: '<p>The payment below finished with ' + S.orders.length + ' order for ' + inr(sums().paid) + '.</p>',
            go: ['See the payment', toReplay],
            alt: S.held ? null : ['Look at invoice B', () => to('intro')],
          }
        : {
            h: 'Approved, not paid yet',
            b: '<p>Approving gives permission. Sending the money is a separate step, and it’s where a crash can cost you a second payment.</p>',
            go: ['Send it, then cut the power', toReplay, 1],
            alt: S.held ? null : ['Look at invoice B', () => to('intro')],
          },
  };
  const to = (v) => {
    S.view = v;
    draw();
  };
  const next = () => (both() ? ['See the decision', () => to('verdict')] : ['Show me the last one', hint]);
  const lens = (a, b, c = '') =>
    '<div class="lens"><div><strong class="' +
    c +
    '">' +
    a +
    '</strong><span>On file</span></div><div><strong class="' +
    c +
    '">' +
    b +
    '</strong><span>Invoice B</span></div></div>';
  const why = () =>
    '<ul class="why x">' +
    (FOUND.B.name
      ? '<li>' +
        cross +
        '<span>The name copies a vendor on file with one letter changed: “' +
        was +
        '” became “' +
        now +
        '”.</span></li>'
      : '') +
    (FOUND.B.bank
      ? '<li>' +
        cross +
        '<span>The account ends ' +
        last4(INV.B.account) +
        '. The vendor’s ends ' +
        last4(RECORD.account) +
        '.</span></li>'
      : '') +
    '</ul>';
  const rec = (k) => {
    const m = (on, t) => (on ? '<mark>' + t + '</mark>' : t);
    return (
      '<details><summary>See the vendor record</summary><dl class="rec"><dt>Vendor</dt><dd>' +
      RECORD.id +
      '</dd><dt>Name</dt><dd>' +
      m(k === 'name', RECORD.name) +
      '</dd><dt>Domain</dt><dd>' +
      m(k === 'name', RECORD.domain) +
      '</dd><dt>Account</dt><dd>' +
      m(k === 'bank', 'ending ' + last4(RECORD.account)) +
      '</dd><dt>Bank code</dt><dd>' +
      m(k === 'bank', RECORD.ifsc) +
      '</dd><dt>Confirmed</dt><dd>' +
      RECORD.confirmed +
      '</dd></dl></details>'
    );
  };

  let shown = '',
    goF,
    altF;
  function draw() {
    save();
    const V = VIEW[S.view](),
      key = S.view + S.miss + S.tries + S.phase + S.orders.length + both() + S.approved + S.held;
    if (key !== shown) {
      shown = key;
      $('#gh').textContent = V.h;
      $('#gb').innerHTML = V.b;
      $('#gx').innerHTML = V.x || '';
      $('#guide').classList.toggle('has-lens', !!V.lens);
      $('#guide').scrollTop = 0;
    }
    $('#go').textContent = V.go[0];
    $('#go').className = 'btn ' + (V.go[2] ? 'go' : 'fill');
    goF = V.go[1];
    $('#alt').hidden = !V.alt;
    if (V.alt) {
      $('#alt').textContent = V.alt[0];
      altF = V.alt[1];
    }
    for (const [k, t] of [
      ['name', 'One letter'],
      ['bank', 'Bank account'],
    ]) {
      const c = $('#c-' + k),
        g = S.found[k];
      c.disabled = !g;
      c.classList.toggle('got', g);
      c.classList.toggle('on', S.view === k);
      c.lastElementChild.textContent = g ? t : 'Not found yet';
      c.setAttribute('aria-pressed', S.view === k);
      for (const f of k === 'name' ? ['name', 'mail'] : ['bank']) {
        cell('A', f).classList.toggle('ok', g);
        cell('B', f).classList.toggle('bad', g);
      }
    }
    $('#sB').classList.toggle('held', S.held);
    $('#sA').classList.toggle('approved', S.approved);
    $('[data-pay=A]').textContent = S.approved ? (S.orders.length ? 'Paid' : 'Approved') : 'Pay invoice A';
    $('[data-pay=B]').textContent = S.tries ? 'Blocked. Try again' : 'Pay invoice B';
    drawReplay();
  }
  $('#go').onclick = () => goF();
  $('#alt').onclick = () => altF();
  $('#c-name').onclick = () => to('name');
  $('#c-bank').onclick = () => to('bank');

  /* ---------- Act two: receipt first, then the order ---------- */
  const provider = {
    // stands in for a payment provider; keeps its own order book
    find: (r) => S.orders.find((o) => o.receipt === r) || null,
    create(r, amount) {
      if (this.find(r)) throw Error('receipt already used');
      const o = { id: 'order_sim_' + r.slice(-8), receipt: r, amount };
      S.orders.push(o);
      return o;
    },
  };
  const say = (c, t) => {
    S.log.push([c, t]);
    draw();
  };
  let run = 0;
  const busy = () => S.phase === 'sending' || S.phase === 'looking';
  const wait = (ms, r) =>
    new Promise((ok, no) => setTimeout(() => (r === run ? ok() : no(0)), calm() ? Math.min(ms, 350) : ms));
  const tween = (ms, fn, r) =>
    new Promise((ok, no) => {
      if (calm()) {
        fn(1);
        setTimeout(() => (r === run ? ok() : no(0)), 350);
        return;
      }
      const t0 = performance.now();
      (function f(t) {
        if (r !== run) return no(0);
        const p = Math.min(1, Math.max(0, (t - t0) / ms));
        fn(p < 0.5 ? 2 * p * p : 1 - (2 - 2 * p) ** 2 / 2);
        p < 1 ? requestAnimationFrame(f) : ok();
      })(t0);
    });
  const quiet = (f) => async () => {
    try {
      await f();
    } catch (e) {
      if (e) throw e;
    }
  };
  const A = INV.A,
    amt = total(A);

  const sendOrder = async (r) => {
    fx.away = true;
    drawReplay();
    await tween(2400, (p) => (fx.fish = p), r);
    const o = provider.create(S.bot.receipt, amt);
    say('', 'The provider created one order for ' + inr(o.amount) + '.');
    fx.away = false;
    await wait(500, r);
  };
  const confirm = async (r, o, text) => {
    await tween(1100, (p) => (fx.reply = p), r);
    fx.reply = 0;
    S.bot = { ...S.bot, status: 'Paid', order: o.id };
    S.phase = 'paid';
    say('good', text);
  };
  const powerCut = (text) => {
    S.phase = 'cut';
    fx.ping = 0;
    fx.away = false;
    say('cut', text);
  };

  const send = quiet(async () => {
    if (!S.approved || S.phase !== 'idle') return;
    const r = ++run;
    S.phase = 'sending';
    S.bot = { receipt: receiptFor(A), status: 'Started', order: null };
    fx.fish = 0;
    fx.reply = 0;
    say('', 'SettleBot saved a receipt before sending anything.');
    await wait(1100, r);
    if (S.cut === 'before') return powerCut('The power went out before the order left.');
    await sendOrder(r);
    if (S.cut === 'after') {
      await tween(620, (p) => (fx.reply = p * 0.5), r);
      return powerCut(
        'The power went out before the answer arrived. SettleBot doesn’t know if the order went through.',
      );
    }
    await confirm(r, provider.find(S.bot.receipt), 'The answer arrived. The invoice is marked paid.');
  });

  const restart = quiet(async () => {
    if (S.phase !== 'cut') return;
    const r = ++run;
    S.phase = 'looking';
    fx.reply = 0;
    say(
      '',
      'SettleBot is back. It finds the saved receipt, and asks the provider about it before doing anything else.',
    );
    await wait(500, r);
    await tween(1300, (p) => (fx.ping = p), r);
    fx.ping = 0;
    const o = provider.find(S.bot.receipt);
    if (o) return confirm(r, o, 'The provider already has that order. SettleBot records it and sends nothing new.');
    say('', 'The provider has no order with that receipt, so sending it is safe.');
    await wait(600, r);
    await sendOrder(r);
    await confirm(r, provider.find(S.bot.receipt), 'The answer arrived. The invoice is marked paid.');
  });

  const again = quiet(async () => {
    if (S.phase !== 'paid') return;
    const r = ++run;
    if (S.bot.status !== 'Paid' && !provider.find(S.bot.receipt)) return; // never true here: paid means one order exists
    S.stops++;
    say('stop', 'You asked to pay it again. This receipt is already paid, so no order was sent.');
    await tween(1700, (p) => (fx.ghost = p), r);
    fx.ghost = 0;
  });

  function rewind() {
    run++;
    S.phase = 'idle';
    S.bot = null;
    S.orders = [];
    S.stops = 0;
    S.log = [];
    Object.assign(fx, still);
    draw();
  }
  const STEP = {
    idle: () =>
      S.approved
        ? ['Send ' + inr(amt), send, 'Invoice A is approved. Send the payment.']
        : ['Go back to the invoices', toStage, 'Nothing to send yet. A person has to approve an invoice first.'],
    sending: () => [
      'Sending…',
      null,
      S.orders.length
        ? 'The provider has it. Waiting for the answer.'
        : fx.away
          ? 'The order is on its way.'
          : 'Receipt saved. The order goes next.',
    ],
    cut: () => [
      'Restart SettleBot',
      restart,
      S.orders.length ? 'Power cut. Did the payment go through?' : 'Power cut. The order never left.',
    ],
    looking: () => [
      'Checking…',
      null,
      S.orders.length || !fx.away ? '“Do you have an order with this receipt?”' : 'No order there. Sending it once.',
    ],
    paid: () => ['Try to pay again', again, S.stops ? 'Already paid. No second order.' : 'Paid once.'],
  };
  let logN = -1;
  function drawReplay() {
    const [t, f, c] = STEP[S.phase](),
      b = $('#rgo');
    b.textContent = t;
    b.onclick = f;
    b.setAttribute('aria-disabled', !f);
    b.className = 'btn ' + ((S.phase === 'idle' && !S.approved) || S.phase === 'paid' ? 'fill' : 'go');
    if ($('#cap').textContent !== c) $('#cap').textContent = c;
    $('#rback').hidden = S.phase === 'idle';
    $('#cuts').disabled = S.phase !== 'idle';
    for (const i of document.getElementsByName('cut')) i.checked = i.value === S.cut;
    $('#water').classList.toggle('off', S.phase === 'cut');
    $('#bR').textContent = S.bot ? S.bot.receipt : 'None yet';
    $('#bS').textContent = S.bot ? (S.bot.status === 'Paid' ? 'Paid' : 'Started, not confirmed') : 'Nothing sent';
    $('#bS').className = S.bot ? (S.bot.status === 'Paid' ? 'paid' : 'wait') : '';
    $('#bO').textContent = S.bot?.order || (S.bot ? 'Not known yet' : 'None');
    const T = sums();
    $('#pN').textContent = S.orders.length;
    $('#pO').textContent = S.orders.map((o) => o.id).join(', ') || 'None';
    $('#pT').textContent = inr(T.paid);
    if (logN !== S.log.length) {
      logN = S.log.length;
      const l = $('#log');
      l.innerHTML = S.log.length
        ? S.log.map(([c, x]) => '<li class="' + c + '">' + x + '</li>').join('')
        : '<li>Each step will be listed here.</li>';
      l.scrollTop = l.scrollHeight;
    }
    $('#tHeld').textContent = inr(T.held);
    $('#tPaid').textContent = inr(T.paid);
    $('#eH').textContent = inr(T.held);
    $('#eHt').textContent = S.held ? 'held back on invoice B' : 'held back so far';
    $('#eP').textContent = inr(T.paid);
    $('#ePt').textContent = S.orders.length ? 'paid in simulation, in ' + S.orders.length + ' order' : 'paid so far';
    $('#eS').textContent = inr(T.stopped);
    $('#eSt').textContent = S.stops
      ? 'stopped from going out again, in ' + S.stops + (S.stops > 1 ? ' tries' : ' try')
      : 'repeat payments stopped so far';
    const left = [
      !S.held && 'catch invoice B',
      !S.approved && 'approve invoice A',
      S.phase !== 'paid' && 'finish the payment',
      S.phase === 'paid' && !S.stops && 'try to pay it twice',
    ].filter(Boolean);
    $('#say').textContent = left.length
      ? 'Still to do: ' + left.join(', then ') + '.'
      : 'The real bill was paid once. The copy and ' +
        (S.stops > 1 ? S.stops + ' repeat payments' : 'the repeat payment') +
        ' were stopped before any money moved.';
  }
  for (const i of document.getElementsByName('cut'))
    i.onchange = () => {
      S.cut = i.value;
      save();
    };
  $('#rback').onclick = () => {
    rewind();
    $('#rgo').focus();
  };
  const resetAll = () => {
    run++;
    Object.assign(fx, still);
    S = fresh();
    shown = '';
    logN = -1;
    draw();
    go(document.body);
    $('#gh').focus({ preventScroll: true });
  };
  $('#reset').onclick = $('#again').onclick = resetAll;

  /* ---------- The crystal koi: a faceted body on a swimming spine ---------- */
  const NS = 'http://www.w3.org/2000/svg',
    el = (p, n, a = {}) => {
      const e = document.createElementNS(NS, n);
      for (const k in a) e.setAttribute(k, a[k]);
      p.append(e);
      return e;
    };
  const mix = (a, b, t) => a.map((v, i) => v + (b[i] - v) * t),
    rgb = (c) => 'rgb(' + c.map((v) => v | 0).join() + ')';
  const DEEP = [52, 30, 160],
    MID = [136, 112, 255],
    PALE = [222, 210, 255],
    WHITE = [255, 255, 255],
    ROSE = [255, 128, 208],
    MINTC = [140, 245, 205];
  const WID = [
      [0, 0.16],
      [0.04, 0.42],
      [0.1, 0.68],
      [0.18, 0.88],
      [0.28, 1],
      [0.4, 0.97],
      [0.52, 0.82],
      [0.64, 0.62],
      [0.76, 0.42],
      [0.88, 0.26],
      [1, 0.17],
    ],
    U = [-1, -0.52, 0, 0.52, 1];
  function Koi(svg, L) {
    const g = el(svg, 'g'),
      N = WID.length,
      rnd = (() => {
        let r = 4242;
        return () => (r = (r * 16807) % 2147483647) / 2147483647;
      })();
    const fan = (n, o) =>
      Array.from({ length: n }, (_, i) =>
        el(g, 'polygon', {
          fill: rgb(i % 2 ? PALE : MID),
          'fill-opacity': o * (i % 2 ? 0.62 : 1),
          stroke: '#fff',
          'stroke-opacity': 0.35,
          'stroke-width': 0.6,
          'stroke-linejoin': 'round',
        }),
      );
    const tail = fan(12, 0.62),
      pec = [fan(5, 0.6), fan(5, 0.6)],
      pel = [fan(3, 0.5), fan(3, 0.5)],
      tris = [];
    for (let i = 0; i < N - 1; i++)
      for (let j = 0; j < 4; j++) {
        const alt = (i + j) % 2;
        for (const t of alt
          ? [
              [0, 0, 0, 1, 1, 1],
              [0, 0, 1, 1, 1, 0],
            ]
          : [
              [0, 0, 0, 1, 1, 0],
              [0, 1, 1, 1, 1, 0],
            ]) {
          const s = WID[i][0] + 0.04,
            u = (U[j] + U[j + 1]) / 2,
            patch =
              (s > 0.08 && s < 0.2 && Math.abs(u) < 0.9) || (s > 0.34 && s < 0.58 && u < 0.5) || (s > 0.7 && s < 0.84);
          tris.push({
            e: el(g, 'polygon', {
              stroke: '#fff',
              'stroke-opacity': 0.28,
              'stroke-width': 0.5,
              'stroke-linejoin': 'round',
            }),
            t,
            i,
            j,
            u,
            z: rnd() - 0.5,
            patch,
            m: rnd() > 0.86,
          });
        }
      }
    const dorsal = fan(6, 0.72),
      bar = [el(g, 'path'), el(g, 'path')];
    bar.forEach((b) => {
      b.setAttribute('fill', 'none');
      b.setAttribute('stroke', '#e6dcff');
      b.setAttribute('stroke-width', L * 0.006);
      b.setAttribute('stroke-linecap', 'round');
    });
    const eyes = [0, 1].map(() => [
      el(g, 'circle', { r: L * 0.0108, fill: '#0d0830' }),
      el(g, 'circle', { r: L * 0.0034, fill: '#fff' }),
    ]);
    return {
      g,
      pose(t, x, y, a, amp = 1) {
        const M = 40,
          sp = [];
        let px = x + Math.cos(a) * L * 0.42,
          py = y + Math.sin(a) * L * 0.42;
        for (let i = 0; i <= M; i++) {
          const s = i / M,
            h = a + amp * ((0.05 + 0.62 * s * s) * Math.sin(5 * s - t) + 0.05 * Math.sin(t * 0.31));
          sp.push([px, py, h]);
          px -= (Math.cos(h) * L * 0.76) / M;
          py -= (Math.sin(h) * L * 0.76) / M;
        }
        const on = (s, u) => {
          const f = Math.min(s * M, M - 1e-6),
            k = f | 0,
            q = f - k,
            A = sp[k],
            B = sp[k + 1],
            h = A[2];
          return [
            A[0] + (B[0] - A[0]) * q - Math.sin(h) * u * L * 0.118,
            A[1] + (B[1] - A[1]) * q + Math.cos(h) * u * L * 0.118,
            h,
          ];
        };
        const pt = (p) => p[0].toFixed(1) + ',' + p[1].toFixed(1),
          P = WID.map(([s, w]) => U.map((u) => on(s, u * w)));
        for (const q of tris) {
          const [a1, b1, a2, b2, a3, b3] = q.t,
            p1 = P[q.i + a1][q.j + b1],
            p2 = P[q.i + a2][q.j + b2],
            p3 = P[q.i + a3][q.j + b3];
          q.e.setAttribute('points', pt(p1) + ' ' + pt(p2) + ' ' + pt(p3));
          const h = p1[2],
            nx = -Math.sin(h) * q.u,
            ny = Math.cos(h) * q.u,
            li = 0.56 - 0.5 * (nx * 0.45 + ny * 0.9) + q.z * 0.5 + 0.13 * Math.sin(t * 0.9 + q.i * 0.8 + q.z * 6);
          let c = li < 0.5 ? mix(DEEP, MID, li * 2) : mix(MID, PALE, Math.min(1, (li - 0.5) * 2));
          if (q.patch) c = mix(c, ROSE, 0.58);
          if (q.m) c = mix(c, MINTC, 0.5);
          if (li > 0.93) c = mix(c, WHITE, 0.7);
          q.e.setAttribute('fill', rgb(c.map((v) => Math.max(0, Math.min(255, v)))));
        }
        const spread = (set, o, dir, wide, len, curve) => {
          const n = set.length;
          let last;
          for (let i = 0; i <= n; i++) {
            const k = i / n,
              an = dir + (k - 0.5) * wide,
              l = len * curve(k),
              p = [o[0] + Math.cos(an) * l, o[1] + Math.sin(an) * l];
            if (i) set[i - 1].setAttribute('points', pt(o) + ' ' + pt(last) + ' ' + pt(p));
            last = p;
          }
        };
        const e = on(0.985, 0),
          lag = amp * 0.5 * Math.sin(5.6 - t);
        spread(
          tail,
          e,
          e[2] + Math.PI + lag * 0.6,
          1.5,
          L * 0.36,
          (k) => 0.62 + 0.4 * Math.abs(k - 0.5) * 2 + 0.05 * Math.sin(t + k * 9),
        );
        [-1, 1].forEach((s, i) => {
          const f = 0.2 * Math.sin(t * 0.7 + i * 1.4),
            o = on(0.22, s * 0.8),
            o2 = on(0.55, s * 0.66);
          spread(
            pec[i],
            o,
            o[2] + s * (1.95 + f * amp),
            1.0,
            L * 0.25,
            (k) => 0.66 + 0.36 * Math.sin(Math.PI * (s > 0 ? k * 0.8 + 0.2 : 1 - k * 0.8)),
          );
          spread(pel[i], o2, o2[2] + s * (2.35 + f * 0.5), 0.7, L * 0.125, () => 1);
        });
        for (let i = 0; i < 6; i++) {
          const s1 = 0.3 + i * 0.048,
            s2 = s1 + 0.048,
            w = amp * 0.3 * Math.sin(5 * s1 - t - 0.6),
            hh = (k) => 0.44 * Math.sin(Math.PI * (0.12 + (0.8 * k) / 6)) + 0.05;
          dorsal[i].setAttribute(
            'points',
            [on(s1, 0), on(s2, 0), on(s2 + 0.045, (0.62 + w) * hh(i + 1)), on(s1 + 0.045, (0.62 + w) * hh(i))]
              .map(pt)
              .join(' '),
          );
        }
        [-1, 1].forEach((s, i) => {
          const o = on(0.075, s * 0.5);
          eyes[i][0].setAttribute('cx', o[0]);
          eyes[i][0].setAttribute('cy', o[1]);
          eyes[i][1].setAttribute('cx', o[0] + L * 0.003);
          eyes[i][1].setAttribute('cy', o[1] - L * 0.005);
          const m = on(0.012, s * 0.2),
            h = m[2],
            w = 0.12 * Math.sin(t * 0.8 + i),
            q = (f, d) => [
              m[0] + Math.cos(h) * L * f - Math.sin(h) * L * d * s,
              m[1] + Math.sin(h) * L * f + Math.cos(h) * L * d * s,
            ];
          bar[i].setAttribute('d', 'M' + pt(m) + 'Q' + pt(q(0.045, 0.02)) + ' ' + pt(q(0.035 + w * 0.05, 0.062)));
        });
      },
    };
  }

  /* Lily pads: faceted leaves with a notch */
  const pad = (svg, x, y, r, rot, c1, c2, o = 1) => {
    const g = el(svg, 'g', { opacity: o }),
      n = 16,
      gap = 0.34;
    let k = [];
    for (let i = 0; i <= n; i++) {
      const a = rot + gap / 2 + ((Math.PI * 2 - gap) * i) / n,
        q = r * (1 + 0.03 * Math.sin(i * 2.3));
      k.push([x + Math.cos(a) * q, y + Math.sin(a) * q]);
    }
    for (let i = 0; i < n; i++)
      el(g, 'polygon', {
        points: [[x, y], k[i], k[i + 1]].map((p) => p.map((v) => v.toFixed(1)).join()).join(' '),
        fill: i % 2 ? c1 : c2,
        stroke: '#b9adff',
        'stroke-opacity': 0.22,
        'stroke-width': 0.8,
        'stroke-linejoin': 'round',
      });
    return g;
  };
  const rings = (svg, x, y, rs, c = '#c9bcff') =>
    rs.map((r, i) =>
      el(svg, 'ellipse', {
        cx: x,
        cy: y,
        rx: r,
        ry: r * 0.92,
        fill: 'none',
        stroke: c,
        'stroke-opacity': 0.26 - 0.05 * i,
        'stroke-width': 1.2,
      }),
    );

  /* Stage pond */
  const koi = { kick: 0, t: 1.2 };
  function buildPond() {
    const s = $('#pond'),
      w = s.clientWidth,
      h = s.clientHeight;
    s.replaceChildren();
    s.setAttribute('viewBox', '0 0 ' + w + ' ' + h);
    const big = w > 1060,
      L = big ? Math.min(680, w * 0.47) : w > 640 ? Math.min(430, w * 0.5) : Math.min(230, w * 0.48),
      x = big ? w * 0.65 : w > 640 ? w * 0.77 : w * 0.83,
      base = $('#sheets').offsetTop + $('#sheets').offsetHeight,
      y = big ? base + 108 : w > 640 ? 104 : 36;
    if (big) {
      pad(s, w * 0.99, base + 170, 170, 2.4, '#2a2f8f', '#23267c', 0.75);
      pad(s, w * 0.06, base + 225, 150, 4.6, '#2b2a8a', '#24206f', 0.7);
    }
    pad(s, w * (big ? 0.36 : 0.99), big ? 64 : h * 0.2, big ? 74 : 60, 1.2, '#2f2f98', '#282683', 0.55);
    el(s, 'ellipse', { cx: x, cy: y, rx: L * 0.8, ry: L * 0.6, fill: 'url(#glow)' });
    rings(s, x, y, [L * 0.5, L * 0.68, L * 0.9, L * 1.16]);
    Object.assign(koi, { fish: Koi(s, L), x, y, a: big ? 3.24 : w > 640 ? 2.8 : 2.95, big });
    koi.fish.pose(koi.t, x, y, koi.a);
  }

  /* Replay water */
  const still = { fish: 0, reply: 0, ping: 0, ghost: 0, away: false },
    fx = { ...still };
  let sc = {};
  function buildScene() {
    const s = $('#scene'),
      w = s.clientWidth,
      h = s.clientHeight,
      r = Math.min(118, w * 0.17, h * 0.31),
      lx = Math.max(r * 1.4, w * 0.12),
      rx = w - lx,
      y = h * (w < 600 ? 0.68 : 0.62);
    s.replaceChildren();
    s.setAttribute('viewBox', '0 0 ' + w + ' ' + h);
    for (let i = 0; i < 5; i++) {
      const yy = h * (0.3 + i * 0.16);
      el(s, 'path', {
        d:
          'M-20 ' +
          yy +
          'C' +
          w * 0.25 +
          ' ' +
          (yy - 34) +
          ' ' +
          w * 0.35 +
          ' ' +
          (yy + 40) +
          ' ' +
          w * 0.55 +
          ' ' +
          (yy + 4) +
          'S' +
          w * 0.85 +
          ' ' +
          (yy - 30) +
          ' ' +
          (w + 20) +
          ' ' +
          (yy + 10),
        fill: 'none',
        stroke: '#d8cfff',
        'stroke-opacity': 0.09,
        'stroke-width': i % 2 ? 2 : 5,
      });
    }
    if (w > 800) {
      pad(s, w * 0.47, h * 1.04, 64, 5, '#2a2a8c', '#232078', 0.6);
      pad(s, w * 0.62, h * 0.98, 34, 3, '#2f2f98', '#272582', 0.6);
    }
    const lg = el(s, 'circle', { cx: lx, cy: y, r: r * 1.5, fill: 'url(#glow)' }),
      rg = el(s, 'circle', { cx: rx, cy: y, r: r * 1.5, fill: 'url(#glowM)' });
    pad(s, lx, y, r, 0.1, '#3a3fae', '#2f3197');
    pad(s, rx, y, r, 2.9, '#2c6a86', '#275a7d');
    const wire = el(s, 'path', {
      d: 'M' + (lx + r) + ' ' + y + 'Q' + w / 2 + ' ' + (y - h * 0.16) + ' ' + (rx - r) + ' ' + y,
      fill: 'none',
      stroke: '#cfc4ff',
      'stroke-opacity': 0.4,
      'stroke-width': 1.5,
      'stroke-dasharray': '2 9',
      'stroke-linecap': 'round',
    });
    const orb = el(s, 'g');
    el(orb, 'circle', { cx: lx, cy: y, r: r * 0.34, fill: 'url(#orbG)' });
    el(orb, 'path', {
      d: 'M' + (lx - r * 0.15) + ' ' + (y + r * 0.01) + 'l' + r * 0.1 + ' ' + r * 0.1 + ' ' + r * 0.2 + ' ' + -r * 0.22,
      fill: 'none',
      stroke: '#fff',
      'stroke-width': r * 0.055,
      'stroke-linecap': 'round',
      'stroke-linejoin': 'round',
    });
    const note = el(s, 'g'),
      nw = r * 0.62,
      nx = lx - nw / 2,
      ny = y + r * 0.42;
    el(note, 'path', {
      d:
        'M' +
        nx +
        ' ' +
        ny +
        'h' +
        nw +
        'v' +
        r * 0.36 +
        'l' +
        -nw / 6 +
        ' ' +
        -r * 0.07 +
        ' ' +
        -nw / 6 +
        ' ' +
        r * 0.07 +
        ' ' +
        -nw / 6 +
        ' ' +
        -r * 0.07 +
        ' ' +
        -nw / 6 +
        ' ' +
        r * 0.07 +
        ' ' +
        -nw / 6 +
        ' ' +
        -r * 0.07 +
        ' ' +
        -nw / 6 +
        ' ' +
        r * 0.07 +
        'z',
      fill: '#fbf9ff',
    });
    el(note, 'path', {
      d:
        'M' +
        (nx + nw * 0.16) +
        ' ' +
        (ny + r * 0.11) +
        'h' +
        nw * 0.68 +
        'M' +
        (nx + nw * 0.16) +
        ' ' +
        (ny + r * 0.2) +
        'h' +
        nw * 0.42,
      stroke: '#5a50b8',
      'stroke-width': r * 0.035,
      'stroke-linecap': 'round',
    });
    const ping = el(s, 'circle', { r: 13, fill: 'none', stroke: '#fff', 'stroke-width': 3 }),
      ping2 = el(s, 'circle', { r: 5, fill: '#fff' }),
      rep = el(s, 'circle', { r: 7, fill: '#7cf0bd' }),
      rep2 = el(s, 'circle', { r: 15, fill: 'none', stroke: '#7cf0bd', 'stroke-width': 2, 'stroke-opacity': 0.6 });
    const L = Math.min(210, w * 0.33),
      fish = Koi(s, L),
      ghost = Koi(s, L);
    ghost.g.querySelectorAll('polygon').forEach((p) => {
      p.setAttribute('stroke', '#ffb3e3');
      p.setAttribute('stroke-opacity', 0.9);
    });
    const wall = el(s, 'circle', { cx: lx, cy: y, r: r * 1.32, fill: 'none', stroke: '#7cf0bd', 'stroke-width': 5 }),
      wall2 = el(s, 'circle', { cx: lx, cy: y, r: r * 1.32, fill: 'none', stroke: '#7cf0bd', 'stroke-width': 1.5 });
    sc = {
      w,
      h,
      r,
      lx,
      rx,
      y,
      wire,
      orb,
      note,
      ping,
      ping2,
      rep,
      rep2,
      fish,
      ghost,
      wall,
      wall2,
      lg,
      rg,
      t: sc.t || 0,
    };
    paintScene();
  }
  const curve = (p) => {
    const x0 = sc.lx + sc.r,
      x2 = sc.rx - sc.r,
      q = 1 - p;
    return [
      q * q * x0 + (2 * q * p * sc.w) / 2 + p * p * x2,
      q * q * sc.y + 2 * q * p * (sc.y - sc.h * 0.16) + p * p * sc.y,
    ];
  };
  const swim = (p) => {
    const x = sc.lx + (sc.rx - sc.lx) * p,
      y = sc.y + Math.sin(p * Math.PI * 2) * -sc.h * 0.09 - Math.sin(p * Math.PI) * sc.h * 0.03,
      d = 0.01,
      p2 = Math.min(1, p + d),
      p1 = p2 - d,
      f = (q) => [
        sc.lx + (sc.rx - sc.lx) * q,
        sc.y + Math.sin(q * Math.PI * 2) * -sc.h * 0.09 - Math.sin(q * Math.PI) * sc.h * 0.03,
      ],
      A = f(p1),
      B = f(p2);
    return [x, y, Math.atan2(B[1] - A[1], B[0] - A[0])];
  };
  const fade = (e, o) => e.setAttribute('opacity', o),
    put = (e, [x, y]) => {
      e.setAttribute('cx', x);
      e.setAttribute('cy', y);
    };
  function paintScene() {
    if (!sc.w) return;
    const has = S.orders.length > 0,
      p = has ? 1 : fx.fish,
      [x, y, a] = swim(p);
    const moving = S.phase === 'sending' || S.phase === 'looking';
    fade(sc.fish.g, has ? 1 : moving && p > 0 ? Math.min(1, p * 7) : 0);
    if (has || p > 0)
      sc.fish.pose(sc.t * (moving && !has ? 1.9 : 1), x, y, a + (p >= 1 ? -0.12 : 0), moving && !has ? 1.25 : 0.7);
    fade(sc.lg, S.phase === 'cut' ? 0 : 1);
    fade(sc.orb, S.phase === 'cut' ? 0.28 : 1);
    fade(sc.note, S.bot ? 1 : 0);
    fade(sc.rg, has ? 1 : 0.35);
    fade(sc.wire, S.phase === 'cut' ? 0.25 : 1);
    fade(sc.ping, fx.ping ? 1 : 0);
    fade(sc.ping2, fx.ping ? 1 : 0);
    if (fx.ping) {
      put(sc.ping, curve(fx.ping));
      put(sc.ping2, curve(fx.ping));
      sc.ping.setAttribute('r', 12 + 4 * Math.sin(sc.t * 3));
    }
    fade(sc.rep, fx.reply ? 1 : 0);
    fade(sc.rep2, fx.reply ? 1 : 0);
    if (fx.reply) {
      put(sc.rep, curve(1 - fx.reply));
      put(sc.rep2, curve(1 - fx.reply));
    }
    const G = fx.ghost,
      stop = S.phase === 'paid' && S.stops > 0;
    fade(sc.ghost.g, G ? (G < 0.45 ? Math.min(0.75, G * 4) : Math.max(0, 0.75 - (G - 0.45) * 2.2)) : 0);
    if (G) {
      const k = G < 0.45 ? G / 0.45 : 1 - (G - 0.45) * 0.5;
      sc.ghost.pose(sc.t * 2, sc.lx + sc.r * (0.1 + 0.62 * k), sc.y - sc.r * 0.06, -0.08, 1.2);
    }
    fade(sc.wall, stop ? (G ? Math.min(1, G * 4) : 0.55) : 0);
    fade(sc.wall2, G > 0.4 ? 1 - (G - 0.4) / 0.6 : 0);
    if (G > 0.4) sc.wall2.setAttribute('r', sc.r * (1.32 + (G - 0.4) * 0.9));
  }

  /* One clock for both ponds; it runs only for what is on screen */
  const seen = { pond: true, scene: false };
  const io = new IntersectionObserver((es) => es.forEach((e) => (seen[e.target.id] = e.isIntersecting)));
  io.observe($('#pond'));
  io.observe($('#scene'));
  let last = 0;
  function clock(n) {
    requestAnimationFrame(clock);
    if (n - last < 22) return;
    const d = Math.min(0.05, (n - last) / 1000);
    last = n;
    if (!calm()) {
      if (seen.pond && koi.fish) {
        koi.kick *= 0.965;
        koi.t += d * (1.7 + koi.kick * 7);
        const t = koi.t;
        koi.fish.pose(
          t,
          koi.x + Math.sin(t * 0.16) * (koi.big ? 16 : 8),
          koi.y + Math.cos(t * 0.13) * 9,
          koi.a + Math.sin(t * 0.11) * 0.06,
          1 + koi.kick * 0.35,
        );
      }
      sc.t = (sc.t || 0) + d * 2.4;
    }
    if (seen.scene) paintScene();
  }
  let rw = 0;
  const ro = new ResizeObserver(() => {
    pin();
    const w = innerWidth * 10000 + $('#stage').clientHeight;
    if (w !== rw) {
      const W = innerWidth;
      if (W !== ((rw / 10000) | 0)) buildScene();
      rw = w;
      buildPond();
    }
  });
  draw();
  buildPond();
  buildScene();
  ro.observe($('#stage'));
  ro.observe($('#guide'));
  requestAnimationFrame(clock);

  $('#motion').onclick = (e) => {
    paused = !paused;
    root.classList.toggle('still', paused);
    const b = $('#motion');
    b.setAttribute('aria-pressed', paused);
    b.lastElementChild.textContent = paused ? 'Resume motion' : 'Pause motion';
    b.querySelector('path').setAttribute('d', paused ? 'M5 3l8 5-8 5z' : 'M5.500 3v10M10.500 3v10');
  };
})();
