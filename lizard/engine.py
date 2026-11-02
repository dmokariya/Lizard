from __future__ import annotations

import bisect
import dataclasses
import json
import logging
import math
import random
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone

from . import backup, funnel, hypotheses, research
from . import stats as lab_stats
from .backtest import run_backtest, run_walk_forward
from .config import ROOT, Settings, settings_fingerprint
from .delta_client import DeltaClient
from .delta_desk import DeltaDesk
from .execution import MODEL_VERSION, RES_SECONDS, complete_bars, covers, geometry, round_trip_cost
from .exits import excursions, scan_exit
from .feed import DeltaFeed
from .learning import apply_backtest_prior, plan, timeframe_multipliers, tuned_exits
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
from .live import LiveBroker
from .market import Market, settlement_rate_sum
from .paper import PaperBroker, Position
from .reconcile import parse_positions, total_balance
from .regime import detect_market as detect_market_regime
from .risk import drawdown_breach, drawdown_pause, pretrade_check
from .store import Store
from .strategies import STRATEGIES, BaseStrategy

log = logging.getLogger(__name__)


# Non-terminal states loaded from the durable journal on restart. INTENT is
# always rolled back in paper (the adapter was never called); in live it is
# kept until the exchange confirms whether the order exists.
_RECOVERABLE = (INTENT, SUBMITTED, ACKNOWLEDGED, FILLED, OPEN, EXIT_SUBMITTED, UNKNOWN)


# Pre-registered forward run: the pass/fail rule is written down *before* the
# run starts so a result cannot be rationalized after the fact.
DEFAULT_RUN_CRITERIA = {
    "days": 10,
    "min_trades": 50,
    "min_net_pnl": 0.0,
    "min_gross_cost_ratio": 1.2,
    "max_drawdown_pct": 0.10,
    "min_validating_strategies": 1,
}


class Engine:
    def __init__(self, settings: Settings, recover: bool = True,
                 read_only_store: bool = False) -> None:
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
        self.execution_model = "exchange" if settings.live_trading else f"{settings.fill_mode}_sim"
        self.store = Store(settings.db_path, execution_model=self.execution_model,
                           day_offset_hours=settings.pnl_day_offset_hours,
                           read_only=read_only_store)
        drift = self.store.model_drift()
        if drift:
            log.warning(
                "evidence model changed since the learning run started: learning "
                "accumulated under %s but the live model is %s — learning restarts "
                "from zero. Restore the original FILL_MODE or reset learning.",
                drift, self.execution_model)
        if not self.store.read_only:
            hypotheses.seed(self.store)
        self.broker: PaperBroker | LiveBroker = self._make_broker(settings)
        self.last_pass_at: datetime | None = None
        self.trading_enabled = self._load_trading_enabled()
        self._derisked = False
        self._reset_pending = False
        # Operator actions are queued by the HTTP thread and applied only on the
        # engine thread between passes, so a request never mutates broker/store
        # state concurrently with a scan.
        self._actions: list[dict] = []
        self._action_log: dict[int, dict] = {}
        self._action_seq = 0
        self._pending_reset_action: dict | None = None
        self._last_tickers: dict[str, dict] = {}
        self._spread_by_sym: dict[str, float] = {}
        self._quote_at: dict[str, datetime] = {}
        self._exit_status: dict = {"at": None, "errors": {}}
        self._cooldown_until: dict[tuple[str, str], datetime] = self._load_cooldowns()
        self._skips: dict[str, int] = {"cooldown": 0, "width": 0, "risk": 0}
        self._regime: str = "neutral"
        self._regime_confidence: float = 0.0
        self._regime_stats: dict[tuple[str, str], dict] = {}
        self._aggregate_stats: dict[str, dict] = {}
        self._timeframe_stats: dict[tuple[str, str], dict] = {}
        self._tf_weights: dict[tuple[str, str], float] = {}
        self._tuning: dict[object, dict] = {}
        # When the cost-aware edge gate refuses a strategy, remember when, so it
        # can re-probe at the exploration weight after a cooldown instead of being
        # benched forever (the gate's own input can only refresh if it trades).
        self._edge_bench_at: dict[str, datetime] = {}
        self._live_positions: list[dict] = []
        self._reconcile_status: dict = {"enabled": False, "ok": False, "at": None,
                                        "balance": None, "positions": 0,
                                        "paper_balance": None, "drift": None, "error": None}
        self._protection_status: dict = {"enabled": False, "at": None,
                                         "trigger_method": None, "positions": {}}
        self._heartbeat_status: dict = {"enabled": False, "armed": False,
                                        "id": None, "pending_symbols": [],
                                        "ttl_ms": None, "last_ack": None,
                                        "error": None, "at": None}
        self._heartbeat_armed: bool = False
        self._heartbeat_symbols: list[str] = []
        self._heartbeat_last_ack: str | None = None
        self._backtest_latest: dict | None = self.store.backtest_latest()
        self._backtest_running: bool = False
        self._backtest_error: str | None = None
        self._lab_running: bool = False
        self._lab_error: str | None = None
        self._backtest_epoch: str | None = None
        self._wfo_latest: dict | None = self._load_wfo_latest()
        self._wfo_running: bool = False
        self._wfo_error: str | None = None
        self._last_book_archive: float = 0.0
        self._maker_view: dict | None = None
        self._maker_view_at: float = 0.0
        self._maker_view_running: bool = False
        self._peak_equity: float = 0.0
        self._funnel: dict[str, int] = funnel.empty()
        self._funnel_lifetime: dict[str, int] = self._load_funnel_lifetime()
        # Dislocation research: per-symbol decision-time features, a bounded
        # per-pass candidate buffer, forward-outcome resolution and the durable
        # evidence state per strategy.
        self._features: dict[str, dict] = {}
        self._pass_candidates: list[dict] = []
        self._last_candidate: dict[tuple[str, str, str], datetime] = {}
        self._last_edge_resolve: float = 0.0
        self._last_edge_recompute: float = 0.0
        # Monotonic clock, so a fresh process must not wait for the machine's
        # uptime to pass the retry window before its first backup.
        self._last_backup_attempt: float = float("-inf")
        self._edge_dirty: bool = True
        self._edge_states: dict[str, dict] = self.store.edge_states(self.execution_model)
        self._edge_view: dict = {"enabled": False, "strategies": [], "conditional": [],
                                 "family_lift": [], "summary": {}}
        if recover:
            self.recover_state()
        self._peak_equity = self._load_peak_equity()

    def _load_funnel_lifetime(self) -> dict[str, int]:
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
                strategy=str(name or getattr(sig, "strategy", "")),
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
        wallet = self.store.wallet_summary(settings.starting_equity, self.execution_model)
        return PaperBroker(settings, starting_equity=wallet["balance"],
                           realized=wallet["realized_pnl"])

    def _peak_key(self) -> str:
        # v2: the wallet now spans every paper simulation model, so the old
        # single-model peak is not comparable. Starting from current equity
        # avoids a spurious catastrophic halt on the first restart after the
        # accounting migration.
        return f"peak_equity:{self.broker.venue}:account_v2"

    def _load_peak_equity(self) -> float:
        raw = self.store.get_meta(self._peak_key())
        if raw is None and self.store.get_meta(f"peak_equity:{self.broker.venue}") is not None:
            log.warning("peak equity baseline re-based for account-wide wallet accounting")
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
            timeframe=row.get("timeframe"),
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
            original_qty=row.get("original_qty") or 0,
            requested_qty=row.get("requested_qty") or 0,
            filled_qty=row.get("filled_qty") or 0,
            entry_pending=bool(row.get("entry_pending") or 0),
            original_notional=row.get("original_notional") or 0,
            partial_exit_value=row.get("partial_exit_value") or 0,
            funding_cost=row.get("funding_cost") or 0,
            funding_source=str(row.get("funding_source") or "estimate"),
            timestamp_source=str(row.get("timestamp_source") or "observation"),
            best_price=row.get("best_price"),
            worst_price=row.get("worst_price"),
            mfe=row.get("mfe") or 0,
            mae=row.get("mae") or 0,
            last_exit_scan_ts=row.get("last_exit_scan_ts") or 0,
            trail_trigger_r=row.get("trail_trigger_r"),
            trail_distance_r=row.get("trail_distance_r"),
            stop_order_id=row.get("stop_order_id"),
            stop_client_id=row.get("stop_client_id"),
            stop_order_price=row.get("stop_order_price") or 0,
            stop_protected_qty=row.get("stop_protected_qty") or 0,
            stop_error=row.get("stop_error"),
        )

    def _row_belongs_to_current_model(self, row: dict) -> bool:
        """True when a journal row is ours to recover. A paper row with a legacy
        NULL model is adopted into the current SIM model (it is local state and
        never touched the exchange); a live row must match venue+model exactly,
        because guessing ownership of real exchange exposure is unsafe."""
        if row["venue"] != self.broker.venue:
            return False
        if self.s.live_trading:
            return row["execution_model"] == self.execution_model
        return row["execution_model"] in (None, "paper", self.execution_model)

    def recover_state(self) -> None:
        """Rebuild in-flight positions from the durable journal so a restart,
        crash or reconnect neither loses nor recreates a trade. In live mode the
        next pass reconciles against Delta, which remains the source of truth;
        in paper mode this persisted state *is* the source of truth."""
        if not self.s.live_trading:
            # A paper INTENT was never submitted to an exchange, so it is always
            # safe to roll back regardless of which SIM model wrote it.
            for row in self.store.load_positions((INTENT,)):
                if row["venue"] != "paper":
                    continue
                self.store.log_event(row["client_id"], REJECTED, "rolled back unsubmitted intent")
                self.store.delete_position(row["client_id"])
        recovered = [r for r in self.store.load_positions(_RECOVERABLE)
                     if self._row_belongs_to_current_model(r)]
        recovered_fees = 0.0
        for row in recovered:
            pos = self._row_to_position(row)
            existing = self.broker.positions.get(pos.symbol)
            if existing is not None:
                # Re-recovery of the same durable identity is idempotent. A
                # different owner for the same symbol is a journal conflict:
                # keep the first, park the duplicate as UNKNOWN for the
                # operator instead of bricking startup.
                if existing.client_id == pos.client_id:
                    continue
                log.error("duplicate durable ownership for %s: keeping %s, "
                          "parking %s as UNKNOWN", pos.symbol, existing.client_id, pos.client_id)
                self.store.log_event(pos.client_id, UNKNOWN,
                                     f"duplicate journal owner for {pos.symbol}")
                row["state"] = UNKNOWN
                self.store.save_position(self._row_to_position({**row, "state": UNKNOWN}))
                continue
            self.broker.positions[pos.symbol] = pos
            recovered_fees += pos.entry_fee or 0.0
        if not self.broker.positions:
            return
        if not self.s.live_trading:
            # Entry fees were deducted from equity when the positions opened and
            # are not in realized PnL, so restore that deduction — only for the
            # rows actually (re)loaded this call, so a second recovery in the
            # same process cannot deduct them again.
            self.broker.equity -= recovered_fees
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

    def _load_wfo_latest(self) -> dict | None:
        raw = self.store.get_meta("walk_forward_latest")
        if not raw:
            return None
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return None

    def walk_forward_latest(self) -> dict | None:
        """Standalone walk-forward result, falling back to the one embedded in
        the latest full backtest so the dashboard always has something to show."""
        if self._wfo_latest:
            return self._wfo_latest
        bt = self._backtest_latest or {}
        return bt.get("walk_forward")

    def _measured_spread_by_sym(self) -> dict[str, float]:
        """Per-symbol quoted spread (bps) from the book archive, so the replay
        charges the market's real spread instead of the configured fallback."""
        try:
            stats = self.store.book_spread_stats()
        except Exception:  # noqa: BLE001
            return {}
        return {s: v["spread_bps"] for s, v in (stats.get("symbols") or {}).items()
                if v.get("spread_bps")}

    def _backtest_bars(self, symbols: list[str]):
        """History for the replay: one resolution, or every configured timeframe
        for a multi-timeframe replay that matches the live decision path.
        Returns `(bars_by_sym, bars_by_tf | None)`."""
        tfs = self.s.backtest_timeframes
        if not tfs:
            bars = self.market.history_candles(symbols, self.s.backtest_resolution, self.s.backtest_days)
            return bars, None
        bars_by_tf = {tf: self.market.history_candles(symbols, tf, self.s.backtest_days) for tf in tfs}
        return bars_by_tf.get(tfs[0], {}), bars_by_tf

    def run_walk_forward(self) -> dict:
        """Real-data multi-fold walk-forward on its own (no maker/taker replay);
        blocks while it runs and persists the result for the dashboard."""
        if self._wfo_running:
            return {"ok": False, "error": "walk-forward already running"}
        self._wfo_running = True
        self._wfo_error = None
        epoch = self.store.learning_epoch()
        try:
            symbols = self.market.symbols()
            if not symbols:
                return {"ok": False, "error": "empty universe"}
            specs = self.market.product_specs()
            bars, bars_by_tf = self._backtest_bars(symbols)
            funding = self.market.funding_history_deep(symbols, self.s.backtest_days)
            wfo = run_walk_forward(self.s, symbols, bars, specs, funding_by_sym=funding,
                                   folds=self.s.wfo_folds, fill_mode="taker",
                                   null_seeds=self.s.wfo_null_seeds,
                                   timeframes=self.s.backtest_timeframes or None,
                                   bars_by_tf=bars_by_tf,
                                   spread_bps_by_sym=self._measured_spread_by_sym() or None)
            if self.store.learning_epoch() != epoch:
                log.warning("walk-forward discarded: learning epoch changed mid-run")
                return {"ok": False, "error": "learning epoch changed mid-run"}
            self._wfo_latest = wfo
            try:
                self.store.set_meta("walk_forward_latest", json.dumps(wfo))
            except Exception as exc:  # noqa: BLE001
                log.debug("walk-forward persist failed: %s", exc)
            log.info("walk-forward complete: %d symbols, %d folds", len(symbols), self.s.wfo_folds)
            return {"ok": True, "walk_forward": wfo}
        except Exception as exc:  # noqa: BLE001
            self._wfo_error = str(exc)
            log.warning("walk-forward failed: %s", exc)
            return {"ok": False, "error": str(exc)}
        finally:
            self._wfo_running = False

    def lab_latest(self) -> dict | None:
        raw = self.store.get_meta("lab_latest")
        try:
            return json.loads(raw) if raw else None
        except (TypeError, ValueError):
            return None

    def run_lab(self, days: int = 45, timeframes: tuple[str, ...] = ("15m", "1h"),
                top: int = 12, null_seeds: int = 3, measured_maker: bool = True,
                min_dsr: float = 0.95) -> dict:
        """Run the edge lab over cached history and record the verdicts. Blocks;
        the dashboard triggers it on a background thread."""
        if self._lab_running:
            return {"ok": False, "error": "lab already running"}
        self._lab_running = True
        self._lab_error = None
        epoch = self.store.learning_epoch()
        try:
            from . import lab as lab_mod
            from .history import load as load_history
            self.market.refresh_universe()
            symbols = self.market.symbols()[:top]
            specs = self.market.product_specs()
            tfs = tuple(timeframes) if timeframes else tuple(self.s.timeframes)
            maker_settings = None
            calibration = None
            if measured_maker:
                calibration = self.maker_calibration()
                if calibration.get("ok"):
                    maker_settings = dataclasses.replace(
                        self.s, maker_fill_prob=calibration["fill_prob"],
                        maker_adverse_selection_bps=calibration["adverse_selection_bps"])
            data = load_history(self.market, symbols, tfs, days, cache_dir=".lab_cache")
            report = lab_mod.evaluate(
                self.s, symbols, data["bars_by_sym"], specs, funding=data["funding"],
                bars_by_tf=data["bars_by_tf"], timeframes=tfs, null_seeds=null_seeds,
                min_dsr=min_dsr, maker_settings=maker_settings)
            if calibration is not None:
                report["maker_calibration"] = calibration
            if self.store.learning_epoch() != epoch:
                log.warning("edge lab discarded: learning epoch changed mid-run")
                return {"ok": False, "error": "learning epoch changed mid-run"}
            report.update(at=datetime.now(timezone.utc).isoformat(), days=days,
                          timeframes=list(tfs), symbols=len(symbols))
            hypotheses.seed(self.store)
            lab_mod.record(self.store, report)
            self.store.set_meta("lab_latest", json.dumps(report))
            log.info("edge lab complete: %d symbols, %dd, %s", len(symbols), days, tfs)
            return {"ok": True, "lab": report}
        except Exception as exc:  # noqa: BLE001
            self._lab_error = str(exc)
            log.warning("edge lab failed: %s", exc)
            return {"ok": False, "error": str(exc)}
        finally:
            self._lab_running = False

    def run_backtest(self) -> dict:
        """Walk-forward replay over `backtest_days` of history; blocks while it runs."""
        if self._backtest_running:
            return {"ok": False, "error": "backtest already running"}
        self._backtest_running = True
        self._backtest_error = None
        self._backtest_epoch = self.store.learning_epoch()
        try:
            symbols = self.market.symbols()
            if not symbols:
                return {"ok": False, "error": "empty universe"}
            specs = self.market.product_specs()
            bars, bars_by_tf = self._backtest_bars(symbols)
            funding_by_sym = self.market.funding_history_deep(symbols, self.s.backtest_days)
            bt_tfs = self.s.backtest_timeframes or None
            spread = self._measured_spread_by_sym() or None
            # The maker book is theoretical (fill probability is a prior, not a
            # certainty); always produce the conservative taker book beside it.
            tuning = dict(self._tuning)
            result = run_backtest(self.s, symbols, bars, specs, funding_by_sym=funding_by_sym,
                                  fill_mode="maker", timeframes=bt_tfs, bars_by_tf=bars_by_tf,
                                  spread_bps_by_sym=spread, tuning=tuning)
            taker = run_backtest(self.s, symbols, bars, specs, funding_by_sym=funding_by_sym,
                                 fill_mode="taker", timeframes=bt_tfs, bars_by_tf=bars_by_tf,
                                 spread_bps_by_sym=spread, tuning=tuning)
            result["execution_model"] = "maker_sim"
            result["theoretical"] = True
            taker["execution_model"] = "taker_sim"
            taker["theoretical"] = False
            result["settings_fingerprint"] = settings_fingerprint(self.s)
            taker["settings_fingerprint"] = settings_fingerprint(self.s)
            result["taker"] = taker["strategies"]
            result["cost_compare"] = {
                "maker_net": round(sum(s["net_pnl"] for s in result["strategies"].values()), 2),
                "taker_net": round(sum(s["net_pnl"] for s in taker["strategies"].values()), 2),
                "maker_cost": round(sum(s["total_cost"] for s in result["strategies"].values()), 2),
                "taker_cost": round(sum(s["total_cost"] for s in taker["strategies"].values()), 2),
            }
            # Multi-fold walk-forward on the same real bars, with a random-entry
            # null control. Purely evaluative; never changes parameters.
            try:
                result["walk_forward"] = run_walk_forward(
                    self.s, symbols, bars, specs, funding_by_sym=funding_by_sym,
                    folds=self.s.wfo_folds, fill_mode="taker",
                    null_seeds=self.s.wfo_null_seeds, timeframes=bt_tfs, bars_by_tf=bars_by_tf,
                    spread_bps_by_sym=spread, tuning=tuning)
            except Exception as exc:  # noqa: BLE001
                log.warning("walk-forward failed: %s", exc)
            # Only persist evidence that still belongs to the current learning
            # epoch and settings. Saving first and checking after let a run that
            # completed across a reset be reloaded from SQLite on the next start.
            if self.store.learning_epoch() != self._backtest_epoch:
                log.warning("backtest discarded: learning epoch changed mid-run")
                return {"ok": False, "error": "learning epoch changed mid-run"}
            self.store.save_backtest(
                result, {"days": self.s.backtest_days,
                         "resolution": self.s.backtest_resolution,
                         "timeframes": list(self.s.backtest_timeframes),
                         "symbols": len(symbols), "notional": self.s.backtest_notional,
                         "settings_fingerprint": result["settings_fingerprint"]}
            )
            self._backtest_latest = result
            log.info("backtest complete: %d symbols, %d days", len(symbols), self.s.backtest_days)
            return {"ok": True, "backtest": result}
        except Exception as exc:  # noqa: BLE001
            self._backtest_error = str(exc)
            log.warning("backtest failed: %s", exc)
            return {"ok": False, "error": str(exc)}
        finally:
            self._backtest_running = False

    def _allocations(self, regime_stats: dict) -> dict:
        allocs = plan(list(STRATEGIES.keys()), regime_stats, self.s, self._regime)
        allocs = apply_backtest_prior(allocs, self._backtest_latest, self.s)
        # Dislocation-research allocation. It is derived only from an adequate,
        # model-matched forward sample; otherwise the learning plan is left
        # untouched. UNPROVEN/PROMISING/DEGRADED/REJECTED only cut risk. A
        # VALIDATING/EDGE state may lift a still-learning strategy toward its
        # evidence cap (never above the normal maximum of 1.0, and never above
        # the hard risk ceilings applied later at order time).
        if self.s.edge_research_enabled:
            for name, alloc in allocs.items():
                edge = self._edge_states.get(name) or {}
                state = edge.get("state") or "UNPROVEN"
                cap = float(edge.get("multiplier", 1.0) or 1.0)
                base = float(alloc.get("weight", 0.0) or 0.0)
                if not edge.get("data_adequate"):
                    weight = base
                elif state in ("VALIDATING", "EDGE") and alloc.get("state") in ("learning", "active"):
                    weight = min(1.0, max(base, cap))
                    if weight > base:
                        alloc["reason"] += f" · edge {state} lifted {base:.2f}->{weight:.2f}"
                else:
                    weight = min(base, cap)
                alloc["edge_state"] = state
                alloc["edge_cap"] = round(cap, 3)
                alloc["weight"] = round(weight, 3)
                if abs(weight - base) > 1e-9 and not (
                        state in ("VALIDATING", "EDGE") and weight > base):
                    alloc["reason"] += f" · edge {state} cap {cap:.2f}"
        if self.execution_model == "maker_sim":
            for alloc in allocs.values():
                alloc["state"] = "learning"
                alloc["weight"] = min(alloc["weight"], self.s.learning_weight)
                alloc["reason"] += " · theoretical maker evidence cannot promote capital"
        return allocs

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
            self.store.record_book_snapshots(datetime.now(timezone.utc).isoformat(), rows,
                                             limit=self.s.book_snapshot_limit)
        self._last_book_archive = now

    def _durable_key(self, name: str) -> str:
        return f"{name}:{self.execution_model}"

    def _load_trading_enabled(self) -> bool:
        raw = self.store.get_meta(self._durable_key("trading_enabled"))
        return True if raw is None else raw == "1"

    def _save_trading_enabled(self) -> None:
        self.store.set_meta(self._durable_key("trading_enabled"), "1" if self.trading_enabled else "0")

    def _load_cooldowns(self) -> dict[tuple[str, str], datetime]:
        raw = self.store.get_meta(self._durable_key("cooldowns"))
        out: dict[tuple[str, str], datetime] = {}
        if not raw:
            return out
        try:
            now = datetime.now(timezone.utc)
            for key, stamp in json.loads(raw).items():
                name, _, sym = key.partition("||")
                dt = datetime.fromisoformat(stamp)
                if dt > now:
                    out[(name, sym)] = dt
        except (ValueError, TypeError):
            pass
        return out

    def _save_cooldowns(self) -> None:
        data = {f"{n}||{s}": dt.isoformat() for (n, s), dt in self._cooldown_until.items()}
        self.store.set_meta(self._durable_key("cooldowns"), json.dumps(data))

    def set_trading(self, enabled: bool) -> None:
        self.trading_enabled = bool(enabled)
        self._save_trading_enabled()
        log.info("trading %s", "enabled" if self.trading_enabled else "stopped")

    def request_reset(self) -> None:
        self._reset_pending = True

    def queue_action(self, kind: str, **params) -> dict:
        """Enqueue an operator action for the engine thread. Returns the action
        with a `queued` status; it is applied by `drain_actions()` between passes,
        so no HTTP request ever mutates broker/store state mid-scan."""
        self._action_seq += 1
        action = {"id": self._action_seq, "kind": kind, "status": "queued",
                  "at": datetime.now(timezone.utc).isoformat(), "params": params,
                  "result": None, "error": None}
        self._actions.append(action)
        self._action_log[self._action_seq] = action
        for old in sorted(self._action_log)[:-50]:
            self._action_log.pop(old, None)
        return action

    def actions_view(self, limit: int = 25) -> list[dict]:
        return [self._action_log[k] for k in sorted(self._action_log, reverse=True)[:limit]]

    def _apply_action(self, action: dict) -> None:
        kind = action["kind"]
        params = action.get("params") or {}
        try:
            if kind == "start":
                self.set_trading(True)
                result = {"trading": self.trading_enabled}
            elif kind == "stop":
                self.set_trading(False)
                result = {"trading": self.trading_enabled}
            elif kind == "flatten":
                # Resolve anything the exchange already filled (including a
                # stop) before submitting fresh exits, so Flatten cannot race a
                # protective order that triggered since the last pass.
                if self.s.live_trading:
                    try:
                        self._confirm_fills()
                    except Exception as exc:  # noqa: BLE001
                        log.warning("flatten pre-confirm failed (continuing): %s", exc)
                result = self._flatten("operator")
                self.set_trading(False)
                self._manage_heartbeat()
                result["trading"] = self.trading_enabled
                log.warning("FLATTEN & HALT: %s", result)
            elif kind == "reset":
                # The wipe itself happens in drain_actions() after the exposure
                # guard, so the action stays `queued` until it is truly applied
                # or refused there.
                self.request_reset()
                self._pending_reset_action = action
                return
            elif kind == "reset_learning":
                result = self.reset_learning()
            elif kind == "start_run":
                try:
                    days = int(params.get("days") or DEFAULT_RUN_CRITERIA["days"])
                except (TypeError, ValueError):
                    days = int(DEFAULT_RUN_CRITERIA["days"])
                result = self.start_run(days, params.get("criteria"))
            elif kind == "rebase_baseline":
                result = self.rebase_risk_baseline()
            elif kind == "deposit":
                result = self.wallet_deposit(float(params.get("amount") or 0), str(params.get("note") or ""))
            elif kind == "withdraw":
                result = self.wallet_withdraw(float(params.get("amount") or 0), str(params.get("note") or ""))
            else:
                raise ValueError(f"unknown action: {kind}")
            action["status"] = "applied"
            action["result"] = result
        except Exception as exc:  # noqa: BLE001
            action["status"] = "error"
            action["error"] = str(exc)
            log.warning("action %s failed: %s", kind, exc)

    def _has_unmanaged_exposure(self) -> bool:
        """True when a full wipe would abandon real/uncertain exposure.

        This scans the *journal*, not just the current broker: rows written by
        another venue/model are isolated on recovery, so a paper-mode reset must
        still see and protect real exchange ownership.
        """
        for row in self.store.load_positions():
            state = row.get("state") or ""
            if is_terminal(state):
                continue
            if state == UNKNOWN:
                return True
            if row.get("venue") == "live" or (row.get("execution_model") or "") == "exchange":
                return True
        return False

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
        self._wfo_latest = None
        self._pass_candidates = []
        self._tuning = {}
        self._funnel = funnel.empty()
        self._funnel_lifetime = funnel.empty()
        self._skips = {"cooldown": 0, "width": 0, "risk": 0}
        self._last_candidate = {}
        self._edge_states = {}
        self._edge_view = {"enabled": False, "strategies": [], "conditional": [],
                           "family_lift": [], "summary": {}}
        self._edge_dirty = True
        self._edge_bench_at = {}
        self._last_edge_recompute = 0.0
        self._last_edge_resolve = 0.0
        try:
            self.store.set_meta("lab_latest", "")
        except Exception as exc:  # noqa: BLE001
            log.debug("lab cache clear failed: %s", exc)
        log.warning("LEARNING RESET -> epoch %s (preserved: %s)", info["epoch"], before)
        return {"ok": True, **info, "preserved": before}

    def _git_commit(self) -> str:
        try:
            return subprocess.check_output(
                ["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"],
                stderr=subprocess.DEVNULL, text=True, timeout=5).strip()
        except Exception:  # noqa: BLE001
            return ""

    def start_run(self, days: int = 10, criteria: dict | None = None) -> dict:
        """Start a pre-registered forward run: a fresh learning epoch plus a
        durable, immutable record of the exact settings, commit and pass/fail
        rule. The rule is fixed now so the result is judged, not rationalized."""
        try:
            days = max(1, int(days))
        except (TypeError, ValueError):
            days = int(DEFAULT_RUN_CRITERIA["days"])
        criteria = {**DEFAULT_RUN_CRITERIA, **(criteria or {}), "days": days}
        info = self.reset_learning()
        started = datetime.now(timezone.utc).isoformat()
        config = {
            "timeframes": list(self.s.timeframes),
            "fill_mode": self.s.fill_mode,
            "explore_epsilon": self.s.explore_epsilon,
            "max_open_positions": self.s.max_open_positions,
            "max_per_strategy": self.s.max_per_strategy,
            "max_open_per_strategy": self.s.max_open_per_strategy,
            "max_random_positions": self.s.max_random_positions,
            "random_reserve": self.s.random_reserve,
            "notional_frac": self.s.notional_frac,
            "risk_pct": self.s.risk_pct,
            "min_edge_cost_mult": self.s.min_edge_cost_mult,
            "min_risk_cost_mult": self.s.min_risk_cost_mult,
            "max_spread_bps": self.s.max_spread_bps,
            "max_drawdown_pct": self.s.max_drawdown_pct,
            "max_drawdown_from_peak_pct": self.s.max_drawdown_from_peak_pct,
            "bench_strategies": list(self.s.bench_strategies),
            "promotion_basis": self.s.promotion_basis,
        }
        record = {
            "started_at": started,
            "days": days,
            "epoch": info["epoch"],
            "start_equity": round(self.broker.equity, 2),
            "criteria": criteria,
            "commit": self._git_commit(),
            "fingerprint": settings_fingerprint(self.s),
            "execution_model": self.execution_model,
            "config": config,
        }
        for key, value in (
            ("run_started_at", started),
            ("run_days", str(days)),
            ("run_epoch", info["epoch"]),
            ("run_start_equity", str(record["start_equity"])),
            ("run_criteria", json.dumps(criteria, sort_keys=True)),
            ("run_config", json.dumps(record, sort_keys=True, default=str)),
        ):
            self.store.set_meta(key, value)
        log.warning(
            "RUN STARTED %s | %d days | epoch %s | equity $%.2f | commit %s | fp %s",
            started, days, info["epoch"], record["start_equity"], record["commit"],
            record["fingerprint"])
        return {"ok": True, **record}

    def run_view(self, run_unrealized: float = 0.0,
                 account_equity: float | None = None) -> dict:
        """Live scorecard for the pre-registered run: the ledger since the run
        epoch, elapsed/remaining days, drawdown and the frozen pass/fail checks.

        `run_unrealized` is the mark-to-market of positions opened inside the run
        (pre-epoch positions are excluded), so the run's equity and drawdown
        reconcile with its own ledger instead of inheriting legacy position PnL.
        `account_equity` is the actual account total for side-by-side display."""
        started = self.store.get_meta("run_started_at")
        if not started:
            return {"started": False, "learning_epoch": self.store.learning_epoch()}
        try:
            start_dt = datetime.fromisoformat(started)
        except (TypeError, ValueError):
            return {"started": False, "learning_epoch": self.store.learning_epoch()}
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)
        criteria = dict(DEFAULT_RUN_CRITERIA)
        try:
            criteria.update(json.loads(self.store.get_meta("run_criteria") or "{}"))
        except (TypeError, ValueError):
            pass
        try:
            days = max(1, int(self.store.get_meta("run_days") or criteria["days"]))
        except (TypeError, ValueError):
            days = int(criteria["days"])
        try:
            start_equity = float(self.store.get_meta("run_start_equity") or 0.0)
        except (TypeError, ValueError):
            start_equity = 0.0
        epoch = self.store.get_meta("run_epoch") or self.store.learning_epoch() or started
        ledger = self.store.run_ledger(epoch, self.execution_model)
        overall = ledger["overall"]
        now = datetime.now(timezone.utc)
        elapsed = max(0.0, (now - start_dt).total_seconds() / 86400.0)
        equity = start_equity + overall["net_pnl"] + run_unrealized
        drawdown = ((start_equity - equity) / start_equity) if start_equity > 0 else 0.0
        cost = overall["total_cost"]
        ratio = (overall["gross_pnl"] / cost) if cost > 0 else None
        validating = sum(
            1 for st in self._edge_states.values()
            if st.get("state") in ("VALIDATING", "EDGE")
            and (st.get("realized_expectancy") or 0.0) > 0)
        checks = {
            "min_trades": overall["trades"] >= int(criteria["min_trades"]),
            "positive_net": overall["net_pnl"] > float(criteria["min_net_pnl"]),
            "gross_covers_cost": (ratio is not None
                                  and ratio >= float(criteria["min_gross_cost_ratio"])),
            "within_drawdown": drawdown <= float(criteria["max_drawdown_pct"]),
            "validating_strategy": validating >= int(criteria["min_validating_strategies"]),
        }
        try:
            record = json.loads(self.store.get_meta("run_config") or "{}")
        except (TypeError, ValueError):
            record = {}
        return {
            "started": True,
            "started_at": started,
            "epoch": epoch,
            "days": days,
            "elapsed_days": round(elapsed, 2),
            "remaining_days": round(max(0.0, days - elapsed), 2),
            "complete": elapsed >= days,
            "start_equity": round(start_equity, 2),
            "equity": round(equity, 2),
            "account_equity": round(self.broker.equity if account_equity is None
                                    else account_equity, 2),
            "run_unrealized": round(run_unrealized, 2),
            "drawdown_pct": round(drawdown, 4),
            "gross_cost_ratio": None if ratio is None else round(ratio, 3),
            "overall": overall,
            "by_strategy": ledger["by_strategy"],
            "by_timeframe": ledger["by_timeframe"],
            "criteria": criteria,
            "checks": checks,
            "passed": all(checks.values()),
            "config": record,
        }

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
        if not math.isfinite(amount) or amount <= 0:
            return {"ok": False, "error": "amount must be a positive finite number"}
        tx = self.store.wallet_deposit(amount, note)
        self.broker.deposit(amount)
        log.info("WALLET deposit %.2f (%s)", amount, note or "-")
        return {"ok": True, "transaction": tx, "balance": round(self.broker.equity, 2)}

    def wallet_withdraw(self, amount: float, note: str = "") -> dict:
        if self.s.live_trading:
            return {"ok": False, "error": "wallet is on Delta in live mode; withdraw there"}
        if not math.isfinite(amount) or amount <= 0:
            return {"ok": False, "error": "amount must be a positive finite number"}
        # Open exposure still needs margin: do not let the operator withdraw the
        # cash that backs the current book.
        required = self.broker.total_notional() / max(self.s.max_total_leverage, 1e-9)
        available = max(0.0, self.broker.equity - required)
        if amount > available:
            return {"ok": False, "error": "insufficient free balance (open positions reserve margin)",
                    "balance": round(self.broker.equity, 2),
                    "free": round(available, 2), "reserved": round(required, 2)}
        tx = self.store.wallet_withdraw(amount, note)
        self.broker.withdraw(amount)
        log.info("WALLET withdraw %.2f (%s)", amount, note or "-")
        return {"ok": True, "transaction": tx, "balance": round(self.broker.equity, 2)}

    def wallet_view(self) -> dict:
        summary = self.store.wallet_summary(self.s.starting_equity, self.execution_model)
        return {
            "starting_equity": self.s.starting_equity,
            "balance": round(self.broker.equity, 2),
            "total_equity": round(self.broker.equity + self._unrealized(), 2),
            "deposits": round(summary["deposits"], 2),
            "withdrawals": round(summary["withdrawals"], 2),
            "net_deposits": round(summary["net_deposits"], 2),
            "realized_pnl": round(summary["realized_pnl"], 2),
            "realized_pnl_model": round(summary["realized_pnl_model"], 2),
            "evidence_model": self.execution_model,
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
        # Apply queued operator actions first, in order, on the engine thread.
        queued, self._actions = self._actions, []
        for action in queued:
            self._apply_action(action)
        if self._reset_pending:
            self._reset_pending = False
            reset_action = self._pending_reset_action
            self._pending_reset_action = None
            if self._has_unmanaged_exposure():
                if reset_action is not None:
                    reset_action["status"] = "error"
                    reset_action["error"] = "refused: live/uncertain exposure exists"
                log.error("refusing full reset: live/uncertain exposure exists — "
                          "close or reconcile owned positions first")
                return
            self.store.reset()
            self.broker = self._make_broker(self.s)
            self._peak_equity = self.broker.equity
            self.market._universe = []
            self.market._universe_at = None
            self._edge_states = {}
            self._edge_view = {"enabled": False, "strategies": [], "conditional": [],
                               "family_lift": [], "summary": {}}
            self._edge_dirty = True
            self._last_edge_recompute = 0.0
            # Derived in-memory state must not survive the wipe: otherwise the
            # lifetime funnel, cooldowns, dedupe windows and cached backtest are
            # re-merged/persisted and resurrect pre-reset activity.
            self._funnel = funnel.empty()
            self._funnel_lifetime = funnel.empty()
            self._skips = {"cooldown": 0, "width": 0, "risk": 0}
            self._cooldown_until = {}
            self._last_candidate = {}
            self._tuning = {}
            self._backtest_latest = None
            self._wfo_latest = None
            if reset_action is not None:
                reset_action["status"] = "applied"
                reset_action["result"] = {"reset": True}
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
        fn = getattr(cls, "regime_allows", None)
        if fn is not None:
            return bool(fn(self._regime))
        regimes = getattr(cls, "regimes", ())
        return not regimes or self._regime == "neutral" or self._regime in regimes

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
        return dist / ref >= self.s.min_risk_cost_mult * self._round_trip_cost_frac(ticker, ref)

    def _evaluate(self, cls, name: str, sym: str, bars_by_tf: dict, ticker: dict | None,
                  funding: dict[str, list[float]] | None = None,
                  count: bool = True, apply_cost: bool = True,
                  prefer_unthrottled: bool = False) -> tuple[object | None, str]:
        """Generate a signal and say exactly why not, for the funnel. Returns
        (signal|None, reason) where reason is '' on success or one of the
        funnel rejection keys.

        With `apply_cost`, a signal whose stop is too tight to clear round-trip
        cost is skipped and the next timeframe is tried; if every timeframe is
        too tight the first is returned so `_open` records the cost rejection.

        With `prefer_unthrottled`, a timeframe whose own settled evidence has
        throttled it (see `timeframe_multipliers`) is skipped so a healthier bar
        size can supply the signal; if none does, the first signal is returned so
        the strategy still samples at the reduced weight."""
        if count:
            self._bump("strategy_evaluations")
        if not self._regime_allows(cls):
            return None, "regime_rejected"
        context = self._context(cls, sym, ticker, funding or {})
        first = None
        for tf in self.s.timeframes:
            bars = bars_by_tf.get(tf, {}).get(sym)
            if not bars:
                continue
            tuned = self._tuned_settings(name, tf)
            try:
                signals = cls().generate(sym, bars, tuned, context=context)
            except Exception as exc:  # noqa: BLE001
                log.debug("%s %s generate failed: %s", name, sym, exc)
                if count:
                    self._bump("evaluation_error")
                continue
            if not signals:
                continue
            if count:
                self._bump("signals")
            sig = signals[0]
            sig.timeframe = tf
            if first is None:
                first = sig
            if prefer_unthrottled and self._tf_weights.get((name, tf), 1.0) < 1.0:
                continue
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

    def _round_trip_cost_frac(self, ticker=None, ref=0.0) -> float:
        """Round-trip execution cost (fees + slippage + spread) as a price fraction."""
        return round_trip_cost(self.s, ref, ticker)

    # ---- dislocation research / contextual edge dataset ----

    def _feature_from_bars(self, bars: list[dict], s: Settings) -> dict:
        import numpy as np

        from . import indicators as ind

        out: dict = {"trend_sign": None, "atr_pct": None, "vol_dir": None, "sweep_state": None}
        if not bars:
            return out
        high = np.array([float(b["high"]) for b in bars], dtype=float)
        low = np.array([float(b["low"]) for b in bars], dtype=float)
        close = np.array([float(b["close"]) for b in bars], dtype=float)
        open_ = np.array([float(b["open"]) for b in bars], dtype=float)
        volume = np.array([float(b.get("volume", 0.0) or 0.0) for b in bars], dtype=float)
        px = float(close[-1])
        if px <= 0:
            return out
        atr_ = ind.atr(high, low, close, s.atr_period)
        if not np.isnan(atr_[-1]):
            out["atr_pct"] = float(atr_[-1] / px)
        if len(close) >= s.trend_ma:
            ema_trend = ind.ema(close, s.trend_ma)
            trend_ma_val = float(ema_trend[-1]) if not np.isnan(ema_trend[-1]) else float(np.mean(close[-s.trend_ma:]))
            out["trend_sign"] = 1.0 if px > trend_ma_val else (-1.0 if px < trend_ma_val else 0.0)
        if len(volume) >= 21:
            avg = float(np.mean(volume[-21:-1]))
            if avg > 0 and volume[-1] >= 2.0 * avg:
                out["vol_dir"] = 1.0 if close[-1] >= open_[-1] else -1.0
        lb = s.sweep_lookback
        if len(bars) >= lb + 1:
            prior_high = float(np.max(high[-lb - 1:-1]))
            prior_low = float(np.min(low[-lb - 1:-1]))
            if low[-1] < prior_low and close[-1] > prior_low:
                out["sweep_state"] = 1.0
            elif high[-1] > prior_high and close[-1] < prior_high:
                out["sweep_state"] = -1.0
        return out

    def _build_features(self, symbols: list[str], bars_by_tf: dict, tickers: dict,
                        funding: dict[str, list[float]]) -> None:
        """Per-symbol decision-time context: cross-sectional relative rank, market
        direction, funding z-score, order-book imbalance, spread, liquidity,
        volatility and microstructure state."""
        import numpy as np

        s = self.s
        feat_tf = s.context_timeframe if s.context_timeframe in bars_by_tf else s.timeframes[-1]
        bars_map = bars_by_tf.get(feat_tf, {}) or {}
        lb = max(2, s.cross_sectional_lookback)
        rets: dict[str, float] = {}
        for sym in symbols:
            bars = bars_map.get(sym) or []
            if len(bars) < lb + 1:
                continue
            try:
                cur, past = float(bars[-1]["close"]), float(bars[-lb - 1]["close"])
            except (KeyError, TypeError, ValueError):
                continue
            if past > 0:
                rets[sym] = cur / past - 1.0
        ranked = sorted(rets.items(), key=lambda kv: kv[1])
        n = len(ranked)
        rank = {sym: (i / (n - 1) if n > 1 else 0.5) for i, (sym, _) in enumerate(ranked)}
        mkt = (sum(rets.values()) / n) if n else 0.0
        btc = rets.get("BTCUSD")
        # When BTC is not in the trimmed universe fall back to the market's own
        # direction rather than silently reporting a flat 0.
        ref_dir = btc if btc is not None else mkt
        btc_dir = 1.0 if ref_dir > 0 else (-1.0 if ref_dir < 0 else 0.0)

        out: dict[str, dict] = {}
        for sym in symbols:
            bars = bars_map.get(sym) or []
            feat = {
                "rel_ret": rets.get(sym), "rel_rank": rank.get(sym), "abs_mom": rets.get(sym),
                "mkt_rel_ret": (rets[sym] - mkt) if sym in rets else None, "btc_dir": btc_dir,
                "trend_sign": None, "atr_pct": None, "vol_dir": None, "sweep_state": None,
                "funding_z": None, "funding_rate": 0.0, "ob_imbalance": None,
                "spread_bps": None, "turnover_usd": None,
            }
            feat.update(self._feature_from_bars(bars, s))
            t = tickers.get(sym) or {}
            bid = t.get("best_bid") or 0.0
            ask = t.get("best_ask") or 0.0
            bs = t.get("bid_size") or 0.0
            as_ = t.get("ask_size") or 0.0
            if bid > 0 and ask > 0:
                mid = (bid + ask) / 2.0
                if mid > 0:
                    feat["spread_bps"] = (ask - bid) / mid * 10_000.0
                if bs + as_ > 0:
                    feat["ob_imbalance"] = (bs - as_) / (bs + as_)
            feat["turnover_usd"] = t.get("turnover_usd")
            feat["funding_rate"] = t.get("funding_rate") or 0.0
            series = [float(x) for x in (funding.get(sym) or [])]
            if len(series) >= s.funding_zscore_period:
                window = np.asarray(series[-s.funding_zscore_period:], dtype=float)
                sd = float(np.std(window))
                if sd > 0:
                    feat["funding_z"] = (window[-1] - float(np.mean(window))) / sd
            out[sym] = feat
        self._features = out

    def _note_candidate(self, name: str, sig, ticker: dict | None, kind: str,
                        accepted: bool, reason: str = "", qty: int = 0,
                        notional: float = 0.0, regime: str | None = None) -> None:
        """Persist the information known at decision time for one candidate.
        Bounded by a per (strategy, symbol, side) dedupe window so a standing
        signal does not flood the dataset."""
        if not self.s.edge_research_enabled or name == "RandomScout":
            return
        sym = getattr(sig, "symbol", "")
        side = getattr(sig, "side", "")
        key = (name, sym, side)
        now = datetime.now(timezone.utc)
        last = self._last_candidate.get(key)
        if last is not None and (now - last).total_seconds() < self.s.candidate_dedupe_min * 60:
            return
        self._last_candidate[key] = now
        feat = self._features.get(sym, {})
        ctx = research.candidate_context(feat, side, name)
        ref = self._mid(ticker, float(getattr(sig, "entry_price", 0.0) or 0.0))
        try:
            stop, target = geometry(sig, ref)
        except ValueError:
            return
        risk_frac = abs(ref - stop) / ref if ref > 0 else 0.0
        tuned = self._tuned_settings(name, getattr(sig, "timeframe", "") or "")
        # Store only what forward scoring needs plus a settings fingerprint, not
        # the whole Settings dump (which bloated candidates to ~3.7 KB each).
        spec = {
            "version": MODEL_VERSION, "model": self.execution_model,
            "timeframe": getattr(sig, "timeframe", "universe"),
            "exit_resolution": tuned.exit_resolution,
            "max_holding_hours": tuned.max_holding_hours,
            "funding_holding_hours": tuned.funding_holding_hours,
            "funding_interval_hours": tuned.funding_interval_hours,
            "trail_trigger_r": tuned.trail_trigger_r,
            "trail_distance_r": tuned.trail_distance_r,
            "settings_hash": settings_fingerprint(tuned),
        }
        self._pass_candidates.append({
            "at": now.isoformat(), "execution_model": self.execution_model,
            "strategy": name, "symbol": sym, "side": side,
            "regime": regime or self._regime, "entry_ref": ref, "stop_price": stop,
            "target_price": target,
            "execution_spec": json.dumps(spec),
            "qty": int(qty), "notional": float(notional), "kind": kind,
            "accepted": 1 if accepted else 0,
            "reject_reason": reason or ("accepted" if accepted else ""),
            "reward_risk": self.s.reward_risk, "risk_frac": risk_frac,
            "cost_frac": self._round_trip_cost_frac(ticker, ref),
            "funding_rate": feat.get("funding_rate", 0.0), "funding_z": feat.get("funding_z"),
            "rel_ret": feat.get("rel_ret"), "rel_rank": feat.get("rel_rank"),
            "mkt_rel_ret": feat.get("mkt_rel_ret"), "abs_mom": feat.get("abs_mom"),
            "trend_sign": feat.get("trend_sign"), "btc_dir": feat.get("btc_dir"),
            "ob_imbalance": feat.get("ob_imbalance"), "spread_bps": feat.get("spread_bps"),
            "turnover_usd": feat.get("turnover_usd"), "atr_pct": feat.get("atr_pct"),
            "vol_dir": feat.get("vol_dir"), "sweep_state": feat.get("sweep_state"),
            "families_aligned": ctx["families_aligned"], "families_present": ctx["families_present"],
            "families": json.dumps(ctx["families"]),
            "mr_dislocation": ctx["mr_dislocation"], "cont_dislocation": ctx["cont_dislocation"],
        })

    def _flush_candidates(self) -> None:
        if not self._pass_candidates:
            return
        try:
            self.store.record_candidates(self._pass_candidates, self.s.candidate_log_limit)
        except Exception as exc:  # noqa: BLE001
            log.debug("candidate persist failed: %s", exc)
        self._pass_candidates = []

    def _forward_outcome(self, row: dict, bars: list[dict]) -> tuple[dict | None, str]:
        """Score one candidate along its own execution geometry.

        Returns `(outcome, status)` where status is one of:
        * ``resolved``    — outcome is present;
        * ``legacy``      — no execution spec / wrong model version; retire it;
        * ``unsupported`` — spec present but unparseable; retire it;
        * ``waiting``     — not enough closed forward data yet; retry later.
        """
        try:
            at = datetime.fromisoformat(row["at"]).timestamp()
        except (TypeError, ValueError, KeyError):
            return None, "legacy"
        try:
            spec = json.loads(row.get("execution_spec") or "{}")
        except (TypeError, ValueError):
            return None, "unsupported"
        if spec.get("version") != MODEL_VERSION:
            return None, "legacy"
        if spec.get("model") != self.execution_model:
            return None, "legacy"
        try:
            stored = spec.get("settings")
            if isinstance(stored, dict):
                settings = Settings(**stored)  # legacy full-Settings candidate
            else:
                settings = dataclasses.replace(
                    self.s,
                    exit_resolution=spec.get("exit_resolution", self.s.exit_resolution),
                    max_holding_hours=spec.get("max_holding_hours", self.s.max_holding_hours),
                    funding_holding_hours=spec.get("funding_holding_hours", self.s.funding_holding_hours),
                    funding_interval_hours=spec.get("funding_interval_hours", self.s.funding_interval_hours),
                    trail_trigger_r=spec.get("trail_trigger_r", self.s.trail_trigger_r),
                    trail_distance_r=spec.get("trail_distance_r", self.s.trail_distance_r),
                )
            entry = float(row["entry_ref"])
            hold = settings.funding_holding_hours if row["strategy"] == "FundingFarmer" else settings.max_holding_hours
            deadline = at + hold * 3600
            seconds = RES_SECONDS[settings.exit_resolution]
            bars = complete_bars(bars, settings.exit_resolution, time.time())
            if entry <= 0 or not covers(bars, at, max(at + 14400, deadline), seconds):
                return None, "waiting"
            pos = Position(symbol=row["symbol"], strategy=row["strategy"], side=row["side"],
                           qty=1, contract_value=1, entry_price=entry, entry_ref=entry,
                           stop_price=float(row["stop_price"]), target_price=float(row["target_price"]),
                           notional=entry, entry_fee=0, opened_at=row["at"], reason="candidate",
                           trail_trigger_r=settings.trail_trigger_r, trail_distance_r=settings.trail_distance_r)
            exit_price, reason, best, worst, exit_at = scan_exit(pos, bars, at, settings, hold)
            if exit_price is None:
                return None, "waiting"
            direction = 1 if row["side"] == "long" else -1
            result = {}
            for label, interval in (("fwd_15m", 900), ("fwd_30m", 1800), ("fwd_1h", 3600), ("fwd_4h", 14400)):
                price_bar = next((bar for bar in bars if float(bar["time"]) >= at + interval), None)
                result[label] = direction * (float(price_bar["open"]) / entry - 1) if price_bar else None
            series = self.market.funding_series_cached([pos.symbol]).get(pos.symbol) or []
            funding = settlement_rate_sum(series, at, exit_at, settings.funding_interval_hours) / 100 if series else (float(row.get("funding_rate") or 0) / 100 * max(0, math.floor(exit_at / (settings.funding_interval_hours * 3600)) - math.floor(at / (settings.funding_interval_hours * 3600))))
            mfe, mae = excursions(pos, best, worst)
            result.update(mfe_pct=mfe / entry, mae_pct=-mae / entry,
                          hyp_net=direction * (exit_price / entry - 1) - float(row.get("cost_frac") or 0) - direction * funding)
            return result, "resolved"
        except (ValueError, TypeError, KeyError):
            return None, "unsupported"

    def _resolve_candidates(self) -> int:
        """Resolve forward outcomes for candidates older than the horizon.
        Returns the number newly resolved so the caller can invalidate the
        (expensive) edge research view only when evidence actually changed."""
        if not self.s.edge_research_enabled:
            return 0
        now = time.monotonic()
        if now - self._last_edge_resolve < self.s.edge_resolve_seconds:
            return 0
        self._last_edge_resolve = now
        # Wait for one closed exit-resolution bar past the 4h horizon so the 4h
        # price exists when the candidate is selected for resolution.
        bar = getattr(self.market, "_RES_SECONDS", {}).get(self.s.exit_resolution, 300)
        horizon = max(4, self.s.max_holding_hours) * 3600.0 + bar
        lookup = max(self.s.edge_resolve_lookup_hours, self.s.funding_holding_hours + 24) * 3600.0
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=lookup)).isoformat()
        expired = 0
        try:
            expired = self.store.expire_candidates(cutoff)
        except Exception as exc:  # noqa: BLE001
            log.debug("candidate expiry failed: %s", exc)
        if expired:
            log.info("retired %d candidate(s) past the %dh resolution window",
                     expired, int(lookup // 3600))
        try:
            pending = self.store.pending_candidates(
                horizon, lookup, self.s.edge_resolve_limit,
                execution_model=self.execution_model)
        except Exception as exc:  # noqa: BLE001
            log.debug("pending candidates read failed: %s", exc)
            return expired
        if not pending:
            return expired
        symbols = sorted({c["symbol"] for c in pending})
        epochs = []
        for c in pending:
            try:
                epochs.append(datetime.fromisoformat(c["at"]).timestamp())
            except (TypeError, ValueError):
                continue
        if not epochs:
            return expired
        try:
            bars_by_sym = self.market.candles_since(
                symbols, self.s.exit_resolution,
                int(min(epochs)) - 60, int(datetime.now(timezone.utc).timestamp()) + 60)
        except Exception as exc:  # noqa: BLE001
            log.debug("candidate resolution candles failed: %s", exc)
            return expired
        resolved = []
        retire: dict[str, list[int]] = {}
        for c in pending:
            outcome, status = self._forward_outcome(c, bars_by_sym.get(c["symbol"]) or [])
            if status == "resolved" and outcome is not None:
                resolved.append({**outcome, "id": c["id"]})
            elif status in ("legacy", "unsupported"):
                retire.setdefault(status, []).append(c["id"])
        wrote = 0
        try:
            if resolved:
                wrote += self.store.resolve_candidates(resolved)
            for status, ids in retire.items():
                wrote += self.store.retire_candidates(ids, status)
        except Exception as exc:  # noqa: BLE001
            log.debug("candidate resolution write failed: %s", exc)
            return expired
        return expired + wrote

    def _recompute_edges(self, force: bool = False) -> None:
        """Rebuild classification + research tables. This scans all resolved
        candidates and is the most expensive recurring work in a pass, so it is
        skipped unless new evidence resolved, `force` is set, or the bounded
        interval elapsed. States still update on every resolution, so allocation
        is never stale by more than one resolution cycle."""
        if not self.s.edge_research_enabled:
            return
        now = time.monotonic()
        if (not force and not self._edge_dirty
                and now - self._last_edge_recompute < self.s.edge_recompute_seconds):
            return
        rows = self.store.candidate_rows(resolved=True, limit=self.s.candidate_log_limit,
                                         exclude_exploration=True,
                                         execution_model=self.execution_model)
        by_strategy: dict[str, list[dict]] = {}
        for r in rows:
            by_strategy.setdefault(r["strategy"], []).append(r)
        for series in by_strategy.values():
            series.reverse()
        realized = self.store.strategy_stats()
        states: dict[str, dict] = {}
        for name in STRATEGIES:
            prior = self._edge_states.get(name, {}).get("state")
            result = research.classify(name, by_strategy.get(name, []), realized.get(name),
                                       self.s, prior)
            cap = 1.0 if not result.get("data_adequate") else research.edge_cap(result["state"], self.s)
            result["multiplier"] = cap
            states[name] = result
            if prior != result["state"] or self._edge_dirty:
                try:
                    self.store.save_edge_state(name, result, cap,
                                               execution_model=self.execution_model)
                except Exception as exc:  # noqa: BLE001
                    log.debug("edge state persist failed: %s", exc)
        self._edge_states = states
        self._edge_view = {
            "enabled": True,
            "regime": self._regime,
            "min_sample": self.s.edge_min_sample,
            "min_days": self.s.edge_min_days,
            "summary": self.store.candidate_summary(self.execution_model),
            "strategies": [states[n] for n in STRATEGIES],
            "conditional": research.conditional_tables(rows, self.s),
            "family_lift": research.family_lift(rows),
        }
        self._edge_dirty = False
        self._last_edge_recompute = now

    def edge_view(self) -> dict:
        if not self._edge_view.get("enabled"):
            try:
                self._recompute_edges(force=True)
            except Exception as exc:  # noqa: BLE001
                log.debug("edge view build failed: %s", exc)
        return self._edge_view

    def _log_daily_evidence(self) -> None:
        """At most once per local day, print a compact one-liner + per-strategy
        read of the forward evidence and current states to the log, so progress
        can be seen without opening the dashboard. Durable across restart via
        meta, so a restart does not spam it."""
        now = datetime.now(timezone.utc)
        today = self.store.local_day(now)
        if self.store.get_meta("evidence_daily_at") == today:
            return
        # Close-of-day record: on the first pass of a new local day, report the
        # day that just completed plus the cumulative forward evidence.
        report = self.store.local_day(now - timedelta(days=1))
        try:
            summary = self.store.candidate_summary(self.execution_model)
            day = self.store.day_summary(report)
            strategies = [s for s in self._edge_view.get("strategies", []) if s.get("samples")]
            strategies.sort(key=lambda s: s.get("expectancy", 0.0), reverse=True)
            states: dict[str, int] = {}
            for s in self._edge_view.get("strategies", []):
                states[s["state"]] = states.get(s["state"], 0) + 1
            log.info(
                "EVIDENCE EOD %s | day trades=%d net=$%.2f costs=$%.2f win=%.0f%% "
                "| candidates=%d resolved=%d accepted=%d | states=%s",
                report, day["trades"], day["net_pnl"], day["total_cost"], day["win_rate"] * 100,
                summary["candidates"], summary["resolved"], summary["accepted"],
                ",".join(f"{k}:{v}" for k, v in sorted(states.items())))
            for st in strategies:
                pf = "inf" if st.get("profit_factor") is None else f"{st['profit_factor']:.2f}"
                log.info(
                    "EVIDENCE   %-15s n=%-4d days=%d fwd_exp=%+.3f%% win=%.0f%% PF=%s state=%s",
                    st["strategy"], st["samples"], st["active_days"], st["expectancy"] * 100,
                    st["win_rate"] * 100, pf, st["state"])
            self.store.set_meta("evidence_daily_at", today)
        except Exception as exc:  # noqa: BLE001
            log.debug("daily evidence log failed: %s", exc)

    def _maybe_backup(self) -> None:
        """Once per day at/after `backup_hour` local time, write a validated
        disaster-recovery snapshot of the non-secret SQLite state. Runs beside
        the live daemon (SQLite's backup API is consistent under WAL) and never
        raises: a failure is logged and retried hourly, but cannot stop trading."""
        if not self.s.backup_enabled:
            return
        now = datetime.now()
        if now.hour < self.s.backup_hour:
            return
        today = now.date().isoformat()
        if self.store.get_meta("backup_daily_at") == today:
            return
        mono = time.monotonic()
        if mono - self._last_backup_attempt < 3600:  # retry at most hourly on failure
            return
        self._last_backup_attempt = mono
        try:
            result = backup.create_backup(self.s.db_path, self.s.backup_dir)
            if not result.get("ok"):
                log.warning("BACKUP failed: %s", result.get("error"))
                return
            try:
                backup.apply_retention(self.s.backup_dir, self.s.backup_daily_keep,
                                       self.s.backup_weekly_keep, self.s.backup_monthly_keep)
            except Exception as exc:  # noqa: BLE001
                log.debug("backup retention failed: %s", exc)
            self.store.set_meta("backup_daily_at", today)
            log.info("BACKUP ok %s (%d bytes)", result.get("archive"), result.get("bytes", 0))
        except Exception as exc:  # noqa: BLE001
            log.warning("BACKUP error: %s", exc)

    def _cooling(self, name: str, sym: str) -> bool:
        if self.s.reentry_cooldown_min <= 0 or name == "RandomScout":
            return False
        return datetime.now(timezone.utc) < self._cooldown_until.get(
            (name, sym), datetime.min.replace(tzinfo=timezone.utc)
        )

    def _tuned_settings(self, name: str, tf: str = "") -> Settings:
        overrides = self._tuning.get((name, tf)) if tf else None
        if not overrides:
            overrides = self._tuning.get(name)
        if not overrides:
            return self.s
        return dataclasses.replace(self.s, **overrides)

    def _recompute_tuning(self, aggregate_stats: dict[str, dict],
                          timeframe_stats: dict | None = None) -> None:
        self._tuning = {}
        timeframe_stats = timeframe_stats or {}
        for name in STRATEGIES:
            if STRATEGIES[name].baseline:
                continue  # RandomScout is the unmodified control
            st = aggregate_stats.get(name)
            if st:
                overrides = tuned_exits(st.get("avg_capture", 0.0), st.get("trades", 0),
                                        st.get("span_days", 0.0), st.get("expectancy", 0.0),
                                        st.get("profit_factor", 0.0), self.s)
                keep = {k: v for k, v in overrides.items() if abs(v - getattr(self.s, k)) > 1e-9}
                if keep:
                    self._tuning[name] = keep
            # Per-timeframe override: a strategy can keep its winners on one bar
            # size and its looser stops on another; the engine looks it up by the
            # bar that actually fired and falls back to the name-level tuning.
            for tf in self.s.timeframes:
                tst = timeframe_stats.get((name, tf))
                if not tst:
                    continue
                overrides = tuned_exits(tst.get("avg_capture", 0.0), tst.get("trades", 0),
                                        tst.get("span_days", 0.0), tst.get("expectancy", 0.0),
                                        tst.get("profit_factor", 0.0), self.s)
                keep = {k: v for k, v in overrides.items() if abs(v - getattr(self.s, k)) > 1e-9}
                if keep:
                    self._tuning[(name, tf)] = keep

    def _detect_regime(self, bars_by_tf: dict[str, dict[str, list[dict]]]) -> tuple[str, float]:
        # Breadth vote across the universe rather than one reference symbol, so a
        # BTC trend does not suppress every mean-reversion strategy market-wide.
        # Pinned to `regime_timeframe` so a very short bar size (5m spans only
        # ~25h at `bar_limit`) cannot starve the regime's trend-MA window.
        tf = self.s.regime_timeframe if self.s.regime_timeframe in bars_by_tf else self.s.timeframes[0]
        bars_map = bars_by_tf.get(tf, {})
        symbols = self.market.symbols()
        if not symbols:
            return "neutral", 0.0
        return detect_market_regime(bars_map, symbols, self.s)

    def _manage_existing(self) -> None:
        errors = {}
        self._exit_status = {"at": None, "errors": {}}
        held = list(self.broker.positions)
        if held:
            try:
                marks = self.market.tickers_map(held)
                self._last_tickers.update(marks)
                self._quote_at.update({sym: datetime.now(timezone.utc) for sym in marks})
            except Exception as exc:
                errors["quotes"] = str(exc)
        if self.s.live_trading:
            try:
                # Populate the product registry from Delta before the first
                # reconciliation: on a fresh process the universe has not run
                # yet, and an empty registry made reconcile fail on every
                # startup pass.
                self.market.ensure_products()
                self._confirm_fills()
                self.reconcile_live(self.market.product_specs())
                self._sync_journal()
            except Exception as exc:
                errors["account"] = str(exc)
        try:
            self.reconcile()
        except Exception as exc:
            errors["exit_scan"] = str(exc)
        self._check_drawdown()
        self._sync_protection()
        self._manage_heartbeat()
        self._exit_status = {"at": datetime.now(timezone.utc).isoformat(), "errors": {**self._exit_status.get("errors", {}), **errors}}

    def _sync_protection(self) -> None:
        """Keep exchange-side protective stops in step with the live book."""
        if not self.s.live_trading:
            self._protection_status = {"enabled": False, "at": None,
                                       "trigger_method": None, "positions": {}}
            return
        try:
            ensure = getattr(self.broker, "ensure_protection", None)
            if ensure is None:
                raise RuntimeError("broker has no exchange-stop protection")
            self._protection_status = ensure()
        except Exception as exc:  # noqa: BLE001
            self._protection_status = {"enabled": True,
                                       "at": datetime.now(timezone.utc).isoformat(),
                                       "trigger_method": self.s.exchange_stop_trigger_method,
                                       "positions": {}, "error": str(exc)}
            log.warning("protective stop sync failed: %s", exc)

    def _manage_heartbeat(self) -> None:
        """Delta deadman for resting ENTRY orders only.

        Delta's deadman actions can cancel orders but cannot close positions.
        It is armed only while an entry is still un-filled, so expiry on a dead
        process cancels that entry and never removes the protective stop of a
        filled position (one position per symbol).
        """
        now = datetime.now(timezone.utc)
        status: dict = {
            "enabled": bool(self.s.live_trading and self.s.heartbeat_enabled),
            "armed": self._heartbeat_armed,
            "id": self.s.heartbeat_id,
            "pending_symbols": [],
            "ttl_ms": self.s.heartbeat_ttl_ms,
            "last_ack": self._heartbeat_last_ack,
            "error": None,
            "at": now.isoformat(),
            "note": "cancels resting entry orders if Lizard stops acking; "
                    "it cannot close filled positions",
        }
        if not status["enabled"]:
            self._heartbeat_status = status
            return
        pending = sorted({
            p.symbol for p in self.broker.positions.values()
            if not is_terminal(p.state)
            and (p.entry_pending
                 or (not is_live(p.state) and p.state in (INTENT, SUBMITTED, ACKNOWLEDGED)))
        })
        status["pending_symbols"] = pending
        if not pending:
            if self._heartbeat_armed:
                try:
                    self.desk.write("heartbeat_ack",
                                    body={"heartbeat_id": self.s.heartbeat_id, "ttl": 0})
                    self._heartbeat_armed = False
                    self._heartbeat_symbols = []
                    self._heartbeat_last_ack = now.isoformat()
                    status["armed"] = False
                    status["last_ack"] = self._heartbeat_last_ack
                except Exception as exc:  # noqa: BLE001
                    status["error"] = str(exc)
                    log.warning("heartbeat disable failed: %s", exc)
            self._heartbeat_status = status
            return
        if not self._heartbeat_armed or pending != self._heartbeat_symbols:
            body = {
                "heartbeat_id": self.s.heartbeat_id,
                "impact": "products",
                "product_symbols": pending,
                "default_ttl": self.s.heartbeat_ttl_ms,
                "config": [{"action": "cancel_orders",
                            "unhealthy_count": self.s.heartbeat_unhealthy_count}],
            }
            try:
                self.desk.write("heartbeat_create", body=body)
                self._heartbeat_armed = True
                self._heartbeat_symbols = pending
            except Exception as exc:  # noqa: BLE001
                status["error"] = str(exc)
                log.warning("heartbeat create failed: %s", exc)
        if self._heartbeat_armed:
            try:
                resp = self.desk.write(
                    "heartbeat_ack",
                    body={"heartbeat_id": self.s.heartbeat_id,
                          "ttl": self.s.heartbeat_ttl_ms})
                self._heartbeat_last_ack = now.isoformat()
                status["last_ack"] = self._heartbeat_last_ack
                status["armed"] = True
                status["expires_at"] = (resp or {}).get("heartbeat_timestamp")
            except Exception as exc:  # noqa: BLE001
                status["error"] = str(exc)
                log.warning("heartbeat ack failed: %s", exc)
        self._heartbeat_status = status

    def run_pass(self) -> None:
        s = self.s
        self._funnel = funnel.empty()
        self._pass_candidates = []
        self._manage_existing()
        self._maybe_backup()
        try:
            self.market.refresh_universe()
        except Exception as exc:  # noqa: BLE001
            # A provider blip must not abort the pass and skip evidence/edge work;
            # continue on the cached universe.
            log.warning("universe refresh failed (using cached universe): %s", exc)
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
        try:
            tickers = self.market.tickers_map(symbols)
            self._last_tickers.update(tickers)
            self._quote_at.update({sym: datetime.now(timezone.utc) for sym in tickers})
        except Exception as exc:  # noqa: BLE001
            # Fall back to the last-known marks without refreshing their age, so
            # a fetch failure cannot masquerade as fresh quotes.
            log.warning("tickers fetch failed (using last marks): %s", exc)
            tickers = dict(self._last_tickers)
        self.feed.set_symbols(symbols[:10] or list(self.s.feed_symbols))
        self._archive_book(tickers)

        bars_by_tf: dict[str, dict[str, list[dict]]] = {}
        for tf in s.timeframes:
            try:
                fetched = self.market.candles(symbols, tf, s.bar_limit)
            except Exception as exc:  # noqa: BLE001
                log.warning("candles %s fetch failed: %s", tf, exc)
                fetched = {}
            bars_by_tf[tf] = {sym: complete_bars(bars, tf, time.time())
                              for sym, bars in fetched.items()}
        tf0 = s.timeframes[0]
        self._funnel["valid_data"] = sum(1 for sym in symbols if bars_by_tf.get(tf0, {}).get(sym))
        self._regime, self._regime_confidence = self._detect_regime(bars_by_tf)
        regime_stats = self.store.regime_stats()
        self._regime_stats = regime_stats
        aggregate_stats = self.store.strategy_stats()
        self._aggregate_stats = aggregate_stats
        self._timeframe_stats = self.store.timeframe_stats()
        self._tf_weights = timeframe_multipliers(self._timeframe_stats, s)
        allocations = self._allocations(regime_stats)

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

        soft_breach, soft_why = self._soft_drawdown_state()
        if soft_breach and not self._derisked:
            self._derisked = True
            log.warning("DERISK: %s — new entries paused", soft_why)
        elif not soft_breach and self._derisked:
            self._derisked = False
            log.info("DERISK cleared: new entries resumed")

        # Live capital is gated on demonstrated, cost-surviving evidence. Exits
        # and reconciliation keep running regardless; only new live entries stop.
        go_live_blocked = False
        if self.s.live_trading and self.s.require_go_live_gate:
            gate = self.go_live_status()
            if not gate["ready"]:
                go_live_blocked = True
                self._bump("go_live_blocked")
                log.warning("GO-LIVE GATE: live entries blocked — unmet: %s",
                            ", ".join(k for k, v in gate["criteria"].items() if not v))

        if self.trading_enabled and not soft_breach and not go_live_blocked:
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
            # Strategies that rank the whole universe at once (generate_universe)
            # are handled in their own loop, never per-symbol.
            universe_names = [n for n in strategy_names
                              if STRATEGIES[n].generate_universe is not BaseStrategy.generate_universe]
            symbol_names = [n for n in strategy_names if n not in universe_names]
            self._recompute_tuning(aggregate_stats, self._timeframe_stats)
            per_strategy: dict[str, int] = {n: 0 for n in strategy_names}
            lifetime: dict[str, int] = {n: int(aggregate_stats.get(n, {}).get("trades", 0) or 0) for n in STRATEGIES}
            open_by_strategy: dict[str, int] = {n: 0 for n in STRATEGIES}
            for p in open_positions.values():
                open_by_strategy[p.strategy] = open_by_strategy.get(p.strategy, 0) + 1
            funding = self._funding_data(strategy_names, symbols)
            self._build_features(symbols, bars_by_tf, tickers, funding)
            # Persist the measured spread once per pass so the entry gate can
            # refuse symbols whose book is too wide to overcome cost.
            self._spread_by_sym = self._measured_spread_by_sym()

            # Give the RandomScout control a guaranteed foothold before the
            # signal strategies fill the (leverage-capped) book; otherwise it
            # only ever sees leftover capacity and never samples.
            self._random_fill(symbols, specs, tickers, bars_by_tf, allocations,
                              target=min(s.random_reserve, s.max_random_positions))

            # Generate universe (cross-sectional) candidates once and bucket them
            # by symbol, so symbol and universe signals compete in one shared,
            # fair selection pass rather than in two disjoint loops.
            universe_candidates: dict[str, list[tuple[str, object, str]]] = {}
            for name in universe_names:
                cls = STRATEGIES[name]
                if not self._regime_allows(cls):
                    self._bump("regime_rejected")
                    continue
                if per_strategy.get(name, 0) >= s.max_per_strategy or \
                        open_by_strategy.get(name, 0) >= s.max_open_per_strategy:
                    self._bump("capacity_rejected")
                    continue
                try:
                    universe_sigs = cls.generate_universe(
                        cls(), symbols, bars_by_tf, self._tuned_settings(name),
                        context={"funding": funding})
                except Exception as exc:  # noqa: BLE001
                    log.debug("%s universe generate failed: %s", name, exc)
                    self._bump("evaluation_error")
                    continue
                self._bump("strategy_evaluations")
                self._bump("signals", len(universe_sigs))
                for sig in universe_sigs:
                    sig.timeframe = (s.context_timeframe if s.context_timeframe in bars_by_tf
                                     else s.timeframes[-1])
                    usym = sig.symbol
                    uticker = tickers.get(usym)
                    ukind = "EDGE" if allocations[name]["state"] == "active" else "LEARNING"
                    if allocations[name]["state"] == "learning" and random.random() < s.explore_epsilon:
                        esig = self._explore_signal(name, usym, bars_by_tf, uticker, funding)
                        if esig is not None:
                            sig, ukind = esig, "EXPLORATION"
                    universe_candidates.setdefault(usym, []).append((name, sig, ukind))

            syms = list(symbols)
            random.shuffle(syms)
            for sym in syms:
                if len(open_positions) >= s.max_open_positions:
                    self._bump("capacity_rejected")
                    break
                if sym in open_positions and not is_live(open_positions[sym].state):
                    self._bump("duplicate_rejected")
                    continue
                held = sym in open_positions
                cv = specs.get(sym, {}).get("contract_value", 1.0)
                ticker = tickers.get(sym)
                candidates: list[tuple[str, object, str]] = []
                for name in symbol_names:
                    if per_strategy[name] >= s.max_per_strategy:
                        self._bump("capacity_rejected")
                        continue
                    if open_by_strategy.get(name, 0) >= s.max_open_per_strategy:
                        self._bump("capacity_rejected")
                        continue
                    if self._cooling(name, sym):
                        sig, _ = self._evaluate(  # type: ignore[assignment]
                            STRATEGIES[name], name, sym, bars_by_tf, ticker, funding,
                            prefer_unthrottled=True)
                        if sig is not None:
                            self._bump("cooldown_rejected")
                            self._record_rejection("cooldown_rejected", name, sig)
                            self._note_candidate(name, sig, ticker, "LEARNING", False,
                                                 "cooldown_rejected", regime=self._regime)
                        self._skips["cooldown"] += 1
                        continue
                    sig, reason = self._evaluate(  # type: ignore[assignment]
                        STRATEGIES[name], name, sym, bars_by_tf, ticker, funding,
                        prefer_unthrottled=True)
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
                candidates.extend(universe_candidates.get(sym, []))
                if not candidates:
                    continue
                if held:
                    # Deliberate one-position-per-symbol: record every signal we
                    # could not act on because the symbol was already held.
                    for cname, csig, ckind in candidates:
                        self._bump("symbol_conflict")
                        self._record_rejection("symbol_conflict", cname, csig,
                                               detail="symbol already held")
                        self._note_candidate(cname, csig, ticker, ckind, False,
                                             "symbol_conflict", regime=self._regime)
                    continue
                # Fair, failure-tolerant selection: try viable candidates in
                # fairness order (least-represented strategy first), moving to the
                # next when one fails a gate; stop once an uncertain submission
                # has reserved the symbol.
                ordered = sorted(candidates, key=lambda c: (
                    open_by_strategy.get(c[0], 0), lifetime.get(c[0], 0), c[0]))
                handled: set[int] = set()
                for cname, csig, ckind in ordered:
                    handled.add(id(csig))
                    if self._cooling(cname, sym):
                        self._bump("cooldown_rejected")
                        self._record_rejection("cooldown_rejected", cname, csig)
                        self._note_candidate(cname, csig, ticker, ckind, False,
                                             "cooldown_rejected", regime=self._regime)
                        continue
                    if per_strategy[cname] >= s.max_per_strategy or \
                            open_by_strategy.get(cname, 0) >= s.max_open_per_strategy:
                        self._bump("capacity_rejected")
                        self._note_candidate(cname, csig, ticker, ckind, False,
                                             "capacity_rejected", regime=self._regime)
                        continue
                    if self._open(sym, cname, csig, ticker, cv, allocations[cname]["weight"],
                                  regime=self._regime, kind=ckind):
                        per_strategy[cname] += 1
                        open_by_strategy[cname] = open_by_strategy.get(cname, 0) + 1
                        lifetime[cname] = lifetime.get(cname, 0) + 1
                        break
                    if sym in open_positions:
                        break  # uncertain submission reserves the symbol
                for cname, csig, ckind in candidates:
                    if id(csig) in handled:
                        continue
                    self._bump("not_selected")
                    self._note_candidate(cname, csig, ticker, ckind, False,
                                         "not_selected", regime=self._regime)

            self._random_fill(symbols, specs, tickers, bars_by_tf, allocations)

        self._reap_rejected()
        self._check_drawdown()
        self.refresh_desk()
        if self.s.edge_research_enabled:
            self._flush_candidates()
            if self._resolve_candidates():
                self._edge_dirty = True
            self._recompute_edges()
            self._log_daily_evidence()
        self._finish_funnel()
        self._sync_protection()
        self._manage_heartbeat()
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
        rows = []
        for pos in list(self.broker.positions.values()):
            if is_terminal(pos.state):
                continue
            pos.updated_at = datetime.now(timezone.utc).isoformat()
            rows.append(pos)
            if stored.get(pos.client_id) != pos.state:
                self.store.log_event(pos.client_id, pos.state, "adapter sync")
                if pos.state == OPEN:
                    self._bump("filled")
                elif pos.state == REJECTED:
                    self._bump("rejected")
        self.store.save_positions(rows)

    def _archive_closed(self, pos, fill) -> None:
        """Record a verified close exactly once and drop it from the live book."""
        self._bump("closed")
        # Trade insert + position delete are one transaction: a crash cannot
        # leave the close recorded while the position still looks open.
        self.store.record_trade(fill, regime=pos.regime, delete_position=pos.client_id,
                                timeframe=getattr(pos, "timeframe", None))
        if pos.venue == "paper":
            self.store.log_event(pos.client_id, EXIT_SUBMITTED, fill.reason)
        self.store.log_event(pos.client_id, CLOSED, fill.reason)
        self.broker.positions.pop(pos.symbol, None)
        if self.s.reentry_cooldown_min > 0 and fill.strategy != "RandomScout":
            self._cooldown_until[(fill.strategy, fill.symbol)] = (
                datetime.now(timezone.utc) + timedelta(minutes=self.s.reentry_cooldown_min)
            )
            self._save_cooldowns()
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
        events = getattr(self.broker, "events", [])
        for client_id, state, detail in events[:]:
            self.store.log_event(client_id, state, detail)
        if events:
            events.clear()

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
        set_specs = getattr(self.broker, "set_specs", None)
        if set_specs is not None:
            set_specs(specs)
        state = self.desk.refresh_account()
        balances, positions = state["balances"], state["positions"]
        balance = total_balance(balances["data"]) if balances["ok"] else None
        error = balances["error"] or positions["error"]
        live_positions = []
        try:
            if positions["ok"]:
                live_positions = parse_positions(positions["data"], strict=True)
                if any(p["symbol"] not in specs or specs[p["symbol"]].get("contract_value", 0) <= 0
                       for p in live_positions):
                    raise ValueError("missing validated contract multiplier for exchange position")
        except ValueError as exc:
            positions = {**positions, "ok": False}
            error = str(exc)
        if balance is None and balances["ok"]:
            error = "wallet cannot be valued in USD; supply USD balance or currency conversion"

        status = {
            "enabled": True,
            "ok": bool(balances["ok"] and positions["ok"] and balance is not None),
            "at": min(balances.get("at") or "", positions.get("at") or "") or None,
            "balance_at": balances.get("at"), "positions_at": positions.get("at"),
            "currency": "USD",
            "balance": round(balance, 2) if balance is not None else None,
            "positions": len(live_positions),
            "paper_balance": round(self.broker.equity, 2),
            "drift": None,
            "external": 0,
            "conflicts": 0,
            "unknown": 0,
            "error": error or None,
        }

        # Only adopt broker truth when *both* reads succeeded: a positions read
        # that failed would otherwise look like "every position vanished" and
        # park the whole book as UNKNOWN.
        if balances["ok"] and positions["ok"] and balance is not None:
            status["drift"] = round(self.broker.equity - balance, 2)
            sync = getattr(self.broker, "sync_account", None)
            if sync is not None:
                sync(balance, live_positions)
            status["external"] = len(getattr(self.broker, "external", []))
            status["conflicts"] = len(getattr(self.broker, "conflicts", {}))
            status["unknown"] = sum(1 for p in self.broker.positions.values()
                                    if p.state == UNKNOWN)
        if status["ok"]:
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
        try:
            recon_age = (datetime.now(timezone.utc) - datetime.fromisoformat(recon["at"])).total_seconds()
            if recon_age > max(60, self.s.loop_seconds * 2):
                reasons.append(f"account snapshot stale ({recon_age:.0f}s)")
        except (ValueError, TypeError, KeyError):
            reasons.append("account snapshot has no valid observation timestamp")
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
            quote_at = self._quote_at.get(symbol)
            if quote_at is None or (datetime.now(timezone.utc) - quote_at).total_seconds() > max(60, self.s.loop_seconds * 2):
                reasons.append(f"quote stale or unobserved for {symbol}")
            if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask >= bid):
                reasons.append(f"no usable market data for {symbol}")
        if strategy and strategy in self.s.bench_strategies:
            reasons.append(f"{strategy} is benched by its null prior")
        return {"applicable": True, "ready": not reasons, "reasons": reasons,
                "at": datetime.now(timezone.utc).isoformat(), "symbol": symbol}

    def _open(self, sym: str, name: str, sig, ticker: dict | None, cv: float,
              weight: float, regime: str | None = None, kind: str = "EDGE",
              record: bool = True) -> bool:
        s = self.s

        def note(accepted: bool, reason: str, qty: int = 0, notional: float = 0.0) -> None:
            if record:
                self._note_candidate(name, sig, ticker, kind, accepted, reason,
                                     qty=qty, notional=notional, regime=regime)

        if s.live_trading:
            preflight = self.live_preflight(sym, name)
            if not preflight["ready"]:
                detail = "; ".join(preflight["reasons"])
                self._bump("preflight_rejected")
                self._record_rejection("preflight_rejected", name, sig, detail=detail)
                note(False, "preflight_rejected")
                log.warning("LIVE preflight blocked %s %s: %s", name, sym, detail)
                return False
        exposed = getattr(self.broker, "exposed_symbols", None)
        if exposed is not None and sym in exposed():
            self._bump("symbol_conflict")
            self._record_rejection("symbol_conflict", name, sig, detail="external exchange position")
            note(False, "symbol_conflict")
            return False
        if kind == "EXPLORATION" and self.s.live_trading and not self.s.exploration_live_enabled:
            # Random exploration never receives meaningful live capital by default.
            self._bump("exploration_rejected")
            self._record_rejection("exploration_rejected", name, sig)
            note(False, "exploration_rejected")
            return False
        ref = self._mid(ticker, sig.entry_price)
        if ref <= 0:
            self._bump("cost_rejected")
            self._record_rejection("cost_rejected", name, sig, detail="no reference price")
            note(False, "cost_rejected")
            return False
        dist = abs(sig.entry_price - sig.stop_price)
        if dist <= 0:
            self._bump("cost_rejected")
            self._record_rejection("cost_rejected", name, sig, detail="zero stop distance")
            note(False, "cost_rejected")
            return False
        if name != "RandomScout" and self.s.max_spread_bps > 0:
            spread_bps = self._spread_by_sym.get(sym)
            if spread_bps is not None and spread_bps > self.s.max_spread_bps:
                self._bump("cost_rejected")
                self._record_rejection("cost_rejected", name, sig,
                                       detail=f"measured spread {spread_bps:.1f}bps > "
                                              f"{self.s.max_spread_bps:g}bps cap")
                note(False, "cost_rejected")
                return False
        if name != "RandomScout" and self.s.min_risk_cost_mult > 0 and \
                dist / ref < self.s.min_risk_cost_mult * self._round_trip_cost_frac(ticker, ref):
            self._skips["width"] += 1
            self._bump("cost_rejected")
            self._record_rejection("cost_rejected", name, sig,
                                   detail=f"stop {dist / ref * 100:.2f}% below "
                                          f"{self.s.min_risk_cost_mult}x round-trip cost")
            note(False, "cost_rejected")
            return False
        if name != "RandomScout" and kind != "EXPLORATION":
            ok_edge, why_edge = self._edge_covers_cost(name)
            if not ok_edge:
                if self._edge_probe_due(name):
                    # Sampled re-probe: keep a trickle of evidence flowing at the
                    # floor weight so the gate can re-open if the edge recovers.
                    self._edge_bench_at[name] = datetime.now(timezone.utc)
                    weight = min(weight, s.explore_weight)
                    self._bump("edge_cost_probe")
                    log.info("edge gate probe %s %s: %s — sampling @ %.3f",
                             name, sym, why_edge, weight)
                else:
                    self._edge_bench_at.setdefault(name, datetime.now(timezone.utc))
                    self._bump("edge_cost_rejected")
                    self._record_rejection("edge_cost_rejected", name, sig, detail=why_edge)
                    note(False, "edge_cost_rejected")
                    return False
            else:
                self._edge_bench_at.pop(name, None)
        try:
            stop, target = geometry(sig, ref)
        except ValueError as exc:
            self._bump("risk_rejected")
            self._record_rejection("risk_rejected", name, sig, detail=str(exc))
            note(False, "risk_rejected")
            return False
        # Timeframe overlay: throttle a bar size whose own settled evidence is
        # poor, without benching the strategy on its other timeframes.
        sig_tf = getattr(sig, "timeframe", "") or ""
        tuned = self._tuned_settings(name, sig_tf)
        weight *= self._tf_weights.get((name, sig_tf), 1.0)
        # Exploration is always sized at the small exploration weight.
        if kind == "EXPLORATION":
            weight = min(weight, s.explore_weight)
        # Canary: live capital starts at a fraction of the paper risk until live
        # evidence matches paper (exploration is already at the floor weight and
        # gated separately, so it is not scaled again).
        if s.live_trading and kind != "EXPLORATION":
            weight *= s.live_risk_scale
        risk_pct = min(max(s.risk_pct * weight, 0.0), s.risk_cap_pct)
        qty = self.broker.size_contracts(ref, stop, cv, risk_pct)
        if s.live_trading and s.live_max_notional > 0:
            qty = min(qty, int(s.live_max_notional / (cv * ref)) if cv * ref > 0 else 0)
        if qty <= 0:
            self._bump("capacity_rejected")
            self._record_rejection("capacity_rejected", name, sig, detail="no notional room")
            note(False, "capacity_rejected")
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
            note(False, key, qty=qty, notional=qty * cv * ref)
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
            regime=regime or "neutral", timeframe=sig_tf or None, client_id=client_id, state=INTENT,
            venue=self.broker.venue, updated_at=now, kind=kind, execution_model=self.execution_model,
        )
        self.store.save_position(intent)
        self.store.log_event(client_id, INTENT, f"{name} {sig.side} {sym} qty={qty} {kind}")
        self._bump("intents")
        pos = self.broker.open(
            sym, name, sig.side, qty, ref, stop, target, cv, sig.reason,
            half_spread=half_spread, funding_rate=funding_rate,
            client_id=client_id, regime=regime or "neutral", kind=kind,
            timeframe=sig_tf or None,
            trail_trigger_r=tuned.trail_trigger_r,
            trail_distance_r=tuned.trail_distance_r,
        )
        if pos is None:
            self._bump("rejected")
            self.store.log_event(client_id, REJECTED, "adapter returned no position")
            self.store.delete_position(client_id)
            note(False, "rejected", qty=qty, notional=qty * cv * ref)
            return False
        if pos.state == REJECTED:
            self._bump("rejected")
            self._journal(pos, "rejected")
            self.store.delete_position(client_id)
            self.broker.positions.pop(sym, None)
            note(False, "rejected", qty=qty, notional=qty * cv * ref)
            return False
        if pos.state == UNKNOWN:
            # The submission outcome is unknown: Delta may hold the order. Keep
            # the position under ownership, journal it, and let poll_fills
            # resolve it by client id — never roll it back as if it never
            # existed, and never retry it blindly.
            self._bump("submission_uncertain")
            self._journal(pos, "submission uncertain — reconciling by client id")
            note(False, "submission_uncertain", qty=qty, notional=qty * cv * ref)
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
        note(True, "accepted", qty=qty, notional=qty * cv * ref)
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
            pos.funding_source = "entry_rate_estimate"
            periods = self.broker._funding_periods(pos.opened_at, datetime.fromtimestamp(closed_ts, timezone.utc).isoformat()) if isinstance(self.broker, PaperBroker) else max(0, math.floor(closed_ts / (self.s.funding_interval_hours * 3600)) - math.floor(opened / (self.s.funding_interval_hours * 3600)))
            cost = pos.funding_rate / 100 * pos.notional * periods
            pos.funding_cost = -cost if pos.side == "short" else cost
            return pos.funding_cost
        pct_sum = settlement_rate_sum(series, opened, closed_ts, self.s.funding_interval_hours)
        cost = (pct_sum / 100.0) * pos.notional
        pos.funding_source = "observed_rate_estimate"
        pos.funding_cost = -cost if pos.side == "short" else cost
        return pos.funding_cost

    def reconcile(self) -> None:
        """Shared exit path: scan bars for stop/target/trail/time on every
        confirmed position and hand the exit to the adapter. Paper closes
        synchronously; live submits and confirms later via fill records.

        In live mode this refuses to submit exits until the account has been
        reconciled: journal truth alone is not proof that the exchange still
        holds the position. Protective exchange stops keep running separately.
        """
        now = datetime.now(timezone.utc)
        if self.s.live_trading and not self._reconcile_status.get("ok"):
            self._exit_status.setdefault("errors", {})["reconcile"] = (
                "account not reconciled; live exits paused")
            return
        positions = {sym: p for sym, p in self.broker.positions.items() if is_live(p.state)}
        if not positions:
            return
        opened_epochs: dict[str, float] = {}
        starts: dict[str, int] = {}
        end = int(now.timestamp()) + 60
        for sym, pos in positions.items():
            try:
                opened_epochs[sym] = datetime.fromisoformat(pos.opened_at).timestamp()
            except (ValueError, TypeError):
                opened_epochs[sym] = now.timestamp()
            # Only refetch bars that have not been scanned: the exit scanner
            # skips everything at/below last_exit_scan_ts, so this turns a
            # multi-day full-history download into ~one bar per pass.
            last = float(getattr(pos, "last_exit_scan_ts", 0) or 0)
            starts[sym] = int(max(opened_epochs[sym] - 60, last if last > 0 else 0))
        bars_by_sym = self.market.candles_since_map(
            list(positions), self.s.exit_resolution, starts, end)

        for sym in list(positions):
            # A failure scanning or closing one symbol must never abort the
            # protection of the rest of the book.
            try:
                self._manage_one_exit(sym, positions[sym], bars_by_sym, opened_epochs, now)
            except Exception as exc:  # noqa: BLE001
                self._exit_status.setdefault("errors", {})[sym] = str(exc)
                log.warning("exit management failed for %s: %s", sym, exc)
        live = [p for sym, p in self.broker.positions.items()
                if not is_terminal(p.state) and positions.get(sym) is p]
        self.store.save_positions(live)

    def _manage_one_exit(self, sym, pos, bars_by_sym, opened_epochs, now) -> None:
        bars = complete_bars(bars_by_sym.get(sym, []), self.s.exit_resolution, now.timestamp())
        max_hold = self.s.funding_holding_hours if pos.strategy == "FundingFarmer" else self.s.max_holding_hours
        exit_ref, reason, best, worst, exit_at = scan_exit(pos, bars, opened_epochs[sym], self.s, max_hold)
        ticker = self._last_tickers.get(sym)
        fresh_quote = sym in self._quote_at and (now - self._quote_at[sym]).total_seconds() <= max(60, self.s.loop_seconds * 2)
        if exit_ref is None and ticker and fresh_quote:
            mark = self._mid(ticker, 0.0)
            stop = pos.stop_price
            risk = abs(pos.entry_price - pos.stop_price)
            trigger = pos.trail_trigger_r or self.s.trail_trigger_r
            distance = pos.trail_distance_r or self.s.trail_distance_r
            trail_on = trigger > 0 and distance > 0
            if pos.side == "long":
                if trail_on and best is not None and best - pos.entry_price >= trigger * risk:
                    stop = max(stop, best - distance * risk)
                if mark <= stop:
                    exit_ref, reason = mark, "trail" if stop > pos.stop_price else "stop"
                elif mark >= pos.target_price:
                    exit_ref, reason = mark, "target"
                best = max(best or pos.entry_price, mark)
                worst = min(worst or pos.entry_price, mark)
            else:
                if trail_on and best is not None and pos.entry_price - best >= trigger * risk:
                    stop = min(stop, best + distance * risk)
                if mark >= stop:
                    exit_ref, reason = mark, "trail" if stop < pos.stop_price else "stop"
                elif mark <= pos.target_price:
                    exit_ref, reason = mark, "target"
                best = min(best or pos.entry_price, mark)
                worst = max(worst or pos.entry_price, mark)
            pos.best_price, pos.worst_price = best, worst
        if not bars and not fresh_quote:
            self._exit_status.setdefault("errors", {})[sym] = "no fresh quotes or exit candles"
        if exit_ref is None:
            try:
                held = now - datetime.fromisoformat(pos.opened_at)
            except (ValueError, TypeError):
                held = timedelta(0)
            if held > timedelta(hours=max_hold):
                ticker = self._last_tickers.get(sym)
                if ticker and sym in self._quote_at and (now - self._quote_at[sym]).total_seconds() < max(60, self.s.loop_seconds * 2):
                    exit_ref, reason = self._mid(ticker, 0.0), "time"
        pos.mfe, pos.mae = self._excursions(pos, best, worst)
        if exit_ref is None:
            return
        # Close at the event time (the bar the exit was detected on), not the
        # processing time, so closed_at and the funding interval are truthful.
        event_ts = exit_at if exit_at is not None else now.timestamp()
        ticker = self._last_tickers.get(sym)
        fill = self.broker.close(
            sym, exit_ref, reason,
            exit_half_spread=self._half_spread(ticker, exit_ref),
            funding_cost=self._exit_funding_cost(pos, event_ts),
            closed_at=datetime.fromtimestamp(event_ts, timezone.utc).isoformat(),
        )
        if fill is not None:
            fill.mfe, fill.mae = self._excursions(pos, best, worst)
            self._archive_closed(pos, fill)
        else:
            # Live exit is in flight: persist the transition so a restart can
            # confirm it rather than resubmit or lose it.
            self._journal(pos, f"exit {reason}")

    def _soft_drawdown_state(self) -> tuple[bool, str]:
        """Soft guard on mark-to-market equity vs peak: pauses new entries only."""
        equity = self.broker.equity + self._unrealized()
        return drawdown_pause(equity, self._peak_equity, self.s)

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
        breached, why = self._catastrophic_state()
        if not breached:
            return
        self._flatten("liquidation")
        self.set_trading(False)
        log.error("CATASTROPHIC halt: %s — trading halted", why)

    def _flatten(self, reason: str) -> dict:
        """Close every managed position and cancel un-filled entry orders.

        Safe to call from the catastrophic guard and from the operator's
        Flatten & Halt action. Per-symbol failures never abort the rest of the
        book; the returned counts are what the dashboard reports.
        """
        result: dict = {"attempted": 0, "confirmed": 0, "submitted": 0,
                        "cancelled_entries": 0, "errors": {}}
        cancel = getattr(self.broker, "cancel_pending_entries", None)
        if self.s.live_trading and cancel is not None:
            try:
                cancelled = cancel()
                result["cancelled_entries"] = cancelled.get("cancelled", 0)
                result["errors"].update(cancelled.get("errors", {}))
            except Exception as exc:  # noqa: BLE001
                result["errors"]["pending"] = str(exc)
        for sym, pos in list(self.broker.positions.items()):
            if not is_live(pos.state):
                continue
            result["attempted"] += 1
            try:
                ticker = self._last_tickers.get(sym)
                ref = self._mid(ticker, 0.0)
                if ref <= 0:
                    if not self.s.live_trading:
                        # Never invent a flat fill at entry during a quote
                        # outage: that would report a zero-PnL liquidation.
                        result["errors"][sym] = "no usable mark; paper flatten skipped"
                        log.error("flatten %s skipped: no usable mark", sym)
                        continue
                    # Live execution prices come from the exchange; entry price
                    # is only the bookkeeping reference for the order record.
                    ref = pos.entry_price
                try:
                    funding = self._exit_funding_cost(
                        pos, datetime.now(timezone.utc).timestamp())
                except Exception as exc:  # noqa: BLE001
                    log.warning("funding estimate failed for %s (closing anyway): %s", sym, exc)
                    funding = None
                fill = self.broker.close(
                    sym, ref, reason,
                    exit_half_spread=self._half_spread(ticker, ref),
                    funding_cost=funding,
                )
                if fill is not None:
                    fill.mfe, fill.mae = self._excursions(pos, None, None)
                    self._archive_closed(pos, fill)
                    result["confirmed"] += 1
                    log.warning("LIQUIDATE %s %s %s pnl=%.2f",
                                fill.strategy, fill.side, fill.symbol, fill.pnl)
                else:
                    self._journal(pos, reason)
                    result["submitted"] += 1
            except Exception as exc:  # noqa: BLE001
                result["errors"][sym] = str(exc)
                log.warning("flatten failed for %s: %s", sym, exc)
        return result

    def strategy_view(self, execution_model: str | None = None) -> list[dict]:
        """Per-strategy metrics plus the learning allocation decision for the
        current regime. `execution_model` reads evidence from another model (the
        go-live gate reads the paper book while live rows accrue under exchange)."""
        aggregate_stats = self.store.strategy_stats(execution_model=execution_model)
        regime_stats = self.store.regime_stats(execution_model=execution_model)
        allocations = self._allocations(regime_stats)
        open_by_strategy: dict[str, int] = {}
        for p in self.broker.positions.values():
            open_by_strategy[p.strategy] = open_by_strategy.get(p.strategy, 0) + 1
        strategies = []
        for name in STRATEGIES:
            st = aggregate_stats.get(name, {"trades": 0, "wins": 0, "losses": 0, "gross_pnl": 0.0, "gross_win": 0.0, "gross_loss": 0.0, "win_rate": 0.0, "expectancy": 0.0, "profit_factor": 0.0})
            alloc = allocations[name]
            pf = st.get("profit_factor", 0.0)
            avg_r = st.get("avg_r")
            r_pf = st.get("r_profit_factor")
            roi_pf = st.get("roi_profit_factor")
            tf_rows = []
            for tf in self.s.timeframes:
                tst = self._timeframe_stats.get((name, tf))
                if not tst:
                    continue
                tf_rows.append({
                    "timeframe": tf,
                    "trades": tst.get("trades", 0),
                    "days": tst.get("active_days", 0),
                    "wins": tst.get("wins", 0),
                    "win_rate": round(tst.get("win_rate", 0.0), 3),
                    "expectancy": round(tst.get("expectancy", 0.0), 2),
                    "profit_factor": None if tst.get("profit_factor", 0.0) == float("inf")
                                      else round(tst.get("profit_factor", 0.0), 2),
                    "avg_capture": round(tst.get("avg_capture", 0.0), 3),
                    "weight_mult": round(self._tf_weights.get((name, tf), 1.0), 3),
                    "tuned": (name, tf) in self._tuning,
                })
            benched = name in self.s.bench_strategies
            strategies.append({
                "name": name,
                "endpoints": list(STRATEGIES[name].endpoints),
                "open_positions": open_by_strategy.get(name, 0),
                "max_open": self.s.max_open_per_strategy,
                "learning_trades": alloc.get("trades", 0),
                "learning_days": alloc.get("active_days", 0),
                "learning_regime": self._regime, "evidence_model": execution_model or self.execution_model,
                "consecutive_days": st.get("consecutive_days", 0),
                "last_at": st.get("last_at"),
                "stale_days": alloc.get("stale_days"),
                "trail_trigger_r": self._tuning.get(name, {}).get("trail_trigger_r", self.s.trail_trigger_r),
                "trail_distance_r": self._tuning.get(name, {}).get("trail_distance_r", self.s.trail_distance_r),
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
                "r_trades": st.get("r_trades", 0),
                "avg_r": None if avg_r is None else round(avg_r, 3),
                "r_profit_factor": (None if r_pf is None
                                    else (None if r_pf == float("inf") else round(r_pf, 2))),
                "r_win_rate": round(st.get("r_win_rate", 0.0), 3),
                "roi_profit_factor": (None if roi_pf is None
                                      else (None if roi_pf == float("inf")
                                            else round(roi_pf, 2))),
                "promotion_basis": alloc.get("metric_basis", self.s.promotion_basis),
                "avg_capture": round(st.get("avg_capture", 0.0), 3),
                "win_rate": round(st.get("win_rate", 0.0), 3),
                "expectancy": round(st.get("expectancy", 0.0), 2),
                "profit_factor": None if pf == float("inf") else round(pf, 2),
                "state": alloc["state"],
                "weight": alloc["weight"],
                "edge_state": self._edge_states.get(name, {}).get("state", "UNPROVEN"),
                "edge_cap": alloc.get("edge_cap", 1.0),
                "edge_samples": self._edge_states.get(name, {}).get("samples", 0),
                "edge_active_days": self._edge_states.get(name, {}).get("active_days", 0),
                "edge_adequate": bool(self._edge_states.get(name, {}).get("data_adequate")),
                "edge_bench_at": (bench_at.isoformat() if (bench_at := self._edge_bench_at.get(name)) else None),
                "edge_rebench_minutes": self.s.edge_rebench_minutes,
                "benched": benched,
                "reason": alloc["reason"]
                          + (" · benched: worse than random-entry null" if benched else "")
                          + (f" · edge gate: re-probing every {self.s.edge_rebench_minutes:g}m"
                             if self._edge_bench_at.get(name) else ""),
                "atr_stop_mult": round(self._tuning.get(name, {}).get("atr_stop_mult", self.s.atr_stop_mult), 3),
                "tuned": name in self._tuning,
                "timeframes": tf_rows,
                "min_sample_size": self.s.min_sample_size,
                "required_days": self.s.promotion_days,
            })
        return strategies

    def _edge_covers_cost(self, name: str) -> tuple[bool, str]:
        """Cost-aware entry gate: the strategy's realised gross edge per trade
        must clear its own realised round-trip cost by `min_edge_cost_mult`.
        Skipped until there is an adequate sample (learning must not be starved)."""
        k = self.s.min_edge_cost_mult
        if k <= 0:
            return True, ""
        st = self._aggregate_stats.get(name) or {}
        trades = st.get("trades", 0)
        if trades < self.s.min_sample_size:
            return True, ""
        avg_notional = st.get("avg_notional", 0.0) or 0.0
        if avg_notional <= 0:
            return True, ""
        gross_frac = (st.get("gross_before_cost", 0.0) / trades) / avg_notional
        cost_frac = (st.get("total_cost", 0.0) / trades) / avg_notional
        if cost_frac <= 0:
            return True, ""
        if gross_frac <= k * cost_frac:
            return False, f"edge {gross_frac * 100:.3f}% <= {k:g}x cost {cost_frac * 100:.3f}%"
        return True, ""

    def _edge_probe_due(self, name: str, now: datetime | None = None) -> bool:
        """True when a strategy previously refused by the cost gate may re-probe.
        Without this the gate deadlocks: refusing entries freezes the aggregate
        stats it reads, so the strategy could never earn its way back."""
        at = self._edge_bench_at.get(name)
        if at is None:
            return False
        now = now or datetime.now(timezone.utc)
        return (now - at).total_seconds() >= self.s.edge_rebench_minutes * 60

    def slippage_calibration(self) -> dict:
        """Configured vs measured execution cost. `optimistic` means the sim is
        charging a tighter spread than the market actually quoted (its PnL is
        therefore flattering)."""
        measured = self.store.book_spread_stats()
        m = measured.get("spread_bps") or 0.0
        snaps = measured.get("snapshots") or 0
        return {
            "configured_spread_bps": self.s.spread_bps,
            "configured_slippage_bps": self.s.slippage_bps,
            "measured_spread_bps": m,
            "measured_snapshots": snaps,
            "optimistic": bool(snaps) and self.s.spread_bps < m,
            "symbols": measured.get("symbols", {}),
        }

    def markout_evidence(self, horizons_min: tuple[int, ...] = (5, 15, 30),
                         max_snapshots: int = 2000) -> dict:
        """Post-fill markout: the signed move from each archived quote to the mid
        `h` minutes later, conditional on the quote being touched. Replaces the
        'price ran past within 3 bars' proxy, which conflated adverse selection
        with ordinary drift."""
        snaps = self.store.book_snapshots(limit=max_snapshots)
        if not snaps:
            return {"ok": False, "error": "no book archive yet"}
        by_sym: dict[str, list[dict]] = {}
        for s in snaps:
            if (s.get("best_bid") or 0) > 0 and (s.get("best_ask") or 0) > 0:
                by_sym.setdefault(s["symbol"], []).append(s)
        if not by_sym:
            return {"ok": False, "error": "no valid quotes archived"}
        res = self.s.exit_resolution
        res_sec = RES_SECONDS.get(res, 300)

        def _epoch(iso: str) -> float:
            try:
                return datetime.fromisoformat(iso).timestamp()
            except (TypeError, ValueError):
                return 0.0

        all_times = [_epoch(s["at"]) for g in by_sym.values() for s in g if _epoch(s["at"]) > 0]
        if not all_times:
            return {"ok": False, "error": "no usable quote timestamps"}
        start = int(min(all_times)) - 60
        end = int(max(all_times)) + max(horizons_min) * 60 + res_sec + 60
        try:
            bars_by_sym = self.market.candles_since(list(by_sym), res, start, end)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"candles unavailable: {exc}"}

        acc: dict[int, dict[str, list[float]]] = {
            h: {"buy": [], "sell": []} for h in horizons_min}
        for sym, group in by_sym.items():
            bars = sorted(bars_by_sym.get(sym) or [], key=lambda b: float(b.get("time", 0)))
            if not bars:
                continue
            ctimes = [float(b["time"]) + res_sec for b in bars]
            for s in group:
                t = _epoch(s["at"])
                if t <= 0:
                    continue
                bid, ask = float(s["best_bid"]), float(s["best_ask"])
                for h in horizons_min:
                    target = t + h * 60
                    j = bisect.bisect_left(ctimes, target)
                    if j >= len(bars):
                        continue
                    mid_after = float(bars[j]["close"])
                    if mid_after <= 0:
                        continue
                    window = bars[bisect.bisect_right(ctimes, t):j + 1]
                    if any(float(b["low"]) <= bid for b in window):
                        acc[h]["buy"].append((mid_after - bid) / bid * 10_000.0)
                    if any(float(b["high"]) >= ask for b in window):
                        acc[h]["sell"].append((ask - mid_after) / ask * 10_000.0)

        horizons: dict[str, dict] = {}
        for h in horizons_min:
            buy, sell = acc[h]["buy"], acc[h]["sell"]
            bm = sum(buy) / len(buy) if buy else None
            sm = sum(sell) / len(sell) if sell else None
            vals = [v for v in (bm, sm) if v is not None]
            markout = sum(vals) / len(vals) if vals else 0.0
            horizons[str(h)] = {
                "buy_markout_bps": None if bm is None else round(bm, 2),
                "sell_markout_bps": None if sm is None else round(sm, 2),
                "markout_bps": round(markout, 2),
                "adverse_selection_bps": round(max(0.0, -markout), 2),
                "buy_fills": len(buy), "sell_fills": len(sell),
            }
        primary = horizons[str(horizons_min[len(horizons_min) // 2])]
        return {"ok": True, "resolution": res, "horizons_min": list(horizons_min),
                "adverse_selection_bps": primary["adverse_selection_bps"],
                "horizons": horizons}

    def maker_calibration(self, max_snapshots: int = 2000) -> dict:
        """Measured maker fill probability (touch) and adverse selection (markout)
        from the book archive, to replace the configured prior."""
        ev = self.maker_evidence(max_snapshots)
        mo = self.markout_evidence(max_snapshots=max_snapshots)
        if not ev.get("ok") and not mo.get("ok"):
            return {"ok": False, "error": ev.get("error") or mo.get("error"),
                    "source": "configured",
                    "fill_prob": self.s.maker_fill_prob,
                    "adverse_selection_bps": self.s.maker_adverse_selection_bps,
                    "configured_fill_prob": self.s.maker_fill_prob,
                    "configured_adverse_selection_bps": self.s.maker_adverse_selection_bps,
                    "markout": mo, "symbols": {}}
        if ev.get("ok"):
            fill = (ev.get("buy_fill_prob", 0.0) + ev.get("sell_fill_prob", 0.0)) / 2.0
            buy_fill = ev.get("buy_fill_prob", 0.0)
            sell_fill = ev.get("sell_fill_prob", 0.0)
        else:
            # No touch archive: the fill side falls back to the configured prior,
            # so report that rather than 0.0 (which reads as "never fills").
            fill = buy_fill = sell_fill = self.s.maker_fill_prob
        # Adverse selection must come from markout; the touch-based "run past"
        # proxy is not adverse selection (it is bounded below by volatility and
        # always looks large), so when markout is unavailable fall back to the
        # configured prior rather than to that proxy.
        adverse = (mo.get("adverse_selection_bps") if mo.get("ok")
                   else self.s.maker_adverse_selection_bps)
        return {
            "ok": True, "source": "measured" if ev.get("ok") else "markout-only",
            "fill_prob": round(fill, 4),
            "buy_fill_prob": buy_fill,
            "sell_fill_prob": sell_fill,
            "adverse_selection_bps": round(float(adverse or 0.0), 2),
            "adverse_selection_source": "markout" if mo.get("ok") else "configured",
            "snapshots": ev.get("snapshots", 0),
            "configured_fill_prob": self.s.maker_fill_prob,
            "configured_adverse_selection_bps": self.s.maker_adverse_selection_bps,
            "markout": mo,
            "symbols": ev.get("symbols", {}),
        }

    def maker_view_cached(self, ttl_seconds: float = 600.0) -> dict:
        """Non-blocking maker evidence + calibration. Both fetch candles for the
        whole book (tens of seconds), so they are measured on a background thread
        and the last value (or a 'warming' marker) is returned immediately. This
        keeps the dashboard's `/api/maker` fast instead of timing out."""
        now = time.monotonic()
        if self._maker_view is not None and (now - self._maker_view_at) < ttl_seconds:
            return self._maker_view
        if not self._maker_view_running:
            self._maker_view_running = True
            threading.Thread(target=self._maker_view_refresh, daemon=True).start()
        if self._maker_view is not None:
            return self._maker_view
        return {"ok": False, "source": "warming", "note": "measuring maker evidence…",
                "calibration": {"ok": False, "source": "warming"}}

    def _maker_view_refresh(self) -> None:
        try:
            ev = self.maker_evidence()
            cal = self.maker_calibration()
            self._maker_view = {**ev, "calibration": cal}
        except Exception as exc:  # noqa: BLE001
            self._maker_view = {"ok": False, "error": str(exc), "source": "error",
                                "calibration": {"ok": False, "error": str(exc)}}
        self._maker_view_at = time.monotonic()
        self._maker_view_running = False

    def _paper_evidence_model(self) -> str:
        """The simulated model paper evidence accrues under. Live execution is
        stamped `exchange`, which is empty until a live trade closes, so the
        go-live gate must read the paper book that justified arming live at all."""
        return f"{self.s.fill_mode}_sim"

    def go_live_status(self) -> dict:
        """Evidence criteria that must hold before live capital is armed. Each
        is a hard requirement; the engine blocks new live entries while any is
        unmet (exits still run). Surfaced on the dashboard so it is never a
        mystery why live is quiet. In live mode the strategy/PnL criteria are
        evaluated against the paper evidence model, not `exchange` (which cannot
        have closed trades yet because the gate is blocking them)."""
        evidence_model = self._paper_evidence_model() if self.s.live_trading else self.execution_model
        if evidence_model == self.store.execution_model:
            strategies = self.strategy_view()
            sample = self.store.learning_sample()
            regime_stats = self.store.regime_stats()
        else:
            strategies = self.strategy_view(execution_model=evidence_model)
            sample = self.store.learning_sample(execution_model=evidence_model)
            regime_stats = self.store.regime_stats(execution_model=evidence_model)
        active = [s["name"] for s in strategies if s["state"] == "active" and not s["benched"]]
        regimes_covered = len({reg for (_n, reg), st in regime_stats.items()
                               if (st.get("trades") or 0) >= self.s.min_sample_size})
        wfo = self.walk_forward_latest() or {}
        beats_null = any(bool((st or {}).get("beats_null"))
                         for st in (wfo.get("strategies") or {}).values())
        wfo_mt = wfo.get("multiple_testing") or {}
        sr_std = float(wfo_mt.get("trial_sharpe_std") or 0.0)
        n_trials = max(int(wfo_mt.get("n_trials") or 0), int(self.s.go_live_trial_count))
        dsrs: list[float] = []
        for st in (wfo.get("strategies") or {}).values():
            mt = (st or {}).get("multiple_testing") or {}
            if mt.get("sharpe") is not None:
                dsrs.append(lab_stats.deflated_sharpe_from_moments(mt, n_trials, sr_std)
                            ["deflated_sharpe"])
            else:
                dsrs.append(float(mt.get("deflated_sharpe") or 0.0))
        best_dsr = max(dsrs) if dsrs else 0.0
        # Both sides of the PnL criterion must use the same epoch scope as the
        # sample/regime criteria. Lifetime PnL made the gate impossible to pass
        # on old history while the sample it compared against was post-reset.
        realized = self.store.realized_pnl(evidence_model, since_epoch=True)
        criteria = {
            "active_strategy": bool(active),
            "sample_days": (sample.get("days") or 0) >= self.s.promotion_days,
            "regimes_covered": regimes_covered >= 2,
            "walk_forward_beats_null": beats_null,
            "deflated_sharpe": best_dsr >= self.s.go_live_min_dsr,
            "paper_pnl_positive": realized > 0,
        }
        if self.s.live_trading:
            criteria["preflight_ok"] = bool(self.live_preflight().get("ready"))
        return {
            "ready": all(criteria.values()),
            "criteria": criteria,
            "evidence_model": evidence_model,
            "active_strategies": active,
            "regimes_covered": regimes_covered,
            "realized_pnl": round(realized, 2),
            "best_deflated_sharpe": round(best_dsr, 4),
            "min_deflated_sharpe": round(float(self.s.go_live_min_dsr or 0.0), 4),
            "dsr_trials": n_trials,
            "pnl_scope": "since learning reset",
            "required_days": self.s.promotion_days,
            "enforced": bool(self.s.require_go_live_gate),
            "canary_risk_scale": self.s.live_risk_scale,
        }

    def hypotheses_view(self) -> list[dict]:
        """Pre-registered research claims and their current verdicts."""
        return self.store.hypotheses()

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
        if self.s.trail_distance_r > 0 and self.s.reward_risk > 0 and self.s.trail_trigger_r > self.s.reward_risk:
            q.append({"id": "trail_unreachable",
                      "label": "Trailing stop activates beyond the target",
                      "detail": f"trail trigger {self.s.trail_trigger_r}R > target "
                               f"{self.s.reward_risk}R — ordinary trades exit at the stop/target "
                               "before trailing can engage; lower trail_trigger_r or widen reward_risk"})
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
            "ok": bool(db["ok"]) and not breached and not self._exit_status.get("errors")
                  and (not self.s.live_trading or bool(self._reconcile_status.get("ok"))),
            "db": db,
            "feed": self.feed.summary(),
            "delta": self.desk.summary(),
            "universe": len(self.market.symbols()),
            "evidence_model": self.execution_model,
            "learning_model": self.store.learning_model(),
            "model_drift": self.store.model_drift(),
            "explore_epsilon": self.s.explore_epsilon,
            "promotion_basis": self.s.promotion_basis,
            "isolated_positions": [r for r in self.store.load_positions(_RECOVERABLE)
                                   if r["venue"] != self.broker.venue or r["execution_model"] != self.execution_model],
            "learning_epoch": self.store.learning_epoch(),
            "learning_sample": self.store.learning_sample(),
            "last_pass_at": self.last_pass_at.isoformat() if self.last_pass_at else None,
            "data_age_seconds": data_age,
            "last_reconcile_at": self._reconcile_status.get("at"),
            "reconcile_ok": self._reconcile_status.get("ok"),
            "protection": self._protection_status,
            "heartbeat": self._heartbeat_status,
            "broker_last_error": getattr(self.broker, "last_error", None),
            "exit_management": dict(self._exit_status),
            "reserved_notional": sum(p.notional for p in self.broker.positions.values()
                                     if not is_live(p.state) and not is_terminal(p.state)),
            "open_positions": sum(1 for p in self.broker.positions.values() if is_live(p.state)),
            "pending_orders": pending,
            "unknown_orders": unknown,
            "unknown_detail": unknown_detail,
            "reconcile_conflicts": conflicts,
            "external_positions": external,
            "live_preflight": self.live_preflight(),
            "go_live": self.go_live_status(),
            "slippage_calibration": self.slippage_calibration(),
            "equity": round(self.broker.equity, 2),
            "total_equity": round(equity, 2),
            "peak_equity": round(self._peak_equity, 2),
            "drawdown_headroom": round(equity - self._peak_equity *
                                       (1.0 - self.s.max_drawdown_from_peak_pct), 2),
            "derisked": self._derisked,
            "soft_drawdown_reason": self._soft_drawdown_state()[1] or None,
            "catastrophic_breach": breached,
            "catastrophic_reason": breach_reason,
            "cooldowns": [
                {"strategy": n, "symbol": s, "until": dt.isoformat()}
                for (n, s), dt in self._cooldown_until.items() if dt > now
            ],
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
            "run_past_bps": adverse_bps,
            "symbols": out,
            "configured": {
                "fill_prob": self.s.maker_fill_prob,
                "adverse_selection_bps": self.s.maker_adverse_selection_bps,
            },
            "note": "Fill probability is touch-based. `run_past_bps` is the average "
                    "excursion through the quote over 3 bars — NOT adverse selection "
                    "(it grows with volatility); true adverse selection is the markout "
                    "in Engine.maker_calibration.",
        }

    def snapshot(self) -> dict:
        strategies = self.strategy_view()

        positions: list[dict] = []
        pending: list[dict] = []
        unrealized_total = 0.0
        run_unrealized_total = 0.0
        now = datetime.now(timezone.utc)
        for sym, p in self.broker.positions.items():
            ticker = self._last_tickers.get(sym)
            mark = self._mid(ticker, p.entry_price)
            direction = 1.0 if p.side == "long" else -1.0
            upl = (mark - p.entry_price) * direction * p.qty * p.contract_value if is_live(p.state) else 0.0
            unrealized_total += upl
            if getattr(p, "learning_eligible", True):
                run_unrealized_total += upl
            capital = p.original_notional or p.notional
            initial_risk = abs(p.entry_price - p.stop_price) * (
                p.original_qty or p.qty) * p.contract_value
            try:
                hold_seconds = max(0.0, (now - datetime.fromisoformat(p.opened_at)).total_seconds())
            except (TypeError, ValueError):
                hold_seconds = 0.0
            row = {
                "symbol": sym, "strategy": p.strategy, "side": p.side, "qty": p.qty,
                "entry": round(p.entry_price, 4), "mark": round(mark, 4),
                "stop": round(p.stop_price, 4), "target": round(p.target_price, 4),
                "notional": round(p.notional, 2), "upl": round(upl, 2),
                "mfe": p.mfe, "mae": p.mae, "funding_cost": p.funding_cost,
                "capital": round(capital, 2),
                "initial_risk": round(initial_risk, 2),
                "risk_pct_equity": (round(initial_risk / self.broker.equity * 100.0, 3)
                                    if self.broker.equity else 0.0),
                "stop_distance_pct": (round(abs(p.entry_price - p.stop_price)
                                            / p.entry_price * 100.0, 3)
                                      if p.entry_price else 0.0),
                "to_stop_pct": (round(abs(mark - p.stop_price) / mark * 100.0, 3)
                                if mark else 0.0),
                "to_target_pct": (round(abs(p.target_price - mark) / mark * 100.0, 3)
                                  if mark else 0.0),
                "roi_pct": (round(upl / p.notional * 100.0, 3) if p.notional else 0.0),
                "r_now": (round(upl / initial_risk, 3) if initial_risk > 0 else None),
                "mfe_pct": round(p.mfe / capital * 100.0, 3) if capital else 0.0,
                "mae_pct": round(p.mae / capital * 100.0, 3) if capital else 0.0,
                "hold_seconds": round(hold_seconds, 1),
                "funding_source": p.funding_source, "timestamp_source": p.timestamp_source,
                "original_qty": p.original_qty, "filled_qty": p.filled_qty,
                "entry_pending": p.entry_pending, "original_notional": p.original_notional,
                "reason": p.reason, "opened_at": p.opened_at,
                "state": p.state, "venue": p.venue, "client_id": p.client_id,
                "kind": p.kind, "execution_model": p.execution_model,
                "learning_eligible": p.learning_eligible,
                "exchange_order_id": p.exchange_order_id,
                "stop_order_id": p.stop_order_id,
                "stop_order_price": p.stop_order_price,
                "stop_protected_qty": p.stop_protected_qty,
                "stop_error": p.stop_error,
                "exchange_stop": bool(p.stop_order_id),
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
            "evidence_model": self.execution_model,
            "learning_model": self.store.learning_model(),
            "model_drift": self.store.model_drift(),
            "actions": self.actions_view(),
            "run": self.run_view(run_unrealized_total,
                                 self.broker.equity + unrealized_total),
            "isolated_positions": [r for r in self.store.load_positions(_RECOVERABLE)
                                   if r["venue"] != self.broker.venue or r["execution_model"] != self.execution_model],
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
            "realized": round(self.store.realized_pnl(self.execution_model, since_epoch=True), 2),
            "realized_cash": self.store.realized_cash_summary(self.execution_model, since_epoch=True),
            "unrealized": round(unrealized_total, 2),
            "total_equity": round(self.broker.equity + unrealized_total, 2),
            "open_positions": len(positions),
            "universe": self.market.symbols(),
            "wallet": self.wallet_view(),
            "reconcile": self._reconcile_status,
            "protection": self._protection_status,
            "heartbeat": self._heartbeat_status,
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
            "hypotheses": self.hypotheses_view(),
            # The edge view is served on demand by /api/edges (the Edge tab); it
            # is not embedded in the 3s snapshot, which keeps the polled payload
            # small (it was ~half the response).
            "regime": self._regime,
            "regime_confidence": round(self._regime_confidence, 3),
            "regime_stats": {f"{k[0]}||{k[1]}": v for k, v in self._regime_stats.items()},
            "questions": self._questions(costs, excursions, strategies),
            "last_pass_at": self.last_pass_at.isoformat() if self.last_pass_at else None,
            "delta": self.desk.summary(),
            "feed": self.feed.summary(),
        }
