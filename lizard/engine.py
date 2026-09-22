from __future__ import annotations

import logging
import random
from datetime import datetime, timedelta, timezone

from .config import Settings
from .delta_client import DeltaClient
from .delta_desk import DeltaDesk
from .feed import DeltaFeed
from .learning import plan
from .market import Market
from .paper import PaperBroker
from .store import Store
from .strategies import STRATEGIES, FundingFarmer

log = logging.getLogger(__name__)


class Engine:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.client = DeltaClient(
            settings.delta_base_url,
            api_key=settings.api_key,
            api_secret=settings.api_secret,
            proxy_url=settings.proxy_url,
        )
        self.market = Market(self.client, settings)
        self.desk = DeltaDesk(self.client, settings)
        self.feed = DeltaFeed(self.client, settings)
        self.broker = PaperBroker(settings)
        self.store = Store(settings.db_path)
        self.last_pass_at: datetime | None = None
        self.trading_enabled = True
        self._reset_pending = False
        self._last_tickers: dict[str, dict] = {}

    def close(self) -> None:
        self.feed.stop()
        self.store.close()
        self.client.close()

    def start_feed(self) -> None:
        self.feed.start()

    def connection_test(self) -> dict:
        return self.client.connection_test()

    def set_trading(self, enabled: bool) -> None:
        self.trading_enabled = bool(enabled)
        log.info("trading %s", "enabled" if self.trading_enabled else "stopped")

    def request_reset(self) -> None:
        self._reset_pending = True

    def drain_actions(self) -> None:
        if self._reset_pending:
            self._reset_pending = False
            self.store.reset()
            self.broker = PaperBroker(self.s)
            self.market._universe = []
            self.market._universe_at = None
            log.info("reset: learning history and paper account cleared")

    def _best_signal(self, cls, name: str, sym: str, bars_by_tf: dict, ticker: dict | None):
        for tf in self.s.timeframes:
            bars = bars_by_tf.get(tf, {}).get(sym)
            if not bars:
                continue
            try:
                if issubclass(cls, FundingFarmer):
                    fr = (ticker or {}).get("funding_rate", 0.0) if ticker else 0.0
                    signals = cls().generate(sym, bars, self.s, funding_rate=fr)
                else:
                    signals = cls().generate(sym, bars, self.s)
            except Exception as exc:  # noqa: BLE001
                log.debug("%s %s generate failed: %s", name, sym, exc)
                continue
            if signals:
                return signals[0]
        return None

    def _mid(self, ticker: dict | None, fallback: float) -> float:
        if not ticker:
            return fallback
        bid = ticker.get("best_bid") or 0.0
        ask = ticker.get("best_ask") or 0.0
        if bid > 0 and ask > 0:
            return (bid + ask) / 2.0
        for key in ("last", "mark", "spot"):
            v = ticker.get(key) or 0.0
            if v > 0:
                return v
        return fallback

    def run_pass(self) -> None:
        s = self.s
        universe = self.market.refresh_universe()
        symbols = self.market.symbols()
        if not symbols:
            log.warning("empty universe")
            return
        specs = self.market.product_specs()
        tickers = self.market.tickers_map(symbols)
        self._last_tickers = tickers
        self.feed.set_symbols(symbols[:10])

        stats = self.store.strategy_stats()
        allocations = plan(list(STRATEGIES.keys()), stats, s)

        open_positions = self.broker.positions

        if self.trading_enabled:
            # Gather bars per timeframe (only needed when placing new trades).
            bars_by_tf: dict[str, dict[str, list[dict]]] = {}
            for tf in s.timeframes:
                bars_by_tf[tf] = self.market.candles(symbols, tf, s.bar_limit)

            strategy_names = [n for n in STRATEGIES if allocations[n]["weight"] > 0 and not STRATEGIES[n].baseline]
            per_strategy: dict[str, int] = {n: 0 for n in strategy_names}

            # Symbol-major, strategy-shuffled: each symbol is assigned to the first
            # strategy (in a fresh random order) that has a signal. This spreads
            # exploration across strategies instead of letting one monopolize.
            syms = list(symbols)
            random.shuffle(syms)
            for sym in syms:
                if len(open_positions) >= s.max_open_positions:
                    break
                if sym in open_positions:
                    continue
                cv = specs.get(sym, {}).get("contract_value", 1.0)
                ticker = tickers.get(sym)
                order = list(strategy_names)
                random.shuffle(order)
                for name in order:
                    if per_strategy[name] >= s.max_per_strategy:
                        continue
                    cls = STRATEGIES[name]
                    sig = self._best_signal(cls, name, sym, bars_by_tf, ticker)
                    if sig is None:
                        continue
                    if self._open(sym, name, sig, ticker, cv, allocations[name]["weight"]):
                        per_strategy[name] += 1
                        break

            self._random_fill(symbols, specs, tickers, bars_by_tf, allocations)

        self.reconcile(tickers)
        self.refresh_desk()
        self.last_pass_at = datetime.now(timezone.utc)

    def refresh_desk(self) -> None:
        """Pull live account/market data from every Delta read endpoint."""
        try:
            self.desk.refresh()
        except Exception as exc:  # noqa: BLE001
            log.debug("desk refresh failed: %s", exc)

    def delta_read(self, key: str, path_params: dict | None = None, query: dict | None = None):
        return self.desk.read(key, path_params=path_params, query=query)

    def delta_write(self, key: str, path_params: dict | None = None, query: dict | None = None, body: dict | None = None):
        return self.desk.write(key, path_params=path_params, query=query, body=body)

    def _open(self, sym: str, name: str, sig, ticker: dict | None, cv: float, weight: float) -> bool:
        s = self.s
        ref = self._mid(ticker, sig.entry_price)
        if ref <= 0:
            return False
        dist = abs(sig.entry_price - sig.stop_price)
        if dist <= 0:
            return False
        stop = ref - dist if sig.side == "long" else ref + dist
        target = ref + s.reward_risk * dist if sig.side == "long" else ref - s.reward_risk * dist
        risk_pct = min(max(s.risk_pct * weight, s.risk_pct * 0.1), s.risk_cap_pct)
        qty = self.broker.size_contracts(ref, stop, cv, risk_pct)
        if qty <= 0:
            return False
        pos = self.broker.open(sym, name, sig.side, qty, ref, stop, target, cv, sig.reason)
        log.info(
            "OPEN %s %s %s qty=%d @ %.4f stop=%.4f tp=%.4f [%s]",
            name, sig.side, sym, qty, pos.entry_price, stop, target, sig.reason,
        )
        return True

    def _random_fill(self, symbols: list[str], specs: dict, tickers: dict, bars_by_tf: dict, allocations: dict) -> None:
        """Fill remaining capacity with random coin-flip tests (RandomScout)."""
        s = self.s
        open_positions = self.broker.positions
        scout = STRATEGIES["RandomScout"]
        weight = 0.25  # baseline always runs at reduced risk regardless of its own stats
        syms = [x for x in symbols if x not in open_positions]
        random.shuffle(syms)
        for sym in syms:
            if len(open_positions) >= s.max_open_positions:
                break
            ticker = tickers.get(sym)
            sig = self._best_signal(scout, "RandomScout", sym, bars_by_tf, ticker)
            if sig is None:
                continue
            cv = specs.get(sym, {}).get("contract_value", 1.0)
            if self._open(sym, "RandomScout", sig, ticker, cv, weight):
                pass

    def reconcile(self, tickers: dict[str, dict]) -> None:
        now = datetime.now(timezone.utc)
        for sym in list(self.broker.positions.keys()):
            pos = self.broker.positions[sym]
            ticker = tickers.get(sym)
            ref = self._mid(ticker, pos.entry_price)
            exit_ref = None
            reason = None
            if pos.side == "long":
                if ref <= pos.stop_price:
                    exit_ref, reason = pos.stop_price, "stop"
                elif ref >= pos.target_price:
                    exit_ref, reason = pos.target_price, "target"
            else:
                if ref >= pos.stop_price:
                    exit_ref, reason = pos.stop_price, "stop"
                elif ref <= pos.target_price:
                    exit_ref, reason = pos.target_price, "target"
            if exit_ref is None:
                opened = datetime.fromisoformat(pos.opened_at)
                if (now - opened) > timedelta(hours=self.s.max_holding_hours):
                    exit_ref, reason = ref, "time"
            if exit_ref is None:
                continue
            fill = self.broker.close(sym, exit_ref, reason)
            if fill is not None:
                self.store.record_trade(fill)
                log.info(
                    "CLOSE %s %s %s pnl=%.2f [%s]",
                    fill.strategy, fill.side, fill.symbol, fill.pnl, reason,
                )

    def strategy_view(self) -> list[dict]:
        """Per-strategy metrics plus the learning allocation decision."""
        stats = self.store.strategy_stats()
        allocations = plan(list(STRATEGIES.keys()), stats, self.s)
        strategies = []
        for name in STRATEGIES:
            st = stats.get(name, {"trades": 0, "wins": 0, "losses": 0, "gross_pnl": 0.0, "gross_win": 0.0, "gross_loss": 0.0, "win_rate": 0.0, "expectancy": 0.0, "profit_factor": 0.0})
            alloc = allocations[name]
            pf = st.get("profit_factor", 0.0)
            strategies.append({
                "name": name,
                "trades": st.get("trades", 0),
                "wins": st.get("wins", 0),
                "losses": st.get("losses", 0),
                "gross_pnl": round(st.get("gross_pnl", 0.0), 2),
                "win_rate": round(st.get("win_rate", 0.0), 3),
                "expectancy": round(st.get("expectancy", 0.0), 2),
                "profit_factor": None if pf == float("inf") else round(pf, 2),
                "state": alloc["state"],
                "weight": alloc["weight"],
                "reason": alloc["reason"],
                "min_sample_size": self.s.min_sample_size,
            })
        return strategies

    def snapshot(self) -> dict:
        strategies = self.strategy_view()

        positions = []
        unrealized_total = 0.0
        for sym, p in self.broker.positions.items():
            ticker = self._last_tickers.get(sym)
            mark = self._mid(ticker, p.entry_price)
            direction = 1.0 if p.side == "long" else -1.0
            upl = (mark - p.entry_price) * direction * p.qty * p.contract_value
            unrealized_total += upl
            positions.append({
                "symbol": sym, "strategy": p.strategy, "side": p.side, "qty": p.qty,
                "entry": round(p.entry_price, 4), "mark": round(mark, 4),
                "stop": round(p.stop_price, 4), "target": round(p.target_price, 4),
                "notional": round(p.notional, 2), "upl": round(upl, 2),
                "reason": p.reason, "opened_at": p.opened_at,
            })
        positions.sort(key=lambda x: x["upl"])

        trades = self.store.list_trades(200)
        total_trades = sum(st["trades"] for st in strategies)
        total_wins = sum(st["wins"] for st in strategies)
        gross_pnl = sum(st["gross_pnl"] for st in strategies)

        return {
            "trading": self.trading_enabled,
            "equity": round(self.broker.equity, 2),
            "realized": round(self.broker.realized, 2),
            "unrealized": round(unrealized_total, 2),
            "total_equity": round(self.broker.equity + unrealized_total, 2),
            "open_positions": len(self.broker.positions),
            "positions": positions,
            "trades": trades,
            "total_trades": total_trades,
            "total_wins": total_wins,
            "total_win_rate": round(total_wins / total_trades, 3) if total_trades else 0.0,
            "total_pnl": round(gross_pnl, 2),
            "strategies": strategies,
            "universe": self.market.symbols(),
            "last_pass_at": self.last_pass_at.isoformat() if self.last_pass_at else None,
            "delta": self.desk.summary(),
            "feed": self.feed.summary(),
        }
