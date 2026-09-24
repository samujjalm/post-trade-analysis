# tradeview

Intraday buy/sell order-flow reports from EIX official trade lists.

Point it at an ISIN and it produces a self-contained HTML report: price and flow
through the session, cumulative delta with divergences marked, a volume profile, a
setup checklist, daily oscillators, and a written read of the flow from the local
Claude CLI.

```bash
python3 fetch_data.py                            # build the history store
python3 tradeview.py --top 20 --side buy         # find the day's strongest net buying
python3 tradeview.py --isin DE0005493365 --open  # full report on one instrument
```

No third-party packages — standard library only. Python 3.9+ (syntax verified against
3.9; developed on 3.14). Plotly loads from a CDN, so the generated report needs a
network connection to draw its charts.

**[COMMANDS.md](COMMANDS.md)** is a verified command reference: every flag, the
screener recipes, terminal snippets for inspecting signals, error paths, and measured
timings.

---

## What's in the box

| File | Role |
|---|---|
| `fetch_data.py` | Downloads official trade lists from the exchange into `data/`. Re-runnable daily. |
| `tradeview.py` | CLI, parsing, metrics, the screener, the Claude call, caching. |
| `signals.py` | Cumulative delta, divergence, absorption, structure, oscillators, setup checklist. |
| `render.py` | HTML + Plotly report generation. |

```
data/      trade lists, gzipped — the history store   (~1.5 MB per session)
reports/   generated HTML, one per ISIN per day
cache/     day summaries + cached model answers       (~0.5 MB per session)
```

`data/` and `cache/` are both gzipped, so 60 sessions cost about 120 MB and a full
year roughly 500 MB. Everything under `cache/` is derived and safe to delete — it
rebuilds from `data/` at about a second per session.

## Usage

```bash
# Analyse one instrument from the newest trade list in data/
python3 tradeview.py --isin DE0005493365

# Ingest a file you downloaded yourself and open the report
python3 tradeview.py --file ~/Downloads/Official_Trade_List_2026-09-24.csv \
                     --isin DE0005493365 --open

# Screen a session
python3 tradeview.py --top 25 --side buy                     # largest net BUY
python3 tradeview.py --top 25 --side sell                    # largest net SELL
python3 tradeview.py --top 25                                # biggest imbalance either way
python3 tradeview.py --top 25 --side buy --date 2026-09-21   # any day in the store
python3 tradeview.py --top 25 --side buy --min-trades 200    # liquid names only

# Coarser buckets, skip the model, force a recompute
python3 tradeview.py --isin DE0005493365 --bucket 30 --no-analysis
python3 tradeview.py --isin DE0005493365 --refresh
```

| Flag | Meaning |
|---|---|
| `--isin` | Instrument to analyse |
| `--file` | Trade list to use; copied into `data/` on first sight |
| `--date` | Pick the session in `data/` matching this date |
| `--top N` | Print the N strongest net-flow instruments and exit |
| `--side` | Direction for `--top`: `buy`, `sell`, or `both` (default) |
| `--min-trades N` | Liquidity floor for `--top` (default 20) |
| `--csv` | Emit `--top` as CSV on stdout instead of a table |
| `--bucket` | Time-bucket width in minutes (default 15) |
| `--no-analysis` | Skip the Claude step |
| `--refresh` | Ignore every cache and recompute |
| `--model` | Model for the Claude CLI (default: your CLI default) |
| `--open` | Open the finished report in a browser |

### Screening a session

`--top` ranks by **net notional in EUR** — buy notional minus sell notional — so it
answers "where did the most money lean today". Large caps dominate that ranking by
construction; the `vs base` column is what shows how *one-sided* the flow was against
the day's market baseline, and that is where smaller names surface.

```
  Session 2026-09-23 - largest net BUY (top 5)
  Market baseline buy share: 54.8% (net flow is measured against this)
  486 instruments qualify with >= 20 prints

  ISIN            trades     notional           net    buy%  vs base    chg%
  --------------------------------------------------------------------------
  US5801351017     2,531    4,556,757    +2,902,414   82.5%   +27.7p  -4.73%
  US02079K3059     1,419    5,201,164    +2,789,693   77.3%   +22.5p  -3.34%
  IE00BK5BQT80       897    5,357,838    +2,285,458   71.6%   +16.7p  -0.68%
  IE000VAHT5T0       564    2,137,734    +1,733,750   91.1%   +36.2p  -0.52%
  US26740W1099     1,310    3,775,011    +1,390,308   68.9%   +14.1p  -7.95%
```

Progress goes to **stderr** and data to **stdout**, so `--csv` pipes cleanly:

```bash
# full reports for the day's five strongest net buyers, in one command
python3 tradeview.py --top 5 --side buy --csv 2>/dev/null | tail -n +2 | cut -d, -f1 \
  | xargs -I{} python3 tradeview.py --isin {} --no-analysis
```

`--min-trades` sets the liquidity floor. On 2026-09-23, 20 prints leaves 486 of 14,102
instruments; 200 prints leaves 61.

## Building history

```bash
python3 fetch_data.py                  # fill in the last 60 sessions
python3 fetch_data.py --sessions 120   # go further back
python3 fetch_data.py --since 2026-06-01
python3 fetch_data.py --all            # the exchange's whole archive (~1 year)
python3 fetch_data.py --list           # what's available, download nothing
```

Safe to re-run daily — stored sessions are skipped. Files land gzipped as
`data/Official_Trade_List_YYYY-MM-DD.csv.gz` (~1.5 MB instead of ~7 MB; the reader
takes plain and gzipped interchangeably). Downloads are paced 0.8 s apart with retry
and backoff, and a partial file is never left in place.

The multi-day store is what turns this from a description into something with
predictive value: the report grows an **Across sessions** panel, daily oscillators
switch on at 16 sessions, and flow percentiles start meaning something. Each session
is summarised once and cached, so adding days stays fast.

### Two endpoints, only one of them useful

The exchange's **Post-trade** page states that data "remains available for at least 24
hours", and that is literal. `/api/trade-files?tradeFileType=posttrade` serves rolling
5-minute snapshots for today and yesterday only. **There is no post-trade archive**, so
history cannot be backfilled from it.

`/api/official-trades` is the one to use: the Kursblatt archive, one complete file per
trading day, going back about a year (252 sessions as of 2026-09-24). That is what
`fetch_data.py` reads, and where `Official_Trade_List_*.csv` comes from.

Past that year, nothing recovers the data after the fact — the only fix is to keep
fetching so your store outlives the exchange's retention window. A weeknight cron is
worth setting up:

```
30 22 * * 1-5  cd /path/to/tradeview && /usr/bin/python3 fetch_data.py >> fetch.log 2>&1
```

## What the numbers mean

**Net flow** — buy notional minus sell notional. The `Side` column is published by the
exchange, so this is measured, not inferred.

**Buy share, and why the baseline matters.** Buy prints outnumber sells across this
whole venue as a structural fact — the market-wide baseline on 2026-09-23 was 54.8% of
directional notional. An instrument at 70% buy is *below* average. Every comparison in
the report is against that day's own baseline, and the percentile ranks it among
instruments with at least 20 prints.

**Volume profile** — buy and sell notional at each price level. The point of control is
the busiest price; the value area is the band holding 70% of volume. These are the
levels the session actually defended.

**Size tiers** — flow split by ticket size. When only the smallest tier is buying, the
bid is retail alone.

**Confidence** — how much data is behind the report: `INSUFFICIENT` / `LOW` / `MEDIUM` /
`HIGH`. On a typical session 47% of instruments trade exactly once and 84% trade five
times or fewer, so most ISINs cannot support a conclusion. The report says so rather
than narrating noise.

## Setup signals

The report opens with a **setup checklist**: each condition met, not met, or lacking
the data to judge, with the number behind it. Deliberately not reduced to a single
score — the conditions are not independent, not equally weighted, and none has been
tested against forward returns on this venue. The tally counts conditions; it does not
rank the setup.

**Cumulative delta is measured in shares, not notional.** Notional delta carries a
price bias: as price falls, the same share count produces less notional, which works
directly against a divergence test looking for higher lows while price makes lower
lows. Notional is still reported for sizing; shares drive every signal.

**No trade classification is performed.** The quote rule (`price >= ask` → aggressive
buy) exists to *estimate* the aggressor side from bid/ask data. This exchange publishes
the side outright, so estimating it would be strictly worse — the quote rule
misclassifies a meaningful share of prints.

| Signal | What it tests |
|---|---|
| **CVD divergence** | Price makes a lower low while cumulative delta makes a higher low — buyers absorbing supply. Bearish mirror on the highs. Swings from ±2-bucket fractal pivots, with a 0.15% minimum separation so noise is not mistaken for structure. |
| **Absorption** | Delta spent per basis point of price actually achieved. Large one-sided delta with no price movement is size being filled against the flow. Measured continuously, so it does not depend on pivot settings the way divergence does. |
| **Break of structure** | Did the close clear the swing high formed *before* the most recent swing low — the level the move actually has to beat? Not the most recent pivot, which is always within a couple of buckets of the close and would fire on noise. |
| **Level context** | Close against VWAP, point of control, and the value-area edges. |
| **RSI / Stochastic** | Wilder's RSI(14) and stochastic(14,3), daily and intraday. |

### A warning about the divergence signal

On this data, "bullish divergence" and "retail dip-buying" produce **the same
signature**: price falls, delta rises. The example session fires a textbook bullish
divergence on DE0005493365 — price 73.75 → 69.95 while cumulative delta rose +532
shares — on a day when the venue's strongest net buyers mostly closed down.

Absorption is the stricter discriminator and did **not** fire there: during the buying
burst the sell side was nearly empty, so there was no supply to absorb. Demand into a
vacuum is not the same as demand taking size from sellers.

Whether divergence predicts anything on this venue is an empirical question. Answering
it needs a day-N → day-N+1 backtest, **which is not built yet**.

### Oscillators

RSI and stochastic run on **daily** bars from the history store, switching on
automatically at 16 sessions (RSI(14) needs 15 bars, stochastic(14,3) needs 16). Below
that the report falls back to **intraday** values from time buckets, clearly labelled
as a weak signal, and says how many more sessions are needed.

The distinction matters: an oscillator computed from this venue's prints is not the
instrument's oscillator. This venue carried 0.05% of the example instrument's notional,
so the real RSI lives on the primary listing venue's price series. Intraday values are
only computable at all for about 1% of instruments — 149 of 14,102 had the 15
consecutive non-empty 15-minute buckets RSI(14) needs.

The two can disagree, and that disagreement is information: on 2026-09-23 the intraday
stochastic read overbought while the daily read oversold and turning up. The daily one
describes the instrument; the intraday one describes only this venue.

## Data handling

**Matched prints are deduplicated.** A crossed trade is reported once per side, giving
two rows with identical ISIN, quantity and price milliseconds apart. Counting both
doubles the volume, so each pair is collapsed to one print. Matched trades that do not
pair up are genuine singles and are kept.

**Both venues are included** (`HAND`, `HANC`) and the split appears in the report
footer.

**Caches are keyed and versioned.** Day summaries are addressed by session date;
analysis answers are keyed by ISIN, session and payload hash. Bumping `SUMMARY_VERSION`
or `ANALYSIS_VERSION` invalidates them. A cold rebuild of 60 sessions takes about 70
seconds; cached runs take about 1.3 seconds.

## The Claude step

The computed statistics — never the raw tape — are passed to `claude -p`, which returns
a six-section desk note: what the flow says, whether price and flow agreed, the setup
conditions, the levels that matter, two scenarios each with an invalidation price, and
what to watch at the open.

The prompt forbids price targets, probabilities, and buy/sell instructions. An LLM
reading one session of retail prints cannot forecast a price, and a confident-sounding
number would be the most dangerous thing the tool could produce. The edge, if any, is
in the statistics; the model's job is synthesis.

Answers are cached per ISIN, session and payload, so re-rendering costs nothing.
`--refresh` regenerates.

## Limits worth keeping in mind

- **This venue does not set the price.** These are prints from one German retail
  exchange. The primary listing venue carries far more volume. What you are reading is
  a sample of retail sentiment, not the flow that moves the price.
- **Retail flow is often contrarian — but do not treat that as a rule.** On 2026-09-23
  all 12 top net-buy names closed down and all 6 top net-sell names closed up. On
  2026-09-21 the same screen was mixed: three of the top five net buyers closed *up*.
  One clean day is not a pattern, and this is exactly what the unbuilt backtest is for.
- **One session is not a baseline.** See *Building history*.
- **No bid/ask or order book depth** in this data, so nothing here measures spread,
  liquidity, or resting interest.
- **No instrument names or sectors** — the trade list carries ISINs only.

Nothing this tool produces is financial advice.

## Colour

Buy is blue, sell is red, everywhere — one meaning per colour across every chart. VWAP
and the point of control sit in neutral ink because they are reference levels, not
categories. The conventional finance green/red pair is deliberately not used: it is the
worst possible choice for deuteranopia, where the two hues collapse into each other.
Blue/red validates at ΔE 21.6 (light) and 19.2 (dark) under simulated colour-vision
deficiency.

Net flow and buy share use the buy/sell hues rather than up/down green, because heavy
buying is not the same as "good" — which is the whole point of the tool.
