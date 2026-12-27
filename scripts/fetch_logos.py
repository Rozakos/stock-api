#!/usr/bin/env python3
"""Look up the icons of some tickers now instead of waiting for the filler.

Usage:
    python scripts/fetch_logos.py AAPL IONQ NVDA

Only tickers that neither an override nor the collection covers cause a
network lookup. The result is kept in LOGO_CACHE_DIR.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main  # noqa: E402


def run(args: list[str]) -> int:
    if not args:
        print("usage: fetch_logos.py SYMBOL [SYMBOL ...]", file=sys.stderr)
        return 2

    main._names = main._load_cached_symbols()  # for company and fund matches
    missing: list[str] = []
    for raw in args:
        sym = raw.strip().upper()
        if not sym:
            continue
        picture = main._picture(sym)
        if picture.job:
            main._run_job(picture.job)
            picture = main._picture(sym)
        if picture.path:
            print(f"  + {sym}: {picture.path}")
        else:
            print(f"  - {sym}: {'not reachable' if picture.pending else 'letter icon'}")
            missing.append(sym)

    if missing:
        print(f"No picture: {', '.join(missing)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
