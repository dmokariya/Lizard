"""Offline maker-vs-taker execution comparison (no live daemon involvement).

Runs the edge-lab replay twice over cached history: once as taker (truthful) and
once as maker using the *measured* calibration (touch fill probability + markout
adverse selection), then reports per-strategy net PnL for both. Use it to answer
"does passive execution pay for itself?" without blocking the engine.

Run:  uv run python -m scripts.exec_compare [--fill 0.77] [--adverse 1.5]
"""
from __future__ import annotations

import argparse
import dataclasses
import json
from pathlib import Path

from lizard import lab as lab_mod
from lizard.config import load_settings
from lizard.delta_client import DeltaClient
from lizard.history import load as load_history
from lizard.market import Market


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fill", type=float, default=0.77, help="measured touch fill prob")
    ap.add_argument("--adverse", type=float, default=1.5, help="measured markout adverse bps")
    ap.add_argument("--days", type=int, default=None)
    args = ap.parse_args()

    s = load_settings()
    days = args.days or s.backtest_days
    client = DeltaClient(s.delta_base_url, api_key=s.api_key, api_secret=s.api_secret,
                         proxy_url=s.proxy_url)
    market = Market(client, s)
    market.refresh_universe()
    symbols = market.symbols()[: s.universe_size]
    specs = market.product_specs()
    tfs = tuple(s.backtest_timeframes) if s.backtest_timeframes else (s.backtest_resolution,)
    data = load_history(market, symbols, tfs, days, cache_dir=".lab_cache")
    print(f"maker-vs-taker: {len(symbols)} symbols, {days}d, tfs={tfs}, "
          f"fill={args.fill}, adverse={args.adverse}bps")

    maker_settings = dataclasses.replace(s, maker_fill_prob=args.fill,
                                         maker_adverse_selection_bps=args.adverse)
    rep = lab_mod.evaluate(s, symbols, data["bars_by_sym"], specs, funding=data["funding"],
                           bars_by_tf=data["bars_by_tf"], timeframes=tfs, null_seeds=1,
                           maker_settings=maker_settings)
    taker = rep.get("taker_net") or {}
    maker = rep.get("maker_net") or {}
    names = sorted(set(taker) | set(maker), key=lambda n: (maker.get(n, 0) - taker.get(n, 0)), reverse=True)
    print(f"\n{'strategy':<16}{'taker':>12}{'maker':>12}{'delta':>12}")
    for n in names:
        t, m = taker.get(n, 0.0), maker.get(n, 0.0)
        print(f"{n:<16}{t:>12.2f}{m:>12.2f}{m - t:>12.2f}")
    print(f"{'TOTAL':<16}{sum(taker.values()):>12.2f}{sum(maker.values()):>12.2f}"
          f"{sum(maker.values()) - sum(taker.values()):>12.2f}")
    print("\nmaker_beats_taker:", (rep.get("results") or {}).get("maker_beats_taker"))
    Path("exec_compare.json").write_text(json.dumps(rep, indent=1))
    print("wrote exec_compare.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
