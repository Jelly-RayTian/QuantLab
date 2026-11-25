"""QuantLab trading and market-regime algorithms (long-only spot, closed OHLCV only).

Every executable piece of strategy logic lives in this one module, because the
source fingerprint that names candidate accounts and seals experiments covers
exactly this file. All functions are pure: no network, clock, randomness,
local state or other samples. ALGORITHMS.md documents the contract and the
research rationale behind every rule below.

Design rules shared by every strategy
-------------------------------------
1. Finite memory. Every per-bar indicator depends on a fixed number of
   trailing bars (simple means, rolling extremes, rolling ranks, exact
   ``math.fsum`` sums). The value at bar ``t`` is identical however much older
   history the window happens to contain, so live and replay agree.
2. Stateless position machine. A strategy sees nothing but the window, so each
   call replays a long/flat machine across the window's decision zone. An exit
   condition always wins, an entry condition opens a position, otherwise the
   previous state carries on. Exits are level or rolling-extreme tests (never
   "since entry" memory), so the machine re-synchronises at the first decisive
   bar of the zone and every window reaches the same state as full history.
3. Low-turnover emission. Any number returned is executed as a rebalance to
   that weight. A strategy therefore answers with a weight only on the bar it
   enters. While holding it answers ``None``: no drift rebalancing, which at
   80 bps per side would bleed the account. While flat it answers ``0.0`` on
   every bar, which re-asserts the exit even if an earlier sell was missed.
4. Volatility-targeted size, fixed at entry: ``TARGET_VOL`` divided by the
   annualised Garman-Klass volatility (with an opening-gap term) of the last
   ``SIZE_WINDOW`` bars, capped at 1. The account layer caps exposure further.
5. Cost gate. A Kraken taker round trip costs about 1.7 %. A strategy enters
   only where the move it trades (volatility over its holding horizon, or the
   distance back to the mean) clears ``COST_MULTIPLE`` times that cost. On
   1m-15m bars the gate usually keeps every strategy flat, by design.
"""
import math
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence, Tuple

from .markets import Bar

REGIME_LABELS = ("uptrend", "downtrend", "range", "high_volatility", "low_volatility")


@dataclass(frozen=True)
class Strategy:
    version: str
    lookback: int
    target: Callable[[Tuple[Bar, ...]], Optional[float]]


# --------------------------------------------------------------------------------------------
# Execution assumptions mirrored here so the fingerprint covers every number a decision uses.
# --------------------------------------------------------------------------------------------
TAKER_FEE = 0.008             # Fixed Kraken Pro Tier 1 taker fee used by the paper ledger.
SLIPPAGE = 0.0005             # Default historical slippage per side (5 bps).
ROUND_TRIP_COST = 2 * (TAKER_FEE + SLIPPAGE)
COST_MULTIPLE = 1.5           # The traded move must clear 1.5 round trips (about 2.55 %).
TARGET_VOL = 0.20             # Annualised volatility budget of one position.
SIZE_WINDOW = 48              # Bars of Garman-Klass variance behind sizing and the cost gate.
MIN_WEIGHT = 0.02             # Below this a position is too small to be worth its ticket.
SECONDS_PER_YEAR = 365 * 86400  # Crypto spot trades every day of the year.
DECISION_ZONE = 96            # Bars over which each call replays the position machine.

_GK = 2 * math.log(2) - 1


# --------------------------------------------------------------------------------------------
# Finite-memory primitives. Series are plain lists aligned with the window; ``None`` appears
# only as a prefix, where an indicator does not yet have enough history.
# --------------------------------------------------------------------------------------------
def _mean(values):
    return math.fsum(values) / len(values)


def _pstdev(values):
    centre = _mean(values)
    return math.sqrt(math.fsum((value - centre) ** 2 for value in values) / len(values))


def _median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def _first_valid(values):
    for index, value in enumerate(values):
        if value is not None:
            return index
    return len(values)


def _rolling(values, size, reducer):
    """reducer(values[t-size+1 .. t]) for every bar with a complete window."""
    out = [None] * len(values)
    for index in range(_first_valid(values) + size - 1, len(values)):
        out[index] = reducer(values[index - size + 1:index + 1])
    return out


def _rank(window, value):
    """Mid-rank percentile of ``value`` inside ``window`` (which contains it): 0 low, 1 high.

    Values within a relative 1e-9 count as ties, so rounding noise is never ranked.
    """
    tolerance = 1e-9 * abs(value)
    below = equal = 0
    for other in window:
        if other < value - tolerance:
            below += 1
        elif other <= value + tolerance:
            equal += 1
    return (below + 0.5 * (equal - 1)) / (len(window) - 1)


def _rolling_rank(values, size):
    out = [None] * len(values)
    for index in range(_first_valid(values) + size - 1, len(values)):
        out[index] = _rank(values[index - size + 1:index + 1], values[index])
    return out


class _Market:
    """Column view of one contiguous window of closed bars."""

    def __init__(self, bars, step):
        self.n = len(bars)
        self.step = step
        self.open = [bar.open for bar in bars]
        self.high = [bar.high for bar in bars]
        self.low = [bar.low for bar in bars]
        self.close = [bar.close for bar in bars]
        self.volume = [bar.volume for bar in bars]
        self.log_close = [math.log(price) for price in self.close]
        self.periods_per_year = SECONDS_PER_YEAR / step
        # Per-bar variance: Garman-Klass range term plus the squared opening gap. Each bar's
        # term is non-negative because open and close lie inside [low, high].
        self.variance = [None] * self.n
        self.true_range = [None] * self.n
        for index in range(1, self.n):
            previous = self.close[index - 1]
            high, low = self.high[index], self.low[index]
            span = math.log(high / low)
            body = math.log(self.close[index] / self.open[index])
            gap = math.log(self.open[index] / previous)
            self.variance[index] = gap * gap + 0.5 * span * span - _GK * body * body
            self.true_range[index] = max(high - low, abs(high - previous), abs(low - previous))
        self._size_variance = _rolling(self.variance, SIZE_WINDOW, _mean)

    def sigma(self, index):
        """Per-bar volatility for sizing and the cost gate."""
        value = self._size_variance[index]
        return None if value is None else math.sqrt(value)

    def close_location(self, index):
        """Where the close sits in the bar's range: -1 at the low, +1 at the high."""
        span = self.high[index] - self.low[index]
        if span <= 0:
            return 0.0
        return (2 * self.close[index] - self.high[index] - self.low[index]) / span


def _market(bars, need):
    """Last ``need`` bars as a _Market, or None when the window is short or has gaps."""
    if need < 2 or len(bars) < need:
        return None
    window = tuple(bars[-need:])
    step = window[1].ts - window[0].ts
    if step <= 0 or any(later.ts - earlier.ts != step for earlier, later in zip(window, window[1:])):
        return None
    return _Market(window, step)


def _entry_weight(market, index):
    """Volatility-targeted weight in [MIN_WEIGHT, 1], or None when the position is not sizeable."""
    sigma = market.sigma(index)
    if not sigma:
        return None
    weight = min(1.0, TARGET_VOL / (sigma * math.sqrt(market.periods_per_year)))
    return round(weight, 4) if weight >= MIN_WEIGHT else None


def _clears_cost(market, index, horizon):
    """Typical move over ``horizon`` bars must clear COST_MULTIPLE round trips."""
    sigma = market.sigma(index)
    return sigma is not None and sigma * math.sqrt(horizon) >= COST_MULTIPLE * ROUND_TRIP_COST


def _tradeable(market, index, horizon):
    return _clears_cost(market, index, horizon) and _entry_weight(market, index) is not None


def _replay_position(start, enter, exit_):
    """Long/flat machine across bars ``start..``. Returns (state, entry index).

    state is True (long), False (flat) or None when no decisive bar occurred in the zone.
    """
    state, entry = None, None
    for index in range(start, len(enter)):
        if exit_[index]:
            state = False
        elif enter[index]:
            if state is not True:
                entry = index
            state = True
    return state, entry


def _emit(market, start, enter, exit_):
    state, entry = _replay_position(start, enter, exit_)
    if state is False:
        return 0.0
    if state is True and entry == market.n - 1:
        return _entry_weight(market, entry)
    return None


# --------------------------------------------------------------------------------------------
# Market regime. Priority (fixed before any result is seen):
#   high_volatility > uptrend / downtrend > low_volatility > range.
# Volatility stress dominates P&L variance and signal reliability, so it is reported first;
# a significant drift is reported next; a quiet tape without drift is low_volatility; anything
# else is a range. Labels depend only on bars visible before the bar being attributed.
# --------------------------------------------------------------------------------------------
REGIME_FAST = 24          # Bars in the short realised-variance estimate.
REGIME_RANK = 120         # Trailing estimates the short variance is ranked against.
REGIME_TREND = 48         # Drift horizon in bars.
REGIME_TREND_Z = 1.5      # |drift| in units of sigma * sqrt(horizon) that counts as a trend.
REGIME_HIGH_VOL = 0.85    # Variance rank at or above which the tape is high_volatility.
REGIME_LOW_VOL = 0.15     # Variance rank at or below which a driftless tape is low_volatility.
# Variance starts at bar 1, the short mean needs REGIME_FAST of them and the rank REGIME_RANK means.
REGIME_MIN_BARS = REGIME_FAST + REGIME_RANK


def _regime_components(market):
    """Per-bar (variance rank, normalised drift) series."""
    fast = _rolling(market.variance, REGIME_FAST, _mean)
    rank = _rolling_rank(fast, REGIME_RANK)
    drift_variance = _rolling(market.variance, REGIME_TREND, _mean)
    drift = [None] * market.n
    for index in range(REGIME_TREND, market.n):
        variance = drift_variance[index]
        if variance is None:
            continue
        move = market.log_close[index] - market.log_close[index - REGIME_TREND]
        drift[index] = move / math.sqrt(variance * REGIME_TREND) if variance > 0 else 0.0
    return rank, drift


def _regime_label(rank, drift):
    if rank is None or drift is None:
        return None
    if rank >= REGIME_HIGH_VOL:
        return "high_volatility"
    if drift >= REGIME_TREND_Z:
        return "uptrend"
    if drift <= -REGIME_TREND_Z:
        return "downtrend"
    if rank <= REGIME_LOW_VOL:
        return "low_volatility"
    return "range"


def classify_regime(window: Sequence[Bar]) -> Optional[str]:
    """Regime of the most recent closed bar, or None with fewer than REGIME_MIN_BARS bars."""
    market = _market(window, REGIME_MIN_BARS)
    if market is None:
        return None
    rank, drift = _regime_components(market)
    return _regime_label(rank[-1], drift[-1])


# --------------------------------------------------------------------------------------------
# Strategies. Each model is an immutable parameter set whose ``signals`` returns per-bar entry
# and exit conditions; ``warmup`` is the first bar index at which every input is defined.
# --------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Model:
    zone: int = DECISION_ZONE

    @property
    def warmup(self) -> int:
        raise NotImplementedError

    @property
    def lookback(self) -> int:
        return self.warmup + self.zone

    def signals(self, market) -> Tuple[List[bool], List[bool]]:
        raise NotImplementedError

    def __call__(self, bars: Tuple[Bar, ...]) -> Optional[float]:
        market = _market(bars, self.lookback)
        if market is None:
            return None
        enter, exit_ = self.signals(market)
        return _emit(market, self.warmup, enter, exit_)


@dataclass(frozen=True)
class TimeSeriesMomentum(_Model):
    """Volatility-scaled multi-horizon time-series momentum.

    Each horizon's log return is divided by sigma * sqrt(horizon) (a z-score under a driftless
    random walk); the score is their average. Enter on a significant positive score while the
    shortest horizon still points up; exit when the score loses its sign or the shortest horizon
    reverses sharply.
    """
    horizons: Tuple[int, ...] = (24, 72, 168)
    norm_window: int = 168
    enter_score: float = 1.0
    exit_score: float = 0.0
    reversal_z: float = -2.0
    hold_bars: int = 72

    @property
    def warmup(self):
        return max(max(self.horizons), self.norm_window, SIZE_WINDOW)

    def signals(self, market):
        n = market.n
        enter, exit_ = [False] * n, [False] * n
        norm = _rolling(market.variance, self.norm_window, _mean)
        short = min(self.horizons)
        log_close = market.log_close
        for index in range(self.warmup, n):
            if not norm[index]:
                continue
            scale = math.sqrt(norm[index])
            scores = {h: (log_close[index] - log_close[index - h]) / (scale * math.sqrt(h))
                      for h in self.horizons}
            score = math.fsum(scores.values()) / len(scores)
            exit_[index] = score <= self.exit_score or scores[short] <= self.reversal_z
            enter[index] = (score >= self.enter_score and scores[short] > 0
                            and _tradeable(market, index, self.hold_bars))
        return enter, exit_


@dataclass(frozen=True)
class TrendFollowing(_Model):
    """Moving-average trend with a closing-high trigger and a chandelier stop.

    Enter when the fast average is above a rising slow average and the close makes a new
    ``breakout``-bar closing high above the fast average. Exit on a close below the highest high
    of ``stop_window`` bars minus ``stop_atr`` ATRs, or when the averages cross down.
    """
    fast: int = 30
    slow: int = 120
    slope_bars: int = 10
    breakout: int = 20
    atr_window: int = 20
    stop_window: int = 22
    stop_atr: float = 3.0
    hold_bars: int = 96

    @property
    def warmup(self):
        return max(self.slow - 1 + self.slope_bars, self.atr_window, self.stop_window - 1,
                   self.breakout - 1, SIZE_WINDOW)

    def signals(self, market):
        n = market.n
        enter, exit_ = [False] * n, [False] * n
        close = market.close
        fast = _rolling(close, self.fast, _mean)
        slow = _rolling(close, self.slow, _mean)
        atr = _rolling(market.true_range, self.atr_window, _mean)
        closing_high = _rolling(close, self.breakout, max)
        stop_high = _rolling(market.high, self.stop_window, max)
        for index in range(self.warmup, n):
            stop = stop_high[index] - self.stop_atr * atr[index]
            exit_[index] = close[index] < stop or fast[index] < slow[index]
            enter[index] = (fast[index] > slow[index] and slow[index] > slow[index - self.slope_bars]
                            and close[index] > fast[index] and close[index] >= closing_high[index]
                            and _tradeable(market, index, self.hold_bars))
        return enter, exit_


@dataclass(frozen=True)
class MeanReversion(_Model):
    """Bollinger-style reversion in log price, filtered by the regime components.

    Enter when the close is between ``deep_z`` and ``enter_z`` standard deviations below its
    ``window``-bar mean, the regime drift shows no significant downtrend, the variance rank is
    not in the top shock tail, the bar closed up, and the distance back to the mean clears the
    cost gate. Exit at the mean, on a deeper ``stop_z`` deviation, or once a downtrend forms.
    """
    window: int = 48
    enter_z: float = -2.0
    deep_z: float = -3.0
    stop_z: float = -4.0
    exit_z: float = 0.0
    trend_guard: float = -REGIME_TREND_Z
    trend_exit: float = -2.0
    shock_rank: float = 0.95

    @property
    def warmup(self):
        return max(REGIME_MIN_BARS - 1, self.window - 1, SIZE_WINDOW)

    def signals(self, market):
        n = market.n
        enter, exit_ = [False] * n, [False] * n
        rank, drift = _regime_components(market)
        log_close = market.log_close
        centre = _rolling(log_close, self.window, _mean)
        spread = _rolling(log_close, self.window, _pstdev)
        hurdle = COST_MULTIPLE * ROUND_TRIP_COST
        for index in range(self.warmup, n):
            if not spread[index]:
                continue
            z = (log_close[index] - centre[index]) / spread[index]
            exit_[index] = z >= self.exit_z or z <= self.stop_z or drift[index] <= self.trend_exit
            distance = math.exp(centre[index] - log_close[index]) - 1
            enter[index] = (self.deep_z <= z <= self.enter_z and drift[index] > self.trend_guard
                            and rank[index] < self.shock_rank
                            and market.close[index] > market.close[index - 1]
                            and distance >= hurdle and _entry_weight(market, index) is not None)
        return enter, exit_


@dataclass(frozen=True)
class VolumeBreakout(_Model):
    """Channel breakout confirmed by abnormal participation.

    Enter when the close clears the prior ``channel``-bar high on at least ``volume_ratio``
    times the median volume of the prior ``volume_window`` bars and closes in the upper part of
    its range. Exit when the close falls back below the prior channel midpoint or below a
    chandelier stop.
    """
    channel: int = 20
    volume_window: int = 50
    volume_ratio: float = 2.0
    close_location: float = 0.4
    atr_window: int = 14
    stop_window: int = 10
    stop_atr: float = 2.5
    hold_bars: int = 48

    @property
    def warmup(self):
        return max(self.channel, self.volume_window, self.atr_window, self.stop_window - 1, SIZE_WINDOW)

    def signals(self, market):
        n = market.n
        enter, exit_ = [False] * n, [False] * n
        close = market.close
        channel_high = _rolling(market.high, self.channel, max)
        channel_low = _rolling(market.low, self.channel, min)
        base_volume = _rolling(market.volume, self.volume_window, _median)
        atr = _rolling(market.true_range, self.atr_window, _mean)
        stop_high = _rolling(market.high, self.stop_window, max)
        for index in range(self.warmup, n):
            upper, lower = channel_high[index - 1], channel_low[index - 1]
            stop = stop_high[index] - self.stop_atr * atr[index]
            exit_[index] = close[index] < (upper + lower) / 2 or close[index] < stop
            base = base_volume[index - 1]
            surge = base > 0 and market.volume[index] >= self.volume_ratio * base
            enter[index] = (close[index] > upper and surge
                            and market.close_location(index) >= self.close_location
                            and _tradeable(market, index, self.hold_bars))
        return enter, exit_


@dataclass(frozen=True)
class VolatilityBreakout(_Model):
    """Volatility squeeze followed by expansion.

    A squeeze is a Bollinger log-width in the bottom ``squeeze_rank`` of its trailing
    ``squeeze_rank_window`` values during the last ``squeeze_memory`` bars. Enter when, after a
    squeeze, an up bar closes above the upper band with a true range of at least ``expansion``
    times the prior ATR. Exit back below the middle band or below a chandelier stop.
    """
    band_window: int = 20
    band_width: float = 2.0
    squeeze_rank_window: int = 120
    squeeze_rank: float = 0.20
    squeeze_memory: int = 6
    expansion: float = 1.5
    atr_window: int = 20
    stop_window: int = 10
    stop_atr: float = 2.5
    hold_bars: int = 48

    @property
    def warmup(self):
        squeeze = (self.band_window - 1) + (self.squeeze_rank_window - 1) + (self.squeeze_memory - 1)
        return max(squeeze, self.atr_window + 1, self.stop_window - 1, SIZE_WINDOW)

    def signals(self, market):
        n = market.n
        enter, exit_ = [False] * n, [False] * n
        log_close, close = market.log_close, market.close
        centre = _rolling(log_close, self.band_window, _mean)
        spread = _rolling(log_close, self.band_window, _pstdev)
        width = [None if value is None else 2 * self.band_width * value for value in spread]
        width_rank = _rolling_rank(width, self.squeeze_rank_window)
        atr = _rolling(market.true_range, self.atr_window, _mean)
        stop_high = _rolling(market.high, self.stop_window, max)
        for index in range(self.warmup, n):
            stop = stop_high[index] - self.stop_atr * atr[index]
            exit_[index] = log_close[index] < centre[index] or close[index] < stop
            squeezed = any(width_rank[j] <= self.squeeze_rank
                           for j in range(index - self.squeeze_memory + 1, index + 1))
            enter[index] = (squeezed and log_close[index] > centre[index] + self.band_width * spread[index]
                            and market.true_range[index] >= self.expansion * atr[index - 1]
                            and close[index] > market.open[index]
                            and _tradeable(market, index, self.hold_bars))
        return enter, exit_


MOMENTUM = TimeSeriesMomentum()
TREND = TrendFollowing()
REVERSION = MeanReversion()
VOLUME = VolumeBreakout()
VOLATILITY = VolatilityBreakout()

# Registered, immutable versions. Changing any line in this file creates new candidate accounts.
STRATEGIES = {
    "momentum": Strategy("tsmom-1.0", MOMENTUM.lookback, MOMENTUM),
    "mean_reversion": Strategy("bollinger-mr-1.0", REVERSION.lookback, REVERSION),
    "trend_following": Strategy("sma-chandelier-1.0", TREND.lookback, TREND),
    "volume_breakout": Strategy("rvol-donchian-1.0", VOLUME.lookback, VOLUME),
    "volatility_breakout": Strategy("squeeze-1.0", VOLATILITY.lookback, VOLATILITY),
}

# Closed bars -> one of REGIME_LABELS (or None).
REGIME = classify_regime
