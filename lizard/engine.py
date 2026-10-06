from __future__ import annotations

import bisect
import dataclasses
import logging
import math
import random
import time
from datetime import datetime, timedelta, timezone

from .backtest import run_backtest
from .config import Settings
from .delta_client import DeltaClient
from .delta_desk import DeltaDesk
from .feed import DeltaFeed
from .exits import excursions, scan_bars
from . import funnel
from .learning import apply_backtest_prior, plan, tuned_exits
from .lifecycle import (
    ACKNOWLEDGED,
    CLOSED,
    EXIT_SUBMITTED,
    FILLED,
    INTENT,
    OPEN,
    REJECTED,
    SUBMITTED,
    UNKNOWN,
    is_live,
    is_terminal,
    new_client_id,
)
from .market import Market, settlement_rate_sum
from .paper import PaperBroker, Position
from .reconcile import parse_positions, total_balance
from .regime import detect_market as detect_market_regime
from .risk import drawdown_breach, pretrade_check
from .store import Store
from .strategies import STRATEGIES
from .live import LiveBroker

log = logging.getLogger(__name__)

# Non-terminal states loaded from the durable journal on restart. INTENT is
# always rolled back in paper (the adapter was never called); in live it is
# kept until the exchange confirms whether the order exists.
_RECOVERABLE = (INTENT, SUBMITTED, ACKNOWLEDGED, FILLED, OPEN, EXIT_SUBMITTED, UNKNOWN)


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
        self.store = Store(settings.db_path)
        self.broker: PaperBroker | LiveBroker = self._make_broker(settings)
        self.last_pass_at: datetime | None = None
        self.trading_enabled = True
        self._reset_pending = False
        self._last_tickers: dict[str, dict] = {}
        self._cooldown_until: dict[tuple[str, str], datetime] = {}
        self._skips: dict[str, int] = {"cooldown": 0, "width": 0, "risk": 0}
        self._regime: str = "neutral"
        self._regime_confidence: float = 0.0
        self._regime_stats: dict[tuple[str, str], dict] = {}
        self._tuning: dict[str, dict] = {}
        self._live_positions: list[dict] = []
        self._reconcile_status: dict = {"enabled": False, "ok": False, "at": None,
                                        "balance": None, "positions": 0,
                                        "paper_balance": None, "drift": None, "error": None}
        self._backtest_latest: dict | None = self.store.backtest_latest()
        self._backtest_running: bool = False
        self._last_book_archive: float = 0.0
        self._peak_equity: float = 0.0
        self._funnel: dict[str, int] = funnel.empty()
        self._funnel_lifetime: dict[str, int] = self._load_funnel_lifetime()
        self.recover_state()
        self._peak_equity = self._load_peak_equity()

    def _load_funnel_lifetime(self) -> dict[str, int]:
        import json
        raw = self.store.get_meta("funnel_lifetime")
        counts = funnel.empty()
        if raw:
            try:
                stored = json.loads(raw)
                for k in funnel.KEYS:
                    counts[k] = int(stored.get(k, 0) or 0)
            except (TypeError, ValueError):
                pass
        return counts

    def _bump(self, key: str, n: int = 1) -> None:
        funnel.bump(self._funnel, key, n)

    def _finish_funnel(self) -> None:
        import json
        pending = sum(1 for p in self.broker.positions.values()
                      if not is_live(p.state) and p.state != REJECTED)
        self._funnel["unknown_pending"] = pending
        funnel.merge(self._funnel_lifetime, self._funnel)
        self.store.set_meta("funnel_lifetime", json.dumps(self._funnel_lifetime))
        try:
            self.store.record_funnel(self._funnel, limit=self.s.funnel_history_limit)
        except Exception as exc:  # noqa: BLE001
            log.debug("funnel record failed: %s", exc)

    def _record_rejection(self, reason: str, name: str | None, sig, detail: str = "",
                          qty: int = 0, notional: float = 0.0) -> None:
        if sig is None:
            return
        try:
            self.store.record_rejection(
                strategy=name or getattr(sig, "strategy", ""),
                symbol=getattr(sig, "symbol", ""), side=getattr(sig, "side", ""),
                entry_ref=float(getattr(sig, "entry_price", 0.0) or 0.0),
                stop_price=float(getattr(sig, "stop_price", 0.0) or 0.0),
                target_price=float(getattr(sig, "target_price", 0.0) or 0.0),
                qty=int(qty), notional=float(notional), reason=reason, detail=detail,
                regime=self._regime, limit=self.s.rejection_log_limit,
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("rejection record failed: %s", exc)

    def _make_broker(self, settings: Settings):
        if settings.live_trading:
            return LiveBroker(self.desk, settings)
        wallet = self.store.wallet_summary(settings.starting_equity)
        return PaperBroker(settings, starting_equity=wallet["balance"],
                           realized=wallet["realized_pnl"])

    def _peak_key(self) -> str:
        return f"peak_equity:{self.broker.venue}"

    def _load_peak_equity(self) -> float:
        raw = self.store.get_meta(self._peak_key())
        try:
            return max(float(raw), self.broker.equity) if raw is not None else self.broker.equity
        except (TypeError, ValueError):
            return self.broker.equity

    @staticmethod
    def _row_to_position(row: dict) -> Position:
        return Position(
            symbol=row["symbol"], strategy=row["strategy"], side=row["side"],
            qty=int(row["qty"]), entry_price=row["entry_price"],
            stop_price=row["stop_price"], target_price=row["target_price"],
            contract_value=row["contract_value"], notional=row["notional"],
            entry_fee=row["entry_fee"], opened_at=row["opened_at"] or "",
            reason=row["reason"] or "", half_spread=row["half_spread"],
            funding_rate=row["funding_rate"], entry_ref=row["entry_ref"],
            entry_slippage=row["entry_slippage"], regime=row["regime"],
            client_id=row["client_id"], state=row["state"], venue=row["venue"],
            exchange_order_id=row["exchange_order_id"],
            exit_order_id=row["exit_order_id"], exit_client_id=row["exit_client_id"],
            exit_ref=row["exit_ref"],
            exit_price=row["exit_price"], exit_fee=row["exit_fee"],
            exit_reason=row["exit_reason"], pnl=row["pnl"], closed_at=row["closed_at"],
            updated_at=row["updated_at"] or "",
            kind=row["kind"] or "EDGE", execution_model=row["execution_model"],
            learning_eligible=bool(row["learning_eligible"]),
            partial_exit_pnl=row.get("partial_exit_pnl") or 0.0,
        )

    def recover_state(self) -> None:
        """Rebuild in-flight positions from the durable journal so a restart,
        crash or reconnect neither loses nor recreates a trade. In live mode the
        next pass reconciles against Delta, which remains the source of truth;
        in paper mode this persisted state *is* the source of truth."""
        if not self.s.live_trading:
            for row in self.store.load_positions((INTENT,)):
                self.store.log_event(row["client_id"], REJECTED, "rolled back unsubmitted intent")
                self.store.delete_position(row["client_id"])
        recovered = self.store.load_positions(_RECOVERABLE)
        for row in recovered:
            pos = self._row_to_position(row)
            self.broker.positions[pos.symbol] = pos
        if not self.broker.positions:
            return
        if not self.s.live_trading:
            # Entry fees were deducted from equity when the positions opened and
            # are not in realized PnL, so restore that deduction for parity.
            self.broker.equity -= self.store.open_entry_fees()
        log.info("recovered %d in-flight position(s) from journal", len(self.broker.positions))

    def close(self) -> None:
        self.feed.stop()
        self.store.close()
        self.client.close()

    def start_feed(self) -> None:
        self.feed.start()

    def connection_test(self) -> dict:
        return self.client.connection_test()

    def backtest_latest(self) -> dict | None:
        return self._backtest_latest

    def run_backtest(self) -> dict:
        """Walk-forward replay over `backtest_days` of history; blocks while it runs."""
        if self._backtest_running:
            return {"ok": False, "error": "backtest already running"}
        self._backtest_running = True
        try:
            symbols = self.market.symbols()
            if not symbols:
                return {"ok": False, "error": "empty universe"}
            specs = self.market.product_specs()
            bars = self.market.history_candles(symbols, self.s.backtest_resolution, self.s.backtest_days)
            funding_by_sym = self.market.funding_history_deep(symbols, self.s.backtest_days)
            # The maker book is theoretical (fill probability is a prior, not a
            # certainty); always produce the conservative taker book beside it.
            result = run_backtest(self.s, symbols, bars, specs, funding_by_sym=funding_by_sym,
                                  fill_mode="maker")
            taker = run_backtest(self.s, symbols, bars, specs, funding_by_sym=funding_by_sym,
                                 fill_mode="taker")
            result["execution_model"] = "maker_sim"
            result["theoretical"] = True
            taker["execution_model"] = "taker_sim"
            taker["theoretical"] = True
            result["taker"] = taker["strategies"]
            result["cost_compare"] = {
                "maker_net": round(sum(s["net_pnl"] for s in result["strategies"].values()), 2),
                "taker_net": round(sum(s["net_pnl"] for s in taker["strategies"].values()), 2),
                "maker_cost": round(sum(s["total_cost"] for s in result["strategies"].values()), 2),
                "taker_cost": round(sum(s["total_cost"] for s in taker["strategies"].values()), 2),
            }
            self.store.save_backtest(
                result, {"days": self.s.backtest_days, "resolution": self.s.backtest_resolution,
                         "symbols": len(symbols), "notional": self.s.backtest_notional}
            )
            self._backtest_latest = result
            log.info("backtest complete: %d symbols, %d days", len(symbols), self.s.backtest_days)
            return {"ok": True, "backtest": result}
        finally:
            self._backtest_running = False

    def _allocations(self, regime_stats: dict, overall_stats: dict) -> dict:
        allocs = plan(list(STRATEGIES.keys()), regime_stats, overall_stats, self.s, self._regime)
        return apply_backtest_prior(allocs, self._backtest_latest, self.s)

    def _archive_book(self, tickers: dict[str, dict]) -> None:
        """Throttled archive of top-of-book quotes for future microstructure backtests."""
        now = time.monotonic()
        if self.s.book_archive_seconds <= 0 or now - self._last_book_archive < self.s.book_archive_seconds:
            return
        rows = [
            {"symbol": sym, "best_bid": t.get("best_bid", 0.0), "best_ask": t.get("best_ask", 0.0),
             "bid_size": t.get("bid_size", 0.0), "ask_size": t.get("ask_size", 0.0)}
            for sym, t in tickers.items()
            if (t.get("best_bid") or 0) > 0 and (t.get("best_ask") or 0) > 0
        ]
        if rows:
            self.store.record_book_snapshots(datetime.now(timezone.utc).isoformat(), rows)
        self._last_book_archive = now

    def set_trading(self, enabled: bool) -> None:
        self.trading_enabled = bool(enabled)
        log.info("trading %s", "enabled" if self.trading_enabled else "stopped")

    def request_reset(self) -> None:
        self._reset_pending = True

    def reset_learning(self) -> dict:
        """Start a fresh forward-learning epoch without touching operational
        state: open positions, the order/lifecycle journal, wallet/account and
        safety state (peak equity, broker IDs) are all preserved. Historical
        trades remain as audit but no longer feed allocation, strategy/regime
        evidence, tuning, promotion or performance aggregates."""
        before = {
            "open_positions": len(self.broker.positions),
            "wallet_balance": round(self.broker.equity, 2),
            "reconciled_positions": len(self._live_positions),
        }
        info = self.store.reset_learning()
        # Mirror the DB mark in memory so the exact set of positions open at the
        # reset is excluded from the new run even before the next journal sync.
        # Iterate a snapshot and compare opened_at (not a blanket mark) so a
        # position opened concurrently just after the reset stays eligible.
        try:
            epoch_dt = datetime.fromisoformat(info["epoch"])
        except (ValueError, TypeError):
            epoch_dt = None
        for pos in list(self.broker.positions.values()):
            try:
                opened_dt = datetime.fromisoformat(pos.opened_at)
            except (ValueError, TypeError):
                pos.learning_eligible = False
                continue
            if epoch_dt is None or opened_dt < epoch_dt:
                pos.learning_eligible = False
        self._backtest_latest = None
        self._tuning = {}
        self._funnel = funnel.empty()
        self._funnel_lifetime = funnel.empty()
        log.warning("LEARNING RESET -> epoch %s (preserved: %s)", info["epoch"], before)
        return {"ok": True, **info, "preserved": before}

    def rebase_risk_baseline(self) -> dict:
        """Reset the catastrophic-drawdown high-water mark to the current
        mark-to-market equity so the guard measures drawdown forward from now.

        Keeps the wallet, open positions, trades, lifecycle journal and the
        learning epoch untouched. This is the risk-side counterpart to a fresh
        learning run: use it deliberately, it loosens a safety gate."""
        equity = self.broker.equity + self._unrealized()
        if equity <= 0:
            equity = self.broker.equity
        before = self._peak_equity
        self._peak_equity = equity
        self.store.set_meta(self._peak_key(), str(round(equity, 2)))
        log.warning("RISK BASELINE rebased: peak %.2f -> %.2f (equity %.2f)",
                    before, equity, self.broker.equity)
        return {"ok": True, "peak_before": round(before, 2),
                "peak_after": round(equity, 2), "equity": round(equity, 2)}

    def wallet_deposit(self, amount: float, note: str = "") -> dict:
        if self.s.live_trading:
            return {"ok": False, "error": "wallet is on Delta in live mode; deposit there"}
        if amount <= 0:
            return {"ok": False, "error": "amount must be positive"}
        tx = self.store.wallet_deposit(amount, note)
        self.broker.deposit(amount)
        log.info("WALLET deposit %.2f (%s)", amount, note or "-")
        return {"ok": True, "transaction": tx, "balance": round(self.broker.equity, 2)}

    def wallet_withdraw(self, amount: float, note: str = "") -> dict:
        if self.s.live_trading:
            return {"ok": False, "error": "wallet is on Delta in live mode; withdraw there"}
        if amount <= 0:
            return {"ok": False, "error": "amount must be positive"}
        if amount > self.broker.equity:
            return {"ok": False, "error": "insufficient wallet balance",
                    "balance": round(self.broker.equity, 2)}
        tx = self.store.wallet_withdraw(amount, note)
        self.broker.withdraw(amount)
        log.info("WALLET withdraw %.2f (%s)", amount, note or "-")
        return {"ok": True, "transaction": tx, "balance": round(self.broker.equity, 2)}

    def wallet_view(self) -> dict:
        summary = self.store.wallet_summary(self.s.starting_equity)
        return {
            "starting_equity": self.s.starting_equity,
            "balance": round(self.broker.equity, 2),
            "total_equity": round(self.broker.equity + self._unrealized(), 2),
            "deposits": round(summary["deposits"], 2),
            "withdrawals": round(summary["withdrawals"], 2),
            "net_deposits": round(summary["net_deposits"], 2),
            "realized_pnl": round(summary["realized_pnl"], 2),
            "transactions": self.store.wallet_transactions(100),
            "live": bool(self.s.live_trading),
        }

    def _unrealized(self) -> float:
        total = 0.0
        for sym, p in self.broker.positions.items():
            ticker = self._last_tickers.get(sym)
            mark = self._mid(ticker, p.entry_price)
            direction = 1.0 if p.side == "long" else -1.0
            total += (mark - p.entry_price) * direction * p.qty * p.contract_value
        return total

    def drain_actions(self) -> None:
        if self._reset_pending:
            self._reset_pending = False
            self.store.reset()
            self.broker = self._make_broker(self.s)
            self._peak_equity = self.broker.equity
            self.market._universe = []
            self.market._universe_at = None
            log.info("reset: learning history and paper account cleared")

    def _context(self, cls, sym: str, ticker: dict | None, funding: dict[str, list[float]]) -> dict:
        """Data payload for one strategy, sourced from the endpoints it declares."""
        context: dict = {}
        if "funding" in cls.endpoints:
            series = funding.get(sym) or []
            context["funding_series"] = series
            context["funding_rate"] = series[-1] if series else 0.0
        if "orderbook" in cls.endpoints and ticker:
            context["best_bid"] = ticker.get("best_bid", 0.0)
            context["best_ask"] = ticker.get("best_ask", 0.0)
            context["bid_size"] = ticker.get("bid_size", 0.0)
            context["ask_size"] = ticker.get("ask_size", 0.0)
        return context

    def _regime_allows(self, cls) -> bool:
        """A strategy with declared regimes is suppressed outside them."""
        if not cls.regimes or self._regime == "neutral":
            return True
        return self._regime in cls.regimes

    def _passes_cost(self, sig, ticker: dict | None) -> bool:
        """The cost/width gate, applied early so a too-tight short-timeframe
        signal falls through to a longer timeframe instead of blocking the
        symbol outright."""
        ref = self._mid(ticker, sig.entry_price)
        dist = abs(sig.entry_price - sig.stop_price)
        if ref <= 0 or dist <= 0:
            return False
        if self.s.min_risk_cost_mult <= 0:
            return True
        return dist / ref >= self.s.min_risk_cost_mult * self._round_trip_cost_frac()

    def _evaluate(self, cls, name: str, sym: str, bars_by_tf: dict, ticker: dict | None,
                  funding: dict[str, list[float]] | None = None,
                  count: bool = True, apply_cost: bool = True) -> tuple[object | None, str]:
        """Generate a signal and say exactly why not, for the funnel. Returns
        (signal|None, reason) where reason is '' on success or one of the
        funnel rejection keys.

        With `apply_cost`, a signal whose stop is too tight to clear round-trip
        cost is skipped and the next timeframe is tried; if every timeframe is
        too tight the first is returned so `_open` records the cost rejection."""
        if count:
            self._bump("strategy_evaluations")
        if not self._regime_allows(cls):
            return None, "regime_rejected"
        context = self._context(cls, sym, ticker, funding or {})
        tuned = self._tuned_settings(name)
        first = None
        for tf in self.s.timeframes:
            bars = bars_by_tf.get(tf, {}).get(sym)
            if not bars:
                continue
            try:
                signals = cls().generate(sym, bars, tuned, context=context)
            except Exception as exc:  # noqa: BLE001
                log.debug("%s %s generate failed: %s", name, sym, exc)
                continue
            if not signals:
                continue
            if count:
                self._bump("signals")
            sig = signals[0]
            if first is None:
                first = sig
            if not apply_cost or self._passes_cost(sig, ticker):
                return sig, ""
        if first is not None:
            return first, ""
        return None, "no_signal"

    def _best_signal(self, cls, name: str, sym: str, bars_by_tf: dict, ticker: dict | None,
                     funding: dict[str, list[float]] | None = None):
        return self._evaluate(cls, name, sym, bars_by_tf, ticker, funding,
                              count=False, apply_cost=False)[0]

    def _explore_signal(self, name: str, sym: str, bars_by_tf: dict, ticker: dict | None,
                        funding: dict[str, list[float]] | None = None):
        """A coin-flip trade (from the RandomScout generator) attributed to
        `name` during its epsilon-greedy learning phase."""
        sig = self._best_signal(STRATEGIES["RandomScout"], "RandomScout", sym, bars_by_tf, ticker, funding)
        if sig is None:
            return None
        sig.strategy = name
        sig.reason = "epsilon-explore"
        return sig

    def _funding_data(self, strategy_names: list[str], symbols: list[str]) -> dict[str, list[float]]:
        """Funding history from the funding endpoint, only when a strategy needs it."""
        if not any("funding" in STRATEGIES[n].endpoints for n in strategy_names):
            return {}
        try:
            return self.market.funding_history(symbols)
        except Exception as exc:  # noqa: BLE001
            log.debug("funding history fetch failed: %s", exc)
            return {}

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

    def _half_spread(self, ticker: dict | None, ref: float) -> float:
        """Half the quoted bid/ask spread, or a configured fallback."""
        if ticker:
            bid = ticker.get("best_bid") or 0.0
            ask = ticker.get("best_ask") or 0.0
            if bid > 0 and ask > 0 and ask > bid:
                return (ask - bid) / 2.0
        return ref * (self.s.spread_bps / 10_000.0) / 2.0

    def _round_trip_cost_frac(self) -> float:
        """Round-trip execution cost (fees + slippage + spread) as a price fraction."""
        s = self.s
        return 2.0 * s.taker_fee + 2.0 * (s.slippage_bps / 10_000.0) + s.spread_bps / 10_000.0

    def _cooling(self, name: str, sym: str) -> bool:
        if self.s.reentry_cooldown_min <= 0 or name == "RandomScout":
            return False
        return datetime.now(timezone.utc) < self._cooldown_until.get(
            (name, sym), datetime.min.replace(tzinfo=timezone.utc)
        )

    def _tuned_settings(self, name: str) -> Settings:
        overrides = self._tuning.get(name)
        if not overrides:
            return self.s
        return dataclasses.replace(self.s, **overrides)

    def _recompute_tuning(self, aggregate_stats: dict[str, dict]) -> None:
        self._tuning = {}
        for name in STRATEGIES:
            if STRATEGIES[name].baseline:
                continue  # RandomScout is the unmodified control
            st = aggregate_stats.get(name)
            capture = st.get("avg_capture", 0.0) if st else 0.0
            trades = st.get("trades", 0) if st else 0
            span = st.get("span_days", 0.0) if st else 0.0
            expectancy = st.get("expectancy", 0.0) if st else 0.0
            pf = st.get("profit_factor", 0.0) if st else 0.0
            overrides = tuned_exits(capture, trades, span, expectancy, pf, self.s)
            keep = {k: v for k, v in overrides.items() if abs(v - getattr(self.s, k)) > 1e-9}
            if keep:
                self._tuning[name] = keep

    def _detect_regime(self, bars_by_tf: dict[str, dict[str, list[dict]]]) -> tuple[str, float]:
        # Breadth vote across the universe rather than one reference symbol, so a
        # BTC trend does not suppress every mean-reversion strategy market-wide.
        # Shortest timeframe: it has the longest history window for the trend MA.
        tf = self.s.timeframes[0]
        bars_map = bars_by_tf.get(tf, {})
        symbols = self.market.symbols()
        if not symbols:
            return "neutral", 0.0
        return detect_market_regime(bars_map, symbols, self.s)

    def run_pass(self) -> None:
        s = self.s
        self._funnel = funnel.empty()
        self.market.refresh_universe()
        symbols = self.market.symbols()
        stats = getattr(self.market, "last_universe_stats", {}) or {}
        self._funnel["universe_raw"] = int(stats.get("raw", 0) or 0)
        self._funnel["universe_operational"] = int(stats.get("operational", 0) or 0)
        self._funnel["universe_above_turnover"] = int(stats.get("above_turnover", 0) or 0)
        self._funnel["universe"] = len(symbols)
        if not symbols:
            log.warning("empty universe")
            self._finish_funnel()
            return
        specs = self.market.product_specs()
        tickers = self.market.tickers_map(symbols)
        self._last_tickers = tickers
        self.feed.set_symbols(symbols[:10])
        self._archive_book(tickers)

        if self.s.live_trading:
            # Delta is the source of truth: mirror the account, then advance any
            # in-flight position using exchange records only (never LTP).
            self.reconcile_live(specs)
        self._confirm_fills()

        bars_by_tf: dict[str, dict[str, list[dict]]] = {}
        for tf in s.timeframes:
            bars_by_tf[tf] = self.market.candles(symbols, tf, s.bar_limit)
        tf0 = s.timeframes[0]
        self._funnel["valid_data"] = sum(1 for sym in symbols if bars_by_tf.get(tf0, {}).get(sym))
        self._regime, self._regime_confidence = self._detect_regime(bars_by_tf)
        regime_stats = self.store.regime_stats()
        self._regime_stats = regime_stats
        aggregate_stats = self.store.strategy_stats()
        allocations = self._allocations(regime_stats, aggregate_stats)

        open_positions = self.broker.positions

        # Never open into a catastrophic breach: if the account is already below
        # the floor (e.g. right after a restart recovering a deep drawdown),
        # flatten what is open and halt instead of adding risk.
        if self.trading_enabled:
            breached, why = self._catastrophic_state()
            if breached:
                self._flatten("liquidation")
                self.set_trading(False)
                log.error("CATASTROPHIC stop before entries: %s", why)

        if self.trading_enabled:
            # Every strategy is allowed to take trades. Learning state only scales
            # risk (`weight`); the one hard gate is the null-prior bench for
            # strategies whose backtest expectancy is reliably worse than random
            # entries with the same exits. To stop the most trigger-happy
            # strategy from monopolising the shared book we cap each strategy's
            # open positions and, when several signal on the same symbol, hand it
            # to the least-represented one. One position per symbol is a
            # deliberate constraint (the broker keys positions by symbol), so
            # conflicts are counted and recorded as missed opportunities.
            strategy_names = [n for n in STRATEGIES
                              if not STRATEGIES[n].baseline and n not in self.s.bench_strategies]
            self._recompute_tuning(aggregate_stats)
            per_strategy: dict[str, int] = {n: 0 for n in strategy_names}
            lifetime: dict[str, int] = {n: int(aggregate_stats.get(n, {}).get("trades", 0) or 0) for n in STRATEGIES}
            open_by_strategy: dict[str, int] = {n: 0 for n in STRATEGIES}
            for p in open_positions.values():
                open_by_strategy[p.strategy] = open_by_strategy.get(p.strategy, 0) + 1
            funding = self._funding_data(strategy_names, symbols)

            # Give the RandomScout control a guaranteed foothold before the
            # signal strategies fill the (leverage-capped) book; otherwise it
            # only ever sees leftover capacity and never samples.
            self._random_fill(symbols, specs, tickers, bars_by_tf, allocations,
                              target=min(s.random_reserve, s.max_random_positions))

            syms = list(symbols)
            random.shuffle(syms)
            for sym in syms:
                if len(open_positions) >= s.max_open_positions:
                    self._bump("capacity_rejected")
                    break
                if sym in open_positions:
                    if not is_live(open_positions[sym].state):
                        self._bump("duplicate_rejected")
                        continue
                held = sym in open_positions
                cv = specs.get(sym, {}).get("contract_value", 1.0)
                ticker = tickers.get(sym)
                candidates: list[tuple[str, object, str]] = []
                for name in strategy_names:
                    if per_strategy[name] >= s.max_per_strategy:
                        self._bump("capacity_rejected")
                        continue
                    if open_by_strategy.get(name, 0) >= s.max_open_per_strategy:
                        self._bump("capacity_rejected")
                        continue
                    if self._cooling(name, sym):
                        sig, _ = self._evaluate(STRATEGIES[name], name, sym, bars_by_tf, ticker, funding)
                        if sig is not None:
                            self._bump("cooldown_rejected")
                            self._record_rejection("cooldown_rejected", name, sig)
                        self._skips["cooldown"] += 1
                        continue
                    sig, reason = self._evaluate(STRATEGIES[name], name, sym, bars_by_tf, ticker, funding)
                    if sig is None:
                        self._bump(reason)
                        continue
                    # A trade is only an "edge" trade for a proven strategy;
                    # learning and probation (demoted) are tagged LEARNING.
                    kind = "EDGE" if allocations[name]["state"] == "active" else "LEARNING"
                    if allocations[name]["state"] == "learning" and random.random() < s.explore_epsilon:
                        esig = self._explore_signal(name, sym, bars_by_tf, ticker, funding)
                        if esig is not None:
                            candidates.append((name, esig, "EXPLORATION"))
                            continue
                    candidates.append((name, sig, kind))
                if not candidates:
                    continue
                if held:
                    # Deliberate one-position-per-symbol: record what we missed.
                    for name, sig, _kind in candidates[:5]:
                        self._bump("symbol_conflict")
                        self._record_rejection("symbol_conflict", name, sig,
                                               detail="symbol already held")
                    self._bump("symbol_conflict", max(0, len(candidates) - 5))
                    continue
                name, sig, kind = min(candidates, key=lambda c: (open_by_strategy.get(c[0], 0), lifetime.get(c[0], 0)))
                if self._open(sym, name, sig, ticker, cv, allocations[name]["weight"],
                              regime=self._regime, kind=kind):
                    per_strategy[name] += 1
                    open_by_strategy[name] = open_by_strategy.get(name, 0) + 1
                    lifetime[name] = lifetime.get(name, 0) + 1

            # Cross-sectional strategies rank the whole universe once per pass
            # instead of acting per symbol.
            for name in strategy_names:
                cls = STRATEGIES[name]
                gen = getattr(cls, "generate_universe", None)
                if gen is None:
                    continue
                if not self._regime_allows(cls):
                    self._bump("regime_rejected")
                    continue
                if per_strategy.get(name, 0) >= s.max_per_strategy or \
                        open_by_strategy.get(name, 0) >= s.max_open_per_strategy:
                    self._bump("capacity_rejected")
                    continue
                try:
                    universe_sigs = gen(cls(), symbols, bars_by_tf, self._tuned_settings(name), context=None)
                except Exception as exc:  # noqa: BLE001
                    log.debug("%s universe generate failed: %s", name, exc)
                    continue
                self._bump("strategy_evaluations")
                self._bump("signals", len(universe_sigs))
                for sig in universe_sigs:
                    if len(open_positions) >= s.max_open_positions or \
                            per_strategy.get(name, 0) >= s.max_per_strategy or \
                            open_by_strategy.get(name, 0) >= s.max_open_per_strategy:
                        self._bump("capacity_rejected")
                        break
                    sym = sig.symbol
                    if sym in open_positions:
                        self._bump("symbol_conflict")
                        self._record_rejection("symbol_conflict", name, sig,
                                               detail="symbol already held")
                        continue
                    cv = specs.get(sym, {}).get("contract_value", 1.0)
                    ticker = tickers.get(sym)
                    if self._open(sym, name, sig, ticker, cv, allocations[name]["weight"],
                                  regime=self._regime, kind="EDGE"):
                        per_strategy[name] = per_strategy.get(name, 0) + 1
                        open_by_strategy[name] = open_by_strategy.get(name, 0) + 1
                        lifetime[name] = lifetime.get(name, 0) + 1

            self._random_fill(symbols, specs, tickers, bars_by_tf, allocations)

        self._reap_rejected()
        self.reconcile()
        self._check_drawdown()
        self.refresh_desk()
        self._finish_funnel()
        self.last_pass_at = datetime.now(timezone.utc)

    def refresh_desk(self) -> None:
        """Pull live account/market data from every Delta read endpoint."""
        try:
            self.desk.refresh()
        except Exception as exc:  # noqa: BLE001
            log.debug("desk refresh failed: %s", exc)

    def _journal(self, pos, detail: str = "") -> None:
        pos.updated_at = datetime.now(timezone.utc).isoformat()
        self.store.save_position(pos)
        self.store.log_event(pos.client_id, pos.state, detail)

    def _sync_journal(self) -> None:
        """Persist any lifecycle state the adapter advanced (e.g. SUBMITTED ->
        OPEN on a confirmed fill) so the journal always matches the book."""
        stored = self.store.position_states()
        for pos in list(self.broker.positions.values()):
            if is_terminal(pos.state):
                continue
            if stored.get(pos.client_id) != pos.state:
                self._journal(pos, "adapter sync")
                if pos.state == OPEN:
                    self._bump("filled")
                elif pos.state == REJECTED:
                    self._bump("rejected")

    def _archive_closed(self, pos, fill) -> None:
        """Record a verified close exactly once and drop it from the live book."""
        self._bump("closed")
        # Trade insert + position delete are one transaction: a crash cannot
        # leave the close recorded while the position still looks open.
        self.store.record_trade(fill, regime=pos.regime, delete_position=pos.client_id)
        if pos.venue == "paper":
            self.store.log_event(pos.client_id, EXIT_SUBMITTED, fill.reason)
        self.store.log_event(pos.client_id, CLOSED, fill.reason)
        self.broker.positions.pop(pos.symbol, None)
        if self.s.reentry_cooldown_min > 0 and fill.strategy != "RandomScout":
            self._cooldown_until[(fill.strategy, fill.symbol)] = (
                datetime.now(timezone.utc) + timedelta(minutes=self.s.reentry_cooldown_min)
            )
        log.info("CLOSE %s %s %s pnl=%.2f mfe=%.2f mae=%.2f [%s]",
                 fill.strategy, fill.side, fill.symbol, fill.pnl,
                 getattr(fill, "mfe", 0.0), getattr(fill, "mae", 0.0), fill.reason)

    def _confirm_fills(self) -> None:
        """Advance in-flight orders with exchange truth and archive confirmed
        closes exactly once. Paper fills synchronously, so it returns nothing."""
        for fill in self.broker.poll_fills():
            pos = self.broker.positions.get(fill.symbol)
            if pos is not None and pos.state == CLOSED:
                self._archive_closed(pos, fill)
        self._sync_journal()
        for client_id, state, detail in getattr(self.broker, "events", [])[:]:
            self.store.log_event(client_id, state, detail)
        if getattr(self.broker, "events", None):
            self.broker.events.clear()

    def _lifecycle_trail(self, client_id: str) -> list[dict]:
        if not client_id:
            return []
        events = self.store.order_events(client_id, limit=12)
        return [{"state": e["state"], "at": e["at"], "detail": e["detail"]} for e in reversed(events)]

    def _reap_rejected(self) -> None:
        for sym, pos in list(self.broker.positions.items()):
            if pos.state == REJECTED:
                self.store.log_event(pos.client_id, REJECTED, pos.reason)
                self.store.delete_position(pos.client_id)
                self.broker.positions.pop(sym, None)

    def reconcile_live(self, specs: dict[str, dict]) -> None:
        """Reconcile the broker with the real Delta account when live.

        Delta is the source of truth. The balance and margined positions are
        mirrored; Lizard-originated positions stay in the journal (matched by
        symbol) and positions we did not open are shown but never managed. A
        provider read failure leaves state untouched (fail-safe).
        """
        try:
            self.desk.refresh()
        except Exception as exc:  # noqa: BLE001
            log.debug("reconcile desk refresh failed: %s", exc)
        self.broker.set_specs(specs)
        state = self.desk.account_state()
        balances = state["balances"]
        positions = state["positions"]
        balance = total_balance(balances["data"]) if balances["ok"] else None
        live_positions = parse_positions(positions["data"]) if positions["ok"] else []

        status = {
            "enabled": True,
            "ok": bool(balances["ok"] and positions["ok"] and balance is not None),
            "at": datetime.now(timezone.utc).isoformat(),
            "balance": round(balance, 2) if balance is not None else None,
            "positions": len(live_positions),
            "paper_balance": round(self.broker.equity, 2),
            "drift": None,
            "external": 0,
            "conflicts": 0,
            "unknown": 0,
            "error": balances["error"] or positions["error"] or None,
        }

        # Only adopt broker truth when *both* reads succeeded: a positions read
        # that failed would otherwise look like "every position vanished" and
        # park the whole book as UNKNOWN.
        if balances["ok"] and positions["ok"] and balance is not None:
            status["drift"] = round(self.broker.equity - balance, 2)
            self.broker.sync_account(balance, live_positions)
            status["external"] = len(getattr(self.broker, "external", []))
            status["conflicts"] = len(getattr(self.broker, "conflicts", {}))
            status["unknown"] = sum(1 for p in self.broker.positions.values()
                                    if p.state == UNKNOWN)
        self._live_positions = live_positions
        self._reconcile_status = status
        if status["ok"]:
            log.info("live reconcile: balance=%.2f positions=%d external=%d conflicts=%d",
                     balance, len(live_positions), status["external"], status["conflicts"])

    def delta_read(self, key: str, path_params: dict | None = None, query: dict | None = None):
        return self.desk.read(key, path_params=path_params, query=query)

    def delta_write(self, key: str, path_params: dict | None = None, query: dict | None = None, body: dict | None = None):
        return self.desk.write(key, path_params=path_params, query=query, body=body)

    def live_preflight(self, symbol: str | None = None, strategy: str | None = None) -> dict:
        """Fail-closed readiness gate for opening *new* live exposure.

        The identical checks run at the execution boundary (`_open`) and in the
        dashboard, so a `LIVE READY: NO` on the UI means no order can be
        submitted — the status is enforced, not decorative. Every reason is
        concrete so the operator knows what to fix."""
        if not self.s.live_trading:
            return {"applicable": False, "ready": False,
                    "reasons": ["paper venue — live preflight does not apply"]}
        reasons: list[str] = []
        if not self.trading_enabled:
            reasons.append("trading is halted")
        if not (self.s.api_key and self.s.api_secret):
            reasons.append("Delta API credentials missing")
        sections = self.desk.summary().get("sections", {}) or {}
        for name in ("wallet_balances", "positions"):
            sec = sections.get(name) or {}
            if not sec.get("ok"):
                reasons.append(f"{name} read failed: {sec.get('error') or 'no data yet'}")
        recon = self._reconcile_status or {}
        if not recon.get("enabled"):
            reasons.append("account not reconciled yet")
        elif not recon.get("ok"):
            reasons.append(f"account reconcile unhealthy: {recon.get('error') or 'failed'}")
        unknown = sorted({p.symbol for p in self.broker.positions.values()
                          if p.state == UNKNOWN})
        if unknown:
            reasons.append("unresolved position(s) UNKNOWN: " + ", ".join(unknown))
        conflicts = getattr(self.broker, "conflicts", None) or {}
        if conflicts:
            reasons.append("reconciliation conflict: " + ", ".join(sorted(conflicts)))
        if symbol:
            exposed = getattr(self.broker, "exposed_symbols", None)
            if exposed is not None and symbol in exposed():
                reasons.append(f"{symbol} holds an unowned exchange position")
        db = self.store.db_health()
        if not db.get("ok"):
            reasons.append(f"database unhealthy: {db.get('error')}")
        equity = self.broker.equity + self._unrealized()
        if not math.isfinite(equity) or equity <= 0:
            reasons.append("equity is not a positive finite number")
        base = self._peak_equity or equity
        breached, why = drawdown_breach(equity, self._peak_equity, base, self.s)
        if breached:
            reasons.append(f"catastrophic risk: {why}")
        if self.last_pass_at is not None:
            age = (datetime.now(timezone.utc) - self.last_pass_at).total_seconds()
            stale = max(self.s.loop_seconds * 5, 60)
            if age > stale:
                reasons.append(f"market data stale ({age:.0f}s since last scan)")
        if symbol:
            ticker = self._last_tickers.get(symbol) or {}
            bid = ticker.get("best_bid") or 0.0
            ask = ticker.get("best_ask") or 0.0
            if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask > 0):
                reasons.append(f"no usable market data for {symbol}")
        if strategy and strategy in self.s.bench_strategies:
            reasons.append(f"{strategy} is benched by its null prior")
        return {"applicable": True, "ready": not reasons, "reasons": reasons,
                "at": datetime.now(timezone.utc).isoformat(), "symbol": symbol}

    def _open(self, sym: str, name: str, sig, ticker: dict | None, cv: float,
              weight: float, regime: str | None = None, kind: str = "EDGE") -> bool:
        s = self.s
        if s.live_trading:
            preflight = self.live_preflight(sym, name)
            if not preflight["ready"]:
                detail = "; ".join(preflight["reasons"])
                self._bump("preflight_rejected")
                self._record_rejection("preflight_rejected", name, sig, detail=detail)
                log.warning("LIVE preflight blocked %s %s: %s", name, sym, detail)
                return False
        exposed = getattr(self.broker, "exposed_symbols", None)
        if exposed is not None and sym in exposed():
            self._bump("symbol_conflict")
            self._record_rejection("symbol_conflict", name, sig, detail="external exchange position")
            return False
        if kind == "EXPLORATION" and self.s.live_trading and not self.s.exploration_live_enabled:
            # Random exploration never receives meaningful live capital by default.
            self._bump("exploration_rejected")
            self._record_rejection("exploration_rejected", name, sig)
            return False
        ref = self._mid(ticker, sig.entry_price)
        if ref <= 0:
            self._bump("cost_rejected")
            self._record_rejection("cost_rejected", name, sig, detail="no reference price")
            return False
        dist = abs(sig.entry_price - sig.stop_price)
        if dist <= 0:
            self._bump("cost_rejected")
            self._record_rejection("cost_rejected", name, sig, detail="zero stop distance")
            return False
        if name != "RandomScout" and self.s.min_risk_cost_mult > 0 and \
                dist / ref < self.s.min_risk_cost_mult * self._round_trip_cost_frac():
            self._skips["width"] += 1
            self._bump("cost_rejected")
            self._record_rejection("cost_rejected", name, sig,
                                   detail=f"stop {dist / ref * 100:.2f}% below "
                                          f"{self.s.min_risk_cost_mult}x round-trip cost")
            return False
        stop = ref - dist if sig.side == "long" else ref + dist
        target = ref + s.reward_risk * dist if sig.side == "long" else ref - s.reward_risk * dist
        # Exploration is always sized at the small exploration weight.
        if kind == "EXPLORATION":
            weight = min(weight, s.explore_weight)
        risk_pct = min(max(s.risk_pct * weight, s.risk_pct * 0.05), s.risk_cap_pct)
        qty = self.broker.size_contracts(ref, stop, cv, risk_pct)
        if qty <= 0:
            self._bump("capacity_rejected")
            self._record_rejection("capacity_rejected", name, sig, detail="no notional room")
            return False
        # Catastrophic exposure gate, shared by paper and live, applied against
        # the current book and mandatory even if strategy sizing was sane.
        ok, why = pretrade_check(sym, sig.side, qty, ref, stop, cv,
                                 self.broker.positions, self.broker.equity, s)
        if not ok:
            self._skips["risk"] = self._skips.get("risk", 0) + 1
            capacity = any(t in why for t in ("notional cap", "leverage", "max open", "exposure"))
            key = "capacity_rejected" if capacity else "risk_rejected"
            self._bump(key)
            self._record_rejection(key, name, sig, detail=why,
                                   qty=qty, notional=qty * cv * ref)
            log.debug("%s skip %s %s: %s", key, name, sym, why)
            return False
        self._bump("eligible")
        half_spread = self._half_spread(ticker, ref)
        funding_rate = float((ticker or {}).get("funding_rate", 0.0) or 0.0)
        client_id = new_client_id(s.order_prefix)
        now = datetime.now(timezone.utc).isoformat()
        # Journal INTENT before the adapter touches the exchange so a crash
        # between submit and confirmation can still be reconciled, not guessed.
        intent = Position(
            symbol=sym, strategy=name, side=sig.side, qty=qty, entry_price=ref,
            stop_price=stop, target_price=target, contract_value=cv,
            notional=qty * cv * ref, entry_fee=0.0, opened_at=now, reason=sig.reason,
            half_spread=half_spread, funding_rate=funding_rate, entry_ref=ref,
            regime=regime or "neutral", client_id=client_id, state=INTENT,
            venue=self.broker.venue, updated_at=now, kind=kind,
        )
        self.store.save_position(intent)
        self.store.log_event(client_id, INTENT, f"{name} {sig.side} {sym} qty={qty} {kind}")
        self._bump("intents")
        pos = self.broker.open(
            sym, name, sig.side, qty, ref, stop, target, cv, sig.reason,
            half_spread=half_spread, funding_rate=funding_rate,
            client_id=client_id, regime=regime or "neutral", kind=kind,
        )
        if pos is None:
            self._bump("rejected")
            self.store.log_event(client_id, REJECTED, "adapter returned no position")
            self.store.delete_position(client_id)
            return False
        if pos.state == REJECTED:
            self._bump("rejected")
            self._journal(pos, "rejected")
            self.store.delete_position(client_id)
            self.broker.positions.pop(sym, None)
            return False
        if pos.state == UNKNOWN:
            # The submission outcome is unknown: Delta may hold the order. Keep
            # the position under ownership, journal it, and let poll_fills
            # resolve it by client id — never roll it back as if it never
            # existed, and never retry it blindly.
            self._bump("submission_uncertain")
            self._journal(pos, "submission uncertain — reconciling by client id")
            log.warning("LIVE entry unresolved %s %s client=%s: %s",
                        name, sym, client_id, pos.reason)
            return False
        if pos.venue == "paper" and pos.state == OPEN:
            # Paper fills synchronously; record the intermediate lifecycle so the
            # journal tells the same explicit story for both venues.
            for st in (SUBMITTED, ACKNOWLEDGED, FILLED):
                self.store.log_event(client_id, st, "paper fill")
            self._bump("submitted")
            self._bump("acknowledged")
            self._bump("filled")
        elif pos.state == ACKNOWLEDGED:
            self._bump("submitted")
            self._bump("acknowledged")
        elif pos.state == SUBMITTED:
            self._bump("submitted")
        self._journal(pos, "submitted")
        log.info(
            "OPEN %s %s %s qty=%d @ %.4f stop=%.4f tp=%.4f [%s] kind=%s",
            name, sig.side, sym, qty, pos.entry_price, stop, target, sig.reason, kind,
        )
        return True

    def _random_fill(self, symbols: list[str], specs: dict, tickers: dict, bars_by_tf: dict,
                     allocations: dict, target: int | None = None) -> None:
        """Fill capacity with random coin-flip tests (RandomScout).

        `target` is how many RandomScout positions to reach (defaults to
        `max_random_positions`); the pre-signal reserve uses a smaller target.
        """
        s = self.s
        open_positions = self.broker.positions
        scout = STRATEGIES["RandomScout"]
        weight = 0.25  # baseline always runs at reduced risk regardless of its own stats
        want = s.max_random_positions if target is None else max(0, target)
        scout_open = sum(1 for p in open_positions.values() if p.strategy == "RandomScout")
        if scout_open >= want:
            return
        syms = [x for x in symbols if x not in open_positions]
        random.shuffle(syms)
        for sym in syms:
            if len(open_positions) >= s.max_open_positions:
                break
            if scout_open >= want:
                break
            ticker = tickers.get(sym)
            self._bump("strategy_evaluations")
            sig = self._best_signal(scout, "RandomScout", sym, bars_by_tf, ticker)
            if sig is None:
                continue
            self._bump("signals")
            cv = specs.get(sym, {}).get("contract_value", 1.0)
            if self._open(sym, "RandomScout", sig, ticker, cv, weight,
                          regime=self._regime, kind="EXPLORATION"):
                scout_open += 1

    def _scan_bars(self, pos, bars: list[dict], opened_ts: float):
        """Walk bars after entry, oldest-first, to find which level was hit first.

        Also tracks the most favourable (`best`) and most adverse (`worst`) price
        seen while the position was open, for MFE/MAE. When a single bar spans
        both stop and target we assume the stop (the pessimistic ordering); gaps
        through a level fill at the bar open.
        """
        return scan_bars(pos, bars, opened_ts, self._tuned_settings(getattr(pos, "strategy", "")))[:4]

    def _excursions(self, pos, best: float | None, worst: float | None) -> tuple[float, float]:
        """MFE/MAE in currency terms, measured from the actual entry fill."""
        return excursions(pos, best, worst)

    def _exit_funding_cost(self, pos, closed_ts: float) -> float | None:
        """Realized funding over the hold, from the observed rate at each
        settlement. Currency, signed as a cost (+ long pays positive funding).
        None means 'no series' so the adapter falls back to its own estimate."""
        try:
            series = self.market.funding_series_cached([pos.symbol]).get(pos.symbol) or []
            opened = datetime.fromisoformat(pos.opened_at).timestamp()
        except (ValueError, TypeError, KeyError):
            return None
        if not series or closed_ts <= opened:
            return None
        pct_sum = settlement_rate_sum(series, opened, closed_ts, self.s.funding_interval_hours)
        cost = (pct_sum / 100.0) * pos.notional
        return -cost if pos.side == "short" else cost

    def reconcile(self) -> None:
        """Shared exit path: scan bars for stop/target/trail/time on every
        confirmed position and hand the exit to the adapter. Paper closes
        synchronously; live submits and confirms later via fill records."""
        now = datetime.now(timezone.utc)
        positions = {sym: p for sym, p in self.broker.positions.items() if is_live(p.state)}
        if not positions:
            return
        opened_epochs: dict[str, float] = {}
        for sym, pos in positions.items():
            try:
                opened_epochs[sym] = datetime.fromisoformat(pos.opened_at).timestamp()
            except (ValueError, TypeError):
                opened_epochs[sym] = now.timestamp()
        start = int(min(opened_epochs.values())) - 60
        end = int(now.timestamp()) + 60
        bars_by_sym = self.market.candles_since(list(positions), self.s.exit_resolution, start, end)

        for sym in list(positions):
            pos = positions[sym]
            exit_ref, reason, best, worst = self._scan_bars(pos, bars_by_sym.get(sym, []), opened_epochs[sym])
            if exit_ref is None:
                try:
                    held = now - datetime.fromisoformat(pos.opened_at)
                except (ValueError, TypeError):
                    held = timedelta(0)
                max_hold = self.s.funding_holding_hours if pos.strategy == "FundingFarmer" else self.s.max_holding_hours
                if held > timedelta(hours=max_hold):
                    ticker = self._last_tickers.get(sym)
                    exit_ref, reason = self._mid(ticker, pos.entry_price), "time"
            if exit_ref is None:
                continue
            ticker = self._last_tickers.get(sym)
            fill = self.broker.close(
                sym, exit_ref, reason,
                exit_half_spread=self._half_spread(ticker, exit_ref),
                funding_cost=self._exit_funding_cost(pos, now.timestamp()),
            )
            if fill is not None:
                fill.mfe, fill.mae = self._excursions(pos, best, worst)
                self._archive_closed(pos, fill)
            else:
                # Live exit is in flight: persist the transition so a restart can
                # confirm it rather than resubmit or lose it.
                self._journal(pos, f"exit {reason}")

    def _catastrophic_state(self) -> tuple[bool, str]:
        """Evaluate the catastrophic guard on mark-to-market equity, updating and
        persisting the peak. Shared by the pre-entry gate and the end-of-pass
        check so a breach can never be opened into."""
        equity = self.broker.equity + self._unrealized()
        self._peak_equity = max(self._peak_equity, equity)
        self.store.set_meta(self._peak_key(), str(round(self._peak_equity, 2)))
        # In live mode the account size is whatever Delta holds, so express the
        # absolute floor relative to the peak; in paper it is the configured
        # starting equity.
        base = self.s.starting_equity if not self.s.live_trading else (
            self._peak_equity or equity)
        return drawdown_breach(equity, self._peak_equity, base, self.s)

    def _check_drawdown(self) -> None:
        """Catastrophic exposure guard: flatten and halt when equity breaches
        the peak-relative or absolute floor. Runs in paper and live alike."""
        if not self.trading_enabled:
            return
        breached, why = self._catastrophic_state()
        if not breached:
            return
        self._flatten("liquidation")
        self.set_trading(False)
        log.error("CATASTROPHIC halt: %s — trading halted", why)

    def _flatten(self, reason: str) -> None:
        for sym, pos in list(self.broker.positions.items()):
            if not is_live(pos.state):
                continue
            ticker = self._last_tickers.get(sym)
            ref = self._mid(ticker, pos.entry_price)
            fill = self.broker.close(
                sym, ref, reason,
                exit_half_spread=self._half_spread(ticker, ref),
                funding_cost=self._exit_funding_cost(pos, datetime.now(timezone.utc).timestamp()),
            )
            if fill is not None:
                fill.mfe, fill.mae = self._excursions(pos, None, None)
                self._archive_closed(pos, fill)
                log.warning("LIQUIDATE %s %s %s pnl=%.2f", fill.strategy, fill.side, fill.symbol, fill.pnl)
            else:
                self._journal(pos, reason)

    def strategy_view(self) -> list[dict]:
        """Per-strategy metrics plus the learning allocation decision for the
        current regime."""
        aggregate_stats = self.store.strategy_stats()
        self._recompute_tuning(aggregate_stats)
        regime_stats = self.store.regime_stats()
        allocations = self._allocations(regime_stats, aggregate_stats)
        open_by_strategy: dict[str, int] = {}
        for p in self.broker.positions.values():
            open_by_strategy[p.strategy] = open_by_strategy.get(p.strategy, 0) + 1
        strategies = []
        for name in STRATEGIES:
            st = aggregate_stats.get(name, {"trades": 0, "wins": 0, "losses": 0, "gross_pnl": 0.0, "gross_win": 0.0, "gross_loss": 0.0, "win_rate": 0.0, "expectancy": 0.0, "profit_factor": 0.0})
            alloc = allocations[name]
            pf = st.get("profit_factor", 0.0)
            benched = name in self.s.bench_strategies
            strategies.append({
                "name": name,
                "endpoints": list(STRATEGIES[name].endpoints),
                "open_positions": open_by_strategy.get(name, 0),
                "max_open": self.s.max_open_per_strategy,
                "trades": st.get("trades", 0),
                "wins": st.get("wins", 0),
                "losses": st.get("losses", 0),
                "days": st.get("active_days", 0),
                "span_days": round(st.get("span_days", 0.0), 2),
                "gross_pnl": round(st.get("gross_pnl", 0.0), 2),
                "gross_before_cost": round(st.get("gross_before_cost", 0.0), 2),
                "fees": round(st.get("fees", 0.0), 2),
                "execution_cost": round(st.get("execution_cost", 0.0), 2),
                "funding": round(st.get("funding", 0.0), 2),
                "total_cost": round(st.get("total_cost", 0.0), 2),
                "avg_mfe": round(st.get("avg_mfe", 0.0), 2),
                "avg_mae": round(st.get("avg_mae", 0.0), 2),
                "avg_return_pct": round(st.get("avg_return_pct", 0.0), 3),
                "avg_notional": round(st.get("avg_notional", 0.0), 2),
                "worst_trade": round(st.get("worst_trade", 0.0), 2),
                "avg_capture": round(st.get("avg_capture", 0.0), 3),
                "win_rate": round(st.get("win_rate", 0.0), 3),
                "expectancy": round(st.get("expectancy", 0.0), 2),
                "profit_factor": None if pf == float("inf") else round(pf, 2),
                "state": alloc["state"],
                "weight": alloc["weight"],
                "benched": benched,
                "reason": alloc["reason"] + (" · benched: worse than random-entry null" if benched else ""),
                "atr_stop_mult": round(self._tuning.get(name, {}).get("atr_stop_mult", self.s.atr_stop_mult), 3),
                "tuned": name in self._tuning,
                "min_sample_size": self.s.min_sample_size,
                "required_days": self.s.promotion_days,
            })
        return strategies

    def _questions(self, costs: dict, excursions: dict, strategies: list[dict]) -> list[dict]:
        """Open questions the user can answer to help the app improve."""
        q: list[dict] = []
        sk = self._skips
        if sk.get("cooldown", 0):
            q.append({"id": "cooldown", "label": "Re-entry cooldown active",
                      "detail": f"{sk['cooldown']} candidate trades skipped by the "
                               f"{self.s.reentry_cooldown_min}min cooldown"})
        if sk.get("width", 0):
            q.append({"id": "width", "label": "Width gate filtering trades",
                      "detail": f"{sk['width']} trades skipped — stop distance below "
                               f"{self.s.min_risk_cost_mult}x round-trip cost"})
        if excursions.get("avg_capture", 1.0) < 0.3 and excursions.get("trades", 0) > 0:
            q.append({"id": "capture", "label": "Low MFE capture",
                      "detail": f"Avg capture {excursions['avg_capture']:.2f} — the book keeps "
                               f"little of its favourable moves"})
        learning = [s for s in strategies if s["state"] == "learning"]
        if learning:
            q.append({"id": "learning", "label": f"{len(learning)} strategy(s) still learning",
                      "detail": "; ".join(f"{s['name']}: {s['reason']}" for s in learning[:4])})
        if self._regime_confidence > 0.3:
            q.append({"id": "regime", "label": f"Regime: {self._regime}",
                      "detail": f"confidence {self._regime_confidence:.2f} — "
                               "verify strategies are aligned to this regime"})
        reasons = self.store.exit_reason_counts()
        reason_total = sum(reasons.values())
        if reason_total >= self.s.min_sample_size:
            stop_share = reasons.get("stop", 0) / reason_total
            if stop_share > 0.55:
                q.append({"id": "stops", "label": "Exits are stop-dominated",
                          "detail": f"{stop_share:.0%} of {reason_total} exits hit the stop "
                                   f"(targets {reasons.get('target', 0)}, trail {reasons.get('trail', 0)}) "
                                   "— widen the ATR stop or bring targets closer"})
        if costs.get("total_cost", 0) > abs(costs.get("net_pnl", 0)) and costs.get("trades", 0) > 0:
            q.append({"id": "costs", "label": "Costs exceed realized PnL",
                      "detail": f"total cost ${costs['total_cost']:.0f} vs net ${costs['net_pnl']:.0f}"})
        unsettled = [p for p in self.broker.positions.values() if p.state == UNKNOWN]
        if unsettled:
            q.append({"id": "unsettled", "label": f"{len(unsettled)} unsettled order(s)",
                      "detail": "; ".join(f"{p.symbol} {p.client_id}" for p in unsettled[:4]) +
                       " — the exchange did not confirm the last transition; reconcile before it is "
                       "retried or ignored"})
        benched = [s for s in strategies if s.get("benched")]
        if benched:
            q.append({"id": "bench", "label": f"{len(benched)} strategy(s) benched by null prior",
                      "detail": "; ".join(s["name"] for s in benched) +
                       " — backtest expectancy reliably worse than random coin-flip entries "
                       "with the same exits (see Backtest tab → sweep)"})
        conflicts = getattr(self.broker, "conflicts", None) or {}
        if conflicts:
            q.append({"id": "conflict", "label": f"{len(conflicts)} reconciliation conflict(s)",
                      "detail": "; ".join(f"{sym}: {why}" for sym, why in sorted(conflicts.items())[:4]) +
                       " — the exchange book contradicts the journal; new exposure on those symbols "
                       "is blocked until the account is reconciled by hand"})
        preflight = self.live_preflight()
        if preflight.get("applicable") and not preflight.get("ready"):
            q.append({"id": "preflight", "label": "LIVE preflight is blocking entries",
                      "detail": "; ".join(preflight["reasons"][:5])})
        return q

    def health(self) -> dict:
        """Single operational health payload for the dashboard and any external
        supervisor. Exposes real state (not a synthetic status)."""
        now = datetime.now(timezone.utc)
        db = self.store.db_health()
        equity = self.broker.equity + self._unrealized()
        base = self.s.starting_equity if not self.s.live_trading else (
            self._peak_equity or equity)
        breached, breach_reason = drawdown_breach(equity, self._peak_equity, base, self.s)
        pending = sum(1 for p in self.broker.positions.values()
                      if not is_live(p.state) and p.state != REJECTED)
        unknown = sum(1 for p in self.broker.positions.values() if p.state == UNKNOWN)
        unknown_detail = [
            {"symbol": p.symbol, "client_id": p.client_id, "state": p.state,
             "reason": p.reason, "lifecycle": self._lifecycle_trail(p.client_id)}
            for p in sorted(self.broker.positions.values(), key=lambda x: x.symbol)
            if p.state == UNKNOWN
        ]
        conflicts = getattr(self.broker, "conflicts", {}) or {}
        external = [
            {"symbol": lp.get("symbol"), "side": lp.get("side"), "size": lp.get("size"),
             "entry_price": lp.get("entry_price"),
             "unrealised_pnl": lp.get("unrealised_pnl")}
            for lp in getattr(self.broker, "external", []) or []
        ]
        data_age = (now - self.last_pass_at).total_seconds() if self.last_pass_at else None
        return {
            "venue": "LIVE" if self.s.live_trading else "PAPER",
            "trading": self.trading_enabled,
            "live_trading": bool(self.s.live_trading),
            "ok": bool(db["ok"]) and not breached,
            "db": db,
            "feed": self.feed.summary(),
            "delta": self.desk.summary(),
            "universe": len(self.market.symbols()),
            "learning_epoch": self.store.learning_epoch(),
            "learning_sample": self.store.learning_sample(),
            "last_pass_at": self.last_pass_at.isoformat() if self.last_pass_at else None,
            "data_age_seconds": data_age,
            "last_reconcile_at": self._reconcile_status.get("at"),
            "reconcile_ok": self._reconcile_status.get("ok"),
            "broker_last_error": getattr(self.broker, "last_error", None),
            "open_positions": sum(1 for p in self.broker.positions.values() if is_live(p.state)),
            "pending_orders": pending,
            "unknown_orders": unknown,
            "unknown_detail": unknown_detail,
            "reconcile_conflicts": conflicts,
            "external_positions": external,
            "live_preflight": self.live_preflight(),
            "equity": round(self.broker.equity, 2),
            "total_equity": round(equity, 2),
            "peak_equity": round(self._peak_equity, 2),
            "drawdown_headroom": round(equity - self._peak_equity *
                                       (1.0 - self.s.max_drawdown_from_peak_pct), 2),
            "catastrophic_breach": breached,
            "catastrophic_reason": breach_reason,
        }

    def maker_evidence(self, max_snapshots: int = 2000) -> dict:
        """Measured maker-fill / adverse-selection evidence from the top-of-book
        archive plus candles. Descriptive, bounded, no fabricated precision."""
        snaps = self.store.book_snapshots(limit=max_snapshots)
        if not snaps:
            return {"ok": False, "error": "no book archive yet", "symbols": {}}
        by_sym: dict[str, list[dict]] = {}
        for s in snaps:
            if (s.get("best_bid") or 0) > 0 and (s.get("best_ask") or 0) > 0:
                by_sym.setdefault(s["symbol"], []).append(s)
        if not by_sym:
            return {"ok": False, "error": "no valid quotes archived", "symbols": {}}
        def _epoch(iso: str) -> float:
            try:
                return datetime.fromisoformat(iso).timestamp()
            except (TypeError, ValueError):
                return 0.0
        times = [_epoch(s["at"]) for group in by_sym.values() for s in group]
        start = int(min(times)) - 60
        end = int(datetime.now(timezone.utc).timestamp()) + 60
        try:
            bars_by_sym = self.market.candles_since(list(by_sym), self.s.exit_resolution, start, end)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"candles unavailable: {exc}", "symbols": {}}

        out: dict[str, dict] = {}
        agg_buy = agg_sell = 0
        agg_n = 0
        adverse_vals: list[float] = []
        for sym, group in by_sym.items():
            bars = bars_by_sym.get(sym) or []
            if not bars:
                continue
            times_b = [float(b.get("time", 0)) for b in bars]
            buy_fill = sell_fill = n = 0
            for s in group[:400]:
                t = _epoch(s["at"])
                if t <= 0:
                    continue
                j = bisect.bisect_right(times_b, t)
                if j >= len(bars):
                    continue
                # look ahead up to 3 bars (exit resolution)
                window = bars[j:j + 3]
                bid, ask = s["best_bid"], s["best_ask"]
                n += 1
                lows = [float(b["low"]) for b in window]
                highs = [float(b["high"]) for b in window]
                if lows and min(lows) <= bid:
                    buy_fill += 1
                    adverse_vals.append((bid - min(lows)) / bid * 10_000.0)
                if highs and max(highs) >= ask:
                    sell_fill += 1
                    adverse_vals.append((max(highs) - ask) / ask * 10_000.0)
            if n:
                out[sym] = {
                    "snapshots": n,
                    "buy_fill_prob": round(buy_fill / n, 3),
                    "sell_fill_prob": round(sell_fill / n, 3),
                }
                agg_buy += buy_fill
                agg_sell += sell_fill
                agg_n += n
        adverse_bps = round(sum(adverse_vals) / len(adverse_vals), 2) if adverse_vals else 0.0
        return {
            "ok": True,
            "resolution": self.s.exit_resolution,
            "snapshots": agg_n,
            "buy_fill_prob": round(agg_buy / agg_n, 3) if agg_n else 0.0,
            "sell_fill_prob": round(agg_sell / agg_n, 3) if agg_n else 0.0,
            "adverse_selection_bps": adverse_bps,
            "symbols": out,
            "note": "Measured from archived quotes + candles; descriptive only. "
                    "Paper maker fills use the configured conservative prior.",
        }

    def snapshot(self) -> dict:
        strategies = self.strategy_view()

        positions = []
        pending = []
        unrealized_total = 0.0
        for sym, p in self.broker.positions.items():
            ticker = self._last_tickers.get(sym)
            mark = self._mid(ticker, p.entry_price)
            direction = 1.0 if p.side == "long" else -1.0
            upl = (mark - p.entry_price) * direction * p.qty * p.contract_value if is_live(p.state) else 0.0
            unrealized_total += upl
            row = {
                "symbol": sym, "strategy": p.strategy, "side": p.side, "qty": p.qty,
                "entry": round(p.entry_price, 4), "mark": round(mark, 4),
                "stop": round(p.stop_price, 4), "target": round(p.target_price, 4),
                "notional": round(p.notional, 2), "upl": round(upl, 2),
                "reason": p.reason, "opened_at": p.opened_at,
                "state": p.state, "venue": p.venue, "client_id": p.client_id,
                "kind": p.kind, "execution_model": p.execution_model,
                "learning_eligible": p.learning_eligible,
                "exchange_order_id": p.exchange_order_id,
                "lifecycle": [] if is_live(p.state) else self._lifecycle_trail(p.client_id),
            }
            (positions if is_live(p.state) else pending).append(row)
        positions.sort(key=lambda x: x["upl"])
        pending.sort(key=lambda x: x["opened_at"])

        costs = self.store.cost_summary()
        excursions = self.store.excursion_summary()
        gross_exposure = self.broker.total_notional()
        trades = self.store.list_trades(200)
        total_trades = sum(st["trades"] for st in strategies)
        total_wins = sum(st["wins"] for st in strategies)

        return {
            "trading": self.trading_enabled,
            "venue": "LIVE" if self.s.live_trading else "PAPER",
            "learning_epoch": self.store.learning_epoch(),
            "execution_model": self.s.fill_mode,
            "maker_fill_prob": self.s.maker_fill_prob,
            "maker_adverse_selection_bps": self.s.maker_adverse_selection_bps,
            "exploration_live_enabled": self.s.exploration_live_enabled,
            "one_position_per_symbol": True,
            "funnel": dict(self._funnel),
            "funnel_lifetime": dict(self._funnel_lifetime),
            "rejection_counts": self.store.rejection_counts(),
            "health": self.health(),
            "equity": round(self.broker.equity, 2),
            "realized": round(costs["net_pnl"], 2),
            "unrealized": round(unrealized_total, 2),
            "total_equity": round(self.broker.equity + unrealized_total, 2),
            "open_positions": len(positions),
            "universe": self.market.symbols(),
            "wallet": self.wallet_view(),
            "reconcile": self._reconcile_status,
            "live_positions": self._live_positions,
            "skips": dict(self._skips),
            "reentry_cooldown_min": self.s.reentry_cooldown_min,
            "min_risk_cost_mult": self.s.min_risk_cost_mult,
            "gross_exposure": round(gross_exposure, 2),
            "book_leverage": round(gross_exposure / self.broker.equity, 2) if self.broker.equity else 0.0,
            "max_total_leverage": self.s.max_total_leverage,
            "notional_frac": self.s.notional_frac,
            "peak_equity": round(self._peak_equity, 2),
            "risk_limits": {
                "max_position_notional_frac": self.s.max_position_notional_frac,
                "max_symbol_notional_frac": self.s.max_symbol_notional_frac,
                "max_risk_per_trade_pct": self.s.max_risk_per_trade_pct,
                "max_drawdown_from_peak_pct": self.s.max_drawdown_from_peak_pct,
                "min_equity_frac": self.s.min_equity_frac,
                "max_open_positions": self.s.max_open_positions,
                "max_total_leverage": self.s.max_total_leverage,
            },
            "positions": positions,
            "pending_orders": pending,
            "trades": trades,
            "total_trades": total_trades,
            "total_wins": total_wins,
            "total_win_rate": round(total_wins / total_trades, 3) if total_trades else 0.0,
            "costs": costs,
            "excursions": excursions,
            "pnl_day": self.store.today_summary(self.s.pnl_day_offset_hours),
            "strategies": strategies,
            "regime": self._regime,
            "regime_confidence": round(self._regime_confidence, 3),
            "regime_stats": {f"{k[0]}||{k[1]}": v for k, v in self._regime_stats.items()},
            "questions": self._questions(costs, excursions, strategies),
            "last_pass_at": self.last_pass_at.isoformat() if self.last_pass_at else None,
            "delta": self.desk.summary(),
            "feed": self.feed.summary(),
        }
