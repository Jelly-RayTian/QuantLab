import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from quantlab import algorithms, markets, paper, portfolio_auto, trade_pnl
from quantlab.service import Service


class PortfolioAutomationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.service = Service(Path(self.temp.name) / "portfolio.sqlite")
        self.end = int(time.time()) // 3600 * 3600
        self.window = tuple(markets.Bar(self.end - 3600 * n, 100, 100.5, 99.5, 100, 10)
                            for n in range(15, 0, -1))
        self.signal = algorithms.Strategy("test-positive", 2, lambda _: 0.5)
        self.registry = patch.dict(algorithms.STRATEGIES, {"momentum": self.signal})
        self.registry.start()
        self.addCleanup(self.registry.stop)
        with patch("time.time", return_value=self.end - 60):
            self.account = self.service.initialize_portfolio("A", "group-A", 1000, "one-thousand")["id"]
            self.service.portfolio_auto.configure("A", self.account, True, "1.00")

    def book(self, bid, ask):
        now = time.time()
        self.service.books["BTC"] = markets.Book("kraken", "BTC", now, 2,
            ((bid, 10),), ((ask, 10), (ask + .10, 10)), "kraken_ws_v2", now, time.monotonic())

    def test_configured_capital_sizes_one_entry_and_stops_after_pause(self):
        with patch("time.time", return_value=self.end + 10):
            self.book(99.95, 100.05)
            self.service.portfolio_auto.on_candle("A", "BTC", self.window)
            self.service.portfolio_auto.on_candle("A", "BTC", self.window)
            result = self.service.state("A")
            self.assertEqual(len(result["fills"]), 1)
            latest = result["portfolio_auto"]["latest"]
            self.assertEqual(latest["status"], "bought")
            self.assertEqual(latest["budget"], 10)
            self.assertLessEqual(latest["estimated_loss"], 10)
            self.assertGreater(latest["amount"], 100)
            self.assertLessEqual(latest["amount"], 350)
            self.assertEqual(result["account"]["initial"], 1000)
            with self.assertRaisesRegex(ValueError, "full close"):
                self.service.manual("A", "BTC", "buy", 10, "try-manual")
            self.service.set_strategy_paused("A", True)
            self.book(97, 97.05)
            self.service.portfolio_auto.process_exits()
            self.assertEqual(len(self.service.state("A")["fills"]), 1)
            self.service.set_strategy_paused("A", False)
            self.service.portfolio_auto.process_exits()
            closed = self.service.state("A")
            self.assertEqual(closed["account"]["invested"], 0)
            self.assertTrue(closed["fills"][0]["id"].startswith("auto-stop/"))
            pnl = self.service.entry_pnl("A", self.account, 1)["entries"][0]
            self.assertEqual(pnl["status"], "closed")
            self.assertAlmostEqual(pnl["realized"], closed["fills"][0]["realized"])

    def test_triggered_exit_retries_and_new_cycle_does_not_carry_settings(self):
        with patch("time.time", return_value=self.end + 10):
            self.book(99.95, 100.05)
            self.service.portfolio_auto.on_candle("A", "BTC", self.window)
            self.book(97, 100)
            self.service.portfolio_auto.process_exits()
            self.assertEqual(self.service.state("A")["portfolio_auto"]["lots"][0]["exit_reason"], "stop")
            self.book(100, 100.05)
            self.service.portfolio_auto.process_exits()
            self.assertEqual(len(self.service.state("A")["fills"]), 2)
            self.service.initialize_portfolio("A", self.account, 500, "new-cycle")
            self.assertFalse(self.service.state("A")["portfolio_auto"]["enabled"])
            self.assertEqual(len(self.service.entry_pnl("A", self.account, 1)["entries"]), 1)

    def test_invalid_risk(self):
        for value in ("0", "NaN", "100.01", "0.000000001"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                portfolio_auto.risk_value(value)

    def test_recommended_risk_scales_with_budget_at_supported_precision(self):
        for capital, expected in ((None, 0.10), (1000, 0.10), (3000, 0.10), (4000, 0.075),
                                  (5000, 0.06), (1_000_000_000, 0.00000030)):
            with self.subTest(capital=capital):
                rate = portfolio_auto.recommended_risk(capital)
                self.assertEqual(rate, expected)
                self.assertEqual(portfolio_auto.risk_value(rate), expected)


class EntryPnLTests(unittest.TestCase):
    def test_partial_exit_reconciles_with_average_cost_and_holding_time(self):
        buys = [
            {"id":"first","asset":"BTC","side":"buy","qty":1,"at":10,"price":100,"fee":1},
            {"id":"auto/second","asset":"BTC","side":"buy","qty":1,"at":20,"price":110,"fee":1},
        ]
        sell = {"id":"sell","asset":"BTC","side":"sell","qty":1,"at":60,"price":120,"fee":1}
        rows = trade_pnl.entries([*buys,sell], {"BTC":125}, 70)
        self.assertTrue(all(row["status"] == "partial" for row in rows))
        self.assertEqual([row["duration"] for row in rows], [50,60])
        self.assertAlmostEqual(sum(row["realized"] for row in rows), 119 - 106)
        self.assertAlmostEqual(sum(row["unrealized"] for row in rows), 125 - 106)
        self.assertEqual(rows[0]["origin"], "auto")
        missing = trade_pnl.entries([*buys,sell], {}, 70)
        self.assertTrue(all(row["net"] is None for row in missing))
        final = trade_pnl.entries([*buys, sell, dict(sell,at=80,price=90)], {}, 100)
        self.assertTrue(all(row["status"] == "closed" for row in final))
        self.assertEqual([row["duration"] for row in final], [60,70])
        self.assertAlmostEqual(sum(row["net"] for row in final), 119 + 89 - 212)


class CapitalAllocationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.service = Service(Path(self.temp.name) / "allocated.sqlite")
        self.auto = self.service.portfolio_auto
        self.end = int(time.time()) // 3600 * 3600
        self.assets = ("BTC", "ETH", "SOL")
        self.windows = {asset: tuple(markets.Bar(self.end - 3600 * n, 100, 100.5, 99.5, 100, volume)
                                     for n in range(15, 0, -1)) for volume, asset in enumerate(self.assets, 1)}
        self.registry = patch.dict(algorithms.STRATEGIES, {
            "momentum": algorithms.Strategy("test-momentum", 2, lambda _: 0),
            "trend_following": algorithms.Strategy("test-trend", 2, lambda _: 0.8),
        })
        self.registry.start()
        self.addCleanup(self.registry.stop)

    def validate(self, assets=None, frame="1h"):
        cells = [{"asset": asset, "strategy": strategy, "return": result, "max_drawdown": 0.02,
                  "frame": frame, "venue": "Kraken Spot", "fills": 4} for asset in (assets or self.assets)
                 for strategy, result in (("momentum", 0.1), ("trend_following", 0.04))]
        plan = {"group": "A", "venue": "kraken", "frames": [frame], "fee_bps": paper.KRAKEN_TAKER * 10000,
                "bounds": [self.end - 1000, self.end - 500, self.end - 300, self.end - 100],
                "versions": {"momentum": "test-momentum", "trend_following": "test-trend"},
                "hypothesis_count": len(cells)}
        final = [dict(cell, **{"return": -cell["return"]}) for cell in cells]
        with self.service.store.connection(write=True) as db:
            db.execute("INSERT INTO experiments VALUES (?,?,?,?,?,?,?,?)",
                       ("research-" + frame, "released", self.end - 61, json.dumps(plan), "", "",
                        json.dumps(cells), json.dumps(final)))

    def configure(self, capital, risk=10):
        with patch("time.time", return_value=self.end - 60):
            self.auto.configure("A", "group-A", True, risk, capital)

    def quote(self, asset, bid=99.95, ask=100.05, ask_size=100):
        now = time.time()
        self.service.books[asset] = markets.Book("kraken", asset, now, 2,
            ((bid, 100),), ((ask, ask_size),), "kraken_ws_v2", now, time.monotonic())

    def test_budget_is_divided_and_selected_strategy_is_kept_on_each_trade(self):
        self.validate()
        self.configure(5000)
        with patch("time.time", return_value=self.end + 10):
            for asset in self.assets:
                self.quote(asset)
            self.auto.on_group_candle("A", self.windows)
            self.auto.on_group_candle("A", self.windows)
            state = self.service.state("A")
            pool = state["portfolio_auto"]
            self.assertEqual(pool["capital_budget"], 5000)
            self.assertAlmostEqual(pool["capital_used"], 5000, delta=0.02)
            self.assertGreaterEqual(pool["capital_available"], 0)
            self.assertLessEqual(pool["capital_used"], 5000)
            self.assertEqual(len(state["fills"]), 3)
            self.assertEqual({item["asset"] for item in pool["allocations"]}, set(self.assets))
            for item in pool["allocations"]:
                self.assertEqual((item["status"], item["strategy"]), ("bought", "trend_following"))
                self.assertAlmostEqual(item["amount"] * (1 + paper.KRAKEN_TAKER), 5000 / 3, delta=0.02)
                self.assertLessEqual(item["estimated_loss"], 500)
            trade_pnl = self.service.entry_pnl("A", "group-A", 1)
            self.assertEqual({item["strategy"] for item in trade_pnl["entries"]}, {"trend_following"})
            # The higher validation-ranked strategy currently wants out. The chosen strategy still holds.
            next_windows = {asset: tuple(markets.Bar(bar.ts + 3600, bar.open, bar.high, bar.low,
                                                    bar.close, bar.volume) for bar in bars)
                            for asset, bars in self.windows.items()}
            with patch("time.time", return_value=self.end + 3610):
                self.auto.on_group_candle("A", next_windows)
                self.assertTrue(all(item["exit_reason"] is None for item in self.service.state("A")["portfolio_auto"]["lots"]))
                self.quote("BTC", 97, 97.05)
                self.auto.process_exits()
                pool = self.service.state("A")["portfolio_auto"]
                self.assertAlmostEqual(pool["capital_available"], 5000 / 3, delta=0.03)
                closed = next(row for row in self.service.entry_pnl("A", "group-A", 1)["entries"]
                              if row["asset"] == "BTC")
                self.assertEqual((closed["strategy"], closed["status"]), ("trend_following", "closed"))

    def test_one_candidate_can_use_full_available_budget_and_lowering_it_never_sells(self):
        self.validate(("BTC",))
        self.configure(3000)
        with patch("time.time", return_value=self.end + 10):
            self.quote("BTC")
            self.auto.on_group_candle("A", {"BTC": self.windows["BTC"]})
            state = self.service.state("A")
            self.assertEqual(len(state["fills"]), 1)
            self.assertAlmostEqual(state["portfolio_auto"]["capital_used"], 3000, delta=0.02)
            self.auto.configure("A", "group-A", True, 10, 1000)
            state = self.service.state("A")
            self.assertEqual(state["portfolio_auto"]["capital_available"], 0)
            self.assertEqual(len(state["fills"]), 1)

    def test_unvalidated_groups_and_stale_market_data_cannot_open_positions(self):
        self.configure(3000)
        with patch("time.time", return_value=self.end + 10):
            self.quote("BTC")
            self.auto.on_group_candle("A", self.windows)
            self.assertFalse(self.service.state("A")["fills"])
            self.validate()
            self.auto.on_group_candle("A", {"BTC": self.windows["BTC"]})
            self.auto.on_group_candle("A", self.windows)
            self.assertFalse(self.service.state("A")["fills"])
            self.service.set_strategy_paused("A", True)
            self.quote("ETH")
            self.quote("SOL")
            self.auto.on_group_candle("A", self.windows)
            self.assertFalse(self.service.state("A")["fills"])

    def test_depth_limit_is_redistributed_and_manual_buys_do_not_use_the_pool(self):
        self.validate()
        self.configure(3000)
        with patch("time.time", return_value=self.end + 10):
            self.quote("BTC", ask_size=5)
            self.quote("ETH")
            self.quote("SOL")
            self.service.manual("A", "SOL", "buy", 750, "manual-order")
            self.auto.on_group_candle("A", self.windows)
            state = self.service.state("A")
            allocations = {row["asset"]: row for row in state["portfolio_auto"]["allocations"]}
            self.assertEqual(allocations["SOL"]["status"], "manual_holding")
            self.assertLess(allocations["BTC"]["amount"], 501)
            self.assertGreater(allocations["ETH"]["amount"], 2400)
            self.assertAlmostEqual(state["portfolio_auto"]["capital_used"], 3000, delta=0.02)
            self.assertAlmostEqual(state["account"]["invested"], 3000 + 750 * (1 + paper.KRAKEN_TAKER), delta=0.02)

    def test_start_resumes_group_and_evaluates_latest_closed_bar_once(self):
        self.validate(("BTC",))
        self.service.set_strategy_paused("A", True)
        self.service.store.save_bars("kraken", "BTC", "1h", self.windows["BTC"])
        with patch("time.time", return_value=self.end + 600):
            result = self.auto.configure("A", "group-A", True, "0.10", 3000, start_now=True)
            self.assertEqual(result["startup_bar"], self.end)
            state = self.service.state("A")
            self.assertFalse(state["automation"]["paused"])
            self.assertTrue(state["portfolio_auto"]["startup_pending"])
            self.auto.process_ready_bar("A")
            self.assertFalse(self.service.state("A")["fills"])
            self.quote("BTC")
            self.auto.process_ready_bar("A")
            state = self.service.state("A")
            self.assertFalse(state["portfolio_auto"]["startup_pending"])
            self.assertEqual(state["portfolio_auto"]["latest"]["status"], "bought")
            self.assertEqual(len(state["fills"]), 1)
            self.assertIsNone(self.auto.configure("A", "group-A", True, "0.10", 3000, start_now=True)["startup_bar"])
            self.auto.process_ready_bar("A")
            self.assertEqual(len(self.service.state("A")["fills"]), 1)

    def test_pausing_cancels_pending_immediate_evaluation(self):
        self.validate(("BTC",))
        self.service.store.save_bars("kraken", "BTC", "1h", self.windows["BTC"])
        with patch("time.time", return_value=self.end + 600):
            self.auto.configure("A", "group-A", True, "0.10", 3000, start_now=True)
            self.service.set_strategy_paused("A", True)
            self.service.set_strategy_paused("A", False)
            self.quote("BTC")
            self.auto.process_ready_bar("A")
            state = self.service.state("A")
            self.assertFalse(state["portfolio_auto"]["startup_pending"])
            self.assertFalse(state["fills"])

    def test_running_portfolio_retries_delayed_bar_without_replaying_older_bars(self):
        self.validate(("BTC",))
        self.configure(3000)
        bars = self.windows["BTC"]
        self.service.store.save_bars("kraken", "BTC", "1h", bars[:-1])
        with patch("time.time", return_value=self.end + 600):
            self.quote("BTC")
            self.assertFalse(self.auto.process_ready_bar("A"))
            self.assertFalse(self.service.state("A")["fills"])
            self.service.store.save_bars("kraken", "BTC", "1h", bars[-1:])
            self.assertTrue(self.auto.process_ready_bar("A"))
            self.assertFalse(self.auto.process_ready_bar("A"))
            state = self.service.state("A")
            self.assertEqual(len(state["fills"]), 1)
            self.assertEqual(state["portfolio_auto"]["latest"]["bar_end"], self.end)
        with patch("time.time", return_value=self.end + 3610):
            self.quote("BTC")
            self.assertFalse(self.auto.process_ready_bar("A"))
            self.assertEqual(len(self.service.state("A")["fills"]), 1)

    def test_short_frame_validates_and_trades_on_its_own_close(self):
        self.configure(3000)
        with patch("time.time", return_value=self.end + 70):
            with self.assertRaisesRegex(ValueError, "No eligible validation"):
                self.auto.configure("A", "group-A", True, 10, 3000, timeframe="5m")
            self.validate(("BTC",), "5m")
            self.auto.configure("A", "group-A", True, 10, 3000, timeframe="5m")
        next_close = self.end + 300
        short_bars = tuple(markets.Bar(next_close - 300 * n, 100, 100.5, 99.5, 100, 10)
                           for n in range(15, 0, -1))
        self.service.store.save_bars("kraken", "BTC", "5m", short_bars)
        with patch("time.time", return_value=next_close + 10):
            self.quote("BTC")
            self.assertTrue(self.auto.process_ready_bar("A"))
            self.assertFalse(self.auto.process_ready_bar("A"))
            pool = self.service.state("A")["portfolio_auto"]
            self.assertEqual(pool["latest"]["bar_end"], next_close)
            self.assertEqual(pool["latest"]["timeframe"], "5m")
            self.assertEqual(pool["lots"][0]["timeframe"], "5m")
            self.assertEqual(self.service.entry_pnl("A", "group-A", 1)["entries"][0]["timeframe"], "5m")

    def test_switch_retains_bracket_and_signal_period_for_open_positions(self):
        self.validate(("BTC",))
        self.validate(("BTC",), "5m")
        self.configure(3000)
        with patch("time.time", return_value=self.end + 10):
            self.quote("BTC")
            self.auto.on_group_candle("A", {"BTC": self.windows["BTC"]})
            self.auto.configure("A", "group-A", True, 10, 3000, timeframe="5m")
            self.assertEqual(len(self.service.state("A")["fills"]), 1)
        next_windows = tuple(markets.Bar(bar.ts + 3600, bar.open, bar.high, bar.low, bar.close, bar.volume)
                             for bar in self.windows["BTC"])
        self.service.store.save_bars("kraken", "BTC", "1h", next_windows)
        plugin = algorithms.Strategy("test-trend", 2, lambda _: 0)
        with patch("time.time", return_value=self.end + 3610), patch.dict(algorithms.STRATEGIES, {"trend_following":plugin}):
            self.quote("BTC")
            self.auto.process_ready_bar("A")
            lot = self.service.state("A")["portfolio_auto"]["lots"][0]
            self.assertEqual((lot["timeframe"], lot["exit_reason"]), ("1h", "signal"))
            self.auto.process_exits()
            self.assertTrue(self.service.state("A")["fills"][0]["id"].startswith("auto-signal/"))


if __name__ == "__main__":
    unittest.main()
