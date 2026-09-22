from __future__ import annotations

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

    db_path: str = str(ROOT / "lizard.db")
    log_path: str = str(ROOT / "lizard.log")
    port: int = 4002

    # Paper account.
    starting_equity: float = 100_000.0
    taker_fee: float = 0.0005
    maker_fee: float = 0.0002
    slippage_bps: float = 3.0  # 0.03%

    # Exploration / risk.
    risk_pct: float = 0.05       # max risk per trade (maximum exploration).
    risk_cap_pct: float = 0.05
    reward_risk: float = 2.0
    max_open_positions: int = 50
    max_per_strategy: int = 5
    notional_frac: float = 0.5      # target notional per position as fraction of equity
    max_total_leverage: float = 50.0

    # Universe.
    universe_size: int = 30
    min_turnover_usd: float = 1_000_000.0
    contract_types: tuple[str, ...] = ("perpetual_futures",)

    # Timeframes / bars.
    timeframes: tuple[str, ...] = ("5m", "15m")
    bar_limit: int = 300
    max_holding_hours: float = 6.0

    # Learning.
    min_sample_size: int = 20
    promote_expectancy: float = 0.0
    promote_profit_factor: float = 1.0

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
    atr_stop_mult: float = 2.0

    loop_seconds: int = 30
    universe_refresh_seconds: int = 1800
    fetch_workers: int = 8


def load_settings() -> Settings:
    load_dotenv(ROOT / ".env")
    return Settings(
        delta_base_url=os.getenv("DELTA_BASE_URL", "https://api.india.delta.exchange"),
        api_key=os.getenv("DELTA_API_KEY", ""),
        api_secret=os.getenv("DELTA_API_SECRET", ""),
        proxy_url=os.getenv("DELTA_PROXY_URL", ""),
        port=int(os.getenv("LIZARD_PORT", "4002")),
    )
