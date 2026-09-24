# tradeview — command reference

Every command here was run against a real 60-session store (2026-07-02 → 2026-09-23)
and the timings are measured, not estimated. Run them from the project root.

```bash
cd ~/code/personal/tradeview
```

---

## Smoke test

Three commands that exercise the whole tool end to end.

```bash
python3 fetch_data.py --list                      # what the exchange has vs what you hold
python3 tradeview.py --top 10 --side buy          # the day's strongest net buying
python3 tradeview.py --isin DE0005493365 --open   # full report, opens in the browser
```

---

## Data store

```bash
python3 fetch_data.py --list              # available vs stored; downloads nothing
python3 fetch_data.py                     # fill the last 60 sessions (idempotent)
python3 fetch_data.py --sessions 90       # widen the window
python3 fetch_data.py --since 2026-08-01  # everything on or after a date
python3 fetch_data.py --all               # the whole archive, ~252 sessions
python3 fetch_data.py --force             # re-download sessions already held
```

Re-running with everything present prints `nothing to download` and exits 0.

```bash
ls -la data/ | head          # gzipped sessions
du -sh data cache reports    # 90M / 31M / 484K on a 60-session store
```

Keep the store current from cron (the exchange only retains ~1 year):

```
30 22 * * 1-5  cd /path/to/tradeview && /usr/bin/python3 fetch_data.py >> fetch.log 2>&1
```

---

## Screener

```bash
python3 tradeview.py --top 10 --side buy                     # largest net BUY
python3 tradeview.py --top 10 --side sell                    # largest net SELL
python3 tradeview.py --top 10                                # biggest imbalance either way
python3 tradeview.py --top 10 --side buy --min-trades 200    # liquid names only
python3 tradeview.py --top 10 --side buy --date 2026-09-21   # any stored session
python3 tradeview.py --top 5  --side buy --csv               # machine-readable
```

Runs in **0.06 s** — it reads only the cached day summary.

`--min-trades` sets the liquidity floor. On 2026-09-23: 20 prints leaves 486 of 14,102
instruments, 200 prints leaves 61.

### Compare two sessions

Worth running, because it shows the contrarian pattern is *not* dependable:

```bash
for d in 2026-09-23 2026-09-21; do
  python3 tradeview.py --top 5 --side buy --date $d 2>/dev/null
done
```

On 2026-09-23 every top net buyer closed down. On 2026-09-21 three of the top five
closed up.

### Piping

Status goes to stderr, data to stdout, so `--csv` composes cleanly.

```bash
# ISIN, net notional, change %
python3 tradeview.py --top 5 --side buy --csv 2>/dev/null | cut -d, -f1,5,10

# just the ISINs
python3 tradeview.py --top 5 --side buy --csv 2>/dev/null | tail -n +2 | cut -d, -f1

# full reports for the day's top 3 net buyers, in one shot
python3 tradeview.py --top 3 --side buy --csv 2>/dev/null | tail -n +2 | cut -d, -f1 \
  | xargs -I{} python3 tradeview.py --isin {} --no-analysis
```

CSV columns: `isin, date, trades, notional, net_notional, buy_share,
excess_vs_market_pp, open, close, change_pct, vwap`

---

## Reports

```bash
python3 tradeview.py --isin DE0005493365 --no-analysis             # 1.3 s
python3 tradeview.py --isin DE0005493365 --bucket 5  --no-analysis # finer buckets
python3 tradeview.py --isin DE0005493365 --bucket 60 --no-analysis # coarser
python3 tradeview.py --isin DE0005493365 --date 2026-09-21 --no-analysis
python3 tradeview.py --isin DE0005493365 --open                    # open when done
```

Different data densities, to see how the report degrades:

```bash
python3 tradeview.py --isin US5801351017 --no-analysis   # 2,531 prints → HIGH
python3 tradeview.py --isin DE0005493365 --no-analysis   #   185 prints → MEDIUM
python3 tradeview.py --isin AT0000758305 --no-analysis   #     1 print  → INSUFFICIENT
```

```bash
open reports/DE0005493365_2026-09-23.html
ls reports/
```

### Validate the generated HTML

```bash
python3 -c "
import re,pathlib,json
h=pathlib.Path('reports/DE0005493365_2026-09-23.html').read_text()
assert not re.findall(r'\{\{[A-Z_]+\}\}',h), 'unsubstituted template tokens'
d=json.loads(re.search(r'window\.__TV__ = (\{.*?\});',h,re.S).group(1))
print('trades',len(d['trades']),'| buckets',len(d['buckets']),'| history',len(d['history']),
      '| osc',d['signals']['osc']['scope'],'| divergences',len(d['signals']['divergences']))
print('OK')"
```

Expected: `trades 185 | buckets 62 | history 60 | osc daily | divergences 2`

---

## Signals from the terminal

The setup checklist only renders in the HTML, so there is no flag for it. This prints
it, along with the divergence count and the daily oscillator state:

```bash
python3 -c "
import tradeview as tv
ISIN='DE0005493365'
src=tv.data_files()[-1]
s=tv.get_day_summary(src); trades,_=tv.load_trade_file(src)
m=tv.analyse_isin(ISIN,trades,s,15,tv.build_history(ISIN,s['date']))
g=m['signals']
print(ISIN,m['date'],'| confidence',m['confidence']['tier'],'| tally',g['checklist']['tally'])
for r in g['checklist']['rows']:
    print(f\"  {r['state']:<12}{r['favours']:<9}{r['name'][:26]:<28}{r['evidence'][:50]}\")
print('divergences:',{k:len(v) for k,v in g['divergence'].items() if k in ('bullish','bearish')})
o=g['daily_oscillators']
print('daily RSI',round(o['rsi'],1),o['rsi_state'],'| stoch',round(o['stoch_k'],1),
      o['stoch_state'],'| turning up',o['stoch_turning_up'])" 2>/dev/null
```

Change `ISIN=` to test another instrument. On 2026-09-23 this gives 5 bullish /
2 bearish, daily RSI 30.2, stochastic oversold and turning up.

### Check how many sessions the oscillators need

```bash
python3 -c "
import signals
print('daily oscillators switch on at',
      max(signals.RSI_PERIOD+1, signals.STOCH_PERIOD+signals.STOCH_SMOOTH-1),'sessions')"
```

---

## Claude analysis and caching

```bash
python3 tradeview.py --isin IE000VAHT5T0             # 47.5 s → "asking claude ..."
python3 tradeview.py --isin IE000VAHT5T0             #  1.3 s → "using cached analysis"
python3 tradeview.py --isin IE000VAHT5T0 --refresh   # regenerate
python3 tradeview.py --isin DE0005493365 --model sonnet   # model passthrough
```

Read a cached answer without opening the report:

```bash
ls cache/analysis/
python3 -c "
import json,pathlib
f=max(pathlib.Path('cache/analysis').glob('*.json'),key=lambda p:p.stat().st_mtime)
print(json.loads(f.read_text())['text'])"
```

**Regenerate only the model answer.** `--refresh` re-parses all 60 sessions (~26 s).
To redo just the Claude step, delete its one cache file:

```bash
rm cache/analysis/DE0005493365_2026-09-23_*.json
python3 tradeview.py --isin DE0005493365
```

---

## Error paths

All of these exit cleanly with a readable message — no tracebacks.

```bash
python3 tradeview.py --isin XX0000000000                          # rc=1  did not trade on 2026-09-23
python3 tradeview.py                                              # rc=2  give --isin or --top
python3 tradeview.py --top 5 --side sideways                      # rc=2  invalid choice
python3 tradeview.py --isin DE0005493365 --date 1999-01-01        # rc=1  no trade list matching
python3 tradeview.py --file /nope/missing.csv --isin DE0005493365 # rc=1  No such file
python3 tradeview.py --top 5 --side buy --min-trades 99999        # rc=0  "(nothing matched)"
python3 fetch_data.py --since notadate                            # rc=1  must be YYYY-MM-DD
```

Run them all and confirm none produces a traceback:

```bash
chk() { out=$(eval "$1" 2>&1); rc=$?;
  if echo "$out" | grep -q Traceback; then echo "TRACEBACK: $1";
  else printf "  rc=%-3s %s\n" "$rc" "$1"; fi; }
chk "python3 tradeview.py --isin XX0000000000 --no-analysis"
chk "python3 tradeview.py"
chk "python3 tradeview.py --top 5 --side sideways"
chk "python3 tradeview.py --isin DE0005493365 --date 1999-01-01"
chk "python3 tradeview.py --file /nope/missing.csv --isin DE0005493365"
chk "python3 fetch_data.py --since notadate"
```

---

## Maintenance

```bash
python3 -m py_compile tradeview.py render.py signals.py fetch_data.py   # syntax check
python3 tradeview.py --help
python3 fetch_data.py --help

rm -rf cache/            # safe: derived, rebuilds from data/ at ~1 s per session
python3 tradeview.py --isin DE0005493365 --no-analysis   # rebuilds it
```

Check 3.9 syntax compatibility:

```bash
python3 -c "
import ast
for f in ['tradeview.py','render.py','signals.py','fetch_data.py']:
    ast.parse(open(f).read(), filename=f, feature_version=(3,9))
    print(f,'parses under 3.9')"
```

---

## Measured timings

| Operation | Time |
|---|---|
| Screener (`--top`) | 0.06 s |
| Report, cached store | 1.3 s |
| Report with fresh Claude analysis | 47.5 s |
| `--refresh` (re-parses all 60 sessions) | ~26 s |
| Cold rebuild from empty cache | ~70 s |
| `fetch_data.py`, 57 new sessions | ~6 min |

## Disk

| Path | Size |
|---|---|
| `data/` | 1.50 MB per session |
| `cache/` | 0.52 MB per session |
| 60 sessions, total | ~120 MB |
| 252 sessions (full archive) | ~500 MB |
