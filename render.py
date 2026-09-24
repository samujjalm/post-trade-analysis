#!/usr/bin/env python3
"""HTML report rendering for tradeview.

Produces a single self-contained HTML file. Plotly is pulled from a CDN; everything
else - styles, data, tables - is inlined.

Colour system, in full:

    Buy   -> blue   (#2a78d6 light / #3987e5 dark)
    Sell  -> red    (#e34948 light / #e66767 dark)
    Price -> primary ink;  VWAP/POC -> muted grey reference lines

Blue/red is the diverging pair, validated for colour-vision deficiency at dE 21.6
(light) and 19.2 (dark). The conventional finance green/red pair is deliberately
not used: it is the single worst choice for deuteranopia, where the two hues
collapse into each other. Colour means exactly one thing across every chart here,
and VWAP sits in neutral ink because it is a reference level, not a category.
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone

PLOTLY_CDN = "https://cdn.jsdelivr.net/npm/plotly.js-dist-min@2.35.2/plotly.min.js"


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def _hhmm(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%H:%M")


def _hhmmss(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%H:%M:%S")


def eur(v: float | None, dp: int = 0) -> str:
    if v is None:
        return "-"
    sign = "-" if v < 0 else ""
    return f"{sign}EUR {abs(v):,.{dp}f}"


def signed_eur(v: float | None) -> str:
    if v is None:
        return "-"
    return f"{'+' if v >= 0 else '-'}EUR {abs(v):,.0f}"


def pct(v: float | None, dp: int = 1) -> str:
    return "-" if v is None else f"{v:.{dp}f}%"


def signed_pct(v: float | None, dp: int = 2) -> str:
    return "-" if v is None else f"{v:+.{dp}f}%"


def markdown_to_html(text: str) -> str:
    """Render the model's markdown answer. Deliberately minimal - headings, lists,
    emphasis and paragraphs are all the prompt asks for."""
    if not text.strip():
        return ""

    def inline(s: str) -> str:
        s = html.escape(s)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"(?<![*\w])\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", s)
        return s

    out: list[str] = []
    list_mode: str | None = None

    def close_list() -> None:
        nonlocal list_mode
        if list_mode:
            out.append(f"</{list_mode}>")
            list_mode = None

    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            close_list()
            continue

        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            close_list()
            level = min(len(m.group(1)) + 1, 6)
            out.append(f"<h{level}>{inline(m.group(2))}</h{level}>")
            continue

        m = re.match(r"^\s*[-*+]\s+(.*)$", line)
        if m:
            if list_mode != "ul":
                close_list()
                out.append("<ul>")
                list_mode = "ul"
            out.append(f"<li>{inline(m.group(1))}</li>")
            continue

        m = re.match(r"^\s*\d+[.)]\s+(.*)$", line)
        if m:
            if list_mode != "ol":
                close_list()
                out.append("<ol>")
                list_mode = "ol"
            out.append(f"<li>{inline(m.group(1))}</li>")
            continue

        close_list()
        out.append(f"<p>{inline(line)}</p>")

    close_list()
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Server-rendered fragments
# --------------------------------------------------------------------------- #


def _tiles(m: dict) -> str:
    price, flow, rel, conf = m["price"], m["flow"], m["relative"], m["confidence"]

    chg = price["change_pct"]
    chg_cls = "up" if (chg or 0) >= 0 else "down"
    cvw = price["close_vs_vwap_pct"]

    # Price deltas get the up/down ink. Flow gets the buy/sell hues instead, so that
    # colour keeps one meaning across the whole report: heavy buying is blue, not
    # "good". The entire point of this tool is that the two are not the same thing.
    net_cls = "buy-side" if flow["net_notional"] >= 0 else "sell-side"

    excess = rel["excess_buy_share_pp"]
    if excess is None:
        excess_txt, excess_cls = "no baseline", "neutral"
    else:
        excess_txt = f"{excess:+.1f}pp vs market"
        excess_cls = "buy-side" if excess >= 0 else "sell-side"

    rank = rel["percentile_vs_liquid_isins"]
    rank_txt = (
        f"{rank:.0f}th pct of {rel['liquid_isin_count']:,} liquid names"
        if rank is not None else "not ranked"
    )

    tiles = [
        ("Close", f"{price['close']:,.2f}", f"{signed_pct(chg)} on the day", chg_cls),
        ("VWAP", f"{price['vwap']:,.3f}", f"close {signed_pct(cvw)} vs VWAP",
         "up" if (cvw or 0) >= 0 else "down"),
        ("Net flow", signed_eur(flow["net_notional"]), "buy minus sell notional", net_cls),
        ("Buy share", pct((flow["buy_share"] or 0) * 100), excess_txt, excess_cls),
        ("Flow rank", rank_txt.split(" ")[0] if rank is not None else "-",
         rank_txt.split(" ", 1)[1] if rank is not None else "too thin to rank", "neutral"),
        ("Traded", eur(flow["notional"]),
         f"{flow['trades']:,} print{'' if flow['trades'] == 1 else 's'} / {flow['qty']:,.0f} shares",
         "neutral"),
        ("Day range", f"{price['low']:,.2f} - {price['high']:,.2f}",
         f"closed {pct((price['close_position_in_range'] or 0) * 100, 0)} up the range", "neutral"),
        ("Confidence", conf["tier"], f"{conf['score']}/100 - {int(conf['coverage'] * 100)}% of session active",
         "conf-" + conf["tier"].lower()),
    ]

    cells = "\n".join(
        f'<div class="tile"><div class="tile-label">{html.escape(label)}</div>'
        f'<div class="tile-value {cls}">{html.escape(value)}</div>'
        f'<div class="tile-note">{html.escape(note)}</div></div>'
        for label, value, note, cls in tiles
    )
    return f'<div class="tiles">{cells}</div>'


def _bucket_table(m: dict) -> str:
    rows = []
    for b in m["buckets"]:
        if b["n"] == 0:
            continue
        rows.append(
            "<tr>"
            f"<td>{_hhmm(b['start'])}</td>"
            f"<td class='num'>{b['n']:,}</td>"
            f"<td class='num'>{b['buy']:,.0f}</td>"
            f"<td class='num'>{b['sell']:,.0f}</td>"
            f"<td class='num {'buy-side' if b['net'] >= 0 else 'sell-side'}'>{b['net']:+,.0f}</td>"
            f"<td class='num'>{b['cumulative_net']:+,.0f}</td>"
            f"<td class='num'>{b['close']:,.3f}</td>"
            f"<td class='num'>{b['vwap']:,.3f}</td>"
            "</tr>"
        )
    return (
        "<table><thead><tr><th>Time UTC</th><th class='num'>Prints</th>"
        "<th class='num'>Buy EUR</th><th class='num'>Sell EUR</th><th class='num'>Net</th>"
        "<th class='num'>Cumulative</th><th class='num'>Close</th><th class='num'>VWAP</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
    )


def _largest_table(m: dict) -> str:
    label = {"B": "Buy", "S": "Sell", "M": "Matched"}
    rows = []
    for t in m["largest_trades"]:
        cls = {"B": "buy-side", "S": "sell-side"}.get(t["side"], "")
        rows.append(
            "<tr>"
            f"<td>{_hhmmss(t['ts'])}</td>"
            f"<td class='{cls}'>{label.get(t['side'], t['side'])}</td>"
            f"<td class='num'>{t['qty']:,.0f}</td>"
            f"<td class='num'>{t['price']:,.3f}</td>"
            f"<td class='num'>{t['notional']:,.0f}</td>"
            "</tr>"
        )
    return (
        "<table><thead><tr><th>Time UTC</th><th>Side</th><th class='num'>Qty</th>"
        "<th class='num'>Price</th><th class='num'>Notional EUR</th></tr></thead><tbody>"
        + "".join(rows) + "</tbody></table>"
    )


def _tier_table(m: dict) -> str:
    rows = []
    for t in m["size_tiers"]:
        if not t["n"]:
            continue
        share = f"{t['buy_share'] * 100:.1f}%" if t["buy_share"] is not None else "-"
        rows.append(
            "<tr>"
            f"<td>{html.escape(t['label'])}</td>"
            f"<td class='num'>{t['n']:,}</td>"
            f"<td class='num'>{t['buy']:,.0f}</td>"
            f"<td class='num'>{t['sell']:,.0f}</td>"
            f"<td class='num {'buy-side' if t['net'] >= 0 else 'sell-side'}'>{t['net']:+,.0f}</td>"
            f"<td class='num'>{share}</td>"
            "</tr>"
        )
    return (
        "<table><thead><tr><th>Trade size</th><th class='num'>Prints</th>"
        "<th class='num'>Buy EUR</th><th class='num'>Sell EUR</th><th class='num'>Net</th>"
        "<th class='num'>Buy share</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
    )


_STATE_MARK = {"met": "&#10003;", "unmet": "&#8212;", "unavailable": "&#183;"}


def _checklist_table(m: dict) -> str:
    """Conditions as met / not met / unavailable, each with the number behind it."""
    cl = m["signals"]["checklist"]
    rows = []
    for r in cl["rows"]:
        if r["state"] == "met":
            cls = {"bullish": "buy-side", "bearish": "sell-side"}.get(r["favours"], "")
            verdict = r["favours"].capitalize() if r["favours"] != "neutral" else "Met"
        elif r["state"] == "unmet":
            cls, verdict = "state-unmet", "Not met"
        else:
            cls, verdict = "state-na", "No data"
        rows.append(
            "<tr>"
            f"<td class='mark {cls}'>{_STATE_MARK[r['state']]}</td>"
            f"<td>{html.escape(r['name'])}</td>"
            f"<td class='{cls}'>{verdict}</td>"
            f"<td class='ev'>{html.escape(r['evidence'])}</td>"
            "</tr>"
        )

    t = cl["tally"]
    summary = (
        f"<p class='tally'>"
        f"<span class='buy-side'>{t['bullish']} bullish</span> &middot; "
        f"<span class='sell-side'>{t['bearish']} bearish</span> &middot; "
        f"{t['unmet']} not met &middot; {t['unavailable']} without data"
        f"</p>"
    )
    return summary + (
        "<table class='checklist'><thead><tr><th></th><th>Condition</th><th>Verdict</th>"
        "<th>Evidence</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
    )


def _divergence_note(m: dict) -> str:
    div = m["signals"]["divergence"]
    if not div["bullish"] and not div["bearish"]:
        return "<p class='muted-note'>No qualifying divergence between price swings and delta swings this session.</p>"
    out = []
    for d in div["bullish"] + div["bearish"]:
        word = "absorbed" if d["kind"] == "bullish" else "distributed"
        cls = "buy-side" if d["kind"] == "bullish" else "sell-side"
        out.append(
            f"<li><span class='{cls}'>{d['kind'].capitalize()}</span>: "
            f"{_hhmm(d['from']['time'])} &rarr; {_hhmm(d['to']['time'])}, "
            f"price {d['from']['price']:,.2f} &rarr; {d['to']['price']:,.2f} "
            f"({d['price_change_pct']:+.2f}%) while cumulative delta {word} "
            f"{d['delta_change']:+,.0f} shares.</li>"
        )
    return "<ul class='divlist'>" + "".join(out) + "</ul>"


def _analysis_section(analysis: dict, m: dict) -> str:
    status = analysis.get("status")
    if status == "skipped":
        body = "<p class='muted-note'>Analysis skipped (<code>--no-analysis</code>).</p>"
    elif status in ("error", "unavailable"):
        body = (
            "<p class='muted-note'>Analysis unavailable: "
            f"{html.escape(analysis.get('error') or 'unknown error')}</p>"
        )
    else:
        body = markdown_to_html(analysis.get("text", ""))

    stamp = ""
    if status in ("fresh", "cached"):
        when = analysis.get("generated_at", "")
        stamp = (
            f"<span class='stamp'>{'cached' if status == 'cached' else 'generated'}"
            f"{' - ' + html.escape(when) if when else ''}</span>"
        )

    conf = m["confidence"]
    warn = ""
    if conf["tier"] in ("LOW", "INSUFFICIENT"):
        warn = (
            f"<div class='warn'><strong>{conf['tier']} confidence.</strong> "
            f"{html.escape(conf['note'])}</div>"
        )

    return f"""
    <section class="card analysis">
      <div class="card-head">
        <h2>Flow read</h2>{stamp}
      </div>
      {warn}
      <div class="prose">{body}</div>
      <p class="disclaimer">Generated by Claude from the computed statistics on this page.
      It is a description of what this session's order flow shows, not financial advice,
      a price forecast, or a recommendation to trade.</p>
    </section>
    """


# --------------------------------------------------------------------------- #
# Page template
# --------------------------------------------------------------------------- #

_CSS = """
:root {
  color-scheme: light;
  --surface: #fcfcfb; --plane: #f9f9f7;
  --ink: #0b0b0b; --ink2: #52514e; --muted: #898781;
  --grid: #e1e0d9; --axis: #c3c2b7;
  --buy: #2a78d6; --sell: #e34948; --neutral: #a8a7a0;
  --border: rgba(11,11,11,0.10);
  --up: #006300; --down: #d03b3b;
  --good: #0ca30c; --warning: #fab219; --serious: #ec835a; --critical: #d03b3b;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    color-scheme: dark;
    --surface: #1a1a19; --plane: #0d0d0d;
    --ink: #ffffff; --ink2: #c3c2b7; --muted: #898781;
    --grid: #2c2c2a; --axis: #383835;
    --buy: #3987e5; --sell: #e66767; --neutral: #6e6d67;
    --border: rgba(255,255,255,0.10);
    --up: #0ca30c; --down: #e66767;
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --surface: #1a1a19; --plane: #0d0d0d;
  --ink: #ffffff; --ink2: #c3c2b7; --muted: #898781;
  --grid: #2c2c2a; --axis: #383835;
  --buy: #3987e5; --sell: #e66767; --neutral: #6e6d67;
  --border: rgba(255,255,255,0.10);
  --up: #0ca30c; --down: #e66767;
}

* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body {
  margin: 0; background: var(--plane); color: var(--ink);
  font: 15px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif;
}
.wrap { max-width: 1180px; margin: 0 auto; padding: 32px 16px 64px; }

header.page { display: flex; flex-wrap: wrap; gap: 16px; align-items: flex-start;
  justify-content: space-between; margin-bottom: 24px; }
h1 { font-size: 26px; margin: 0 0 4px; letter-spacing: -0.01em; }
.sub { color: var(--ink2); font-size: 14px; margin: 0; }
.sub code { background: var(--surface); border: 1px solid var(--border);
  padding: 1px 6px; border-radius: 5px; font-size: 12px; }

button.theme {
  background: var(--surface); color: var(--ink2); border: 1px solid var(--border);
  border-radius: 8px; padding: 8px 14px; font: inherit; font-size: 13px; cursor: pointer;
  min-height: 36px;
}
button.theme:hover { color: var(--ink); }

.card { background: var(--surface); border: 1px solid var(--border);
  border-radius: 12px; padding: 20px; margin-bottom: 20px; }
.card-head { display: flex; align-items: baseline; justify-content: space-between;
  gap: 12px; flex-wrap: wrap; margin-bottom: 4px; }
h2 { font-size: 17px; margin: 0 0 2px; letter-spacing: -0.005em; }
.card > p.hint { color: var(--ink2); font-size: 13px; margin: 0 0 16px; max-width: 78ch; }
.stamp { color: var(--muted); font-size: 12px; }

.tiles { display: grid; gap: 12px; margin-bottom: 20px;
  grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); }
.tile { background: var(--surface); border: 1px solid var(--border);
  border-radius: 12px; padding: 14px 16px; }
.tile-label { color: var(--muted); font-size: 11px; text-transform: uppercase;
  letter-spacing: 0.06em; margin-bottom: 6px; }
.tile-value { font-size: 23px; font-weight: 600; letter-spacing: -0.015em; line-height: 1.15; }
.tile-note { color: var(--ink2); font-size: 12px; margin-top: 5px; }
.up { color: var(--up); } .down { color: var(--down); } .neutral { color: var(--ink); }
.buy-side { color: var(--buy); } .sell-side { color: var(--sell); }
.conf-high { color: var(--good); } .conf-medium { color: var(--ink); }
.conf-low { color: var(--serious); } .conf-insufficient { color: var(--critical); }

.chart { width: 100%; }
#chart-tape { height: 620px; }
.split { display: grid; gap: 20px; grid-template-columns: 1fr 1fr; }
#chart-profile, #chart-tiers { height: 440px; }
#chart-hist-flow, #chart-hist-price { height: 300px; }

details.tv { margin-top: 14px; border-top: 1px solid var(--border); padding-top: 10px; }
details.tv summary { cursor: pointer; color: var(--ink2); font-size: 13px;
  list-style: none; min-height: 24px; display: flex; align-items: center; }
details.tv summary::-webkit-details-marker { display: none; }
details.tv summary::before { content: "▸ "; color: var(--muted); margin-right: 6px; }
details.tv[open] summary::before { content: "▾ "; }
.scroll { overflow-x: auto; max-height: 420px; overflow-y: auto; margin-top: 10px; }

table { border-collapse: collapse; width: 100%; font-size: 13px; }
th, td { padding: 7px 10px; text-align: left; border-bottom: 1px solid var(--border);
  white-space: nowrap; }
th { color: var(--muted); font-weight: 500; font-size: 11px; text-transform: uppercase;
  letter-spacing: 0.05em; position: sticky; top: 0; background: var(--surface); }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }

table.checklist td.ev { white-space: normal; color: var(--ink2); font-size: 12.5px;
  min-width: 260px; }
table.checklist td.mark { width: 26px; text-align: center; font-size: 14px; }
.state-unmet { color: var(--muted); } .state-na { color: var(--muted); opacity: 0.75; }
p.tally { margin: 0 0 14px; font-size: 13px; color: var(--ink2); }
p.tally span { font-weight: 600; }
ul.divlist { margin: 14px 0 0; padding-left: 20px; font-size: 13px; color: var(--ink2); }
ul.divlist li { margin-bottom: 6px; max-width: 84ch; }
ul.divlist span { font-weight: 600; }
#chart-delta { height: 460px; }
#chart-osc { height: 340px; }
.osc-note { color: var(--muted); font-size: 12.5px; margin: 0; padding: 22px 0; }

.prose h2 { font-size: 15px; margin: 22px 0 8px; }
.prose h3 { font-size: 14px; margin: 18px 0 6px; }
.prose h2:first-child { margin-top: 6px; }
.prose p, .prose li { color: var(--ink2); font-size: 14px; }
.prose p { margin: 0 0 10px; max-width: 80ch; }
.prose ul, .prose ol { margin: 0 0 12px; padding-left: 22px; }
.prose li { margin-bottom: 4px; max-width: 78ch; }
.prose strong { color: var(--ink); font-weight: 600; }
.prose code { background: var(--plane); border: 1px solid var(--border);
  padding: 1px 5px; border-radius: 4px; font-size: 12.5px; }

.warn { border-left: 3px solid var(--serious); background: var(--plane);
  padding: 10px 14px; border-radius: 0 8px 8px 0; margin: 12px 0 16px;
  font-size: 13.5px; color: var(--ink2); }
.warn strong { color: var(--ink); }
.disclaimer, .muted-note { color: var(--muted); font-size: 12px; margin: 18px 0 0;
  max-width: 80ch; line-height: 1.5; }

footer.notes { margin-top: 12px; color: var(--muted); font-size: 12.5px; line-height: 1.6; }
footer.notes h2 { font-size: 13px; color: var(--ink2); margin-bottom: 8px; }
footer.notes ul { padding-left: 20px; margin: 0 0 12px; }
footer.notes li { margin-bottom: 6px; max-width: 86ch; }
footer.notes strong { color: var(--ink2); }

@media (max-width: 860px) {
  .split { grid-template-columns: 1fr; }
  #chart-tape { height: 680px; }
}
"""

_JS = r"""
const D = window.__TV__;

const THEMES = {
  light: { surface:'#fcfcfb', ink:'#0b0b0b', ink2:'#52514e', muted:'#898781',
           grid:'#e1e0d9', axis:'#c3c2b7', buy:'#2a78d6', sell:'#e34948', neutral:'#a8a7a0' },
  dark:  { surface:'#1a1a19', ink:'#ffffff', ink2:'#c3c2b7', muted:'#898781',
           grid:'#2c2c2a', axis:'#383835', buy:'#3987e5', sell:'#e66767', neutral:'#6e6d67' }
};

const FONT = 'system-ui, -apple-system, "Segoe UI", sans-serif';
const nf0 = new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 });
const nf3 = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 3 });
const eur  = v => (v < 0 ? '-' : '') + 'EUR ' + nf0.format(Math.abs(v));
const seur = v => (v < 0 ? '-' : '+') + 'EUR ' + nf0.format(Math.abs(v));

function currentTheme() {
  const stamped = document.documentElement.getAttribute('data-theme');
  if (stamped) return stamped;
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

function base(t) {
  return {
    paper_bgcolor: t.surface, plot_bgcolor: t.surface,
    font: { family: FONT, size: 12, color: t.ink2 },
    margin: { l: 66, r: 24, t: 28, b: 44 },
    hoverlabel: { font: { family: FONT, size: 12 }, bordercolor: t.axis },
    hovermode: 'closest',
    legend: { orientation: 'h', y: 1.06, x: 0, font: { size: 12, color: t.ink2 } },
    showlegend: true
  };
}

function ax(t, extra) {
  return Object.assign({
    gridcolor: t.grid, zerolinecolor: t.axis, linecolor: t.axis,
    tickfont: { size: 11, color: t.muted }, automargin: true,
    title: { font: { size: 11, color: t.muted } }
  }, extra || {});
}

const CONFIG = { displaylogo: false, responsive: true,
  modeBarButtonsToRemove: ['select2d','lasso2d','autoScale2d','toggleSpikelines'] };

/* ---------- 1. Intraday tape: price, flow per bucket, cumulative net ---------- */
function drawTape(t) {
  const bk = D.buckets.filter(b => b.n > 0);
  const bt = bk.map(b => b.time);
  const traces = [];

  traces.push({
    x: D.trades.map(r => r.time), y: D.trades.map(r => r.price),
    type: 'scatter', mode: 'lines', name: 'Price',
    line: { color: t.ink, width: 2, shape: 'hv' },
    hovertemplate: '%{x|%H:%M:%S}<br>%{y:,.3f}<extra>Price</extra>',
    xaxis: 'x', yaxis: 'y', showlegend: false
  });

  if (D.showMarkers) {
    const maxN = Math.max(...D.trades.map(r => r.notional), 1);
    for (const [side, name, color] of [['B','Buy',t.buy], ['S','Sell',t.sell]]) {
      const rows = D.trades.filter(r => r.side === side);
      if (!rows.length) continue;
      traces.push({
        x: rows.map(r => r.time), y: rows.map(r => r.price),
        type: 'scatter', mode: 'markers', name: name, legendgroup: side,
        marker: {
          color: color, opacity: 0.75,
          size: rows.map(r => 8 + 14 * Math.sqrt(r.notional / maxN)),
          line: { width: 2, color: t.surface }
        },
        customdata: rows.map(r => [r.qty, r.notional]),
        hovertemplate: '%{x|%H:%M:%S}<br>%{y:,.3f} x %{customdata[0]:,.0f}<br>' +
                       'EUR %{customdata[1]:,.0f}<extra>' + name + '</extra>',
        xaxis: 'x', yaxis: 'y', showlegend: false
      });
    }
  }

  traces.push({
    x: bt, y: bk.map(b => b.buy), type: 'bar', name: 'Buy', legendgroup: 'B',
    marker: { color: t.buy, line: { width: 0 } },
    hovertemplate: '%{x|%H:%M}<br>Buy EUR %{y:,.0f}<extra></extra>',
    xaxis: 'x2', yaxis: 'y2'
  });
  traces.push({
    x: bt, y: bk.map(b => -b.sell), type: 'bar', name: 'Sell', legendgroup: 'S',
    marker: { color: t.sell, line: { width: 0 } },
    customdata: bk.map(b => b.sell),
    hovertemplate: '%{x|%H:%M}<br>Sell EUR %{customdata:,.0f}<extra></extra>',
    xaxis: 'x2', yaxis: 'y2'
  });

  // Split the cumulative line at zero so its sign is legible. Each arm is nulled out
  // where it does not apply rather than clamped to zero: clamping lays a flat coloured
  // line along the axis for the whole session and invents a series the data does not
  // contain. Nulls break the line instead, which is what a sign change actually is.
  const cum = bk.map(b => b.cum);
  const arm = (sign) => cum.map(v => (v === 0 ? 0 : (Math.sign(v) === sign ? v : null)));

  if (cum.some(v => v > 0)) {
    traces.push({
      x: bt, y: arm(1), type: 'scatter', mode: 'lines', name: 'Cumulative net',
      fill: 'tozeroy', line: { color: t.buy, width: 2 }, fillcolor: t.buy + '2e',
      connectgaps: false, hoverinfo: 'skip',
      xaxis: 'x3', yaxis: 'y3', showlegend: false
    });
  }
  if (cum.some(v => v < 0)) {
    traces.push({
      x: bt, y: arm(-1), type: 'scatter', mode: 'lines',
      fill: 'tozeroy', line: { color: t.sell, width: 2 }, fillcolor: t.sell + '2e',
      connectgaps: false, hoverinfo: 'skip',
      xaxis: 'x3', yaxis: 'y3', showlegend: false
    });
  }
  traces.push({
    x: bt, y: cum, type: 'scatter', mode: 'lines', line: { width: 0 },
    hovertemplate: '%{x|%H:%M}<br>Cumulative %{y:+,.0f} EUR<extra></extra>',
    xaxis: 'x3', yaxis: 'y3', showlegend: false
  });

  const layout = Object.assign(base(t), {
    barmode: 'relative', bargap: 0.25,
    margin: { l: 74, r: 24, t: 34, b: 46 },
    xaxis:  ax(t, { domain: [0, 1], anchor: 'y',  showticklabels: false, showgrid: false }),
    xaxis2: ax(t, { domain: [0, 1], anchor: 'y2', matches: 'x', showticklabels: false, showgrid: false }),
    xaxis3: ax(t, { domain: [0, 1], anchor: 'y3', matches: 'x', showgrid: false }),
    yaxis:  ax(t, { domain: [0.56, 1.0], title: { text: 'Price EUR', font: { size: 11, color: t.muted } },
                    tickformat: ',.2f' }),
    yaxis2: ax(t, { domain: [0.30, 0.50], title: { text: 'Flow per bucket', font: { size: 11, color: t.muted } },
                    tickformat: ',.0f', zeroline: true }),
    yaxis3: ax(t, { domain: [0, 0.22], title: { text: 'Cumulative net', font: { size: 11, color: t.muted } },
                    tickformat: ',.0f', zeroline: true }),
    shapes: [{
      type: 'line', xref: 'paper', x0: 0, x1: 1, yref: 'y',
      y0: D.vwap, y1: D.vwap, line: { color: t.muted, width: 1.5, dash: 'dot' }
    }],
    annotations: [{
      xref: 'paper', x: 1, xanchor: 'right', yref: 'y', y: D.vwap, yanchor: 'bottom',
      text: 'VWAP ' + nf3.format(D.vwap), showarrow: false,
      font: { size: 11, color: t.muted }
    }]
  });

  Plotly.react('chart-tape', traces, layout, CONFIG);
}

/* ---------- 2. Volume profile: where buying and selling actually happened ---------- */
function drawProfile(t) {
  const lv = D.profile.levels.filter(l => l.notional > 0);
  const y = lv.map(l => l.mid);
  const maxSide = Math.max(...lv.map(l => Math.max(l.buy, l.sell)), 1);

  const traces = [
    { x: lv.map(l => l.buy), y: y, type: 'bar', orientation: 'h', name: 'Buy',
      marker: { color: t.buy, line: { width: 0 } },
      hovertemplate: '%{y:,.3f}<br>Buy EUR %{x:,.0f}<extra></extra>' },
    { x: lv.map(l => -l.sell), y: y, type: 'bar', orientation: 'h', name: 'Sell',
      marker: { color: t.sell, line: { width: 0 } },
      customdata: lv.map(l => l.sell),
      hovertemplate: '%{y:,.3f}<br>Sell EUR %{customdata:,.0f}<extra></extra>' }
  ];

  const step = niceStep(maxSide);
  const tv = [], tt = [];
  for (let v = -Math.ceil(maxSide / step) * step; v <= maxSide + step / 2; v += step) {
    tv.push(v); tt.push(nf0.format(Math.abs(v)));
  }

  const shapes = [], anns = [];
  if (D.profile.value_area) {
    shapes.push({ type: 'rect', xref: 'paper', x0: 0, x1: 1, yref: 'y',
      y0: D.profile.value_area.low, y1: D.profile.value_area.high,
      fillcolor: t.muted, opacity: 0.16, line: { width: 0 }, layer: 'below' });
  }
  if (D.profile.poc) {
    shapes.push({ type: 'line', xref: 'paper', x0: 0, x1: 1, yref: 'y',
      y0: D.profile.poc.price, y1: D.profile.poc.price,
      line: { color: t.ink, width: 1.5, dash: 'dot' } });
    anns.push({ xref: 'paper', x: 0.02, xanchor: 'left', yref: 'y', y: D.profile.poc.price,
      yanchor: 'bottom', text: 'POC ' + nf3.format(D.profile.poc.price),
      showarrow: false, font: { size: 11, color: t.ink } });
  }

  const layout = Object.assign(base(t), {
    barmode: 'relative', bargap: 0.2,
    margin: { l: 66, r: 20, t: 30, b: 52 },
    xaxis: ax(t, { title: { text: 'Notional EUR  (sell / buy)', font: { size: 11, color: t.muted } },
                   tickvals: tv, ticktext: tt, zeroline: true, zerolinewidth: 1.5 }),
    yaxis: ax(t, { title: { text: 'Price EUR', font: { size: 11, color: t.muted } },
                   tickformat: ',.2f', showgrid: false }),
    shapes: shapes, annotations: anns
  });

  Plotly.react('chart-profile', traces, layout, CONFIG);
}

function niceStep(max) {
  const raw = max / 3;
  const mag = Math.pow(10, Math.floor(Math.log10(Math.max(raw, 1))));
  const n = raw / mag;
  return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * mag;
}

/* ---------- 3. Flow by trade size ---------- */
function drawTiers(t) {
  // Labels sit outside the bar end: white on the red fill misses text contrast, and a
  // label inside a short bar gets clipped.
  const ti = D.tiers;
  const traces = [
    { x: ti.map(r => r.buy), y: ti.map(r => r.label), type: 'bar', orientation: 'h',
      name: 'Buy', marker: { color: t.buy, line: { width: 0 } },
      text: ti.map(r => r.buy > 0 ? eur(r.buy) : ''), textposition: 'outside',
      cliponaxis: false, outsidetextfont: { color: t.ink2, size: 11 },
      hovertemplate: '%{y}<br>Buy EUR %{x:,.0f}<extra></extra>' },
    { x: ti.map(r => r.sell), y: ti.map(r => r.label), type: 'bar', orientation: 'h',
      name: 'Sell', marker: { color: t.sell, line: { width: 0 } },
      text: ti.map(r => r.sell > 0 ? eur(r.sell) : ''), textposition: 'outside',
      cliponaxis: false, outsidetextfont: { color: t.ink2, size: 11 },
      hovertemplate: '%{y}<br>Sell EUR %{x:,.0f}<extra></extra>' }
  ];

  const layout = Object.assign(base(t), {
    barmode: 'group', bargap: 0.46, bargroupgap: 0.16,
    margin: { l: 110, r: 96, t: 30, b: 52 },
    xaxis: ax(t, { title: { text: 'Notional EUR', font: { size: 11, color: t.muted } },
                   tickformat: ',.0f' }),
    yaxis: ax(t, { showgrid: false, automargin: true })
  });

  Plotly.react('chart-tiers', traces, layout, CONFIG);
}

/* ---------- 4. Price vs cumulative delta, with divergences drawn in ---------- */
function drawDelta(t) {
  const S = D.signals;
  if (!S || S.series.times.length < 3) return;
  const x = S.series.times, px = S.series.closes, cv = S.series.cvd;

  const traces = [
    { x: x, y: px, type: 'scatter', mode: 'lines', name: 'Price',
      line: { color: t.ink, width: 2 },
      hovertemplate: '%{x|%H:%M}<br>%{y:,.3f}<extra>Price</extra>',
      xaxis: 'x', yaxis: 'y', showlegend: false },
    { x: x, y: cv, type: 'scatter', mode: 'lines', name: 'Cumulative delta',
      line: { color: t.ink, width: 2 },
      hovertemplate: '%{x|%H:%M}<br>%{y:+,.0f} shares<extra>Cum. delta</extra>',
      xaxis: 'x2', yaxis: 'y2', showlegend: false }
  ];

  // Swing points on both series - the divergence test compares these, so show them.
  for (const [idxs, axSuffix, series] of [[S.pivots.lows, '', px], [S.pivots.highs, '', px],
                                          [S.pivots.lows, '2', cv], [S.pivots.highs, '2', cv]]) {
    traces.push({
      x: idxs.map(i => x[i]), y: idxs.map(i => series[i]),
      type: 'scatter', mode: 'markers', hoverinfo: 'skip',
      marker: { size: 8, color: t.muted, line: { width: 2, color: t.surface } },
      xaxis: 'x' + axSuffix, yaxis: 'y' + axSuffix, showlegend: false
    });
  }

  // One connector per divergence, on both panels, so the disagreement is visible.
  let legendShown = { bullish: false, bearish: false };
  for (const d of S.divergences) {
    const col = d.kind === 'bullish' ? t.buy : t.sell;
    for (const [suffix, series] of [['', px], ['2', cv]]) {
      traces.push({
        x: [x[d.from_idx], x[d.to_idx]], y: [series[d.from_idx], series[d.to_idx]],
        type: 'scatter', mode: 'lines',
        name: d.kind === 'bullish' ? 'Bullish divergence' : 'Bearish divergence',
        legendgroup: d.kind,
        line: { color: col, width: 2, dash: 'dash' }, hoverinfo: 'skip',
        xaxis: 'x' + suffix, yaxis: 'y' + suffix,
        showlegend: suffix === '' && !legendShown[d.kind]
      });
      if (suffix === '') legendShown[d.kind] = true;
    }
  }

  const layout = Object.assign(base(t), {
    margin: { l: 74, r: 24, t: 34, b: 46 },
    xaxis:  ax(t, { domain: [0, 1], anchor: 'y', showticklabels: false, showgrid: false }),
    xaxis2: ax(t, { domain: [0, 1], anchor: 'y2', matches: 'x', showgrid: false }),
    yaxis:  ax(t, { domain: [0.54, 1.0], tickformat: ',.2f',
                    title: { text: 'Price EUR', font: { size: 11, color: t.muted } } }),
    yaxis2: ax(t, { domain: [0, 0.44], tickformat: ',.0f', zeroline: true,
                    title: { text: 'Cum. delta (shares)', font: { size: 11, color: t.muted } } })
  });

  Plotly.react('chart-delta', traces, layout, CONFIG);
}

/* ---------- 5. Oscillators ---------- */
function drawOsc(t) {
  const o = D.signals && D.signals.osc;
  if (!o || !o.available) return;
  const x = o.times, hf = o.hoverfmt;

  const band = (y0, y1, yref) => ({
    type: 'rect', xref: 'paper', x0: 0, x1: 1, yref: yref, y0: y0, y1: y1,
    fillcolor: t.muted, opacity: 0.12, line: { width: 0 }, layer: 'below'
  });

  const traces = [
    { x: x, y: o.rsi, type: 'scatter', mode: 'lines', name: 'RSI',
      line: { color: t.ink, width: 2 }, connectgaps: false,
      hovertemplate: '%{x|' + hf + '}<br>RSI %{y:.1f}<extra></extra>',
      xaxis: 'x', yaxis: 'y', showlegend: false },
    { x: x, y: o.k, type: 'scatter', mode: 'lines', name: '%K',
      line: { color: t.ink, width: 2 }, connectgaps: false,
      hovertemplate: '%{x|' + hf + '}<br>%K %{y:.1f}<extra></extra>',
      xaxis: 'x2', yaxis: 'y2' },
    { x: x, y: o.d, type: 'scatter', mode: 'lines', name: '%D',
      line: { color: t.muted, width: 2 }, connectgaps: false,
      hovertemplate: '%{x|' + hf + '}<br>%D %{y:.1f}<extra></extra>',
      xaxis: 'x2', yaxis: 'y2' }
  ];

  const layout = Object.assign(base(t), {
    margin: { l: 56, r: 24, t: 34, b: 46 },
    legend: { orientation: 'h', y: 1.12, x: 0, font: { size: 12, color: t.ink2 } },
    xaxis:  ax(t, { domain: [0, 1], anchor: 'y', showticklabels: false, showgrid: false }),
    xaxis2: ax(t, { domain: [0, 1], anchor: 'y2', matches: 'x', showgrid: false }),
    yaxis:  ax(t, { domain: [0.56, 1.0], range: [0, 100], tickvals: [0, 30, 50, 70, 100],
                    title: { text: 'RSI', font: { size: 11, color: t.muted } } }),
    yaxis2: ax(t, { domain: [0, 0.44], range: [0, 100], tickvals: [0, 20, 50, 80, 100],
                    title: { text: 'Stoch', font: { size: 11, color: t.muted } } }),
    shapes: [band(0, 30, 'y'), band(70, 100, 'y'), band(0, 20, 'y2'), band(80, 100, 'y2')]
  });

  Plotly.react('chart-osc', traces, layout, CONFIG);
}

/* ---------- 6. Session history (two single-measure charts, never a dual axis) ---------- */
function drawHistory(t) {
  if (!D.history.length) return;
  const d = D.history.map(h => h.date);

  Plotly.react('chart-hist-flow', [{
    x: d, y: D.history.map(h => h.net), type: 'bar', name: 'Net flow',
    marker: { color: D.history.map(h => h.net >= 0 ? t.buy : t.sell), line: { width: 0 } },
    hovertemplate: '%{x}<br>Net %{y:+,.0f} EUR<extra></extra>', showlegend: false
  }], Object.assign(base(t), {
    showlegend: false, bargap: 0.35,
    margin: { l: 70, r: 20, t: 30, b: 46 },
    xaxis: ax(t, { showgrid: false, tickformat: '%b %d' }),
    yaxis: ax(t, { title: { text: 'Net flow EUR', font: { size: 11, color: t.muted } },
                   tickformat: ',.0f', zeroline: true })
  }), CONFIG);

  // Past ~25 sessions the markers collide into a solid band - drop to a bare line.
  const dense = D.history.length > 25;
  Plotly.react('chart-hist-price', [{
    x: d, y: D.history.map(h => h.close), type: 'scatter',
    mode: dense ? 'lines' : 'lines+markers',
    name: 'Close', line: { color: t.ink, width: 2 },
    marker: { size: 8, color: t.ink, line: { width: 2, color: t.surface } },
    hovertemplate: '%{x}<br>Close %{y:,.3f}<extra></extra>', showlegend: false
  }], Object.assign(base(t), {
    showlegend: false,
    margin: { l: 70, r: 20, t: 30, b: 46 },
    xaxis: ax(t, { showgrid: false, tickformat: '%b %d' }),
    yaxis: ax(t, { title: { text: 'Close EUR', font: { size: 11, color: t.muted } },
                   tickformat: ',.2f' })
  }), CONFIG);
}

function drawAll() {
  const t = THEMES[currentTheme()];
  drawTape(t); drawProfile(t); drawTiers(t); drawDelta(t); drawOsc(t); drawHistory(t);
}

document.getElementById('theme-toggle').addEventListener('click', () => {
  const next = currentTheme() === 'dark' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', next);
  try { localStorage.setItem('tv-theme', next); } catch (e) {}
  drawAll();
});

try {
  const saved = localStorage.getItem('tv-theme');
  if (saved) document.documentElement.setAttribute('data-theme', saved);
} catch (e) {}

window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
  if (!document.documentElement.getAttribute('data-theme')) drawAll();
});

drawAll();
"""


def build_report(m: dict, analysis: dict, meta: dict) -> str:
    """Assemble the full HTML report."""
    payload = {
        "isin": m["isin"],
        "vwap": m["price"]["vwap"],
        "showMarkers": len(m["trades"]) <= 600,
        "trades": [
            {"time": _iso(t["ts"]), "price": t["price"], "qty": t["qty"],
             "side": t["side"], "notional": round(t["notional"], 2)}
            for t in m["trades"]
        ],
        "buckets": [
            {"time": _iso(b["start"]), "n": b["n"], "buy": round(b["buy"], 2),
             "sell": round(b["sell"], 2), "net": round(b["net"], 2),
             "cum": round(b["cumulative_net"], 2)}
            for b in m["buckets"]
        ],
        "profile": {
            "levels": [
                {"mid": round(l["mid"], 4), "buy": round(l["buy"], 2),
                 "sell": round(l["sell"], 2), "notional": round(l["notional"], 2)}
                for l in m["volume_profile"]["levels"]
            ],
            "poc": m["volume_profile"]["poc"],
            "value_area": m["volume_profile"]["value_area"],
        },
        "tiers": [
            {"label": t["label"], "buy": round(t["buy"], 2), "sell": round(t["sell"], 2)}
            for t in m["size_tiers"] if t["n"] > 0
        ],
        # Today is appended so the series ends on the session being reported - seeing
        # where it sits against its own recent history is the whole point of the panel.
        "history": (
            [
                {"date": h["date"], "net": round(h["net_notional"], 2), "close": h["close"]}
                for h in m["history"]
            ]
            + [{"date": m["date"], "net": round(m["flow"]["net_notional"], 2),
                "close": m["price"]["close"]}]
        ) if m["history"] else [],
        "signals": _signals_payload(m),
    }

    sess = f"{_hhmm(m['session']['start'])}-{_hhmm(m['session']['end'])} UTC"
    venues = ", ".join(f"{v} ({n:,})" for v, n in sorted(m["venues"].items(), key=lambda kv: -kv[1]))
    trunc = ""
    if m["trades_truncated"]:
        trunc = f" &middot; price line shows first {len(m['trades']):,} of {len(m['trades']) + m['trades_truncated']:,} prints"

    history_block = ""
    if payload["history"]:
        history_block = f"""
    <section class="card">
      <div class="card-head"><h2>Across sessions</h2></div>
      <p class="hint">Net flow only becomes a signal when you can see whether today is
      unusual for this instrument. Two measures, two charts &mdash; putting price and flow
      on one pair of axes would invent a correlation the data does not contain.</p>
      <div class="split">
        <div id="chart-hist-flow" class="chart"></div>
        <div id="chart-hist-price" class="chart"></div>
      </div>
    </section>"""

    osc = payload["signals"]["osc"]
    daily = m["signals"]["daily_oscillators"]
    if osc["available"] and osc["scope"] == "daily":
        osc_hint = (
            f"RSI({14}) and stochastic on daily closes from your history store "
            f"({daily['bars']} sessions)."
        )
        osc_body = '<div id="chart-osc" class="chart"></div>'
    elif osc["available"]:
        osc_hint = (
            f"Computed on {m['bucket_minutes']}-minute buckets from this venue's prints alone "
            "&mdash; treat it as a weak signal, not the instrument's oscillator. This venue is a "
            "fraction of the traded volume, so the real oscillator lives on the primary listing "
            f"venue's price series. Daily values switch on automatically once "
            f"{daily['missing']} more session{'' if daily['missing'] == 1 else 's'} "
            f"{'is' if daily['missing'] == 1 else 'are'} in <code>data/</code>."
        )
        osc_body = '<div id="chart-osc" class="chart"></div>'
    else:
        osc_hint = "Neither daily nor intraday bars are sufficient yet."
        osc_body = (
            f"<p class='osc-note'>Daily RSI needs {daily['bars_needed']} sessions; "
            f"{daily['bars']} available. Add more trade lists to <code>data/</code>.</p>"
        )

    oscillators_block = f"""
    <section class="card">
      <div class="card-head"><h2>Oscillators</h2>
        <span class="stamp">{html.escape(osc['label'])}</span></div>
      <p class="hint">{osc_hint}</p>
      {osc_body}
    </section>"""

    analysis_html = _analysis_section(analysis, m)
    rel = m["relative"]
    baseline_pct = pct((rel["market_buy_share"] or 0) * 100)

    return _PAGE \
        .replace("{{TITLE}}", html.escape(f"{m['isin']} - {m['date']} order flow")) \
        .replace("{{ISIN}}", html.escape(m["isin"])) \
        .replace("{{DATE}}", html.escape(m["date"])) \
        .replace("{{SESSION}}", html.escape(sess)) \
        .replace("{{SOURCE}}", html.escape(meta["file"])) \
        .replace("{{VENUES}}", html.escape(venues)) \
        .replace("{{BUCKET}}", str(m["bucket_minutes"])) \
        .replace("{{TRUNC}}", trunc) \
        .replace("{{BASELINE}}", baseline_pct) \
        .replace("{{COLLAPSED}}", f"{meta['matched_prints_collapsed']:,}") \
        .replace("{{TILES}}", _tiles(m)) \
        .replace("{{CHECKLIST}}", _checklist_table(m)) \
        .replace("{{DIVERGENCE}}", _divergence_note(m)) \
        .replace("{{OSCILLATORS}}", oscillators_block) \
        .replace("{{BUCKET_TABLE}}", _bucket_table(m)) \
        .replace("{{TIER_TABLE}}", _tier_table(m)) \
        .replace("{{LARGEST_TABLE}}", _largest_table(m)) \
        .replace("{{HISTORY}}", history_block) \
        .replace("{{ANALYSIS}}", analysis_html) \
        .replace("{{CSS}}", _CSS) \
        .replace("{{JS}}", _JS) \
        .replace("{{PLOTLY}}", PLOTLY_CDN) \
        .replace("{{PAYLOAD}}", json.dumps(payload, default=str))


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _signals_payload(m: dict) -> dict:
    """Series and markers the divergence and oscillator charts need."""
    sig = m["signals"]
    ser = sig["series"]

    # Prefer the daily oscillators: computed from real session closes, they describe
    # the instrument. The intraday pair only describes this venue's own prints.
    daily, intraday = sig["daily_oscillators"], sig["intraday_oscillators"]
    if daily["available"]:
        dates = [h["date"] for h in m["history"]] + [m["date"]]
        osc = {
            "available": True, "label": daily["label"], "scope": "daily",
            "times": dates, "hoverfmt": "%Y-%m-%d",
            "rsi": daily["rsi_series"], "k": daily["stoch_k_series"], "d": daily["stoch_d_series"],
        }
    elif intraday["available"]:
        osc = {
            "available": True, "label": intraday["label"], "scope": "intraday",
            "times": [_iso(t) for t in ser["times"]], "hoverfmt": "%H:%M",
            "rsi": intraday["rsi_series"], "k": intraday["stoch_k_series"],
            "d": intraday["stoch_d_series"],
        }
    else:
        osc = {"available": False, "label": daily["label"], "scope": "none"}

    return {
        "series": {
            "times": [_iso(t) for t in ser["times"]],
            "closes": ser["closes"],
            "cvd": [round(v, 2) for v in ser["cvd_shares"]],
        },
        "pivots": {"highs": ser["pivot_highs"], "lows": ser["pivot_lows"]},
        "divergences": [
            {"kind": d["kind"], "from_idx": d["from"]["idx"], "to_idx": d["to"]["idx"]}
            for d in sig["divergence"]["bullish"] + sig["divergence"]["bearish"]
        ],
        "osc": osc,
    }


_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{TITLE}}</title>
<style>{{CSS}}</style>
</head>
<body>
<div class="wrap">

  <header class="page">
    <div>
      <h1>{{ISIN}}</h1>
      <p class="sub">{{DATE}} &middot; {{SESSION}} &middot; {{BUCKET}}-minute buckets
      &middot; <code>{{SOURCE}}</code></p>
    </div>
    <button class="theme" id="theme-toggle" type="button">Toggle theme</button>
  </header>

  {{TILES}}

  <section class="card">
    <div class="card-head"><h2>Setup conditions</h2></div>
    <p class="hint">Each condition met, not met, or lacking the data to judge, with the
    number behind it. Deliberately not reduced to a single score: these conditions are
    not independent, not equally weighted, and none has yet been tested against forward
    returns on this venue. The tally counts conditions &mdash; it does not rank the setup.</p>
    {{CHECKLIST}}
  </section>

  <section class="card">
    <div class="card-head"><h2>Intraday tape</h2></div>
    <p class="hint">Price on top, buy and sell notional per bucket in the middle, and the
    running total of buy minus sell at the bottom. The bottom panel is the one to read for
    direction: a line that keeps climbing while price falls is accumulation into weakness;
    the two agreeing is trend.{{TRUNC}}</p>
    <div id="chart-tape" class="chart"></div>
    <details class="tv">
      <summary>Table view &mdash; flow per bucket</summary>
      <div class="scroll">{{BUCKET_TABLE}}</div>
    </details>
  </section>

  <div class="split">
    <section class="card">
      <div class="card-head"><h2>Volume profile</h2></div>
      <p class="hint">Buying (right) and selling (left) at each price level. The shaded band
      is the value area holding 70% of volume; POC is the single busiest price. These are the
      levels the session actually defended.</p>
      <div id="chart-profile" class="chart"></div>
    </section>

    <section class="card">
      <div class="card-head"><h2>Flow by trade size</h2></div>
      <p class="hint">Whether the larger tickets lean the same way as the small ones. When
      every tier points one way the flow is broad; when only the smallest tier is buying,
      it is retail alone.</p>
      <div id="chart-tiers" class="chart"></div>
      <details class="tv">
        <summary>Table view &mdash; size tiers</summary>
        <div class="scroll">{{TIER_TABLE}}</div>
      </details>
    </section>
  </div>

  <section class="card">
    <div class="card-head"><h2>Delta &amp; divergence</h2></div>
    <p class="hint">Price above, cumulative delta below, both marked at their swing
    points. Delta is measured in <strong>shares</strong>, not notional: a notional delta
    shrinks as price falls, which works directly against a test looking for higher lows
    while price makes lower lows. A dashed connector marks where the two series
    disagree &mdash; price making a lower low while delta makes a higher low is buyers
    absorbing the supply.</p>
    <div id="chart-delta" class="chart"></div>
    {{DIVERGENCE}}
  </section>

  {{OSCILLATORS}}

  {{HISTORY}}

  {{ANALYSIS}}

  <section class="card">
    <div class="card-head"><h2>Largest prints</h2></div>
    <p class="hint">The biggest tickets of the session by notional.</p>
    <div class="scroll">{{LARGEST_TABLE}}</div>
  </section>

  <footer class="notes">
    <h2>How to read this, and what it cannot tell you</h2>
    <ul>
      <li><strong>This venue does not set the price.</strong> These are prints from one
      retail exchange ({{VENUES}}). The primary listing venue carries far more volume, so
      what you see here is a sample of retail sentiment, not the flow that moves the price.</li>
      <li><strong>Buy share is only meaningful against the baseline.</strong> Across every
      instrument on this venue today, {{BASELINE}} of directional notional was buy-side.
      A stock at 70% buy is below average, not bullish. The tiles compare against that number.</li>
      <li><strong>Retail flow is often contrarian.</strong> Heavy buying into a falling price
      is dip-buying. It is a sentiment reading, not evidence the price will recover.</li>
      <li><strong>Matched prints were deduplicated.</strong> Crossed trades are reported from
      both sides; {{COLLAPSED}} double prints were collapsed so volume is not counted twice.</li>
      <li><strong>One session is not a baseline.</strong> Flow becomes predictive only when
      ranked against an instrument's own history. Keep adding daily files to
      <code>data/</code> and the across-sessions panel fills in.</li>
      <li><strong>No bid/ask or order book depth</strong> is in this data, so nothing here
      measures spread, liquidity, or resting interest.</li>
    </ul>
  </footer>

</div>

<script src="{{PLOTLY}}"></script>
<script>window.__TV__ = {{PAYLOAD}};</script>
<script>{{JS}}</script>
</body>
</html>
"""
