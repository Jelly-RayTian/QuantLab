import math
import random
import tempfile
import time
import unittest
from pathlib import Path

from quantlab import algorithms as alg, catalog, markets, research
from quantlab.markets import Bar
from quantlab.store import Store

HOUR = 3600
LIVE_WINDOW = 719  # Kraken REST returns 720 rows and the last one is still open.


def bars_from_returns(returns, step=HOUR, start=None, wick=0.01, volumes=None, price=100.0):
    """Deterministic bars: open at the previous close, wicks of ``wick`` beyond the body."""
    start = start if start is not None else 1_700_000_000 // step * step
    out = []
    for index, move in enumerate(returns):
        open_ = price
        close = price * math.exp(move)
        high, low = max(open_, close) * (1 + wick), min(open_, close) * (1 - wick)
        volume = volumes[index] if volumes else 100.0
        out.append(Bar(start + index * step, open_, high, low, close, volume))
        price = close
    return out


def random_walk(n, sigma, seed, drift=0.0, step=HOUR, start=None, phases=None):
    """Seeded OHLCV path; ``phases`` is a list of (length, drift, sigma multiplier)."""
    rng = random.Random(seed)
    start = start if start is not None else 1_700_000_000 // step * step
    schedule = []
    for length, phase_drift, scale in (phases or [(n, drift, 1.0)]):
        schedule += [(phase_drift, scale)] * length
    price, out = 100.0, []
    for index, (phase_drift, scale) in enumerate(schedule[:n]):
        s = sigma * scale
        open_ = price * math.exp(rng.gauss(0, s * 0.2))
        close = open_ * math.exp(phase_drift * sigma + rng.gauss(0, s))
        high = max(open_, close) * math.exp(abs(rng.gauss(0, s * 0.5)))
        low = min(open_, close) * math.exp(-abs(rng.gauss(0, s * 0.5)))
        volume = rng.lognormvariate(3, 0.5) * (4 if rng.random() < 0.03 else 1)
        out.append(Bar(start + index * step, open_, high, low, close, volume))
        price = close
    return out


def walk(strategy, bars):
    """Outputs for every complete window, as the live loop and replay would request them."""
    size = strategy.lookback
    return [strategy.target(tuple(bars[end - size:end])) for end in range(size, len(bars) + 1)]


def entries(outputs):
    return [value for value in outputs if value not in (None, 0.0)]


MIXED = [(150, 0.3, 1.0), (150, -0.3, 1.0), (150, 0.0, 1.0), (60, 0.0, 0.4), (90, 0.0, 2.5),
         (150, 0.35, 1.0), (150, 0.0, 1.0)]
_MIXED_WALKS = {}


def mixed(seed):
    """Cached (bars, {strategy: outputs}) for a seeded regime-switching 1h path."""
    if seed not in _MIXED_WALKS:
        bars = random_walk(950, 0.01, seed=seed, phases=MIXED)
        _MIXED_WALKS[seed] = (bars, {key: walk(s, bars) for key, s in alg.STRATEGIES.items()})
    return _MIXED_WALKS[seed]


class ContractTests(unittest.TestCase):
    def test_registry_matches_catalog_and_live_window(self):
        enabled = {key for key in catalog.CATALOG if catalog.strategy_state(key) == "enabled"}
        self.assertEqual(enabled, {"momentum", "mean_reversion", "trend_following",
                                   "volume_breakout", "volatility_breakout"})
        for key, strategy in alg.STRATEGIES.items():
            with self.subTest(key=key):
                self.assertIs(catalog.require(key), strategy)
                self.assertTrue(strategy.version and ":" not in strategy.version)
                self.assertLessEqual(strategy.lookback, LIVE_WINDOW)
                self.assertEqual(strategy.lookback, strategy.target.lookback)
        self.assertIs(alg.REGIME, alg.classify_regime)

    def test_outputs_are_valid_weights_and_deterministic(self):
        bars, walks = mixed(3)
        for key, strategy in alg.STRATEGIES.items():
            with self.subTest(key=key):
                outputs = walks[key]
                for value in outputs:
                    if value is not None:
                        self.assertIsInstance(value, float)
                        self.assertNotIsInstance(value, bool)
                        self.assertTrue(0.0 <= value <= 1.0)
                for end in range(len(bars), strategy.lookback, -53):
                    window = tuple(bars[end - strategy.lookback:end])
                    self.assertEqual(strategy.target(window), outputs[end - strategy.lookback])
                self.assertEqual(catalog.target_weight(strategy, tuple(bars)), outputs[-1])
                self.assertGreater(len(entries(outputs)), 0, "the mixed path should trigger at least one entry")

    def test_entries_are_single_bar_events_and_holding_never_rebalances(self):
        for seed in (3, 5):
            _, walks = mixed(seed)
            for key, outputs in walks.items():
                for previous, current in zip(outputs, outputs[1:]):
                    if current not in (None, 0.0):
                        self.assertFalse(previous not in (None, 0.0), f"{key} emitted consecutive targets")

    def test_short_or_gapped_windows_hold(self):
        bars = random_walk(400, 0.01, seed=4)
        gapped = bars[:350] + [Bar(b.ts + HOUR, b.open, b.high, b.low, b.close, b.volume) for b in bars[350:]]
        for key, strategy in alg.STRATEGIES.items():
            with self.subTest(key=key):
                self.assertIsNone(strategy.target(tuple(bars[:strategy.lookback - 1])))
                self.assertIsNone(strategy.target(tuple(gapped[-strategy.lookback:])))
                self.assertIsNone(strategy.target(()))

    def test_windowed_decisions_match_full_history(self):
        """A position rebuilt from windowed answers equals the machine run on all history."""
        for seed in (5,):
            bars, walks = mixed(seed)
            full = alg._market(bars, len(bars))
            for key, strategy in alg.STRATEGIES.items():
                with self.subTest(seed=seed, key=key):
                    model = strategy.target
                    enter, exit_ = model.signals(full)
                    path, state = [None] * len(bars), None
                    for index in range(model.warmup, len(bars)):
                        state = False if exit_[index] else (True if enter[index] else state)
                        path[index] = state
                    held, matched, compared = None, 0, 0
                    for end, answer in enumerate(walks[key], start=model.lookback):
                        if answer is not None:
                            held = answer > 0
                        truth = path[end - 1]
                        if held is None or truth is None:
                            continue
                        compared += 1
                        matched += held == truth
                    self.assertGreater(compared, 500)
                    self.assertEqual(matched, compared)

    def test_indicators_are_defined_from_warmup(self):
        bars = random_walk(400, 0.01, seed=8)
        for key, strategy in alg.STRATEGIES.items():
            model = strategy.target
            market = alg._market(bars, model.lookback)
            self.assertIsNotNone(market.sigma(model.warmup), key)
            # signals() indexes every series at warmup; it would raise on an undefined value.
            model.signals(market)

    def test_cost_gate_keeps_fast_bars_flat(self):
        """The same shape at 1-minute volatility never clears a 1.7 % round trip."""
        bars = random_walk(700, 0.0007, seed=3, step=60, phases=MIXED)
        for key, strategy in alg.STRATEGIES.items():
            with self.subTest(key=key):
                outputs = walk(strategy, bars)
                self.assertEqual(entries(outputs), [])
                self.assertIn(0.0, outputs)

    def test_entry_weight_is_volatility_targeted(self):
        calm = alg._market(random_walk(300, 0.005, seed=9), 300)
        wild = alg._market(random_walk(300, 0.02, seed=9), 300)
        self.assertGreater(alg._entry_weight(calm, 299), alg._entry_weight(wild, 299))
        sigma = wild.sigma(299) * math.sqrt(wild.periods_per_year)
        self.assertAlmostEqual(alg._entry_weight(wild, 299), round(alg.TARGET_VOL / sigma, 4))


class StrategyScenarioTests(unittest.TestCase):
    def test_trend_strategies_enter_uptrends_and_stay_out_of_downtrends(self):
        up = random_walk(700, 0.01, seed=21, phases=[(300, 0.0, 1.0), (400, 0.5, 1.0)])
        down = random_walk(700, 0.01, seed=21, phases=[(300, 0.0, 1.0), (400, -0.5, 1.0)])
        for key in ("momentum", "trend_following"):
            strategy = alg.STRATEGIES[key]
            with self.subTest(key=key):
                rising = walk(strategy, up)
                tail = rising[300 - strategy.lookback:]
                self.assertGreater(len(entries(tail)), 0)
                falling = walk(strategy, down)
                self.assertEqual(entries(falling[300 - strategy.lookback + 48:]), [])
                self.assertEqual(falling[-1], 0.0)

    def test_momentum_exits_when_the_trend_reverses(self):
        bars = random_walk(900, 0.01, seed=22, phases=[(300, 0.0, 1.0), (300, 0.5, 1.0), (300, -0.6, 1.0)])
        outputs = walk(alg.STRATEGIES["momentum"], bars)
        first_entry = next(i for i, value in enumerate(outputs) if value not in (None, 0.0))
        self.assertIn(0.0, outputs[first_entry:])
        self.assertEqual(outputs[-1], 0.0)

    def test_mean_reversion_buys_range_dips_but_not_downtrends(self):
        ranging = random_walk(1500, 0.012, seed=23)
        outputs = walk(alg.STRATEGIES["mean_reversion"], ranging)
        self.assertGreater(len(entries(outputs)), 0)
        crash = random_walk(700, 0.012, seed=23, phases=[(300, 0.0, 1.0), (400, -0.6, 1.0)])
        falling = walk(alg.STRATEGIES["mean_reversion"], crash)
        self.assertEqual(entries(falling[300 - alg.REVERSION.lookback + 60:]), [])

    def test_volume_breakout_needs_volume_and_a_strong_close(self):
        flat = [0.01 if i % 2 else -0.01 for i in range(alg.VOLUME.lookback - 1)]

        def scenario(volume, close_move, wick_top):
            bars = bars_from_returns(flat)
            last = bars[-1]
            top = max(b.high for b in bars[-20:])
            close = top * math.exp(close_move)
            high = close * (1 + wick_top)
            bars.append(Bar(last.ts + HOUR, last.close, high, last.close * 0.999, close, volume))
            return alg.VOLUME(tuple(bars))

        self.assertGreater(scenario(500.0, 0.01, 0.001), 0)
        self.assertEqual(scenario(150.0, 0.01, 0.001), 0.0)   # 1.5x volume is not a surge.
        self.assertEqual(scenario(500.0, 0.01, 0.08), 0.0)    # Closed far from the high.

    def test_volatility_breakout_needs_a_prior_squeeze(self):
        size = alg.VOLATILITY.lookback

        def scenario(squeeze_bars):
            moves = [0.01 if i % 2 else -0.01 for i in range(size - 1 - squeeze_bars)]
            moves += [0.001 if i % 2 else -0.001 for i in range(squeeze_bars)]
            wicks = [0.01] * (size - 1 - squeeze_bars) + [0.001] * squeeze_bars
            bars = []
            price = 100.0
            for index, (move, wick) in enumerate(zip(moves, wicks)):
                close = price * math.exp(move)
                bars.append(Bar(1_700_000_000 // HOUR * HOUR + index * HOUR, price,
                                max(price, close) * (1 + wick), min(price, close) * (1 - wick), close, 100.0))
                price = close
            last = bars[-1]
            close = last.close * 1.03
            bars.append(Bar(last.ts + HOUR, last.close, close * 1.002, last.close * 0.999, close, 100.0))
            return alg.VOLATILITY(tuple(bars))

        self.assertGreater(scenario(30), 0)
        self.assertEqual(scenario(0), 0.0)


class RegimeTests(unittest.TestCase):
    def regime(self, returns, wick=0.002):
        return alg.classify_regime(tuple(bars_from_returns(returns, wick=wick)))

    def test_labels_and_priority(self):
        n = alg.REGIME_MIN_BARS
        swing = [0.01 if i % 2 else -0.01 for i in range(n)]
        self.assertEqual(self.regime(swing), "range")
        self.assertEqual(self.regime([0.004] * n), "uptrend")
        self.assertEqual(self.regime([-0.004] * n), "downtrend")
        self.assertEqual(self.regime(swing[:-24] + [3 * r for r in swing[-24:]], wick=0), "high_volatility")
        self.assertEqual(self.regime(swing[:-24] + [0.2 * r for r in swing[-24:]], wick=0), "low_volatility")
        # A volatility spike outranks a trend.
        self.assertEqual(self.regime([0.004] * (n - 24) + [0.02] * 24, wick=0), "high_volatility")

    def test_needs_history_and_contiguity(self):
        bars = bars_from_returns([0.004] * alg.REGIME_MIN_BARS)
        self.assertIsNone(alg.classify_regime(tuple(bars[1:])))
        broken = bars[:50] + [Bar(b.ts + 60, b.open, b.high, b.low, b.close, b.volume) for b in bars[50:]]
        self.assertIsNone(alg.classify_regime(tuple(broken)))
        self.assertEqual(alg.classify_regime(tuple(bars)), "uptrend")

    def test_label_uses_only_the_trailing_window(self):
        bars = random_walk(600, 0.01, seed=31, phases=MIXED)
        for end in range(alg.REGIME_MIN_BARS, 600, 37):
            self.assertEqual(alg.classify_regime(tuple(bars[:end])),
                             alg.classify_regime(tuple(bars[end - alg.REGIME_MIN_BARS:end])))
            self.assertIn(alg.classify_regime(tuple(bars[:end])), alg.REGIME_LABELS)


class ResearchIntegrationTests(unittest.TestCase):
    def test_registered_strategies_run_through_sealed_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "research.sqlite")
            count = 820
            start = (int(time.time()) // HOUR - count - 2) * HOUR
            bars = random_walk(count, 0.01, seed=41, start=start, phases=MIXED)
            store.save_bars("kraken", "BTC", "1h", bars)
            bounds = {"warmup_start": 0, "validation_start": 260, "holdout_start": 540, "end": count}
            plan = {"group": "A", "assets": ["BTC"], "frames": ["1h"],
                    "strategies": ["volume_breakout", "mean_reversion"],
                    **{key: markets.utc(start + offset * HOUR) for key, offset in bounds.items()}}
            experiment = research.prepare(store, plan)
            results = research.evaluate(store, experiment, final=False)
            self.assertEqual({row["strategy"] for row in results}, {"volume_breakout", "mean_reversion"})
            for row in results:
                labels = set(row["regimes"])
                self.assertTrue(labels <= set(alg.REGIME_LABELS) | {"unclassified"})
                self.assertNotIn("unclassified", labels)
                self.assertEqual(sum(v["bars"] for v in row["regimes"].values()), row["bars"])


if __name__ == "__main__":
    unittest.main()
