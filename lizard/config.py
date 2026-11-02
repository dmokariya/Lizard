from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    delta_base_url: str = "https://api.india.delta.exchange"
    api_key: str = ""
    api_secret: str = ""
    proxy_url: str = ""

    # Live trading: Delta's mutating endpoints (orders, positions, transfers,
    # margin, MMP) are only callable when this is explicitly enabled.
    live_trading: bool = False
    # Live execution adapter. Orders carry a unique client_order_id so a restart
    # can adopt an in-flight order instead of resubmitting it; fills are only
    # ever taken from the exchange's order/fill records, never inferred from LTP.
    order_prefix: str = "lz"
    live_order_type: str = "market_order"
    live_time_in_force: str = "ioc"
    # Grace before an order that never appeared in the order list is verified
    # against Delta by client id: a proven-absent entry is rolled back as
    # REJECTED, an unreadable broker keeps it owned as UNKNOWN.
    order_confirm_timeout_seconds: int = 300
    # Offline protection. Once a LIVE entry is confirmed, a reduce-only stop
    # order is placed on Delta at the position's stop, so the stop survives this
    # process going offline. The adapter cancels/replaces it as the position
    # changes and recognises an exchange stop fill as a normal exit.
    exchange_stop_enabled: bool = True
    exchange_stop_trigger_method: str = "mark_price"
    # Deadman heartbeat for resting ENTRY orders only. Delta's deadman can
    # cancel orders but cannot close positions, so it is scoped to symbols that
    # still have an un-filled entry; expiry cancels those entries and never
    # touches the protective stop of a filled position (one position/symbol).
    heartbeat_enabled: bool = True
    heartbeat_id: str = "lizard-entry-guard"
    # Must exceed several engine loops: a missed ack while the process is alive
    # would cancel a resting entry. The engine acks once per pass.
    heartbeat_ttl_ms: int = 120000
    heartbeat_unhealthy_count: int = 1

    # WebSocket market/account feed.
    feed_enabled: bool = True
    ws_public_url: str = "wss://public-socket.india.delta.exchange"
    ws_private_url: str = "wss://socket.india.delta.exchange"
    ws_proxy_url: str = ""  # falls back to DELTA_PROXY_URL when empty
    feed_symbols: tuple[str, ...] = ("BTCUSD", "ETHUSD")

    db_path: str = str(ROOT / "lizard.db")
    log_path: str = str(ROOT / "lizard.log")
    port: int = 4002

    # Paper account. `starting_equity` is the initial wallet balance; the broker
    # sizes every position from the live wallet (equity), so it can only trade
    # what is actually in the wallet.
    starting_equity: float = 10_000.0
    taker_fee: float = 0.0005
    maker_fee: float = 0.0002
    # Execution model for PAPER. "taker" crosses the spread and pays market
    # impact, matching the live adapter which sends market orders — so paper is
    # measured on the same conservative execution the live path would get. This
    # is the default and the truthful book. "maker" posts passive orders at the
    # near quote (lower fee, earns the spread) and is THEORETICAL only: it must
    # not be read as edge because it does not assume every posted quote fills —
    # the credit is scaled by `maker_fill_prob` and reduced by
    # `maker_adverse_selection_bps` per side (conservative priors, not
    # measurements; see Engine.maker_evidence). Use maker to compare, not to
    # judge profitability.
    fill_mode: str = "taker"
    maker_fill_prob: float = 0.5      # fraction of posted quotes assumed to fill
    maker_adverse_selection_bps: float = 1.0  # modeled adverse selection per side
    slippage_bps: float = 3.0       # market-impact slippage per side (taker only)
    spread_bps: float = 5.0         # fallback half-spread per side when no book quote
    funding_interval_hours: float = 8.0

    # Exploration / risk.
    risk_pct: float = 0.02          # max risk per trade.
    risk_cap_pct: float = 0.02
    reward_risk: float = 1.0        # sweep: 2R targets were unreachable (11% hit rate)
    # Hard cap enforced by pretrade_check. The leverage bound is the practical
    # limit at the default notional_frac; this is the emergency count guard.
    max_open_positions: int = 100
    max_per_strategy: int = 20         # new opens per strategy per pass
    max_open_per_strategy: int = 6     # global cap on a strategy's open positions
    max_random_positions: int = 3      # cap on baseline (RandomScout) positions
    random_reserve: int = 1            # slots held back so the baseline can sample
    # Target notional per position as a fraction of equity (0.25).
    # With max_total_leverage=5 the book can hold up to 20 positions
    # at this size; the leverage bound, not a position count, limits it.
    notional_frac: float = 0.25
    max_total_leverage: float = 5.0
    # Soft drawdown guard: when mark-to-market equity is this far below its peak,
    # stop opening new positions (existing ones are still managed and exited).
    # It is a graduated, self-clearing de-risk step, distinct from the hard
    # flatten in `max_drawdown_from_peak_pct`.
    max_drawdown_pct: float = 0.25
    # Catastrophic limits, enforced before every open against current marks and
    # peak equity. They are deliberately generous so normal sizing never trips
    # them, but a bug, a bad fill or a gap cannot take the whole account. At the
    # default 5x gross leverage the soft pause is a ~5% adverse book move and
    # the hard flatten a ~9% move; lower `max_total_leverage` to make them safer,
    # not these floors.
    max_position_notional_frac: float = 0.35   # hard cap on one position vs equity
    max_symbol_notional_frac: float = 0.50     # all strategies' exposure to one symbol
    max_risk_per_trade_pct: float = 0.02       # hard cap on stop-distance loss
    max_drawdown_from_peak_pct: float = 0.45   # flatten + halt from equity high-water mark
    min_equity_frac: float = 0.25              # absolute floor as a fraction of starting equity

    # Exits.
    exit_resolution: str = "5m"
    # Trailing stop. DISABLED by default (0): with a 1R target, a trigger above
    # 1R can never fire (price reaches the target first) and a trigger below it
    # clips winners before the target, so the coherent policy for this geometry
    # is a hard 1R target plus the ATR stop. The self-tuner may still enable
    # trailing (positive values) for a robust, low-capture strategy; an enabled
    # trigger must stay <= reward_risk to be reachable.
    trail_trigger_r: float = 0.0
    trail_distance_r: float = 0.0

    # Entry filters (cost-aware). `reentry_cooldown_min` pauses a strategy-symbol
    # pair after an exit so chop is not re-entered on the way out; RandomScout is
    # exempt (its job is to sample without assumptions). `min_risk_cost_mult`
    # requires the stop distance to be at least N x the round-trip cost
    # (fees + slippage + spread), so trades too small to overcome costs are skipped.
    reentry_cooldown_min: int = 15
    min_risk_cost_mult: float = 8.0
    # Persistent-spread gate: refuse new entries whose symbol's measured quoted
    # spread (book archive) exceeds this, because the round-trip cost of a wide
    # book cannot be overcome. Symbols with no measurement are still admitted so
    # they can be sampled. 0 = off.
    max_spread_bps: float = 8.0
    # Cost-aware edge gate. A strategy that already has an adequate sample must
    # show a realised gross edge per trade that clears its own realised
    # round-trip cost by this multiple, or it is refused new entries. 0 = off.
    min_edge_cost_mult: float = 1.5
    # A strategy refused by the edge gate is re-sampled one entry at a time every
    # this many minutes (at the exploration weight), so a recovery in the market
    # or a strategy tweak can re-open the gate instead of a permanent bench.
    edge_rebench_minutes: float = 360.0
    # Go-live gate: refuse new LIVE entries until the evidence criteria are met
    # (see Engine.go_live_status). Paper/live-shared management is unaffected.
    require_go_live_gate: bool = True
    # The best strategy's Deflated Sharpe must reach this before live arming.
    go_live_min_dsr: float = 0.95
    # The DSR must deflate for the whole search, not only the strategies in the
    # current replay. This is the number of independent trials the operator has
    # effectively run (parameter sweep variants + windows + strategy selection);
    # the gate uses at least this many trials.
    go_live_trial_count: int = 32
    # Canary sizing for live capital: scale live risk and cap live notional so
    # the first live trades stay small until live evidence matches paper.
    live_risk_scale: float = 0.05
    live_max_notional: float = 0.0

    # Universe.
    universe_size: int = 50
    min_turnover_usd: float = 1_000_000.0
    contract_types: tuple[str, ...] = ("perpetual_futures",)

    # Timeframes / bars. A strategy runs its generator on every timeframe here
    # and the engine takes the first signal that clears the cost gate, so a
    # too-tight short-timeframe signal falls through to the next one.
    timeframes: tuple[str, ...] = ("5m", "15m", "30m", "1h", "2h")
    # Regime detection and contextual features used to be positional
    # (`timeframes[0]` / `timeframes[-1]`). Pin them by name so adding 5m (whose
    # 300 bars span only ~25h) cannot silently starve the trend-MA window.
    regime_timeframe: str = "1h"
    context_timeframe: str = "1h"
    bar_limit: int = 300
    # Per-timeframe throttle: a bar size whose own settled evidence is losing is
    # down-weighted (and, in selection, skipped in favour of a healthier one).
    # This is a lighter gate than promotion — it only reduces risk and is
    # reversible — so it can act after this many consecutive days rather than the
    # full `promotion_days`, which otherwise let a bleeding 5m run for 10 days.
    tf_throttle_days: int = 2
    # Signal candles are re-fetched every pass today; they barely change at
    # 15m/1h, so cache them per (resolution, symbol). 0 = auto (a quarter of the
    # timeframe, min 60s). Exit candles (candles_since) are never cached.
    candle_cache_seconds: int = 0
    max_holding_hours: float = 24.0
    # Local UTC offset in hours used for the PnL and learning calendar day.
    # 0 = UTC; set 5.5 for IST (UTC+05:30). The day rolls at local midnight,
    # i.e. the UTC instant is local-midnight minus this offset.
    pnl_day_offset_hours: float = 0.0

    # Learning. A strategy must take at least `min_sample_size` trades spread
    # over `promotion_days` consecutive calendar days before it can be promoted
    # or demoted; until then it stays in `learning` and keeps trading.
    min_sample_size: int = 10
    promotion_days: int = 10
    # Promotion metric. `r` ranks by net R-multiple (net PnL / initial risk),
    # `roi` by net return on invested notional, and `dollar` by net dollar
    # expectancy. R is the default because it is invariant to position size and
    # stop width. ROI stays visible beside it for comparison.
    promotion_basis: str = "r"
    promote_expectancy: float = 0.0
    promote_r_expectancy: float = 0.0
    promote_roi_pct: float = 0.0
    promote_profit_factor: float = 1.2
    explore_weight: float = 0.05    # benched strategies keep sampling at this weight
    learning_weight: float = 0.25   # unproven strategies trade at this weight while sampling
    # Epsilon-greedy exploration: while a (strategy, regime) pair is still
    # learning, this fraction of its entries are random coin-flip trades so it
    # samples the market before committing to its own signal. Exploration is
    # tagged EXPLORATION, sized at `explore_weight`, isolated from the owning
    # strategy's performance, and disabled on live capital unless explicitly
    # enabled. Kept small: every exploration trade is excluded from the
    # strategy's own sample, so a high epsilon directly slows promotion.
    explore_epsilon: float = 0.05
    exploration_live_enabled: bool = False
    # Null-prior bench: strategies whose walk-forward expectancy is reliably
    # worse than random coin-flip entries with the same exits/sizing/regime gates.
    # Re-derived after the multi-timeframe/exit redesign by the multi-seed null
    # study (`scripts/derive_bench.py`, 43 sym, 30d, 15m-2h, 6 seeds, z<=-1σ):
    # RSISwing -10.6σ, LiquiditySweep -5.6σ, BreakoutBlitz -3.3σ,
    # VolumeProfile -1.2σ. The old 15m-only list is obsolete — notably TrendTrail
    # is now +7.2σ *above* null (not benched). They take no new positions but
    # still manage and exit whatever they hold. Empty = nothing benched.
    bench_strategies: tuple[str, ...] = ("RSISwing", "LiquiditySweep", "BreakoutBlitz", "VolumeProfile")
    funding_refresh_seconds: int = 3600  # funding-rate history cache TTL
    funding_zscore_period: int = 20  # lookback for "extreme" funding detection
    funding_zscore: float = 1.5      # fade funding only beyond this many std devs
    funding_fade_rate: float = 0.02  # absolute fallback when history is unavailable
    funding_stop_mult: float = 6.0   # carry trades hold with a wide stop to collect funding
    funding_holding_hours: float = 72.0  # FundingFarmer holds through multiple settlements

    # Edge research / dislocation hunter. Every evaluated signal (taken and
    # rejected) is persisted with its decision-time context, then forward
    # outcomes are measured at fixed horizons independent of whether the trade
    # was taken. An evidence state machine classifies each strategy and a
    # bounded cap scales allocation inside the existing hard risk limits.
    edge_research_enabled: bool = True
    edge_min_sample: int = 30          # resolved forward samples before any state
    edge_min_days: int = 5             # active calendar days before any state
    edge_min_bucket: int = 8           # min n for a conditional-expectancy bucket
    edge_pf_promising: float = 1.1
    edge_pf_validating: float = 1.2
    edge_pf_edge: float = 1.3
    edge_slippage_stress_bps: float = 3.0  # extra cost the edge must survive
    edge_resolve_seconds: int = 300        # throttle forward-outcome resolution
    edge_resolve_horizon_hours: float = 4.0
    edge_resolve_lookup_hours: float = 72.0
    edge_resolve_limit: int = 1000       # per pass; headroom to drain a backlog after sleep
    # Rebuild the expensive edge research view (all resolved candidates,
    # conditional tables, family lift) only when new evidence resolved or at
    # most this often. State/classification still updates on new evidence, so
    # allocation is never stale beyond one resolution cycle.
    edge_recompute_seconds: int = 300
    candidate_dedupe_min: int = 30     # one candidate per strategy/symbol/side per window
    candidate_log_limit: int = 50000
    # Allocation caps per evidence state (fraction of the normal max weight).
    edge_weight_unproven: float = 0.25
    edge_weight_promising: float = 0.5
    edge_weight_validating: float = 0.75
    edge_weight_edge: float = 1.0
    edge_weight_degraded: float = 0.25
    edge_weight_rejected: float = 0.05

    # Indicators.
    atr_period: int = 14
    rsi_period: int = 14
    fast_ma: int = 20
    slow_ma: int = 50
    trend_ma: int = 200
    breakout_lookback: int = 20
    zscore_period: int = 20
    bb_period: int = 20
    bb_std: float = 2.0
    atr_stop_mult: float = 3.0
    # Self-tuning: a strategy whose realised capture (net PnL / MFE) falls below
    # `tune_target_capture` widens its ATR stop (giving winners room), and one
    # above it tightens the stop (locking profit sooner). Bounded by the min/max
    # so adaptation is gradual and reversible. Tuning only engages on a robust
    # sample (`tune_min_trades` spread over `tune_min_span_days`), not on the
    # handful of trades that satisfy the promotion gate.
    tune_target_capture: float = 0.5
    tune_min_mult: float = 1.0
    tune_max_mult: float = 3.5
    tune_min_trades: int = 40
    tune_min_span_days: int = 5

    # Cross-sectional relative momentum: long the K strongest and short the K
    # weakest symbols by `cross_sectional_lookback`-bar return, so the book bets
    # on relative strength rather than absolute direction.
    cross_sectional_k: int = 3
    cross_sectional_lookback: int = 20
    # Order-book L1 imbalance threshold: |bid_size - ask_size| / (bid+ask) above
    # this is read as short-term directional pressure.
    orderflow_imbalance: float = 0.6
    # Liquidity sweep: a bar must take out the prior `sweep_lookback`-bar extreme
    # and close back inside it (stop-hunt reversal).
    sweep_lookback: int = 24
    # Volume profile: volume-at-price over `volume_profile_lookback` bars binned
    # into `volume_profile_bins`; `value_area_fraction` of volume defines the
    # value area the price is faded back toward.
    volume_profile_lookback: int = 96
    volume_profile_bins: int = 24
    value_area_fraction: float = 0.70
    # Anchored VWAP: anchored this many bars back; a close crossing it is read as
    # control changing hands.
    vwap_anchor_bars: int = 48
    # Backtest: walk-forward replay over `backtest_days` of history at the
    # primary timeframe, sizing each synthetic trade at `backtest_notional`.
    backtest_days: int = 30
    backtest_notional: float = 1000.0
    # Used when `backtest_timeframes` is empty (single-resolution replay).
    backtest_resolution: str = "15m"
    # Optional multi-timeframe replay that mirrors the live decision path (each
    # symbol evaluated on every bar size, first signal past the cost gate wins).
    # Empty = single-resolution replay at `backtest_resolution`. Default to the
    # timeframes live actually trades so walk-forward/deflated-Sharpe evidence
    # measures the traded configuration; 5m is excluded because its realised edge
    # is negative (the live engine throttles and skips it).
    backtest_timeframes: tuple[str, ...] = ("15m", "30m", "1h", "2h")
    # Multi-fold walk-forward over the same real history: the window is split
    # into contiguous time segments scored independently (consistency across
    # periods), each compared against a random-entry null baseline.
    wfo_folds: int = 3
    wfo_null_seeds: int = 1
    # Archive top-of-book snapshots for future microstructure backtests. The
    # table is pruned to `book_snapshot_limit` rows so continuous local
    # operation cannot grow the database without bound.
    book_archive_seconds: int = 300
    book_snapshot_limit: int = 200000
    # Opportunity funnel / rejected-signal evidence: bounded history so the
    # database stays lightweight while still answering "why no trade?".
    funnel_history_limit: int = 500
    rejection_log_limit: int = 5000

    # Local disaster-recovery backup of the non-secret SQLite state. Snapshots
    # are written to `backup_dir` (never the live DB path) once per day at/after
    # `backup_hour` local time, with bounded tiered retention.
    backup_enabled: bool = True
    backup_dir: str = str(Path.home() / "TradingBackups" / "Lizard")
    backup_hour: int = 3
    backup_daily_keep: int = 7
    backup_weekly_keep: int = 4
    backup_monthly_keep: int = 6

    loop_seconds: int = 30
    universe_refresh_seconds: int = 1800
    account_refresh_seconds: int = 300
    fetch_workers: int = 8


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


def _env_list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.getenv(name)
    if raw is None:
        return default
    parts = tuple(part.strip() for part in raw.split(",") if part.strip())
    return parts or default


def load_settings() -> Settings:
    load_dotenv(ROOT / ".env")
    # Optional experiment profile, loaded only when the process is explicitly
    # started with LIZARD_RUN_PROFILE. This keeps a pre-registered run's knobs
    # out of the everyday config (and out of the test suite) while still being a
    # single reviewable, secret-free file that the supervisor can activate.
    profile = os.getenv("LIZARD_RUN_PROFILE")
    if profile:
        path = Path(profile)
        if not path.is_absolute():
            path = ROOT / path
        if path.exists():
            load_dotenv(path, override=True)
    base = Settings(
        delta_base_url=os.getenv("DELTA_BASE_URL", "https://api.india.delta.exchange"),
        api_key=os.getenv("DELTA_API_KEY", ""),
        api_secret=os.getenv("DELTA_API_SECRET", ""),
        proxy_url=os.getenv("DELTA_PROXY_URL", ""),
        live_trading=_env_bool("DELTA_LIVE_TRADING", False),
        feed_enabled=_env_bool("LIZARD_FEED", True),
        ws_public_url=os.getenv("DELTA_WS_PUBLIC_URL", "wss://public-socket.india.delta.exchange"),
        ws_private_url=os.getenv("DELTA_WS_PRIVATE_URL", "wss://socket.india.delta.exchange"),
        ws_proxy_url=os.getenv("DELTA_WS_PROXY_URL", ""),
        port=_env_int("LIZARD_PORT", 4002),
        # Execution model and universe are tunable without a code change so the
        # operator can gather evidence before widening them.
        fill_mode=os.getenv("LIZARD_FILL_MODE", "taker").strip().lower() or "taker",
        universe_size=_env_int("LIZARD_UNIVERSE_SIZE", 50),
        min_turnover_usd=_env_float("LIZARD_MIN_TURNOVER_USD", 1_000_000.0),
        exploration_live_enabled=_env_bool("LIZARD_EXPLORATION_LIVE", False),
        explore_epsilon=_env_float("LIZARD_EXPLORE_EPSILON", base_default("explore_epsilon")),
        # Risk / book sizing, exits and the daily PnL boundary are documented
        # knobs, so they are overridable from the environment too.
        risk_pct=_env_float("LIZARD_RISK_PCT", base_default("risk_pct")),
        notional_frac=_env_float("LIZARD_NOTIONAL_FRAC", base_default("notional_frac")),
        max_total_leverage=_env_float("LIZARD_MAX_TOTAL_LEVERAGE", base_default("max_total_leverage")),
        max_open_positions=_env_int("LIZARD_MAX_OPEN_POSITIONS", base_default("max_open_positions")),
        max_open_per_strategy=_env_int("LIZARD_MAX_OPEN_PER_STRATEGY", base_default("max_open_per_strategy")),
        max_per_strategy=_env_int("LIZARD_MAX_PER_STRATEGY", base_default("max_per_strategy")),
        max_random_positions=_env_int("LIZARD_MAX_RANDOM_POSITIONS", base_default("max_random_positions")),
        random_reserve=_env_int("LIZARD_RANDOM_RESERVE", base_default("random_reserve")),
        timeframes=_env_list("LIZARD_TIMEFRAMES", base_default("timeframes")),
        bench_strategies=_env_list("LIZARD_BENCH_STRATEGIES", base_default("bench_strategies")),
        max_drawdown_pct=_env_float("LIZARD_MAX_DRAWDOWN_PCT", base_default("max_drawdown_pct")),
        max_drawdown_from_peak_pct=_env_float("LIZARD_MAX_DRAWDOWN_FROM_PEAK_PCT",
                                              base_default("max_drawdown_from_peak_pct")),
        reward_risk=_env_float("LIZARD_REWARD_RISK", base_default("reward_risk")),
        trail_trigger_r=_env_float("LIZARD_TRAIL_TRIGGER_R", base_default("trail_trigger_r")),
        trail_distance_r=_env_float("LIZARD_TRAIL_DISTANCE_R", base_default("trail_distance_r")),
        min_risk_cost_mult=_env_float("LIZARD_MIN_RISK_COST_MULT", base_default("min_risk_cost_mult")),
        max_spread_bps=_env_float("LIZARD_MAX_SPREAD_BPS", base_default("max_spread_bps")),
        min_edge_cost_mult=_env_float("LIZARD_MIN_EDGE_COST_MULT", base_default("min_edge_cost_mult")),
        edge_rebench_minutes=_env_float("LIZARD_EDGE_REBENCH_MINUTES", base_default("edge_rebench_minutes")),
        require_go_live_gate=_env_bool("LIZARD_REQUIRE_GO_LIVE_GATE", base_default("require_go_live_gate")),
        go_live_min_dsr=_env_float("LIZARD_GO_LIVE_MIN_DSR", base_default("go_live_min_dsr")),
        go_live_trial_count=_env_int("LIZARD_GO_LIVE_TRIAL_COUNT", base_default("go_live_trial_count")),
        live_risk_scale=_env_float("LIZARD_LIVE_RISK_SCALE", base_default("live_risk_scale")),
        live_max_notional=_env_float("LIZARD_LIVE_MAX_NOTIONAL", base_default("live_max_notional")),
        exchange_stop_enabled=_env_bool("LIZARD_EXCHANGE_STOP", base_default("exchange_stop_enabled")),
        exchange_stop_trigger_method=os.getenv(
            "LIZARD_EXCHANGE_STOP_TRIGGER", base_default("exchange_stop_trigger_method")),
        heartbeat_enabled=_env_bool("LIZARD_HEARTBEAT", base_default("heartbeat_enabled")),
        heartbeat_id=os.getenv("LIZARD_HEARTBEAT_ID", base_default("heartbeat_id")),
        heartbeat_ttl_ms=_env_int("LIZARD_HEARTBEAT_TTL_MS", base_default("heartbeat_ttl_ms")),
        heartbeat_unhealthy_count=_env_int("LIZARD_HEARTBEAT_UNHEALTHY_COUNT",
                                           base_default("heartbeat_unhealthy_count")),
        reentry_cooldown_min=_env_int("LIZARD_REENTRY_COOLDOWN_MIN", base_default("reentry_cooldown_min")),
        min_sample_size=_env_int("LIZARD_MIN_SAMPLE_SIZE", base_default("min_sample_size")),
        promotion_days=_env_int("LIZARD_PROMOTION_DAYS", base_default("promotion_days")),
        promotion_basis=(os.getenv("LIZARD_PROMOTION_BASIS",
                                   base_default("promotion_basis")).strip().lower() or "r"),
        promote_r_expectancy=_env_float("LIZARD_PROMOTE_R",
                                        base_default("promote_r_expectancy")),
        promote_roi_pct=_env_float("LIZARD_PROMOTE_ROI_PCT",
                                   base_default("promote_roi_pct")),
        tf_throttle_days=_env_int("LIZARD_TF_THROTTLE_DAYS", base_default("tf_throttle_days")),
        # Fixed offset (hours) added to UTC midnight to define the PnL/learning
        # day; e.g. 5.5 for IST so the day rolls at local midnight.
        pnl_day_offset_hours=_env_float("LIZARD_PNL_DAY_OFFSET_HOURS", base_default("pnl_day_offset_hours")),
        # Bounded durable retention for the evidence/audit tables (rows kept,
        # pruned oldest-first on write). LIZARD_CANDIDATE_LOG_LIMIT caps the
        # contextual edge/evidence dataset.
        candidate_log_limit=_env_int("LIZARD_CANDIDATE_LOG_LIMIT", base_default("candidate_log_limit")),
        rejection_log_limit=_env_int("LIZARD_REJECTION_LOG_LIMIT", base_default("rejection_log_limit")),
        funnel_history_limit=_env_int("LIZARD_FUNNEL_HISTORY_LIMIT", base_default("funnel_history_limit")),
        book_snapshot_limit=_env_int("LIZARD_BOOK_SNAPSHOT_LIMIT", base_default("book_snapshot_limit")),
    )
    return base


_DEFAULTS = Settings()


def base_default(field: str):
    return getattr(_DEFAULTS, field)


def settings_fingerprint(settings: Settings) -> str:
    """Short, secret-free fingerprint of a settings snapshot.

    Used to version research evidence (candidates, backtests) so a prior cannot
    be applied after the execution model or tuning changed underneath it.
    """
    payload = dataclasses.asdict(settings)
    # Secrets plus operational paths/knobs that do not change an experiment's
    # behaviour (the temp DB path made every sweep run look like a new config).
    for volatile in (
        "api_key", "api_secret", "proxy_url", "ws_proxy_url",
        "ws_public_url", "ws_private_url", "feed_enabled", "feed_symbols",
        "db_path", "log_path", "port", "backup_dir", "backup_enabled",
        "backup_hour", "backup_daily_keep", "backup_weekly_keep",
        "backup_monthly_keep", "loop_seconds", "universe_refresh_seconds",
        "account_refresh_seconds", "fetch_workers", "candidate_log_limit",
        "rejection_log_limit", "funnel_history_limit", "book_snapshot_limit",
        # Learning policy knobs do not change the execution geometry a backtest
        # measured, so they must not invalidate model-scoped backtest priors.
        "promotion_basis", "promote_r_expectancy", "promote_roi_pct",
    ):
        payload.pop(volatile, None)
    blob = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha1(blob.encode()).hexdigest()[:16]
