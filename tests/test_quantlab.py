import tempfile
import time
import unittest

from pathlib import Path
from unittest.mock import patch

from quantlab import algorithms, markets, paper, research
from quantlab.service import Service


class QuantLabTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.service = Service(Path(self.temp.name) / "test.sqlite", group_b=True)
        self.store = self.service.store
        for asset in ("BTC", "ETH", "SOL", "XRP"):
            self.book(asset)

    def book(self, asset, mid=100, age=0):
        at = time.time() - age
        book = markets.Book("kraken", asset, at, 12,
                            ((mid - 0.1, 1000),), ((mid + 0.1, 2), (mid + 0.2, 1000)),
                            source="kraken_ws_v2", event_at=at, received_mono=time.monotonic() - age)
        self.service.books[asset] = book

    def test_portfolio_persistence_idempotency_and_position_costs(self):
        buy = self.service.manual("A", "BTC", "buy", 250, "same")
        self.assertGreater(buy["price"], 100.1)  # The order walked the second level.
        self.assertAlmostEqual(buy["fee"], 2)
        self.assertEqual(buy, self.service.manual("A", "BTC", "buy", 250, "same"))
        with self.assertRaisesRegex(ValueError, "different"):
            self.service.manual("A", "ETH", "buy", 250, "same")
        self.assertEqual(len(self.service.state("A")["fills"]), 1)
        self.assertEqual(self.service.state("B")["account"]["cash"], 10000)
        sold = self.service.manual("A", "BTC", "sell", 300, "close")
        self.assertAlmostEqual(sold["qty"], buy["qty"])
        view = self.service.state("A")["account"]
        self.assertAlmostEqual(view["cash"], 10000 + sold["realized"])
        self.assertAlmostEqual(view["positions"][0]["pnl"], sold["realized"])
        reopened = Service(self.store.path)
        self.assertEqual(len(reopened.state("A")["fills"]), 2)

    def test_policy_and_drawdown(self):
        for cohort, asset, amount, message in (
            ("A", "XRP", 100, "outside"), ("C", "SOL", 100, "not enabled"),
            ("A", "BTC", 4000, "exposure"), ("A", "BTC", float("nan"), "Invalid"),
        ):
            with self.subTest(cohort=cohort, asset=asset, amount=amount):
                with self.assertRaisesRegex(ValueError, message):
                    self.service.manual(cohort, asset, "buy", amount, "reject")
        self.service.manual("A", "BTC", "buy", 3000, "price-drop")
        self.book("BTC", 30)
        with self.assertRaisesRegex(ValueError, "drawdown"):
            self.service.manual("A", "ETH", "buy", 100, "risk")
        self.book("ETH", age=90)
        with self.assertRaisesRegex(ValueError, "No fresh"):
            self.service.manual("A", "ETH", "buy", 100, "old")
        self.book("BTC", 30)
        self.service.manual("A", "BTC", "sell", 50, "exit")
        self.assertEqual(self.service.state("A")["account"]["halt"], 1)

    def test_invalidated_feed_blocks_fills_until_new_verified_snapshot(self):
        self.service._invalidate_books("checksum")
        self.assertEqual(self.service.quotes("A")["error"], "checksum")
        with self.assertRaisesRegex(ValueError, "No fresh"):
            self.service.manual("A", "BTC", "buy", 100, "lost")
        self.book("BTC")
        self.service._put_book(self.service.books["BTC"])
        restored = self.service.manual("A", "BTC", "buy", 100, "restored")
        self.assertEqual(restored["quote_source"], "kraken_ws_v2")
        self.assertGreaterEqual(restored["price"], restored["quote_ask"])

    def test_correlated_exposure_limit(self):
        self.service.correlation_cache["A"] = {"values": {"ETH/BTC": 0.95}}
        self.service.manual("A", "BTC", "buy", 3200, "btc")
        with self.assertRaisesRegex(ValueError, "correlated exposure"):
            self.service.manual("A", "ETH", "buy", 3200, "eth")
        self.service.manual("A", "SOL", "buy", 3200, "sol")

    def test_group_portfolios_and_strategy_cell_have_independent_balances(self):
        now = int(time.time()) // 60 * 60
        bars = [markets.Bar(now - i * 60, 100, 101, 99, 100, 10) for i in (2, 1)]
        player = algorithms.Strategy("test", 2, lambda _: .1)
        with patch.dict(algorithms.STRATEGIES, {"momentum": player}):
            self.service.run_strategy("A", "BTC", "momentum", "1m", bars)
            self.service.run_strategy("A", "BTC", "momentum", "1m", bars)
        first = self.service.state("A")
        self.assertEqual(first["candidates"][0]["fills"], 1)
        self.assertLess(first["candidates"][0]["cash"], 10_000)
        self.assertEqual(first["account"]["cash"], 10_000)
        self.assertEqual(self.service.state("B")["account"]["cash"], 10_000)
        self.assertEqual(self.service.state("C")["account"]["cash"], 10_000)

    def test_matrix_freeze_no_future_rows_and_holdout_once(self):
        step = 60
        start = 1700000040
        bars = [markets.Bar(start + i * step, 100 + i, 101 + i, 99 + i, 100 + i, 10) for i in range(120)]
        self.store.save_bars("kraken", "BTC", "1m", bars)
        self.store.save_bars("kraken", "ETH", "1m", bars)
        plan = {"group": "A", "assets": ["BTC", "ETH"], "frames": ["1m"], "strategies": ["momentum"],
                **{key: markets.utc(start + i * step) for key, i in
                   (("warmup_start", 0), ("validation_start", 20), ("holdout_start", 70), ("end", 120))}}
        observed = []

        def test_target(window):
            observed.append(window[-1].ts)
            return .10

        player = algorithms.Strategy("test", 2, test_target)
        with patch.dict(algorithms.STRATEGIES, {"momentum": player}):
            exp = research.prepare(self.store, plan)
            with self.assertRaisesRegex(ValueError, "protected holdout"):
                research.prepare(self.store, plan)
            validation = research.evaluate(self.store, exp, final=False)
            self.assertEqual(len(validation), 2)
            self.assertLess(max(observed), start + 69 * step)
            self.assertGreater(validation[0]["fills"], 0)
            observed.clear()
            self.assertEqual(len(research.evaluate(self.store, exp, final=True)), 2)
            self.assertGreaterEqual(min(observed), start + 70 * step)
            with self.assertRaisesRegex(ValueError, "validated"):
                research.evaluate(self.store, exp, final=True)

    def test_unimplemented_data_path_remains_blocked(self):
        from quantlab import catalog
        with patch.dict(algorithms.STRATEGIES, {"order_flow_imbalance": algorithms.Strategy("test", 2, lambda _: 0)}):
            self.assertEqual(catalog.strategy_state("order_flow_imbalance"), "data_blocked")
            with self.assertRaisesRegex(ValueError, "unverified"):
                catalog.require("order_flow_imbalance")
        self.assertIn("getSlot", markets.RPC_METHODS)
        with self.assertRaisesRegex(ValueError, "allowlist"):
            markets.request(markets.SOLANA, rpc="sendTransaction")


if __name__ == "__main__":
    unittest.main()
