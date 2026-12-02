"""The locked long-call screener page (docs/options.html).

The HTML is a fixed shell; every number lives in a sealed box (see
lockbox.py) that the browser opens with the private key from the owner's
bookmark link (#k=...). The browser then applies the owner's rule with
the viewer's own date, like the spreadsheet's TODAY().
"""
from __future__ import annotations

import json

from ..data_layer.options_leaps import (BENCH_MONTHS, BENCH_RATE, MAX_STRIKE_X, MIN_MONTHS,
                                        OLD_DAYS, price_day)
from .lockbox import seal


def payload(dataset: dict) -> dict:
    """Only what the page shows, as compact arrays."""
    st, short, none, err = [], [], [], []
    for s in dataset.get("stocks", []):
        status = s.get("status")
        if status == "ok":
            st.append({"s": s["s"], "c": s["c"], "n": s.get("n") or "", "p": s["p"],
                       "pt": s.get("pt"), "pd": price_day(s), "dy": s.get("dy") or 0, "x": s["x"],
                       "k": [[r["k"], r["r"], r["td"], r["v"], r["oi"], r["b"], r["a"], r["pc"]]
                             for r in s["rows"]]})
        elif status == "short":
            short.append([s["s"], s.get("x"), s.get("m")])
        elif status == "none":
            none.append(s["s"])
        elif s.get("s"):
            err.append([s["s"], s.get("why") or "error"])
    return {"built": dataset.get("built_at"), "snap": dataset.get("snapshot"),
            "rule": {"rate": BENCH_RATE, "per": BENCH_MONTHS, "min": MIN_MONTHS,
                     "old": OLD_DAYS, "maxk": MAX_STRIKE_X},
            "st": st, "short": short, "none": none, "err": err}


def render(dataset: dict, pub_key: str) -> str:
    box = seal(payload(dataset), pub_key)
    box_json = json.dumps(box, separators=(",", ":")).replace("</", "<\\/")
    return PAGE.replace("{{BOX}}", box_json).replace("{{CSS}}", CSS).replace("{{JS}}", JS)


def render_status(dataset: dict) -> str:
    """Plaintext counts for the health check (no symbols, no prices)."""
    keep = ("built_at", "snapshot", "counts", "us_symbols", "requests", "throttled", "stopped",
            "elapsed_sec")
    return json.dumps({k: dataset.get(k) for k in keep}, indent=1) + "\n"


CSS = """
:root{
  --bg:#0a0e17; --card:#0f1923; --card2:#0c141d; --line:#1e2d3d; --line2:#152233;
  --ink:#e8e6e3; --ink2:#8899aa; --muted:#6b7d8e; --faint:#4a5568; --accent:#ff9800;
  --pass:#0ca30c; --fail:#e66767; --up:#00e676; --down:#ff6b6b;
  color-scheme: dark;
}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:"SF Mono","Cascadia Mono","Fira Code","Consolas",monospace;
  max-width:1040px;margin:0 auto;padding:1rem;color:var(--ink);background:var(--bg);line-height:1.45}
header{margin-bottom:.8rem;border-bottom:1px solid var(--line);padding-bottom:.7rem}
h1{font-size:1.1rem;color:var(--accent);letter-spacing:.06em;text-transform:uppercase}
.meta{color:var(--muted);font-size:.74rem;margin-top:.25rem}
.meta strong{color:var(--ink2);font-weight:600}
nav{margin-top:.5rem;font-size:.78rem}
nav a{color:var(--accent);text-decoration:none;margin-right:.75rem;border-bottom:1px dotted #ff980050}
.card{background:var(--card);border:1px solid var(--line);border-radius:4px;margin-bottom:.6rem;padding:.6rem .7rem}
.rule{font-size:.72rem;color:var(--ink2)}
.rule b{color:var(--ink);font-weight:600}
.rule code{color:var(--ink);font:inherit}
.lock{font-size:.85rem;color:var(--ink2);padding:1.2rem .8rem;text-align:center}
.lock b{color:var(--ink)}
.lock button{margin-top:.8rem}
.ctl{display:flex;flex-wrap:wrap;gap:.45rem .8rem;align-items:center;margin:.2rem 0 .6rem}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:4px;overflow:hidden}
.seg button{font:inherit;font-size:.72rem;background:var(--card);color:var(--ink2);border:0;
  padding:.3rem .55rem;cursor:pointer;border-right:1px solid var(--line)}
.seg button:last-child{border-right:0}
.seg button[aria-pressed="true"]{background:#1a2733;color:var(--ink);box-shadow:inset 0 -2px 0 var(--accent)}
select,input[type=search],button.plain{font:inherit;font-size:.72rem;background:var(--card);color:var(--ink2);
  border:1px solid var(--line);border-radius:4px;padding:.28rem .45rem}
button.plain{cursor:pointer}
label.tg{font-size:.72rem;color:var(--ink2);display:inline-flex;gap:.3rem;align-items:center;cursor:pointer}
.sum{font-size:.78rem;color:var(--ink2);margin-bottom:.5rem}
.sum b{color:var(--ink)}
.tscroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:.74rem}
th{color:var(--muted);font-weight:600;text-align:right;padding:.3rem .4rem;border-bottom:1px solid var(--line);
  white-space:nowrap;font-size:.66rem}
td{padding:.32rem .4rem;text-align:right;border-bottom:1px solid var(--line2);white-space:nowrap;
  font-variant-numeric:tabular-nums}
th:first-child,td:first-child{text-align:left}
tr.st{cursor:pointer}
tr.st:hover td,tr.st:focus-visible td{background:#132130;outline:none}
tr.st.open td{background:#132130}
tr.none td{color:var(--muted)}
.sym{font-weight:700;color:var(--ink)}
.nm{color:var(--muted);font-size:.64rem;max-width:12rem;overflow:hidden;text-overflow:ellipsis;display:block}
.tag{display:inline-block;font-size:.56rem;font-weight:700;width:1rem;text-align:center;border-radius:3px;
  margin-right:.3rem;vertical-align:1px}
.tag.H{background:#1a3a2a;color:#69f0ae;border:1px solid #2e7d53}
.tag.W{background:#1a2a3a;color:#42a5f5;border:1px solid #1565c0}
.ok{color:var(--up)} .bad{color:var(--down)} .dim{color:var(--muted)}
.chip{display:inline-block;font-size:.6rem;font-weight:700;padding:0 .3rem;border-radius:3px;border:1px solid}
.chip.p{color:#69f0ae;border-color:#2e7d53;background:#1a3a2a}
.chip.f{color:#ff8a80;border-color:#7d2e2e;background:#3a1a1a}
.chip.o{color:var(--accent);border-color:#7a4a00;background:#2a1d0a}
.chip.n{color:var(--ink2);border-color:var(--line);background:var(--card2);font-weight:600}
td .chip{margin-left:.15rem}
.detail td .chip{margin-left:0}
button.link{font:inherit;background:none;border:0;padding:0;color:var(--muted);cursor:pointer;text-decoration:underline dotted}
td.detail{padding:.5rem .4rem .8rem;background:var(--card2);text-align:left;white-space:normal}
.detail table{font-size:.7rem}
.detail tr.cut td{background:#1a2a1a}
.detail tr.old td{color:var(--muted)}
.dnote{font-size:.68rem;color:var(--ink2);margin:.1rem 0 .45rem}
.dnote b{color:var(--ink);font-weight:600}
.chart svg{display:block;width:100%;height:auto;overflow:visible}
.chart .ax{stroke:var(--line);stroke-width:1}
.chart .bl{stroke:var(--accent);stroke-width:1.3;stroke-dasharray:5 4}
.chart .cl{stroke:var(--ink2);stroke-width:1;stroke-dasharray:2 3}
.chart text{fill:var(--muted);font-size:10px;font-family:inherit}
.chart text.bt{fill:var(--accent)}
.chart .dp{fill:var(--pass)} .chart .df{fill:var(--fail)}
.chart .old{fill:none;stroke-width:1.4} .chart .old.dp{stroke:var(--pass)} .chart .old.df{stroke:var(--fail)}
details.skip{font-size:.72rem;color:var(--ink2);margin-top:.6rem}
details.skip summary{cursor:pointer;color:var(--ink2)}
details.skip p{margin:.35rem 0 0 .9rem;line-height:1.6}
footer{color:var(--faint);font-size:.66rem;margin-top:1rem;border-top:1px solid var(--line);padding-top:.5rem}
@media (max-width:600px){
  body{padding:.7rem .6rem}
  .hm{display:none}
  td,th{padding:.3rem .2rem}
  .nm{max-width:5.5rem}
}
@media (max-width:340px){ .pk{display:none} .nm{max-width:4.3rem} }
"""

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<meta name="referrer" content="no-referrer">
<title>Long calls</title>
<style>{{CSS}}</style>
</head>
<body>
<header>
  <h1>Long calls</h1>
  <div class="meta" id="meta">Locked page</div>
  <nav><a href="./index.html">&larr; Daily briefing</a><a href="./13f.html">13F net flow</a><a href="./manage.html">Manage tickers</a></nav>
</header>
<main id="main">
  <div class="card lock" id="lock">
    <div>&#128274; <b>This page is locked.</b></div>
    <div style="margin-top:.4rem">Open it with your bookmarked link &mdash; the one ending in <b>#k=&hellip;</b></div>
    <noscript><p style="margin-top:.6rem">It needs JavaScript to unlock.</p></noscript>
  </div>
</main>
<footer>Personal tool. Option prices are Yahoo last trades (15-min delayed); not investment advice.</footer>
<script type="application/json" id="box">{{BOX}}</script>
<script>{{JS}}</script>
</body>
</html>
"""

JS = r"""
'use strict';
var LS = 'stockmon.options.k', INFO = 'stock-mon page lock v1';
var D = null, CW = 0, st = {grp: 'all', pass: true, sort: 'lev', q: '', open: {}};

function $(id){ return document.getElementById(id); }
function el(tag, cls, txt){ var e = document.createElement(tag); if (cls) e.className = cls; if (txt != null) e.textContent = txt; return e; }
function clear(e){ while (e.firstChild) e.removeChild(e.firstChild); return e; }
function ub64(s){ s = s.replace(/-/g, '+').replace(/_/g, '/'); while (s.length % 4) s += '=';
  var b = atob(s), a = new Uint8Array(b.length); for (var i = 0; i < b.length; i++) a[i] = b.charCodeAt(i); return a; }
function b64u(a){ var s = ''; for (var i = 0; i < a.length; i++) s += String.fromCharCode(a[i]);
  return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, ''); }
function lsGet(){ try { return localStorage.getItem(LS); } catch (e) { return null; } }
function lsSet(v){ try { if (v) localStorage.setItem(LS, v); else localStorage.removeItem(LS); } catch (e) {} }
function hashKey(){ var m = /(?:^#|&)k=([A-Za-z0-9_-]{40,60})/.exec(location.hash || ''); return m ? m[1] : null; }

async function openBox(d){
  var box = JSON.parse($('box').textContent), S = crypto.subtle, pub = ub64(box.pub);
  var priv = await S.importKey('jwk', {kty: 'EC', crv: 'P-256', ext: true, d: d,
      x: b64u(pub.slice(1, 33)), y: b64u(pub.slice(33, 65))},
    {name: 'ECDH', namedCurve: 'P-256'}, false, ['deriveBits']);
  var epk = await S.importKey('raw', ub64(box.epk), {name: 'ECDH', namedCurve: 'P-256'}, false, []);
  var bits = await S.deriveBits({name: 'ECDH', public: epk}, priv, 256);
  var hk = await S.importKey('raw', bits, 'HKDF', false, ['deriveKey']);
  var key = await S.deriveKey({name: 'HKDF', hash: 'SHA-256', salt: ub64(box.salt), info: new TextEncoder().encode(INFO)},
    hk, {name: 'AES-GCM', length: 256}, false, ['decrypt']);
  var ct = Uint8Array.from(atob(box.ct), function(c){ return c.charCodeAt(0); });
  var plain = await S.decrypt({name: 'AES-GCM', iv: ub64(box.iv)}, key, ct);
  var txt = await new Response(new Blob([plain]).stream().pipeThrough(new DecompressionStream('gzip'))).text();
  return JSON.parse(txt);
}

function showLock(msg, canForget){
  var box = clear($('lock'));
  box.appendChild(el('div', null, '\u{1F512} ')).appendChild(el('b', null, 'This page is locked.'));
  box.appendChild(el('div', null, msg)).style.marginTop = '.4rem';
  if (canForget) {
    var b = el('button', 'plain', 'Forget the key saved on this device');
    b.onclick = function(){ lsSet(null); showLock('Saved key removed. Open the page with your bookmarked link.', false); };
    box.appendChild(b);
  }
}

// ---- the owner's rule ------------------------------------------------------
function ymd(s){ var p = s.split('-'); return [+p[0], +p[1], +p[2]]; }   // never new Date('YYYY-MM-DD'): that's UTC
function localToday(){ var n = new Date(); return [n.getFullYear(), n.getMonth() + 1, n.getDate()]; }
function datedif(a, b){   // Excel DATEDIF(a, b, "M"); null = #NUM!
  if (b[0] < a[0] || (b[0] === a[0] && (b[1] < a[1] || (b[1] === a[1] && b[2] < a[2])))) return null;
  var m = (b[0] - a[0]) * 12 + (b[1] - a[1]);
  return b[2] < a[2] ? m - 1 : m;
}
function iso(a){ return a[0] + '-' + ('0' + a[1]).slice(-2) + '-' + ('0' + a[2]).slice(-2); }
function dayNum(a){ return Date.UTC(a[0], a[1] - 1, a[2]) / 864e5; }
function evalStock(s, today){
  var months = datedif(today, ymd(s.x)), R = D.rule;
  var bench = months == null ? -1 : R.rate / R.per * months;
  var snap = s.pd ? ymd(s.pd) : today;
  var rows = s.k.map(function(a){
    var age = a[2] ? dayNum(snap) - dayNum(ymd(a[2])) : null;
    var cost = (a[1] - (s.p - a[0])) / s.p;
    return {k: a[0], r: a[1], td: a[2], v: a[3], oi: a[4], b: a[5], a: a[6], pc: a[7],
            cost: cost, pass: cost < bench, age: age, old: age == null || age > R.old,
            mv: a[7] ? s.p / a[7] - 1 : null};
  });
  // Same as cutoff() in options_leaps.py: the cut-off comes from recent
  // trades (all, if none is recent); any strike under the benchmark, however
  // old its trade, still makes the stock pass, but only as "weak".
  var use = rows.filter(function(r){ return !r.old; });
  if (!use.length) use = rows;
  var cut = null, broken = false, best = null, top = null;
  use.forEach(function(r){
    if (r.pass) { if (broken) r.odd = true; else cut = r; } else broken = true;
  });
  rows.forEach(function(r){
    if (!best || r.cost < best.cost) best = r;
    if (r.pass && (!top || r.k > top.k)) top = r;
  });
  if (cut) top = cut;
  return {s: s, months: months, bench: bench, rows: rows, cut: cut, top: top, best: best,
          kind: !top ? 'none' : top === cut && !cut.old ? 'cut' : 'weak',
          eligible: months != null && months >= R.min};
}

// ---- formatting ------------------------------------------------------------
var MON = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
function pct(x, d){ return x == null || isNaN(x) ? '—' : (x * 100).toFixed(d == null ? 2 : d) + '%'; }
function spct(x){ return x == null || isNaN(x) ? '—' : (x >= 0 ? '+' : '') + (x * 100).toFixed(1) + '%'; }
function usd(x){ return x == null ? '—' : x >= 1000 ? x.toFixed(0) : x >= 100 ? x.toFixed(1) : x.toFixed(2); }
function kfmt(k){ return k % 1 ? k.toFixed(1) : String(k); }
function dfmt(s, yr){ if (!s) return '—'; var a = ymd(s); return MON[a[1] - 1] + ' ' + a[2] + (yr ? ', ' + a[0] : ''); }
function xfmt(s){ var a = ymd(s); return MON[a[1] - 1] + ' ' + a[0]; }
function nfmt(n){ return n == null ? '—' : n >= 1e4 ? Math.round(n / 1e3) + 'k' : String(Math.round(n)); }
function ago(age){ return age == null ? '' : age <= 0 ? 'same day' : age + 'd ago'; }
function etTime(iso){
  try { return new Date(iso).toLocaleString('en-US', {timeZone: 'America/New_York', month: 'short', day: 'numeric',
    hour: 'numeric', minute: '2-digit'}) + ' New York'; } catch (e) { return iso; }
}

// ---- page ------------------------------------------------------------------
function render(){
  var fid = document.activeElement && document.activeElement.id;
  var main = $('main');
  CW = main.clientWidth || CW;   // before clearing (see redraw)
  var today = localToday();
  clear(main);
  var all = D.st.map(function(s){ return evalStock(s, today); });
  var elig = all.filter(function(e){ return e.eligible; });
  var late = all.filter(function(e){ return !e.eligible; });
  var skipped = late.map(function(e){ return e.s.s; }).concat(D.short.map(function(a){ return a[0]; }), D.none,
    D.err.map(function(a){ return a[0]; }));

  var rule = main.appendChild(el('div', 'card rule'));
  var r1 = rule.appendChild(el('div'));
  r1.appendChild(el('b', null, 'Your rule: '));
  r1.appendChild(document.createTextNode('cost % = '));
  r1.appendChild(el('code', null, '(last − (stock − strike)) / stock'));
  r1.appendChild(document.createTextNode(' must be below the benchmark '));
  r1.appendChild(el('code', null, D.rule.rate + '/' + D.rule.per + ' × whole months to expiry'));
  r1.appendChild(document.createTextNode('.'));
  var r2 = rule.appendChild(el('div'));
  r2.style.marginTop = '.3rem';
  r2.textContent = 'Each stock’s longest call expiry, if it is at least ' + D.rule.min + ' months away. Months counted from ' +
    dfmt(iso(today), true) + ' (this device’s date, like TODAY()). ' +
    'Option price = last trade. A trade more than ' + D.rule.old + ' days older than the stock price is “old”: it still counts, ' +
    'but doesn’t set the cut-off, and a stock that passes only on old or out-of-line trades is marked and listed after the rest.';

  var ctl = main.appendChild(el('div', 'ctl'));
  var seg = ctl.appendChild(el('div', 'seg'));
  [['all', 'All'], ['H', 'Holdings'], ['W', 'Watchlist']].forEach(function(o){
    var b = seg.appendChild(el('button', null, o[1]));
    b.id = 'g-' + o[0];
    b.setAttribute('aria-pressed', st.grp === o[0]);
    b.onclick = function(){ st.grp = o[0]; render(); };
  });
  var tg = ctl.appendChild(el('label', 'tg'));
  var cb = tg.appendChild(el('input')); cb.type = 'checkbox'; cb.checked = st.pass; cb.id = 'f-pass';
  cb.onchange = function(){ st.pass = cb.checked; render(); };
  tg.appendChild(document.createTextNode('only stocks with a pass'));
  var sel = ctl.appendChild(el('select'));
  sel.id = 'f-sort';
  sel.setAttribute('aria-label', 'Sort');
  [['lev', 'Sort: cut-off strike, % of price'], ['room', 'Sort: room under benchmark'], ['sym', 'Sort: symbol']].forEach(function(o){
    var op = sel.appendChild(el('option', null, o[1])); op.value = o[0]; op.selected = st.sort === o[0];
  });
  sel.onchange = function(){ st.sort = sel.value; render(); };
  var q = ctl.appendChild(el('input')); q.type = 'search'; q.placeholder = 'symbol'; q.value = st.q; q.size = 8;
  q.id = 'f-q';
  q.setAttribute('aria-label', 'Find a symbol');
  q.oninput = function(){ st.q = q.value.trim().toUpperCase(); redraw(); };

  var sum = main.appendChild(el('div', 'sum'));
  var box = main.appendChild(el('div', 'tscroll'));
  var TIER = {cut: 0, weak: 1, none: 2};

  // Measure before rebuilding, then swap the table in one step: reading a
  // size halfway through a rebuild lays out a short page and loses the scroll.
  function redraw(){ CW = box.clientWidth || CW; drawTable(); }
  function drawTable(){
    var inGrp = function(e){ return st.grp === 'all' || e.s.c === st.grp; };
    // A search looks at every screened stock, passing or not.
    var rows = elig.filter(function(e){
      return inGrp(e) && (st.q ? e.s.s.indexOf(st.q) === 0 : !st.pass || e.top);
    });
    var nPass = elig.filter(function(e){ return e.top && inGrp(e); }).length;
    var nWeak = elig.filter(function(e){ return e.kind === 'weak' && inGrp(e); }).length;
    var nGrp = elig.filter(inGrp).length;
    clear(sum);
    sum.appendChild(el('b', null, nPass + ' of ' + nGrp));
    sum.appendChild(document.createTextNode(' stocks with a 2-year+ call have at least one strike under the benchmark' +
      (nWeak ? '; ' + nWeak + ' of them only on old or out-of-line trades (marked).' : '.')));
    rows.sort(function(a, b){
      if (st.sort === 'sym') return a.s.s.localeCompare(b.s.s);
      if (a.kind !== b.kind) return TIER[a.kind] - TIER[b.kind];
      if (!a.top) return (a.best ? a.best.cost - a.bench : 9) - (b.best ? b.best.cost - b.bench : 9);
      if (st.sort === 'room') return (b.bench - b.top.cost) - (a.bench - a.top.cost);
      return b.top.k / b.s.p - a.top.k / a.s.p;
    });
    var t = el('table');
    var hr = t.appendChild(el('thead')).appendChild(el('tr'));
    [['Stock'], ['Price', 'hm'], ['Expiry'], ['Bench'], ['Cut-off', null, ' strike'], ['Cost %'], ['Room, pts', 'hm'], ['Leverage', 'hm'], ['Last trade', 'hm']]
      .forEach(function(h){ var th = hr.appendChild(el('th', h[1] || null, h[0])); if (h[2]) th.appendChild(el('span', 'hm', h[2])); });
    var tb = t.appendChild(el('tbody'));
    if (!rows.length) {
      var miss = st.q && skipped.some(function(x){ return x.indexOf(st.q) === 0; });
      var tr0 = tb.appendChild(el('tr')), td0 = tr0.appendChild(el('td', 'dim',
        !st.q ? 'Nothing to show for this filter.' : miss ? 'Not screened — see the list below the table.' : 'No match.'));
      td0.colSpan = 9;
    }
    rows.forEach(function(e){
      var s = e.s, c = e.top, tr = tb.appendChild(el('tr', 'st' + (c ? '' : ' none') + (st.open[s.s] ? ' open' : '')));
      tr.tabIndex = 0;
      tr.setAttribute('data-s', s.s);
      var td = tr.appendChild(el('td'));
      td.appendChild(el('span', 'tag ' + s.c, s.c));
      td.appendChild(el('span', 'sym', s.s));
      if (s.n) td.appendChild(el('span', 'nm', s.n));
      tr.appendChild(el('td', 'hm', usd(s.p)));
      var tdx = tr.appendChild(el('td'));
      tdx.appendChild(el('span', 'hm', xfmt(s.x) + ' · '));
      tdx.appendChild(document.createTextNode(e.months + 'm'));
      tr.appendChild(el('td', null, pct(e.bench)));
      if (c) {
        var tdk = tr.appendChild(el('td', null, kfmt(c.k) + ' '));
        tdk.appendChild(el('span', 'dim pk' + (e.kind === 'weak' ? ' hm' : ''), '(' + Math.round(c.k / s.p * 100) + '%)'));
        if (e.kind === 'weak') tdk.appendChild(el('span', 'chip n', c.old ? 'old' : 'odd')).title =
          c.old ? 'passes only on a trade over ' + D.rule.old + ' days old' : 'passes only above a strike that fails';
        tr.appendChild(el('td', 'ok', pct(c.cost)));
        tr.appendChild(el('td', 'hm', (e.bench - c.cost >= 0 ? '+' : '') + ((e.bench - c.cost) * 100).toFixed(2)));
        tr.appendChild(el('td', 'hm', (s.p / c.r).toFixed(1) + '×'));
        var tdt = tr.appendChild(el('td', 'hm' + (c.old ? ' bad' : ''), dfmt(c.td)));
        if (c.mv != null && Math.abs(c.mv) >= 0.005) tdt.appendChild(el('span', 'dim', ' ' + spct(c.mv)));
      } else {
        var b = e.best;
        tr.appendChild(el('td', 'dim', 'none passes'));
        tr.appendChild(el('td', 'bad', b ? pct(b.cost) : '—')).title = b ? 'lowest cost %, strike ' + kfmt(b.k) : '';
        tr.appendChild(el('td', 'hm dim', b ? ((e.bench - b.cost) * 100).toFixed(2) : '—'));
        tr.appendChild(el('td', 'hm', ''));
        tr.appendChild(el('td', 'hm', ''));
      }
      var toggle = function(){
        st.open[s.s] = !st.open[s.s];
        redraw();
        var again = box.querySelector('tr[data-s="' + s.s + '"]');
        if (again) again.focus({preventScroll: true});
      };
      tr.onclick = toggle;
      tr.onkeydown = function(ev){ if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); toggle(); } };
      tr.setAttribute('aria-expanded', !!st.open[s.s]);
      if (st.open[s.s]) {
        var dtr = tb.appendChild(el('tr')), dtd = dtr.appendChild(el('td', 'detail'));
        dtd.colSpan = 9;
        detail(dtd, e);
      }
    });
    clear(box).appendChild(t);
  }
  drawTable();

  // Not screened: under the minimum today, no long expiry, no options, errors.
  var sk = main.appendChild(el('details', 'skip'));
  var nSkip = late.length + D.short.length + D.none.length + D.err.length;
  sk.appendChild(el('summary', null, 'Not screened (' + nSkip + ')'));
  function line(label, items){
    if (!items.length) return;
    var p = sk.appendChild(el('p'));
    p.appendChild(el('b', null, label + ' (' + items.length + '): '));
    p.appendChild(document.createTextNode(items.join(', ')));
  }
  line('Longest expiry now under ' + D.rule.min + ' months', late.map(function(e){ return e.s.s + ' ' + xfmt(e.s.x); })
    .concat(D.short.map(function(a){ return a[0] + (a[1] ? ' ' + xfmt(a[1]) : ''); })));
  line('No options on Yahoo', D.none);
  line('Could not fetch this run', D.err.map(function(a){ return a[0]; }));
  if (fid && $(fid)) $(fid).focus({preventScroll: true});
}

function detail(box, e){
  var s = e.s, c = e.cut, top = e.top;
  var n = box.appendChild(el('div', 'dnote'));
  n.appendChild(el('b', null, s.s + ' ' + usd(s.p)));
  n.appendChild(document.createTextNode(' at ' + (s.pt ? etTime(s.pt) : '?') + ' · expiry ' + dfmt(s.x, true) + ' (' + e.months +
    ' months) · benchmark ' + pct(e.bench, 3) + (s.dy ? ' · dividend ' + pct(s.dy, 1) + '/yr (not in the formula)' : '')));
  if (e.kind === 'none' && e.best) n.appendChild(el('div', null, 'No strike passes; the cheapest is ' + kfmt(e.best.k) + ' at ' + pct(e.best.cost) + '.'));
  // (Passes only out of line: the "Out of line" note below says so.)
  if (e.kind === 'weak' && top.old) n.appendChild(el('div', null, 'Passes only on old trades: ' + kfmt(top.k) +
    ' last traded ' + dfmt(top.td) + (top.mv != null ? ', and the stock has moved ' + spct(top.mv) + ' since' : '') +
    '. Check the bid / ask before relying on it.'));
  var odd = e.rows.filter(function(r){ return r.odd; });
  if (odd.length) n.appendChild(el('div', null, 'Out of line: ' + odd.map(function(r){ return kfmt(r.k); }).join(', ') +
    ' pass above a strike that fails — usually an old or odd trade, not a bargain.'));
  chart(box.appendChild(el('div', 'chart')), e);
  var wrap = box.appendChild(el('div', 'tscroll'));
  var t = wrap.appendChild(el('table'));
  var hr = t.appendChild(el('thead')).appendChild(el('tr'));
  [['Strike'], ['% of price', 'hm'], ['Last'], ['Traded'], ['Stock since', 'hm'], ['Cost %'], [''], ['Vol', 'hm'], ['OI', 'hm'], ['Bid / ask', 'hm']]
    .forEach(function(h){ hr.appendChild(el('th', h[1] || null, h[0])); });
  var tb = t.appendChild(el('tbody'));
  e.rows.forEach(function(r){
    var tr = tb.appendChild(el('tr', (r === top ? 'cut' : '') + (r.old ? ' old' : '')));
    tr.appendChild(el('td', null, kfmt(r.k)));
    tr.appendChild(el('td', 'hm', Math.round(r.k / s.p * 100) + '%'));
    tr.appendChild(el('td', null, usd(r.r)));
    var tdd = tr.appendChild(el('td', null, dfmt(r.td)));
    if (r.age) tdd.appendChild(el('span', 'hm', ' · ' + ago(r.age)));
    tr.appendChild(el('td', 'hm', spct(r.mv)));
    tr.appendChild(el('td', r.pass ? 'ok' : 'bad', pct(r.cost)));
    // Old trades: their cost % compares an old option price with today's
    // stock price, so they get a neutral chip whichever way they come out.
    var lab = r === c ? 'cut-off' : r.odd ? 'odd' : r.pass ? 'pass' : 'fail';
    var cls = r.old ? 'n' : r.odd ? 'o' : r.pass ? 'p' : 'f';
    tr.appendChild(el('td')).appendChild(el('span', 'chip ' + cls, lab + (r.old ? ' · old' : '')));
    tr.appendChild(el('td', 'hm', nfmt(r.v)));
    tr.appendChild(el('td', 'hm', nfmt(r.oi)));
    tr.appendChild(el('td', 'hm', (r.b ? usd(r.b) : '—') + ' / ' + (r.a ? usd(r.a) : '—')));
  });
}

function chart(box, e){
  var rows = e.rows; if (rows.length < 2) return;
  // Width from the last measurement (CW), never read mid-rebuild.
  var NS = 'http://www.w3.org/2000/svg', W = Math.max(280, (CW || 600) - 14), H = 150, L = 38, R = 10, T = 10, B = 24;
  function S(tag, at, p){ var n = document.createElementNS(NS, tag); for (var k in at) n.setAttribute(k, at[k]); p.appendChild(n); return n; }
  var svg = S('svg', {viewBox: '0 0 ' + W + ' ' + H, role: 'img', 'aria-label': 'Cost % by strike against the benchmark'}, box);
  var xs = rows.map(function(r){ return r.k / e.s.p; });
  var x0 = Math.min.apply(null, xs), x1 = Math.max.apply(null, xs);
  if (x1 - x0 < 0.05) { x0 -= 0.05; x1 += 0.05; }
  var ymax = Math.max(e.bench * 1.8, 0.04), ymin = Math.min(0, Math.min.apply(null, rows.map(function(r){ return r.cost; })));
  ymax = Math.min(ymax, Math.max.apply(null, rows.map(function(r){ return r.cost; })) + 0.01, 0.3);
  if (ymax <= e.bench) ymax = e.bench * 1.3;
  function X(v){ return L + (v - x0) / (x1 - x0) * (W - L - R); }
  function Y(v){ return T + (ymax - Math.max(ymin, Math.min(ymax, v))) / (ymax - ymin) * (H - T - B); }
  S('line', {x1: L, x2: W - R, y1: Y(0), y2: Y(0), 'class': 'ax'}, svg);
  S('line', {x1: L, x2: W - R, y1: Y(e.bench), y2: Y(e.bench), 'class': 'bl'}, svg);
  var bt = S('text', {x: L + 2, y: Y(e.bench) - 4, 'class': 'bt'}, svg); bt.textContent = 'benchmark ' + pct(e.bench);
  if (e.top) S('line', {x1: X(e.top.k / e.s.p), x2: X(e.top.k / e.s.p), y1: T, y2: H - B, 'class': 'cl'}, svg);
  [0, ymax / 2, ymax].forEach(function(v){
    var t = S('text', {x: L - 4, y: Y(v) + 3, 'text-anchor': 'end'}, svg); t.textContent = (v * 100).toFixed(0) + '%';
  });
  var t1 = S('text', {x: L, y: H - 6}, svg); t1.textContent = 'strike ' + Math.round(x0 * 100) + '% of price';
  var t2 = S('text', {x: W - R, y: H - 6, 'text-anchor': 'end'}, svg); t2.textContent = Math.round(x1 * 100) + '%';
  rows.forEach(function(r){
    var cls = (r.pass ? 'dp' : 'df') + (r.old ? ' old' : '');
    var c = S('circle', {cx: X(r.k / e.s.p), cy: Y(r.cost), r: 3.4, 'class': cls}, svg);
    S('title', {}, c).textContent = 'strike ' + kfmt(r.k) + ' · last ' + usd(r.r) + ' (' + dfmt(r.td) + ') · cost ' + pct(r.cost);
  });
}

async function start(){
  var fromHash = hashKey(), k = fromHash || lsGet();
  if (!k) { showLock('Open it with your bookmarked link — the one ending in #k=…', false); return; }
  try {
    D = await openBox(k);
  } catch (e) {
    showLock(fromHash ? 'This link’s key doesn’t open the page. If you were sent a newer link, use that one.'
                      : 'The key saved on this device no longer opens the page. Use your bookmarked link.', !fromHash);
    return;
  }
  lsSet(k);   // lets the plain options.html link (e.g. from the briefing) open on this device
  var m = clear($('meta'));
  m.appendChild(document.createTextNode('Stock prices as of '));
  m.appendChild(el('strong', null, D.snap ? etTime(D.snap) : '?'));
  m.appendChild(document.createTextNode(' · built ' + (D.built ? etTime(D.built) : '?') + ' · '));
  var fg = m.appendChild(el('button', 'link', 'lock this device'));
  fg.title = 'Forget the key saved in this browser; the bookmarked link still opens the page';
  fg.onclick = function(){
    lsSet(null);
    history.replaceState(null, '', location.pathname + location.search);   // drop #k= too
    location.reload();
  };
  render();
}
// Opening the bookmark in a tab already on this page only changes the #
// part, which doesn't reload it.
window.addEventListener('hashchange', function(){ if (hashKey()) location.reload(); });
start();
"""
