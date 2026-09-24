# tradeview

Intraday buy/sell order-flow reports from EIX official trade lists.

Point it at an ISIN and it produces a self-contained HTML report — price and flow
through the session, a volume profile, a size breakdown, and a written read of the
flow from the local Claude CLI.

```bash
python3 tradeview.py --isin DE0005493365 --open
```

No third-party packages. Python 3.9+. Plotly loads from a CDN, so the generated
report needs a network connection to draw its charts.

---

## Usage

```bash
# Analyse one instrument from the newest trade list in data/
python3 tradeview.py --isin DE0005493365

# Ingest a new daily file (copied into data/ automatically) and open the report
python3 tradeview.py --file ~/Downloads/Official_Trade_List_2026-09-24.csv \
                     --isin DE0005493365 --open

# Find something worth looking at: strongest net flow of the session
python3 tradeview.py --top 25

# Coarser buckets, skip the model, force a recompute
python3 tradeview.py --isin DE0005493365 --bucket 30 --no-analysis
python3 tradeview.py --isin DE0005493365 --refresh
```

| Flag | Meaning |
|---|---|
| `--isin` | Instrument to analyse |
| `--file` | Trade list to use; copied into `data/` on first sight |
| `--date` | Pick the file in `data/` matching this date |
| `--top N` | Print the N strongest net-flow instruments and exit |
| `--bucket` | Time-bucket width in minutes (default 15) |
| `--no-analysis` | Skip the Claude step |
| `--refresh` | Ignore every cache and recompute |
| `--model` | Model for the Claude CLI (default: your CLI default) |
| `--open` | Open the finished report in a browser |

```
data/      daily trade list CSVs — the history store
reports/   generated HTML, one per ISIN per day
cache/     per-day summaries and cached model answers
```

## Building history

The multi-day store is the part that turns this from a description into something
with predictive value. Drop each daily file into `data/` (or pass `--file` once) and
the report grows an **Across sessions** panel showing whether today's flow is unusual
*for this instrument* — which is the only way net flow becomes a signal rather than a
number.

Each file is summarised once and cached, so adding days stays fast.

## What the numbers mean

**Net flow** — buy notional minus sell notional. The `Side` column is published by the
exchange, so this is measured, not inferred by tick rule.

**Buy share, and why the baseline matters.** Buy prints outnumber sells across this
entire venue as a structural fact — the market-wide baseline on 2026-09-23 was 54.8%
of directional notional. An instrument at 70% buy is *below* average. Every comparison
in the report is against that day's own baseline, and the percentile ranks it among
instruments with at least 20 prints.

**Volume profile** — buy and sell notional at each price level. The point of control is
the busiest price; the value area is the band holding 70% of volume. These are the
levels the session actually defended.

**Size tiers** — flow split by ticket size. When only the smallest tier is buying, the
bid is retail alone.

**Confidence** — how much data is behind the report, as `INSUFFICIENT` / `LOW` /
`MEDIUM` / `HIGH`. On a typical session 47% of instruments trade exactly once and 84%
trade five times or fewer, so most ISINs cannot support a conclusion. The report says
so rather than narrating noise.

## Data handling

**Matched prints are deduplicated.** A crossed trade is reported once per side, giving
two rows with identical ISIN, quantity and price milliseconds apart. Counting both
doubles the volume, so each pair is collapsed to one print. Matched trades that do not
pair up are genuine singles and are kept.

**Both venues are included** (`HAND`, `HANC`) and the split is shown in the report
footer.

## The Claude step

The computed statistics — never the raw tape — are passed to `claude -p`, which
returns a five-section desk note: what the flow says, whether price and flow agreed,
the levels that matter, two scenarios each with an invalidation price, and what to
watch at the open.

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
- **Retail flow is frequently contrarian.** On 2026-09-23 nearly every instrument with
  the strongest net *buying* closed down, and the strongest net *selling* closed up.
  Heavy buying into a falling price is dip-buying, not a recovery signal.
- **One session is not a baseline.** See *Building history*.
- **No bid/ask or order book depth** is in this data, so nothing here measures spread,
  liquidity, or resting interest.
- **No instrument names or sectors** — the trade list carries ISINs only.

Nothing this tool produces is financial advice.

## Colour

Buy is blue, sell is red, everywhere — one meaning per colour across every chart.
VWAP and the point of control sit in neutral ink because they are reference levels,
not categories. The conventional finance green/red pair is deliberately not used: it
is the worst possible choice for deuteranopia, where the two hues collapse into each
other. Blue/red validates at ΔE 21.6 (light) and 19.2 (dark) under simulated
colour-vision deficiency.

Net flow and buy share use the buy/sell hues rather than up/down green, because heavy
buying is not the same as "good" — which is the whole point of the tool.
