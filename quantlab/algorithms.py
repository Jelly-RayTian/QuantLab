"""Implement and review trading/ML/regime algorithms in this file.

The platform ships no alpha strategy. See ALGORITHMS.md for the contract.
"""
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

from .markets import Bar

REGIME_LABELS = ("uptrend", "downtrend", "range", "high_volatility", "low_volatility")


@dataclass(frozen=True)
class Strategy:
    version: str
    lookback: int
    target: Callable[[Tuple[Bar, ...]], Optional[float]]


# Implement strategies here and register each concrete immutable version.
STRATEGIES = {}

# Optional callable: closed bars -> one of REGIME_LABELS (or None).
REGIME = None
