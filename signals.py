#!/usr/bin/env python3
"""Order-flow signals: cumulative delta, divergence, absorption, structure, oscillators.

The exchange publishes the aggressor side on every print, so no trade classification
is needed here. The quote rule (classify by comparing the print against the prevailing
bid/ask) exists to *estimate* that field and misclassifies a meaningful share of
prints; with the real side given, estimating it would be strictly worse.

Cumulative delta is carried in **shares**, not notional. Notional delta has a price
bias baked in - as price falls, the same share count produces less notional - which
works directly against a divergence test hunting for higher lows while price makes
lower lows. Notional is still reported, for sizing; shares drive the signals.
"""

from __future__ import annotations

from typing import Sequence

# A pivot needs this many buckets either side to count as a swing.
PIVOT_WINDOW = 2
# Ignore swing pairs closer together than this in price - they are noise, not structure.
MIN_SWING_SEPARATION_PCT = 0.15
# Report at most this many divergences per direction, most recent first.
MAX_DIVERGENCES = 3
RSI_PERIOD = 14
STOCH_PERIOD = 14
STOCH_SMOOTH = 3


# --------------------------------------------------------------------------- #
# Swing / pivot detection
# --------------------------------------------------------------------------- #


def find_pivots(values: Sequence[float], k: int = PIVOT_WINDOW) -> tuple[list[int], list[int]]:
    """Fractal pivots: index i is a swing high if it tops its +/-k window.

    Returns (high_indices, low_indices). A flat window yields neither, so a run of
    identical values does not manufacture swings.
    """
    highs: list[int] = []
    lows: list[int] = []
    n = len(values)
    if n < 2 * k + 1:
        return highs, lows

    for i in range(k, n - k):
        window = values[i - k : i + k + 1]
        hi, lo = max(window), min(window)
        if hi == lo:
            continue
        if values[i] == hi:
            highs.append(i)
        if values[i] == lo:
            lows.append(i)
    return highs, lows


def _significant(a: float, b: float) -> bool:
    """True when two swing prices differ by enough to be structure rather than noise."""
    if a == 0:
        return False
    return abs(b - a) / abs(a) * 100 >= MIN_SWING_SEPARATION_PCT


def detect_divergences(
    times: Sequence[str],
    prices: Sequence[float],
    delta: Sequence[float],
) -> dict:
    """Compare price swings against cumulative-delta swings at the same points.

    Bullish: price makes a lower low while cumulative delta makes a higher low -
    sellers are pushing price down but buyers are absorbing the supply.
    Bearish: price makes a higher high while delta makes a lower high.
    """
    highs, lows = find_pivots(prices)
    bullish: list[dict] = []
    bearish: list[dict] = []

    for i, j in zip(lows, lows[1:]):
        if prices[j] < prices[i] and _significant(prices[i], prices[j]) and delta[j] > delta[i]:
            bullish.append(
                {
                    "kind": "bullish",
                    "from": {"time": times[i], "price": prices[i], "delta": delta[i], "idx": i},
                    "to": {"time": times[j], "price": prices[j], "delta": delta[j], "idx": j},
                    "price_change_pct": (prices[j] / prices[i] - 1) * 100,
                    "delta_change": delta[j] - delta[i],
                }
            )

    for i, j in zip(highs, highs[1:]):
        if prices[j] > prices[i] and _significant(prices[i], prices[j]) and delta[j] < delta[i]:
            bearish.append(
                {
                    "kind": "bearish",
                    "from": {"time": times[i], "price": prices[i], "delta": delta[i], "idx": i},
                    "to": {"time": times[j], "price": prices[j], "delta": delta[j], "idx": j},
                    "price_change_pct": (prices[j] / prices[i] - 1) * 100,
                    "delta_change": delta[j] - delta[i],
                }
            )

    return {
        "bullish": bullish[-MAX_DIVERGENCES:][::-1],
        "bearish": bearish[-MAX_DIVERGENCES:][::-1],
        "pivot_highs": highs,
        "pivot_lows": lows,
    }


# --------------------------------------------------------------------------- #
# Absorption - effort against result
# --------------------------------------------------------------------------- #


def absorption(buckets: Sequence[dict], day_low: float, day_high: float) -> dict:
    """Delta spent per unit of price actually achieved.

    A bucket that absorbs a large one-sided delta while price barely moves is someone
    filling size against the flow. Measured continuously rather than only at swing
    points, so it does not depend on pivot-detection settings the way divergence does.
    """
    scored: list[dict] = []
    for b in buckets:
        if b["n"] == 0 or not b["open"]:
            continue
        effort = abs(b["delta_shares"])
        if effort == 0:
            continue
        result_bps = abs(b["close"] - b["open"]) / b["open"] * 10_000
        scored.append(
            {
                "time": b["start"],
                "effort_shares": effort,
                "result_bps": result_bps,
                "ratio": effort / max(result_bps, 1.0),
                "delta_shares": b["delta_shares"],
                "close": b["close"],
                "open": b["open"],
            }
        )

    if not scored:
        return {"events": [], "at_lows": None, "at_highs": None}

    scored.sort(key=lambda s: s["ratio"], reverse=True)
    top = scored[:3]

    rng = day_high - day_low
    at_lows = at_highs = None
    if rng > 0:
        for s in top:
            pos = (s["close"] - day_low) / rng
            if at_lows is None and pos <= 0.25 and s["delta_shares"] > 0:
                at_lows = dict(s, range_position=pos)
            if at_highs is None and pos >= 0.75 and s["delta_shares"] < 0:
                at_highs = dict(s, range_position=pos)

    return {"events": top, "at_lows": at_lows, "at_highs": at_highs}


# --------------------------------------------------------------------------- #
# Local market structure
# --------------------------------------------------------------------------- #


def structure(prices: Sequence[float], times: Sequence[str]) -> dict:
    """Break of structure: did the close clear the swing that actually capped the move?

    The reference level is deliberately not the most recent pivot. A pivot needs k bars
    either side to confirm, so the latest one is always within a few bars of the close
    and nearly any close "breaks" it - the test would fire on noise. The level that
    means something is the swing high formed *before* the most recent swing low: that is
    the resistance the current move has to clear to make a higher high. Mirrored for the
    downside.
    """
    highs, lows = find_pivots(prices)
    empty = {
        "last_swing_high": None, "last_swing_low": None, "close": None,
        "reference_high": None, "reference_low": None,
        "broke_up": None, "broke_down": None,
    }
    if not prices:
        return empty

    close = prices[-1]
    sh = highs[-1] if highs else None
    sl = lows[-1] if lows else None

    # Resistance: the last swing high that formed before the most recent swing low.
    ref_hi = next((i for i in reversed(highs) if sl is not None and i < sl), None)
    # Support: the last swing low that formed before the most recent swing high.
    ref_lo = next((i for i in reversed(lows) if sh is not None and i < sh), None)

    def pt(i):
        return {"price": prices[i], "time": times[i]} if i is not None else None

    return {
        "last_swing_high": pt(sh),
        "last_swing_low": pt(sl),
        "reference_high": pt(ref_hi),
        "reference_low": pt(ref_lo),
        "close": close,
        "broke_up": (close > prices[ref_hi]) if ref_hi is not None else None,
        "broke_down": (close < prices[ref_lo]) if ref_lo is not None else None,
    }


# --------------------------------------------------------------------------- #
# Oscillators
# --------------------------------------------------------------------------- #


def rsi(closes: Sequence[float], period: int = RSI_PERIOD) -> list[float | None]:
    """Wilder's RSI. Leading entries are None until the first full period."""
    out: list[float | None] = [None] * len(closes)
    if len(closes) < period + 1:
        return out

    gains = losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    avg_gain, avg_loss = gains / period, losses / period
    out[period] = 100.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)

    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(d, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-d, 0.0)) / period
        out[i] = 100.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)

    return out


def stochastic(
    highs: Sequence[float], lows: Sequence[float], closes: Sequence[float],
    period: int = STOCH_PERIOD, smooth: int = STOCH_SMOOTH,
) -> tuple[list[float | None], list[float | None]]:
    """Stochastic %K and its %D signal line."""
    n = len(closes)
    k: list[float | None] = [None] * n
    for i in range(period - 1, n):
        hh = max(highs[i - period + 1 : i + 1])
        ll = min(lows[i - period + 1 : i + 1])
        k[i] = 50.0 if hh == ll else 100 * (closes[i] - ll) / (hh - ll)

    d: list[float | None] = [None] * n
    for i in range(n):
        window = [v for v in k[max(0, i - smooth + 1) : i + 1] if v is not None]
        if len(window) == smooth:
            d[i] = sum(window) / smooth
    return k, d


def oscillators(highs, lows, closes, label: str, unit: str = "bar") -> dict:
    """RSI and stochastic for one bar series, with enough context to judge them."""
    need = max(RSI_PERIOD + 1, STOCH_PERIOD + STOCH_SMOOTH - 1)
    if len(closes) < need:
        return {
            "label": label, "available": False, "bars": len(closes), "unit": unit,
            "bars_needed": need, "missing": need - len(closes),
        }

    r = rsi(closes)
    k, d = stochastic(highs, lows, closes)
    last_r, last_k, last_d = r[-1], k[-1], d[-1]
    prev_k = k[-2] if len(k) > 1 else None

    return {
        "label": label, "available": True, "bars": len(closes), "unit": unit,
        "rsi": last_r,
        "rsi_series": r,
        "rsi_state": None if last_r is None else (
            "oversold" if last_r < 30 else "overbought" if last_r > 70 else "neutral"
        ),
        "stoch_k": last_k, "stoch_d": last_d,
        "stoch_k_series": k, "stoch_d_series": d,
        "stoch_state": None if last_k is None else (
            "oversold" if last_k < 20 else "overbought" if last_k > 80 else "neutral"
        ),
        "stoch_turning_up": (
            last_k is not None and prev_k is not None and last_d is not None
            and last_k > prev_k and last_k > last_d
        ),
    }


# --------------------------------------------------------------------------- #
# Setup checklist
# --------------------------------------------------------------------------- #


def _row(name, state, favours, evidence):
    return {"name": name, "state": state, "favours": favours, "evidence": evidence}


def build_checklist(m: dict, sig: dict) -> dict:
    """Each condition reported met / not met / unavailable, with the number behind it.

    Deliberately not reduced to a single score: these conditions are not independent,
    they are not equally weighted, and none of them has been validated against forward
    returns on this venue yet. A composite number would imply a precision that does
    not exist. The tally counts conditions; it does not rank the setup.
    """
    rows: list[dict] = []
    price, flow, vp = m["price"], m["flow"], m["volume_profile"]
    div, ab, st = sig["divergence"], sig["absorption"], sig["structure"]

    # --- flow-based ---
    if div["bullish"]:
        d = div["bullish"][0]
        rows.append(_row(
            "Bullish CVD divergence", "met", "bullish",
            f"price {d['from']['price']:,.2f} -> {d['to']['price']:,.2f} "
            f"({d['price_change_pct']:+.2f}%) while delta rose {d['delta_change']:+,.0f} shares"
        ))
    elif div["bearish"]:
        d = div["bearish"][0]
        rows.append(_row(
            "Bearish CVD divergence", "met", "bearish",
            f"price {d['from']['price']:,.2f} -> {d['to']['price']:,.2f} "
            f"({d['price_change_pct']:+.2f}%) while delta fell {d['delta_change']:+,.0f} shares"
        ))
    else:
        rows.append(_row("CVD divergence", "unmet", "neutral",
                         "no qualifying divergence between price and delta swings"))

    if ab["at_lows"]:
        e = ab["at_lows"]
        rows.append(_row(
            "Absorption at the lows", "met", "bullish",
            f"{e['delta_shares']:+,.0f} shares absorbed for {e['result_bps']:.0f} bps of movement, "
            f"{e['range_position'] * 100:.0f}% up the day's range"
        ))
    elif ab["at_highs"]:
        e = ab["at_highs"]
        rows.append(_row(
            "Distribution at the highs", "met", "bearish",
            f"{e['delta_shares']:+,.0f} shares absorbed for {e['result_bps']:.0f} bps of movement, "
            f"{e['range_position'] * 100:.0f}% up the day's range"
        ))
    else:
        rows.append(_row("Absorption at an extreme", "unmet", "neutral",
                         "heaviest absorption did not land at the day's extremes"))

    late = m["late_session"]
    if late["trades"] >= 3 and late["net_notional"] > 0:
        rows.append(_row("Late-session flow held", "met", "bullish",
                         f"last {late['minutes']}m net {late['net_notional']:+,.0f} EUR "
                         f"over {late['trades']} prints"))
    elif late["trades"] >= 3 and late["net_notional"] < 0:
        rows.append(_row("Late-session flow held", "met", "bearish",
                         f"last {late['minutes']}m net {late['net_notional']:+,.0f} EUR "
                         f"over {late['trades']} prints"))
    else:
        rows.append(_row("Late-session flow held", "unavailable", "neutral",
                         f"only {late['trades']} prints in the last {late['minutes']} minutes"))

    # --- structure ---
    if st["broke_up"]:
        rows.append(_row("Break of structure", "met", "bullish",
                         f"close {st['close']:,.2f} above reference swing high "
                         f"{st['reference_high']['price']:,.2f}"))
    elif st["broke_down"]:
        rows.append(_row("Break of structure", "met", "bearish",
                         f"close {st['close']:,.2f} below reference swing low "
                         f"{st['reference_low']['price']:,.2f}"))
    elif st["reference_high"] or st["reference_low"]:
        ref = st["reference_high"] or st["reference_low"]
        rows.append(_row("Break of structure", "unmet", "neutral",
                         f"close {st['close']:,.2f} still inside structure, "
                         f"reference level {ref['price']:,.2f}"))
    else:
        rows.append(_row("Break of structure", "unavailable", "neutral",
                         "not enough confirmed swings to define a reference level"))

    # --- level context ---
    cvw = price["close_vs_vwap_pct"]
    rows.append(_row(
        "Close reclaimed VWAP", "met" if (cvw or 0) > 0 else "unmet",
        "bullish" if (cvw or 0) > 0 else "bearish",
        f"close {price['close']:,.2f} vs VWAP {price['vwap']:,.3f} ({cvw:+.2f}%)"
    ))

    va = vp["value_area"]
    if va:
        if price["close"] <= va["low"]:
            rows.append(_row("Position in value area", "met", "bullish",
                             f"close {price['close']:,.2f} at or below value-area low {va['low']:,.2f}"))
        elif price["close"] >= va["high"]:
            rows.append(_row("Position in value area", "met", "bearish",
                             f"close {price['close']:,.2f} at or above value-area high {va['high']:,.2f}"))
        else:
            rows.append(_row("Position in value area", "unmet", "neutral",
                             f"close {price['close']:,.2f} inside value area "
                             f"{va['low']:,.2f}-{va['high']:,.2f}"))

    poc = vp["poc"]
    if poc:
        above = price["close"] > poc["price"]
        rows.append(_row(
            "Close vs point of control", "met", "bullish" if above else "bearish",
            f"close {price['close']:,.2f} {'above' if above else 'below'} POC {poc['price']:,.2f}"
        ))

    # --- oscillators ---
    for osc in (sig["daily_oscillators"], sig["intraday_oscillators"]):
        tag = osc["label"]
        if not osc["available"]:
            u = osc["unit"] + ("" if osc["missing"] == 1 else "s")
            rows.append(_row(f"{tag} RSI({RSI_PERIOD})", "unavailable", "neutral",
                             f"needs {osc['missing']} more {u}; have {osc['bars']}"))
            continue
        state = osc["rsi_state"]
        rows.append(_row(
            f"{tag} RSI({RSI_PERIOD})",
            "met" if state in ("oversold", "overbought") else "unmet",
            "bullish" if state == "oversold" else "bearish" if state == "overbought" else "neutral",
            f"RSI {osc['rsi']:.1f} ({state})"
        ))
        if osc["stoch_k"] is not None:
            ss = osc["stoch_state"]
            turning = " and turning up" if osc["stoch_turning_up"] else ""
            rows.append(_row(
                f"{tag} stochastic",
                "met" if ss in ("oversold", "overbought") else "unmet",
                "bullish" if ss == "oversold" else "bearish" if ss == "overbought" else "neutral",
                f"%K {osc['stoch_k']:.1f} / %D {osc['stoch_d']:.1f} ({ss}{turning})"
            ))

    tally = {
        "bullish": sum(1 for r in rows if r["state"] == "met" and r["favours"] == "bullish"),
        "bearish": sum(1 for r in rows if r["state"] == "met" and r["favours"] == "bearish"),
        "unmet": sum(1 for r in rows if r["state"] == "unmet"),
        "unavailable": sum(1 for r in rows if r["state"] == "unavailable"),
        "total": len(rows),
    }
    return {"rows": rows, "tally": tally}


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def compute(m: dict, history: list[dict], bucket_minutes: int) -> dict:
    """All signals for one instrument-session."""
    active = [b for b in m["buckets"] if b["n"] > 0]
    times = [b["start"] for b in active]
    closes = [b["close"] for b in active]
    cvd_shares = [b["cum_delta_shares"] for b in active]

    div = detect_divergences(times, closes, cvd_shares)
    ab = absorption(m["buckets"], m["price"]["low"], m["price"]["high"])
    st = structure(closes, times)

    intraday = oscillators(
        [b["high"] for b in active], [b["low"] for b in active], closes,
        f"Intraday {bucket_minutes}m", unit="bucket",
    )

    # Daily bars: every prior session in the store, then today.
    d_high = [h["high"] for h in history] + [m["price"]["high"]]
    d_low = [h["low"] for h in history] + [m["price"]["low"]]
    d_close = [h["close"] for h in history] + [m["price"]["close"]]
    daily = oscillators(d_high, d_low, d_close, "Daily", unit="session")

    sig = {
        "divergence": div,
        "absorption": ab,
        "structure": st,
        "intraday_oscillators": intraday,
        "daily_oscillators": daily,
        "delta": {
            "shares": m["flow"]["buy_qty"] - m["flow"]["sell_qty"],
            "notional": m["flow"]["net_notional"],
            "final_cum_shares": cvd_shares[-1] if cvd_shares else 0.0,
        },
        "series": {
            "times": times, "closes": closes, "cvd_shares": cvd_shares,
            "pivot_highs": div["pivot_highs"], "pivot_lows": div["pivot_lows"],
        },
    }
    sig["checklist"] = build_checklist(m, sig)
    return sig
