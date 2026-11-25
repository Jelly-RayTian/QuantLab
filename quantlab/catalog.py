"""Capabilities declared up front. Registry entries cannot bypass data gates."""
from . import algorithms

CATALOG = {
    "momentum": ("Momentum", ("ohlcv",)),
    "mean_reversion": ("Mean Reversion", ("ohlcv",)),
    "trend_following": ("Trend Following", ("ohlcv",)),
    "statistical_arbitrage": ("Statistical Arbitrage", ("aligned_multi_asset",)),
    "volume_breakout": ("Volume Breakout", ("ohlcv",)),
    "volatility_breakout": ("Volatility Breakout", ("ohlcv",)),
    "order_flow_imbalance": ("Order Flow Imbalance", ("event_order_book", "trades")),
    "cross_exchange_arbitrage": ("Cross-Exchange Arbitrage", ("synchronized_venues", "event_order_book")),
    "machine_learning": ("Machine Learning Prediction", ("ohlcv", "frozen_model", "purged_fit")),
}


def strategy_state(key):
    if CATALOG[key][1] != ("ohlcv",):
        return "data_blocked"
    return "enabled" if key in algorithms.STRATEGIES else "awaiting_algorithm"


def require(key):
    if key not in CATALOG or strategy_state(key) != "enabled":
        raise ValueError(f"Strategy unavailable or required data/model unverified: {key}")
    plugin = algorithms.STRATEGIES[key]
    if not plugin.version or not 2 <= plugin.lookback <= 720:
        raise ValueError("Plugin requires a version and a lookback between 2 and 720")
    return plugin


def target_weight(plugin, bars):
    value = plugin.target(bars[-plugin.lookback:])
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise ValueError("Strategy target must be a finite weight in [0, 1] or None")
    return value
