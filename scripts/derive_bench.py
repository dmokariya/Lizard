"""Derive the null-prior bench from current evidence.

A strategy belongs on the bench only if its walk-forward expectancy is reliably
*worse* than random-entry trades with the same exits/sizing/regime gates. The
original list (TrendTrail/GoldenCross/ReversionReaper) came from a 14d/15m study
under the old exits; the config has changed enough since that it must be
re-derived.

This runs the current-config replay once, then N random-entry null seeds, and
reports each strategy's gap to the null distribution as a z-score. It writes
`bench_suggested.json` (and prints) — it does NOT edit config. Review the output
before hard-gating anything.

Run:  uv run python -m scripts.derive_bench [--days 30] [--seeds 6] [--z 1.0]
"""
from __future__ import annotations

import argparse
import json
import statistics
from datetime import datetime, timezone
from pathlib import Path

from lizard import backtest as bt
from lizard.config import load_settings
from lizard.delta_client import DeltaClient
from lizard.history import load as load_history
from lizard.market import Market

NAMES = (*bt._BACKTEST_STRATEGIES, "CrossSection", "FundingFarmer", "FundingCarry")
OUT = Path("bench_suggested.json")


def _exps(per: dict) -> dict[str, float]:
    return {n: bt._stats(per.get(n, []))["expectancy"] for n in NAMES}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=None)
    ap.add_argument("--seeds", type=int, default=6)
    ap.add_argument("--z", type=float, default=1.0, help="bench when z <= -z and real<0")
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
    print(f"bench study: {len(symbols)} symbols, {days}d, tfs={tfs}, seeds={args.seeds}")

    data = load_history(market, symbols, tfs, days, cache_dir=".lab_cache")
    bars_by_tf = data["bars_by_tf"]
    bars = bars_by_tf.get(tfs[0], {})
    funding = data["funding"]

    def replay(null: bool, seed: int | None) -> dict[str, float]:
        per, *_ = bt._replay(s, symbols, bars, specs, None, funding, None, "taker", None,
                             null=null, seed=seed, bars_by_tf=bars_by_tf, timeframes=tfs)
        return _exps(per)

    real = replay(False, None)
    nulls: dict[str, list[float]] = {n: [] for n in NAMES}
    for i in range(args.seeds):
        seed = 1000 + i
        nr = replay(True, seed)
        for n in NAMES:
            nulls[n].append(nr[n])
        print(f"  null seed {seed} done")

    rows = []
    for n in NAMES:
        vals = nulls[n]
        mean = statistics.mean(vals) if vals else 0.0
        sd = statistics.pstdev(vals) if len(vals) > 1 else 0.0
        z = (real[n] - mean) / sd if sd > 0 else 0.0
        rows.append({"strategy": n, "real": round(real[n], 4),
                     "null_mean": round(mean, 4), "null_sd": round(sd, 4),
                     "z": round(z, 2), "below_null": bool(sd > 0 and z <= -args.z and real[n] < 0)})
    rows.sort(key=lambda r: r["z"])
    suggested = [r["strategy"] for r in rows if r["below_null"]]

    print(f"\n{'strategy':<16}{'real':>9}{'null_mean':>11}{'null_sd':>9}{'z':>7}  bench")
    for r in rows:
        print(f"{r['strategy']:<16}{r['real']:>9}{r['null_mean']:>11}{r['null_sd']:>9}{r['z']:>7}  "
              f"{'YES' if r['below_null'] else ''}")
    print(f"\nsuggested bench_strategies = {tuple(suggested)!r}")
    OUT.write_text(json.dumps({
        "at": datetime.now(timezone.utc).isoformat(), "days": days, "timeframes": list(tfs),
        "seeds": args.seeds, "z_threshold": args.z,
        "suggested": suggested, "rows": rows,
    }, indent=1))
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
