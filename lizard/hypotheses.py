"""Pre-registered research claims.

Each hypothesis is recorded *before* its test is run so its wording cannot be
retro-fitted to a result. Registering is idempotent and never overwrites an
existing record. These are the standing claims of the v1 edge program; verdicts
are written back with `Store.record_hypothesis` as tests complete.
"""

from __future__ import annotations

STANDING: tuple[dict, ...] = (
    {
        "name": "funding_carry_edge",
        "statement": "Fading extreme funding (carry) on liquid perps earns positive "
                     "expectancy after costs.",
        "prediction": "FundingFarmer net expectancy > 0 over a full sample and beats the "
                      "random-entry null.",
        "test": "walk-forward vs seeded null on taker and maker fills; deflated Sharpe >= 0.95",
    },
    {
        "name": "maker_beats_taker",
        "statement": "Passive (maker) execution is net-positive where taker is net-negative "
                     "for at least one strategy.",
        "prediction": "maker-model net > taker-model net using measured fill probability.",
        "test": "run_backtest maker vs taker books over the same bars",
    },
    {
        "name": "low_frequency_edge",
        "statement": "Longer horizons (1h-2h) survive costs where 5m does not.",
        "prediction": "per-timeframe expectancy is positive and larger on 1h/2h than on 5m.",
        "test": "multi-timeframe walk-forward per-TF breakdown",
    },
    {
        "name": "cross_sectional_relative_value",
        "statement": "Cross-sectional relative momentum mean-reverts after costs.",
        "prediction": "CrossSection net expectancy > 0 and market-neutral.",
        "test": "walk-forward vs seeded null",
    },
)


def seed(store) -> None:
    for h in STANDING:
        store.register_hypothesis(h["name"], h["statement"], h.get("prediction", ""),
                                  h.get("test", ""))
