#!/usr/bin/env python3
"""Download EIX official trade lists (Kursblatt) into the local history store.

    python3 fetch_data.py                  # fill in anything missing from the last 60 sessions
    python3 fetch_data.py --sessions 120   # go further back
    python3 fetch_data.py --since 2026-06-01
    python3 fetch_data.py --list           # show what the exchange has, download nothing

Files are stored gzipped as data/Official_Trade_List_YYYY-MM-DD.csv.gz - trade lists
compress about 4.3x, which is the difference between 100 MB and 420 MB for a quarter
of history. tradeview.py reads plain and gzipped files interchangeably.

Two endpoints exist and they are not equivalent:

  /api/official-trades   the Kursblatt archive - one complete file per trading day,
                         going back about a year. This is what we want.
  /api/trade-files       the post-trade feed - rolling 5-minute snapshots kept for
                         24 hours only. No archive, so no use for building history.

Sessions already present are skipped, so this is safe to re-run daily.
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = "https://european-investor-exchange.com"
INDEX_URL = f"{BASE}/api/official-trades"
CONTENT_URL = f"{BASE}/api/trade-file-contents"

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"

DEFAULT_SESSIONS = 60
# Courtesy pause between downloads. These are ~7 MB each from a small exchange's
# CDN; there is no reason to hammer it.
REQUEST_DELAY_S = 0.8
RETRIES = 3
TIMEOUT_S = 180
UA = "tradeview/1.0 (personal order-flow analysis; stdlib urllib)"

_DATE_RE = re.compile(r"Kursblatt\.(\d{4}-\d{2}-\d{2})\.")


def _get(url: str, *, decode: bool = True) -> bytes | str:
    last: Exception | None = None
    for attempt in range(1, RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
                raw = resp.read()
            return raw.decode("utf-8") if decode else raw
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
            last = exc
            if attempt < RETRIES:
                back = 2 ** attempt
                print(f"    retry {attempt}/{RETRIES - 1} in {back}s ({exc})")
                time.sleep(back)
    raise SystemExit(f"  failed after {RETRIES} attempts: {last}")


def list_sessions() -> list[tuple[str, str]]:
    """Every session the exchange currently publishes, as (date, storage key)."""
    entries = json.loads(_get(INDEX_URL))
    out: list[tuple[str, str]] = []
    for e in entries:
        key = e.get("fileName", "")
        m = _DATE_RE.search(key)
        if m:
            out.append((m.group(1), key))
    out.sort()
    return out


def local_path(day: str) -> Path:
    return DATA_DIR / f"Official_Trade_List_{day}.csv.gz"


def already_have(day: str) -> Path | None:
    """A session counts as present whether it was stored gzipped or plain."""
    for candidate in (local_path(day), DATA_DIR / f"Official_Trade_List_{day}.csv"):
        if candidate.exists() and candidate.stat().st_size > 0:
            return candidate
    return None


def download(day: str, key: str) -> tuple[Path, int, int, int]:
    """Fetch one session and store it gzipped.

    The content endpoint answers with a redirect to a short-lived presigned S3 URL,
    which urllib follows for us.
    """
    url = f"{CONTENT_URL}?{urllib.parse.urlencode({'key': key})}"
    raw = _get(url, decode=False)

    if not raw.lstrip()[:200].startswith(b"Trading day"):
        head = raw[:120].decode("utf-8", "replace")
        raise SystemExit(f"  {day}: unexpected payload, refusing to store. Got: {head!r}")

    target = local_path(day)
    tmp = target.with_suffix(".part")
    with gzip.open(tmp, "wb", compresslevel=6) as fh:
        fh.write(raw)
    tmp.replace(target)

    rows = raw.count(b"\n") - 1
    return target, len(raw), target.stat().st_size, rows


def main() -> int:
    p = argparse.ArgumentParser(
        prog="fetch_data",
        description="Download EIX official trade lists into data/ for tradeview.",
    )
    p.add_argument("--sessions", type=int, default=DEFAULT_SESSIONS,
                   help=f"how many of the most recent sessions to hold locally (default {DEFAULT_SESSIONS})")
    p.add_argument("--since", help="download every session on or after this date (YYYY-MM-DD)")
    p.add_argument("--all", action="store_true", help="download the exchange's entire archive")
    p.add_argument("--list", action="store_true", help="show what is available and exit")
    p.add_argument("--force", action="store_true", help="re-download sessions already stored")
    args = p.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    print(f"  listing {INDEX_URL}")
    sessions = list_sessions()
    if not sessions:
        raise SystemExit("  the archive listing came back empty")
    print(f"  exchange publishes {len(sessions)} sessions: {sessions[0][0]} -> {sessions[-1][0]}")

    if args.list:
        have = sum(1 for d, _ in sessions if already_have(d))
        print(f"  already in data/: {have}")
        return 0

    if args.all:
        wanted = sessions
    elif args.since:
        try:
            datetime.strptime(args.since, "%Y-%m-%d")
        except ValueError:
            raise SystemExit("  --since must be YYYY-MM-DD")
        wanted = [s for s in sessions if s[0] >= args.since]
    else:
        wanted = sessions[-args.sessions:]

    todo = [(d, k) for d, k in wanted if args.force or not already_have(d)]
    skipped = len(wanted) - len(todo)
    if skipped:
        print(f"  {skipped} session(s) already stored, skipping")
    if not todo:
        print("  nothing to download - history store is up to date\n")
        return 0

    print(f"  downloading {len(todo)} session(s)\n")
    raw_total = gz_total = rows_total = 0
    failures: list[str] = []

    for i, (day, key) in enumerate(todo, 1):
        print(f"  [{i:>3}/{len(todo)}] {day} ", end="", flush=True)
        try:
            _, raw_n, gz_n, rows = download(day, key)
        except SystemExit as exc:
            print(f"FAILED - {exc}")
            failures.append(day)
            continue
        raw_total += raw_n
        gz_total += gz_n
        rows_total += rows
        print(f"{rows:>7,} trades  {raw_n / 1e6:>5.1f} MB -> {gz_n / 1e6:.1f} MB")
        if i < len(todo):
            time.sleep(REQUEST_DELAY_S)

    print(
        f"\n  stored {len(todo) - len(failures)} session(s), {rows_total:,} trades, "
        f"{gz_total / 1e6:.0f} MB on disk (from {raw_total / 1e6:.0f} MB raw)"
    )
    if failures:
        print(f"  failed: {', '.join(failures)} - re-run to retry")
    print(f"\n  next: python3 tradeview.py --isin <ISIN>\n")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
