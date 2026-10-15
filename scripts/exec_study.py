"""Measure the real economics of passive (maker) vs aggressive (taker) execution.

Reads the top-of-book archive read-only, joins it to candles, and reports per
symbol and in aggregate:

  * touch fill probability      (a quote is 'filled' when price trades to it)
  * run-past proxy              (how far price travels through the quote in 3 bars)
  * markout                     (signed mid move h minutes after the touch)
  * quoted spread

The run-past proxy is NOT adverse selection — it grows with volatility and always
looks large — so the maker-vs-taker verdict must use markout, not run-past. This
script prints both so the difference is visible.

Run:  uv run python -m scripts.exec_study [--limit 5000] [--res 5m]
"""
from __future__ import annotations

import argparse
import bisect
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from lizard.config import load_settings
from lizard.delta_client import DeltaClient
from lizard.execution import RES_SECONDS
from lizard.market import Market

OUT = Path("exec_study.json")


def _epoch(iso: str) -> float:
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return 0.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=5000)
    ap.add_argument("--res", default=None)
    ap.add_argument("--horizons", default="5,15,30")
    args = ap.parse_args()

    s = load_settings()
    res = args.res or s.exit_resolution
    res_sec = RES_SECONDS.get(res, 300)
    horizons = [int(h) for h in args.horizons.split(",")]

    con = sqlite3.connect(f"file:{s.db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    snaps = [dict(r) for r in con.execute(
        "SELECT symbol,at,best_bid,best_ask FROM book_snapshots"
        " WHERE best_bid>0 AND best_ask>0 ORDER BY id DESC LIMIT ?", (args.limit,))]
    con.close()
    if not snaps:
        print("no book archive")
        return 1
    by_sym: dict[str, list[dict]] = {}
    for x in snaps:
        by_sym.setdefault(x["symbol"], []).append(x)
    print(f"book archive: {len(snaps)} quotes, {len(by_sym)} symbols, res={res}")

    client = DeltaClient(s.delta_base_url, api_key=s.api_key, api_secret=s.api_secret,
                         proxy_url=s.proxy_url)
    market = Market(client, s)
    times = [_epoch(x["at"]) for x in snaps if _epoch(x["at"]) > 0]
    start = int(min(times)) - 60
    end = int(max(times)) + max(horizons) * 60 + res_sec + 60
    bars_by_sym = market.candles_since(list(by_sym), res, start, end)

    agg = {"n": 0, "buy_fill": 0, "sell_fill": 0,
           "runpast": [], "spread": [], **{f"mo{h}": [] for h in horizons}}
    per_sym: dict[str, dict] = {}
    for sym, group in by_sym.items():
        bars = sorted(bars_by_sym.get(sym) or [], key=lambda b: float(b.get("time", 0)))
        if not bars:
            continue
        ctimes = [float(b["time"]) + res_sec for b in bars]
        loc = {"n": 0, "buy_fill": 0, "sell_fill": 0, "spread": [],
               **{f"mo{h}": [] for h in horizons}}
        for x in group:
            t = _epoch(x["at"])
            if t <= 0:
                continue
            j0 = bisect.bisect_right(ctimes, t)
            if j0 >= len(bars):
                continue
            bid, ask = float(x["best_bid"]), float(x["best_ask"])
            if bid <= 0 or ask <= 0:
                continue
            loc["n"] += 1
            loc["spread"].append((ask - bid) / ((ask + bid) / 2) * 10_000.0)
            window = bars[j0:j0 + 3]
            lows = [float(b["low"]) for b in window]
            highs = [float(b["high"]) for b in window]
            if lows and min(lows) <= bid:
                loc["buy_fill"] += 1
                agg["runpast"].append((bid - min(lows)) / bid * 10_000.0)
            if highs and max(highs) >= ask:
                loc["sell_fill"] += 1
                agg["runpast"].append((max(highs) - ask) / ask * 10_000.0)
            for h in horizons:
                jj = bisect.bisect_left(ctimes, t + h * 60)
                if jj >= len(bars):
                    continue
                mid_after = float(bars[jj]["close"])
                if any(float(b["low"]) <= bid for b in bars[j0:jj + 1]):
                    loc[f"mo{h}"].append((mid_after - bid) / bid * 10_000.0)
                if any(float(b["high"]) >= ask for b in bars[j0:jj + 1]):
                    loc[f"mo{h}"].append((ask - mid_after) / ask * 10_000.0)
        if not loc["n"]:
            continue
        per_sym[sym] = {k: (round(sum(v) / len(v), 2) if isinstance(v, list) and v else v)
                        for k, v in loc.items()}
        for k in ("n", "buy_fill", "sell_fill"):
            agg[k] += loc[k]
        agg["spread"].extend(loc["spread"])
        for h in horizons:
            agg[f"mo{h}"].extend(loc[f"mo{h}"])

    def mean(xs):
        return sum(xs) / len(xs) if xs else 0.0

    n = agg["n"] or 1
    mo = {h: mean(agg[f"mo{h}"]) for h in horizons}
    adverse = {h: max(0.0, -mo[h]) for h in horizons}
    print(f"\naggregate over {agg['n']} quotes, {len(per_sym)} symbols")
    print(f"  touch fill prob : buy {agg['buy_fill']/n:.3f}  sell {agg['sell_fill']/n:.3f}")
    print(f"  quoted spread   : {mean(agg['spread']):.2f} bps (median {sorted(agg['spread'])[len(agg['spread'])//2]:.2f})")
    print(f"  run-past proxy  : {mean(agg['runpast']):.2f} bps  (NOT adverse selection)")
    for h in horizons:
        print(f"  markout {h:>3}m     : {mo[h]:+.2f} bps  -> adverse {adverse[h]:.2f} bps")
    # Implied round-trip cost comparison
    fee_taker, fee_maker = s.taker_fee * 1e4, s.maker_fee * 1e4
    slip = s.slippage_bps
    spread = mean(agg["spread"])
    taker = 2 * fee_taker + 2 * slip + spread
    # maker assumes it captures the spread but pays adverse selection at the mid horizon
    h_mid = horizons[len(horizons) // 2]
    maker = 2 * fee_maker + 2 * adverse[h_mid]
    print(f"\nimplied round-trip: taker {taker:.1f} bps  vs  maker {maker:.1f} bps"
          f"  (maker adverse {adverse[h_mid]:.1f}@{h_mid}m, fee {fee_maker:.1f}/side)")
    print(f"verdict: {'TAKER' if taker <= maker else 'MAKER'} is cheaper by {abs(taker-maker):.1f} bps")

    OUT.write_text(json.dumps({
        "res": res, "quotes": agg["n"], "horizons_min": horizons,
        "touch_fill_buy": round(agg["buy_fill"] / n, 4),
        "touch_fill_sell": round(agg["sell_fill"] / n, 4),
        "spread_bps": round(spread, 2),
        "runpast_bps": round(mean(agg["runpast"]), 2),
        "markout_bps": {str(h): round(mo[h], 2) for h in horizons},
        "adverse_selection_bps": {str(h): round(adverse[h], 2) for h in horizons},
        "implied_round_trip": {"taker_bps": round(taker, 2), "maker_bps": round(maker, 2)},
        "per_symbol": per_sym,
    }, indent=1))
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
