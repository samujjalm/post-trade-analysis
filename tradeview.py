#!/usr/bin/env python3
"""
tradeview - intraday order-flow analysis for EIX official trade lists.

Reads an exchange "Official Trade List" CSV, computes buy/sell flow metrics for a
single ISIN, renders a self-contained HTML report, and asks the local Claude CLI
for a written read of the flow.

    python3 tradeview.py --isin DE0005493365
    python3 tradeview.py --isin DE0005493365 --bucket 30 --open
    python3 tradeview.py --top 25 --side buy

Zero third-party dependencies - standard library only. Plotly loads from a CDN in
the generated HTML, so the report needs a network connection to draw its charts.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import webbrowser
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, NamedTuple

import render
import signals

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
REPORT_DIR = ROOT / "reports"
CACHE_DIR = ROOT / "cache"
SUMMARY_DIR = CACHE_DIR / "daily"
ANALYSIS_DIR = CACHE_DIR / "analysis"

# Bump when the shape of a cached daily summary changes, to invalidate old files.
SUMMARY_VERSION = 5
# Bump when the analysis prompt or its payload changes, to invalidate old answers.
ANALYSIS_VERSION = 3

# Two matched ("M") prints of the same size and price within this window are one
# trade reported from both sides. See docs in README.
MATCHED_PAIR_WINDOW_MS = 2_000

# An ISIN needs at least this many trades before its buy share is stable enough to
# rank against the rest of the market.
BASELINE_MIN_TRADES = 20

SIZE_TIERS: list[tuple[str, float, float]] = [
    ("< EUR 500", 0.0, 500.0),
    ("EUR 500-2k", 500.0, 2_000.0),
    ("EUR 2k-10k", 2_000.0, 10_000.0),
    ("EUR 10k+", 10_000.0, math.inf),
]

LATE_SESSION_MINUTES = 90
MAX_TRADES_TO_PLOT = 8_000


def log(msg: str = "") -> None:
    """Progress and status go to stderr, so stdout carries only data.

    This is what lets `--top ... --csv` be piped into another tool without the
    progress lines landing in the middle of the rows.
    """
    print(msg, file=sys.stderr, flush=True)


class Trade(NamedTuple):
    ts: int  # epoch milliseconds, UTC
    isin: str
    qty: float
    price: float
    venue: str
    side: str  # "B" | "S" | "M"

    @property
    def notional(self) -> float:
        return self.qty * self.price


# --------------------------------------------------------------------------- #
# Loading and normalisation
# --------------------------------------------------------------------------- #

_TS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?Z?$")


def parse_timestamp(raw: str) -> int:
    """Parse the file's ISO-8601 UTC timestamp into epoch milliseconds."""
    m = _TS_RE.match(raw.strip())
    if not m:
        raise ValueError(f"unrecognised timestamp: {raw!r}")
    y, mo, d, h, mi, s, frac = m.groups()
    dt = datetime(int(y), int(mo), int(d), int(h), int(mi), int(s), tzinfo=timezone.utc)
    ms = int(dt.timestamp() * 1000)
    if frac:
        ms += int(frac.ljust(3, "0")[:3])
    return ms


def dedupe_matched(trades: list[Trade]) -> tuple[list[Trade], int]:
    """Collapse double-printed matched trades.

    A crossed trade is reported once per side, giving two rows with identical
    ISIN/quantity/price milliseconds apart. Counting both doubles the volume, so
    each such pair is collapsed to a single print. Matched trades that do not pair
    up are genuine singles and are kept as they are.
    """
    kept: list[Trade] = []
    groups: dict[tuple[str, float, float], list[Trade]] = defaultdict(list)

    for t in trades:
        if t.side == "M":
            groups[(t.isin, t.qty, t.price)].append(t)
        else:
            kept.append(t)

    dropped = 0
    for group in groups.values():
        group.sort(key=lambda t: t.ts)
        i = 0
        while i < len(group):
            pair_follows = (
                i + 1 < len(group) and group[i + 1].ts - group[i].ts <= MATCHED_PAIR_WINDOW_MS
            )
            kept.append(group[i])
            if pair_follows:
                dropped += 1
                i += 2
            else:
                i += 1

    kept.sort(key=lambda t: t.ts)
    return kept, dropped


def load_trade_file(path: Path) -> tuple[list[Trade], dict]:
    """Read one official trade list into normalised, deduplicated trades."""
    trades: list[Trade] = []
    skipped = 0

    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "rt", newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        required = {
            "Trading day & Trading time UTC",
            "Instrument Identifier",
            "Quantity",
            "Unit Price",
            "Side",
        }
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise SystemExit(
                f"{path.name}: missing expected column(s): {', '.join(sorted(missing))}"
            )

        for row in reader:
            try:
                qty = float(row["Quantity"])
                price = float(row["Unit Price"])
                if qty <= 0 or price <= 0:
                    skipped += 1
                    continue
                trades.append(
                    Trade(
                        ts=parse_timestamp(row["Trading day & Trading time UTC"]),
                        isin=row["Instrument Identifier"].strip(),
                        qty=qty,
                        price=price,
                        venue=(row.get("Venue Identifier") or "").strip(),
                        side=(row["Side"] or "").strip().upper(),
                    )
                )
            except (ValueError, KeyError, TypeError):
                skipped += 1

    trades, matched_dropped = dedupe_matched(trades)
    meta = {
        "file": path.name,
        "rows_skipped": skipped,
        "matched_prints_collapsed": matched_dropped,
        "trades": len(trades),
    }
    return trades, meta


def session_date(trades: Iterable[Trade]) -> str:
    for t in trades:
        return datetime.fromtimestamp(t.ts / 1000, timezone.utc).strftime("%Y-%m-%d")
    return "unknown"


# --------------------------------------------------------------------------- #
# Per-day summaries (the multi-day store)
# --------------------------------------------------------------------------- #


def summarise_day(trades: list[Trade]) -> dict:
    """Compact per-ISIN aggregate for one session, cached to disk for history."""
    agg: dict[str, dict] = {}

    for t in trades:
        a = agg.get(t.isin)
        if a is None:
            a = agg[t.isin] = {
                "n": 0, "qty": 0.0, "notional": 0.0,
                "buy_n": 0, "buy_notional": 0.0, "buy_qty": 0.0,
                "sell_n": 0, "sell_notional": 0.0, "sell_qty": 0.0,
                "matched_n": 0, "matched_notional": 0.0,
                "open": t.price, "high": t.price, "low": t.price, "close": t.price,
                "first_ts": t.ts, "last_ts": t.ts,
            }
        v = t.notional
        a["n"] += 1
        a["qty"] += t.qty
        a["notional"] += v
        if t.side == "B":
            a["buy_n"] += 1
            a["buy_notional"] += v
            a["buy_qty"] += t.qty
        elif t.side == "S":
            a["sell_n"] += 1
            a["sell_notional"] += v
            a["sell_qty"] += t.qty
        else:
            a["matched_n"] += 1
            a["matched_notional"] += v
        if t.price > a["high"]:
            a["high"] = t.price
        if t.price < a["low"]:
            a["low"] = t.price
        if t.ts >= a["last_ts"]:
            a["last_ts"] = t.ts
            a["close"] = t.price
        if t.ts <= a["first_ts"]:
            a["first_ts"] = t.ts
            a["open"] = t.price

    for a in agg.values():
        a["vwap"] = a["notional"] / a["qty"] if a["qty"] else 0.0
        directional = a["buy_notional"] + a["sell_notional"]
        a["buy_share"] = a["buy_notional"] / directional if directional else None
        a["net_notional"] = a["buy_notional"] - a["sell_notional"]
        # Trim before this goes to disk: a year of sessions x 14k instruments adds up,
        # and the open/close prices have already been resolved from these timestamps.
        a.pop("first_ts", None)
        a.pop("last_ts", None)
        for k in ("notional", "buy_notional", "sell_notional", "matched_notional",
                  "net_notional", "vwap"):
            a[k] = round(a[k], 4)
        for k in ("qty", "buy_qty", "sell_qty"):
            a[k] = round(a[k], 4)
        if a["buy_share"] is not None:
            a["buy_share"] = round(a["buy_share"], 6)

    market = market_baseline(agg)
    return {"version": SUMMARY_VERSION, "date": session_date(trades), "market": market, "isins": agg}


def market_baseline(agg: dict[str, dict]) -> dict:
    """Market-wide reference for the day.

    Buy prints outnumber sell prints across this venue as a matter of course, so a
    single ISIN's buy share means nothing until it is read against the day's own
    baseline. This produces that baseline plus the distribution needed to rank an
    ISIN inside it.
    """
    total_buy = sum(a["buy_notional"] for a in agg.values())
    total_sell = sum(a["sell_notional"] for a in agg.values())
    directional = total_buy + total_sell

    shares = sorted(
        a["buy_share"]
        for a in agg.values()
        if a["buy_share"] is not None and a["n"] >= BASELINE_MIN_TRADES
    )

    return {
        "isin_count": len(agg),
        "trade_count": sum(a["n"] for a in agg.values()),
        "total_notional": sum(a["notional"] for a in agg.values()),
        "buy_share": (total_buy / directional) if directional else None,
        "liquid_isin_count": len(shares),
        "buy_share_distribution": shares,
        "buy_share_median": shares[len(shares) // 2] if shares else None,
    }


def data_files() -> list[Path]:
    """Every trade list in the store, plain or gzipped, oldest first."""
    return sorted(
        list(DATA_DIR.glob("*.csv")) + list(DATA_DIR.glob("*.csv.gz")),
        key=lambda p: p.name,
    )


def summary_path(date: str) -> Path:
    # Gzipped: a summary covers every instrument that traded, which is ~2.7 MB of JSON
    # per session. Over a year of history that is most of a gigabyte uncompressed.
    return SUMMARY_DIR / f"{date}.json.gz"


_FILE_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def get_day_summary(path: Path, *, refresh: bool = False) -> dict:
    """Load a day's summary from cache, computing and storing it on first sight.

    The cache is addressed by the session date parsed from the filename, so a lookup
    reads at most one summary. Scanning every cached summary instead would mean
    re-parsing the whole cache once per file - quadratic, and each summary is megabytes.
    """
    stat = path.stat()
    fingerprint = f"{stat.st_size}:{int(stat.st_mtime)}:{SUMMARY_VERSION}"

    if not refresh:
        m = _FILE_DATE_RE.search(path.name)
        if m:
            candidate = summary_path(m.group(1))
            if candidate.exists():
                try:
                    with gzip.open(candidate, "rt", encoding="utf-8") as fh:
                        cached = json.load(fh)
                    if (cached.get("source") == path.name
                            and cached.get("fingerprint") == fingerprint):
                        return cached
                except (json.JSONDecodeError, OSError, EOFError):
                    pass

    # Cache miss: parsing a session takes about a second, and a fresh store has
    # dozens of them, so say what is happening rather than sitting silent.
    log(f"    summarising {path.name}")
    trades, meta = load_trade_file(path)
    summary = summarise_day(trades)
    summary["source"] = path.name
    summary["fingerprint"] = fingerprint
    summary["meta"] = meta

    SUMMARY_DIR.mkdir(parents=True, exist_ok=True)
    with gzip.open(summary_path(summary["date"]), "wt", encoding="utf-8", compresslevel=6) as fh:
        json.dump(summary, fh)
    return summary


def build_history(focus_isin: str, exclude_date: str, *, refresh: bool = False) -> list[dict]:
    """Per-day series for one ISIN across every trade list in the data store."""
    history: list[dict] = []
    for path in data_files():
        try:
            summary = get_day_summary(path, refresh=refresh)
        except (OSError, SystemExit):
            continue
        if summary["date"] == exclude_date:
            continue
        entry = summary["isins"].get(focus_isin)
        if not entry:
            continue
        history.append(
            {
                "date": summary["date"],
                "open": entry["open"],
                "high": entry["high"],
                "low": entry["low"],
                "close": entry["close"],
                "vwap": entry["vwap"],
                "net_notional": entry["net_notional"],
                "delta_shares": entry.get("buy_qty", 0.0) - entry.get("sell_qty", 0.0),
                "notional": entry["notional"],
                "buy_share": entry["buy_share"],
                "trades": entry["n"],
                "market_buy_share": summary["market"]["buy_share"],
            }
        )
    history.sort(key=lambda e: e["date"])
    return history


# --------------------------------------------------------------------------- #
# Metrics for the focus instrument
# --------------------------------------------------------------------------- #


def percentile_rank(sorted_values: list[float], value: float) -> float | None:
    """Share of the distribution at or below `value`, as a percentage."""
    if not sorted_values:
        return None
    below = sum(1 for v in sorted_values if v <= value)
    return 100.0 * below / len(sorted_values)


def time_buckets(trades: list[Trade], bucket_minutes: int, session: tuple[int, int]) -> list[dict]:
    """Buy/sell flow and price action per fixed time bucket."""
    width_ms = bucket_minutes * 60_000
    start_ms, end_ms = session
    start = (start_ms // width_ms) * width_ms

    buckets: dict[int, dict] = {}
    for t in trades:
        key = ((t.ts - start) // width_ms) * width_ms + start
        b = buckets.get(key)
        if b is None:
            b = buckets[key] = {
                "start": key, "n": 0, "qty": 0.0, "notional": 0.0,
                "buy": 0.0, "sell": 0.0, "matched": 0.0,
                "buy_qty": 0.0, "sell_qty": 0.0,
                "open": t.price, "high": t.price, "low": t.price, "close": t.price,
                "_first": t.ts, "_last": t.ts,
            }
        v = t.notional
        b["n"] += 1
        b["qty"] += t.qty
        b["notional"] += v
        if t.side == "B":
            b["buy"] += v
            b["buy_qty"] += t.qty
        elif t.side == "S":
            b["sell"] += v
            b["sell_qty"] += t.qty
        else:
            b["matched"] += v
        b["high"] = max(b["high"], t.price)
        b["low"] = min(b["low"], t.price)
        if t.ts >= b["_last"]:
            b["_last"], b["close"] = t.ts, t.price
        if t.ts <= b["_first"]:
            b["_first"], b["open"] = t.ts, t.price

    out: list[dict] = []
    cumulative = 0.0       # notional, for sizing
    cum_shares = 0.0       # shares - this is the series the signals run on
    cursor = start
    while cursor <= end_ms:
        b = buckets.get(cursor)
        if b:
            b["net"] = b["buy"] - b["sell"]
            b["delta_shares"] = b["buy_qty"] - b["sell_qty"]
            cumulative += b["net"]
            cum_shares += b["delta_shares"]
            b["cumulative_net"] = cumulative
            b["cum_delta_shares"] = cum_shares
            b["vwap"] = b["notional"] / b["qty"] if b["qty"] else None
            b.pop("_first", None)
            b.pop("_last", None)
            out.append(b)
        else:
            out.append(
                {
                    "start": cursor, "n": 0, "qty": 0.0, "notional": 0.0,
                    "buy": 0.0, "sell": 0.0, "matched": 0.0, "net": 0.0,
                    "buy_qty": 0.0, "sell_qty": 0.0, "delta_shares": 0.0,
                    "cumulative_net": cumulative, "cum_delta_shares": cum_shares, "vwap": None,
                    "open": None, "high": None, "low": None, "close": None,
                }
            )
        cursor += width_ms
    return out


def volume_profile(trades: list[Trade], bins: int = 24) -> dict:
    """Buy and sell volume stacked by price level, plus point of control and value area."""
    prices = [t.price for t in trades]
    lo, hi = min(prices), max(prices)
    if hi <= lo:
        hi = lo * 1.0001 + 1e-9

    width = (hi - lo) / bins
    levels = [
        {"low": lo + i * width, "high": lo + (i + 1) * width, "buy": 0.0, "sell": 0.0,
         "matched": 0.0, "qty": 0.0, "notional": 0.0}
        for i in range(bins)
    ]

    for t in trades:
        idx = min(int((t.price - lo) / width), bins - 1)
        lvl = levels[idx]
        lvl["qty"] += t.qty
        lvl["notional"] += t.notional
        if t.side == "B":
            lvl["buy"] += t.notional
        elif t.side == "S":
            lvl["sell"] += t.notional
        else:
            lvl["matched"] += t.notional

    for lvl in levels:
        lvl["mid"] = (lvl["low"] + lvl["high"]) / 2

    total = sum(l["notional"] for l in levels)
    poc = max(levels, key=lambda l: l["notional"]) if total else None

    # Value area: the smallest set of levels holding 70% of traded notional.
    value_area = None
    if total:
        ranked = sorted(levels, key=lambda l: l["notional"], reverse=True)
        acc, chosen = 0.0, []
        for lvl in ranked:
            chosen.append(lvl)
            acc += lvl["notional"]
            if acc >= 0.7 * total:
                break
        value_area = {
            "low": min(l["low"] for l in chosen),
            "high": max(l["high"] for l in chosen),
            "share": acc / total,
        }

    return {
        "levels": levels,
        "poc": {"price": poc["mid"], "notional": poc["notional"]} if poc else None,
        "value_area": value_area,
    }


def size_tiers(trades: list[Trade]) -> list[dict]:
    """Flow split by trade size, to separate small tickets from larger ones."""
    tiers = [
        {"label": label, "lo": lo, "hi": hi, "n": 0, "notional": 0.0,
         "buy": 0.0, "sell": 0.0, "matched": 0.0}
        for label, lo, hi in SIZE_TIERS
    ]
    for t in trades:
        v = t.notional
        for tier in tiers:
            if tier["lo"] <= v < tier["hi"]:
                tier["n"] += 1
                tier["notional"] += v
                if t.side == "B":
                    tier["buy"] += v
                elif t.side == "S":
                    tier["sell"] += v
                else:
                    tier["matched"] += v
                break
    for tier in tiers:
        directional = tier["buy"] + tier["sell"]
        tier["buy_share"] = tier["buy"] / directional if directional else None
        tier["net"] = tier["buy"] - tier["sell"]
    return tiers


def confidence(n_trades: int, notional: float, coverage: float) -> dict:
    """How far these numbers can be trusted.

    Most instruments on this venue trade a handful of times a day. Reading a story
    into eight prints is the fastest way to lose money with this tool, so every
    report states plainly how much data is behind it.
    """
    score = 0.0
    score += min(45.0, 45.0 * math.log10(max(n_trades, 1) + 1) / math.log10(301))
    score += min(35.0, 35.0 * math.log10(max(notional, 1) + 1) / math.log10(500_001))
    score += 20.0 * coverage
    score = round(min(score, 100.0), 1)

    if n_trades < 15 or notional < 5_000:
        tier, note = "INSUFFICIENT", "Too few prints to read flow. Treat every number below as noise."
    elif n_trades < 50 or notional < 20_000:
        tier, note = "LOW", "Thin tape. Directional readings are fragile and easily flipped by one trade."
    elif n_trades < 200 or notional < 100_000:
        tier, note = "MEDIUM", "Enough prints for a directional read, not enough for precise levels."
    else:
        tier, note = "HIGH", "Dense tape. Levels and flow are well supported by this session's data."

    return {"score": score, "tier": tier, "note": note, "coverage": round(coverage, 3)}


def analyse_isin(
    isin: str,
    all_trades: list[Trade],
    summary: dict,
    bucket_minutes: int,
    history: list[dict],
) -> dict:
    trades = [t for t in all_trades if t.isin == isin]
    if not trades:
        raise SystemExit(f"No trades found for {isin} in this session.")

    session = (min(t.ts for t in all_trades), max(t.ts for t in all_trades))
    qty = sum(t.qty for t in trades)
    notional = sum(t.notional for t in trades)
    prices = [t.price for t in trades]

    buys = [t for t in trades if t.side == "B"]
    sells = [t for t in trades if t.side == "S"]
    matched = [t for t in trades if t.side == "M"]
    buy_notional = sum(t.notional for t in buys)
    sell_notional = sum(t.notional for t in sells)
    directional = buy_notional + sell_notional
    buy_share = buy_notional / directional if directional else None

    vwap = notional / qty
    open_px, close_px = trades[0].price, trades[-1].price

    buckets = time_buckets(trades, bucket_minutes, session)
    active = sum(1 for b in buckets if b["n"] > 0)
    coverage = active / len(buckets) if buckets else 0.0

    market = summary["market"]
    baseline = market["buy_share"]
    # Only rank an instrument that has enough prints of its own. A single 100%-buy
    # trade would otherwise land in the 100th percentile and read as huge conviction.
    rank = (
        percentile_rank(market["buy_share_distribution"], buy_share)
        if buy_share is not None and len(trades) >= BASELINE_MIN_TRADES
        else None
    )

    late_cutoff = session[1] - LATE_SESSION_MINUTES * 60_000
    late = [t for t in trades if t.ts >= late_cutoff]
    late_buy = sum(t.notional for t in late if t.side == "B")
    late_sell = sum(t.notional for t in late if t.side == "S")

    largest = sorted(trades, key=lambda t: t.notional, reverse=True)[:15]
    venues: dict[str, int] = defaultdict(int)
    for t in trades:
        venues[t.venue or "unknown"] += 1

    result = {
        "isin": isin,
        "date": summary["date"],
        "session": {"start": session[0], "end": session[1]},
        "bucket_minutes": bucket_minutes,
        "price": {
            "open": open_px, "high": max(prices), "low": min(prices), "close": close_px,
            "vwap": vwap,
            "change_pct": (close_px / open_px - 1) * 100 if open_px else None,
            "range_pct": (max(prices) / min(prices) - 1) * 100 if min(prices) else None,
            "close_vs_vwap_pct": (close_px / vwap - 1) * 100 if vwap else None,
            "close_position_in_range": (
                (close_px - min(prices)) / (max(prices) - min(prices))
                if max(prices) > min(prices) else None
            ),
        },
        "flow": {
            "trades": len(trades), "qty": qty, "notional": notional,
            "buy_trades": len(buys), "buy_notional": buy_notional,
            "buy_qty": sum(t.qty for t in buys),
            "sell_trades": len(sells), "sell_notional": sell_notional,
            "sell_qty": sum(t.qty for t in sells),
            "matched_trades": len(matched), "matched_notional": sum(t.notional for t in matched),
            "net_notional": buy_notional - sell_notional,
            "net_shares": sum(t.qty for t in buys) - sum(t.qty for t in sells),
            "buy_share": buy_share,
            "avg_trade_notional": notional / len(trades),
            "avg_buy_notional": buy_notional / len(buys) if buys else None,
            "avg_sell_notional": sell_notional / len(sells) if sells else None,
        },
        "relative": {
            "market_buy_share": baseline,
            "market_buy_share_median": market["buy_share_median"],
            "excess_buy_share_pp": (buy_share - baseline) * 100 if buy_share is not None and baseline else None,
            "percentile_vs_liquid_isins": rank,
            "liquid_isin_count": market["liquid_isin_count"],
            "share_of_market_notional": notional / market["total_notional"] if market["total_notional"] else None,
        },
        "late_session": {
            "minutes": LATE_SESSION_MINUTES,
            "trades": len(late),
            "buy_notional": late_buy,
            "sell_notional": late_sell,
            "net_notional": late_buy - late_sell,
            "buy_share": late_buy / (late_buy + late_sell) if (late_buy + late_sell) else None,
        },
        "buckets": buckets,
        "volume_profile": volume_profile(trades),
        "size_tiers": size_tiers(trades),
        "largest_trades": [
            {"ts": t.ts, "qty": t.qty, "price": t.price, "side": t.side, "notional": t.notional}
            for t in largest
        ],
        "venues": dict(venues),
        "confidence": confidence(len(trades), notional, coverage),
        "history": history,
        "trades": [
            {"ts": t.ts, "qty": t.qty, "price": t.price, "side": t.side, "notional": t.notional}
            for t in trades[:MAX_TRADES_TO_PLOT]
        ],
        "trades_truncated": max(0, len(trades) - MAX_TRADES_TO_PLOT),
    }

    result["signals"] = signals.compute(result, history, bucket_minutes)
    return result


# --------------------------------------------------------------------------- #
# Claude analysis via the local CLI
# --------------------------------------------------------------------------- #

PROMPT_TEMPLATE = """You are reading one session of order-flow data for a single instrument and \
writing a short desk note for a retail trader who will decide how to position tomorrow.

## What this data is, and what it is not

The numbers below come from one exchange's official trade list: post-trade prints from a \
small German retail venue. Three limits are load-bearing, and your note must respect them:

1. This venue is NOT where price is set. The primary listing venue carries far more volume. \
   What you are reading is a sample of retail sentiment, not the flow that moves the price.
2. Buy prints outnumber sell prints across this whole venue as a structural fact. A high buy \
   share is only meaningful measured against the market baseline given below. Say so.
3. Retail flow is frequently a contrarian or lagging signal. Heavy retail buying into a falling \
   price is dip-buying, and it is not evidence the price will recover.

## Your task

Write the note in exactly these six sections, using markdown `##` headings:

## What the flow says
What the buy/sell split, its position versus the market baseline, the shape of the cumulative \
net flow through the day, and the trade-size mix actually show. Be concrete and quote numbers.

## Price and flow agreement
Did price and flow point the same way? Name the divergence explicitly if there was one, and say \
what that pattern typically means. Reference VWAP and where the close sat in the day's range.

## Setup conditions
Work through `signals.checklist`. Say which conditions are met and which are not, and what the \
combination adds up to. Treat a cumulative-delta divergence as the important one: it is the \
difference between absorption (buyers taking supply at a level) and simple dip-buying. If the \
checklist is mostly unmet or unavailable, say the setup has not formed. Do not describe an \
oscillator marked unavailable as if it had a value, and where an oscillator is labelled intraday, \
note that it is computed from this venue's prints alone.

## Levels that matter
Support and resistance from the volume profile - point of control, value area edges, VWAP, the \
day's high and low, and the swing levels in `signals.structure`. Give prices, and say what each \
level is built on.

## Two scenarios
A bullish and a bearish path for the next session. Each needs a specific invalidation price - \
the level that proves it wrong. Do not give a price target and do not state a probability.

## What to watch at the open
Three or four concrete, observable things that would confirm or kill each scenario.

## Rules

- Never output a price target, a probability, or a buy/sell instruction. You are describing what \
  the flow shows and what would change the picture, not issuing a recommendation.
- Lead with the data confidence tier. If it is LOW or INSUFFICIENT, say up front that the sample \
  is too thin to carry a conclusion, and keep the whole note short and hedged.
- Quote real numbers from the payload. Never invent a figure that is not in it.
- If price and flow disagree, that tension is the most interesting thing in the data. Lead with it.
- No preamble, no restating these instructions. Start at the first heading.
- Keep it under 750 words.

## Data

```json
{payload}
```
"""


def build_analysis_payload(metrics: dict) -> dict:
    """Trim the metrics to what the model actually needs.

    The raw tape can run to thousands of prints and adds nothing to a written read,
    so only the aggregates and the bucketed shape are sent.
    """
    buckets = [
        {
            "time_utc": datetime.fromtimestamp(b["start"] / 1000, timezone.utc).strftime("%H:%M"),
            "buy": round(b["buy"], 2),
            "sell": round(b["sell"], 2),
            "net": round(b["net"], 2),
            "cumulative_net": round(b["cumulative_net"], 2),
            "cumulative_delta_shares": round(b["cum_delta_shares"], 2),
            "close": b["close"],
            "vwap": round(b["vwap"], 4) if b["vwap"] else None,
            "trades": b["n"],
        }
        for b in metrics["buckets"] if b["n"] > 0
    ]

    sig = metrics["signals"]
    osc_summary = {}
    for key in ("daily_oscillators", "intraday_oscillators"):
        o = sig[key]
        osc_summary[key] = (
            {"label": o["label"], "available": False,
             "bars": o["bars"], "bars_needed": o["bars_needed"]}
            if not o["available"] else
            {"label": o["label"], "available": True, "bars": o["bars"],
             "rsi": round(o["rsi"], 1) if o["rsi"] is not None else None,
             "rsi_state": o["rsi_state"],
             "stoch_k": round(o["stoch_k"], 1) if o["stoch_k"] is not None else None,
             "stoch_d": round(o["stoch_d"], 1) if o["stoch_d"] is not None else None,
             "stoch_state": o["stoch_state"], "stoch_turning_up": o["stoch_turning_up"]}
        )

    vp = metrics["volume_profile"]
    return {
        "isin": metrics["isin"],
        "session_date": metrics["date"],
        "confidence": metrics["confidence"],
        "price": {k: (round(v, 4) if isinstance(v, float) else v) for k, v in metrics["price"].items()},
        "flow": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in metrics["flow"].items()},
        "relative_to_market": {
            k: (round(v, 4) if isinstance(v, float) else v) for k, v in metrics["relative"].items()
        },
        "late_session": {
            k: (round(v, 2) if isinstance(v, float) else v) for k, v in metrics["late_session"].items()
        },
        "time_buckets": buckets,
        "volume_profile": {
            "point_of_control": vp["poc"],
            "value_area": vp["value_area"],
            "levels": [
                {"price_mid": round(l["mid"], 4), "buy": round(l["buy"], 2), "sell": round(l["sell"], 2)}
                for l in vp["levels"] if l["notional"] > 0
            ],
        },
        "size_tiers": [
            {k: v for k, v in tier.items() if k not in ("lo", "hi")}
            for tier in metrics["size_tiers"] if tier["n"] > 0
        ],
        "largest_trades": [
            {
                "time_utc": datetime.fromtimestamp(t["ts"] / 1000, timezone.utc).strftime("%H:%M:%S"),
                "qty": t["qty"], "price": t["price"], "side": t["side"],
                "notional": round(t["notional"], 2),
            }
            for t in metrics["largest_trades"][:10]
        ],
        "signals": {
            "cumulative_delta_shares": round(sig["delta"]["final_cum_shares"], 2),
            "divergence": {
                "bullish": [_divergence_summary(d) for d in sig["divergence"]["bullish"]],
                "bearish": [_divergence_summary(d) for d in sig["divergence"]["bearish"]],
            },
            "absorption": {
                "at_lows": sig["absorption"]["at_lows"],
                "at_highs": sig["absorption"]["at_highs"],
                "top_events": [
                    {"time_utc": datetime.fromtimestamp(e["time"] / 1000, timezone.utc).strftime("%H:%M"),
                     "delta_shares": round(e["delta_shares"], 2),
                     "result_bps": round(e["result_bps"], 1),
                     "close": e["close"]}
                    for e in sig["absorption"]["events"]
                ],
            },
            "structure": sig["structure"],
            "oscillators": osc_summary,
            "checklist": sig["checklist"],
        },
        "prior_sessions": metrics["history"][-10:],
    }


def _divergence_summary(d: dict) -> dict:
    return {
        "from": {"time_utc": datetime.fromtimestamp(d["from"]["time"] / 1000, timezone.utc).strftime("%H:%M"),
                 "price": d["from"]["price"], "cumulative_delta_shares": round(d["from"]["delta"], 2)},
        "to": {"time_utc": datetime.fromtimestamp(d["to"]["time"] / 1000, timezone.utc).strftime("%H:%M"),
               "price": d["to"]["price"], "cumulative_delta_shares": round(d["to"]["delta"], 2)},
        "price_change_pct": round(d["price_change_pct"], 3),
        "delta_change_shares": round(d["delta_change"], 2),
    }


def run_claude_analysis(metrics: dict, *, refresh: bool = False, model: str | None = None) -> dict:
    """Ask the local Claude CLI for a written read, caching per ISIN and session."""
    if shutil.which("claude") is None:
        return {"status": "unavailable", "text": "", "error": "`claude` CLI not found on PATH."}

    payload = build_analysis_payload(metrics)
    payload_json = json.dumps(payload, sort_keys=True, default=str)
    key = hashlib.sha256(
        f"{ANALYSIS_VERSION}:{model or 'default'}:{payload_json}".encode()
    ).hexdigest()[:20]
    cache_file = ANALYSIS_DIR / f"{metrics['isin']}_{metrics['date']}_{key}.json"

    if cache_file.exists() and not refresh:
        try:
            cached = json.loads(cache_file.read_text())
            cached["status"] = "cached"
            return cached
        except (json.JSONDecodeError, OSError):
            pass

    prompt = PROMPT_TEMPLATE.format(payload=json.dumps(payload, indent=2, default=str))
    cmd = ["claude", "-p", "--output-format", "text"]
    if model:
        cmd += ["--model", model]

    try:
        proc = subprocess.run(
            cmd, input=prompt, text=True, capture_output=True, timeout=300
        )
    except subprocess.TimeoutExpired:
        return {"status": "error", "text": "", "error": "Claude CLI timed out after 300s."}
    except OSError as exc:
        return {"status": "error", "text": "", "error": f"Could not run Claude CLI: {exc}"}

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:800]
        return {"status": "error", "text": "", "error": f"Claude CLI exited {proc.returncode}. {detail}"}

    result = {
        "status": "fresh",
        "text": proc.stdout.strip(),
        "model": model or "default",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    ANALYSIS_DIR.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(result))
    return result


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def resolve_source(args) -> Path:
    if args.file:
        path = Path(args.file).expanduser().resolve()
        if not path.exists():
            raise SystemExit(f"No such file: {path}")
        target = DATA_DIR / path.name
        if not target.exists():
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            log(f"  ingested {path.name} into data/")
        return target

    candidates = data_files()
    if not candidates:
        raise SystemExit(
            f"No trade lists in {DATA_DIR}. Add one with --file <path-to-csv>."
        )
    if args.date:
        for c in candidates:
            if args.date in c.name:
                return c
        raise SystemExit(f"No trade list in data/ matching date {args.date}.")
    return candidates[-1]


def print_top(summary: dict, n: int, *, side: str = "both", min_trades: int = BASELINE_MIN_TRADES,
              as_csv: bool = False) -> None:
    """Rank the session's instruments by net flow.

    `side` picks the direction: "buy" ranks by the largest net buying, "sell" by the
    largest net selling, "both" by the largest imbalance either way. Ranking is by net
    notional in EUR, so it answers "where did the most money lean", which large caps
    will tend to dominate - the `vs base` column is what shows how one-sided the flow
    was relative to the instrument's own turnover.
    """
    rows = [
        (isin, a) for isin, a in summary["isins"].items()
        if a["n"] >= min_trades and a["net_notional"] is not None
    ]

    if side == "buy":
        rows = [r for r in rows if r[1]["net_notional"] > 0]
        rows.sort(key=lambda r: r[1]["net_notional"], reverse=True)
        heading = f"largest net BUY (top {n})"
    elif side == "sell":
        rows = [r for r in rows if r[1]["net_notional"] < 0]
        rows.sort(key=lambda r: r[1]["net_notional"])
        heading = f"largest net SELL (top {n})"
    else:
        rows.sort(key=lambda r: abs(r[1]["net_notional"]), reverse=True)
        heading = f"strongest directional flow, either way (top {n})"

    market = summary["market"]
    baseline = market["buy_share"]
    selected = rows[:n]

    def excess_of(a: dict) -> float:
        if a["buy_share"] is None or not baseline:
            return 0.0
        return (a["buy_share"] - baseline) * 100

    def change_of(a: dict) -> float:
        return (a["close"] / a["open"] - 1) * 100 if a["open"] else 0.0

    if as_csv:
        w = csv.writer(sys.stdout)
        w.writerow(["isin", "date", "trades", "notional", "net_notional", "buy_share",
                    "excess_vs_market_pp", "open", "close", "change_pct", "vwap"])
        for isin, a in selected:
            w.writerow([
                isin, summary["date"], a["n"], f"{a['notional']:.2f}",
                f"{a['net_notional']:.2f}",
                f"{a['buy_share']:.6f}" if a["buy_share"] is not None else "",
                f"{excess_of(a):.2f}", a["open"], a["close"],
                f"{change_of(a):.4f}", f"{a['vwap']:.4f}",
            ])
        return

    print(f"\n  Session {summary['date']} - {heading}")
    print(f"  Market baseline buy share: {baseline:.1%} (net flow is measured against this)")
    noun = "instrument" if len(rows) == 1 else "instruments"
    prints = "print" if min_trades == 1 else "prints"
    print(f"  {len(rows):,} {noun} qualify with >= {min_trades} {prints}\n")
    print(f"  {'ISIN':<14} {'trades':>7} {'notional':>12} {'net':>13} {'buy%':>7} {'vs base':>8} {'chg%':>7}")
    print("  " + "-" * 74)
    if not selected:
        print(f"  (nothing matched - try a lower --min-trades)")
    for isin, a in selected:
        print(
            f"  {isin:<14} {a['n']:>7,} {a['notional']:>12,.0f} {a['net_notional']:>+13,.0f} "
            f"{(a['buy_share'] or 0) * 100:>6.1f}% {excess_of(a):>+7.1f}p {change_of(a):>+6.2f}%"
        )
    print()


def main() -> int:
    p = argparse.ArgumentParser(
        prog="tradeview",
        description="Intraday buy/sell order-flow report from an EIX official trade list.",
    )
    p.add_argument("--isin", help="Instrument to analyse, e.g. DE0005493365")
    p.add_argument("--file", help="Trade list CSV to use (copied into data/ on first use)")
    p.add_argument("--date", help="Use the trade list in data/ matching this date")
    p.add_argument("--bucket", type=int, default=15, help="Time-bucket width in minutes (default 15)")
    p.add_argument("--top", type=int, metavar="N", help="List the N ISINs with the strongest net flow and exit")
    p.add_argument("--side", choices=("buy", "sell", "both"), default="both",
                   help="Direction for --top: largest net buying, net selling, or either (default both)")
    p.add_argument("--min-trades", type=int, default=BASELINE_MIN_TRADES, metavar="N",
                   help=f"Minimum prints for --top to include an instrument (default {BASELINE_MIN_TRADES})")
    p.add_argument("--csv", action="store_true", help="Emit --top as CSV on stdout instead of a table")
    p.add_argument("--no-analysis", action="store_true", help="Skip the Claude analysis")
    p.add_argument("--refresh", action="store_true", help="Ignore caches and recompute everything")
    p.add_argument("--model", help="Model for the Claude CLI (default: your CLI default)")
    p.add_argument("--open", action="store_true", help="Open the report in a browser when done")
    args = p.parse_args()

    if not args.isin and args.top is None:
        p.error("give --isin ISIN, or --top N to see the most active instruments")

    for d in (DATA_DIR, REPORT_DIR, SUMMARY_DIR, ANALYSIS_DIR):
        d.mkdir(parents=True, exist_ok=True)

    source = resolve_source(args)
    log(f"  reading {source.name}")
    summary = get_day_summary(source, refresh=args.refresh)

    if args.top is not None:
        print_top(summary, args.top, side=args.side, min_trades=args.min_trades,
                  as_csv=args.csv)
        return 0

    isin = args.isin.strip().upper()
    if isin not in summary["isins"]:
        raise SystemExit(f"{isin} did not trade on {summary['date']}.")

    trades, meta = load_trade_file(source)
    if meta["matched_prints_collapsed"]:
        log(f"  collapsed {meta['matched_prints_collapsed']:,} double-printed matched trades")

    history = build_history(isin, exclude_date=summary["date"], refresh=args.refresh)
    if history:
        log(f"  found {len(history)} prior session(s) for {isin}")

    log(f"  computing metrics for {isin}")
    metrics = analyse_isin(isin, trades, summary, args.bucket, history)
    c = metrics["confidence"]
    log(f"  confidence: {c['tier']} ({c['score']}/100) - {metrics['flow']['trades']:,} trades")

    if args.no_analysis:
        analysis = {"status": "skipped", "text": "", "error": None}
    else:
        log("  asking claude for a read of the flow ...")
        analysis = run_claude_analysis(metrics, refresh=args.refresh, model=args.model)
        if analysis["status"] == "cached":
            log("  using cached analysis (--refresh to regenerate)")
        elif analysis["status"] == "error":
            log(f"  analysis failed: {analysis['error']}")

    out = REPORT_DIR / f"{isin}_{metrics['date']}.html"
    out.write_text(render.build_report(metrics, analysis, meta), encoding="utf-8")
    log(f"\n  report: {out}\n")

    if args.open:
        webbrowser.open(out.as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
