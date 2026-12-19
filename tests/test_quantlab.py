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

    def test_buy_capacity_matches_order_limit_and_counts_existing_exposure(self):
        account = self.service.initialize_portfolio("A", "group-A", 1000, "capacity-test")["id"]
        capacity = self.service.state("A")["buy_capacity"]["BTC"]
        self.assertEqual(capacity["reason"], "asset")
        self.assertTrue(349 < capacity["maximum"] < 350)
        with self.assertRaisesRegex(ValueError, "asset exposure"):
            self.service.manual("A", "BTC", "buy", capacity["maximum"] + .01, "over", account)
        self.service.manual("A", "BTC", "buy", capacity["maximum"], "bound", account)
        self.assertEqual(self.service.state("A")["buy_capacity"]["BTC"]["maximum"], 0)
        self.book("BTC", age=13)
        self.assertEqual(self.service.state("A")["buy_capacity"]["ETH"],
                         {"maximum": None, "reason": "valuation"})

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

    def test_account_invested_and_full_close_with_small_remaining_value(self):
        bought = self.service.manual("A", "BTC", "buy", 10, "buy-for-close")
        view = self.service.state("A")["account"]
        self.assertAlmostEqual(view["invested"], 10 + bought["fee"])
        self.assertAlmostEqual(view["cash"], 10_000 - view["invested"])
        self.assertEqual(view["positions"][0]["invested"], view["invested"])
        self.book("BTC", mid=80)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.service.close_position("A", "group-A", "BTC", bought["qty"] * 2, "close")
        filled = self.service.close_position("A", "group-A", "BTC", bought["qty"], "close")
        self.assertEqual(filled["qty"], bought["qty"])
        self.assertLess(filled["amount"], paper.MIN_TICKET)
        self.assertEqual(filled, self.service.close_position("A", "group-A", "BTC", bought["qty"], "close"))
        self.assertEqual(self.service.state("A")["account"]["invested"], 0)

    def test_automation_pause_persists_and_does_not_block_manual_orders(self):
        end = int(time.time()) // 60 * 60
        bars = [markets.Bar(end - i * 60, 100, 101, 99, 100, 10) for i in (2,1)]
        player = algorithms.Strategy("test", 2, lambda _: .1)
        self.service.set_strategy_paused("A", True)
        with patch.dict(algorithms.STRATEGIES, {"momentum": player}):
            self.service.run_strategy("A", "BTC", "momentum", "1m", bars)
            self.assertFalse(self.service.state("A")["candidates"])
            self.assertTrue(self.service.state("A")["automation"]["paused"])
            self.assertFalse(self.service.state("B")["automation"]["paused"])
            self.assertTrue(Service(self.store.path).state("A")["automation"]["paused"])
            self.service.manual("A", "BTC", "buy", 50, "manual-while-paused")
            self.service.set_strategy_paused("all", True)
            self.assertFalse(self.service.state("A")["automation"]["any_running"])
            self.service.set_strategy_paused("A", False)
            with self.store.connection() as db:
                self.assertFalse(self.service._can_run_strategy(db, "A", end))
                self.assertTrue(self.service._can_run_strategy(db, "A", time.time() + 60))

    def test_strategy_position_requires_pause_and_stays_separate_from_group(self):
        with self.store.connection(write=True) as db:
            self.store.add_account(db, "strategy-test", "A", "strategy", "momentum", "test", "BTC", "1m")
            filled = paper.order(db, "strategy-test", ("BTC",), "BTC", "buy", 100,
                                 self.service.book_map(), "buy-strategy")
        with self.assertRaisesRegex(ValueError, "Pause this group"):
            self.service.close_position("A", "strategy-test", "BTC", filled["qty"], "close-strategy")
        self.service.set_strategy_paused("A", True)
        closed = self.service.close_position("A", "strategy-test", "BTC", filled["qty"], "close-strategy")
        self.assertEqual(closed["account"], "strategy-test")
        view = self.service.state("A")
        self.assertEqual(view["account"]["cash"], 10_000)
        self.assertEqual(view["candidates"][0]["invested"], 0)

    def test_custom_initialization_archives_positions_and_is_idempotent(self):
        bought = self.service.manual("A", "BTC", "buy", 100, "pre-reset-buy", "group-A")
        new = self.service.initialize_portfolio("A", "group-A", "2500.25", "new-round")
        current = self.service.state("A")
        self.assertEqual(current["account"]["id"], new["id"])
        self.assertEqual(current["account"]["cash"], 2500.25)
        self.assertEqual(current["account"]["initial"], 2500.25)
        self.assertEqual(current["account"]["invested"], 0)
        self.assertEqual(current["account"]["max_dd"], 0)
        self.assertEqual(current["fills"], [])
        self.assertEqual(current["archive_count"], 1)
        restored = Service(self.store.path)
        self.assertEqual(restored.state("A")["account"]["id"], new["id"])
        archive = restored.portfolio_history("A")
        self.assertEqual([item["id"] for item in archive], ["group-A"])
        self.assertEqual(archive[0]["fills"], 1)
        details = restored.portfolio_history("A", "group-A")
        self.assertEqual(details["positions"][0]["qty"], bought["qty"])
        self.assertEqual(details["fills"][0], bought)
        self.assertEqual(self.service.initialize_portfolio("A", "group-A", 2500.25, "new-round"), new)
        self.assertEqual(self.service.manual("A", "BTC", "buy", 100, "pre-reset-buy", "group-A"), bought)
        for action in (
            lambda: self.service.initialize_portfolio("A", "group-A", 3500, "stale-init"),
            lambda: self.service.manual("A", "BTC", "buy", 100, "stale-order", "group-A"),
            lambda: self.service.close_position("A", "group-A", "BTC", bought["qty"], "stale-close"),
        ):
            with self.assertRaisesRegex(ValueError, "changed"):
                action()
        self.assertEqual(restored.state("B")["account"]["initial"], 10_000)

    def test_rejects_invalid_initial_capital(self):
        for amount in ("0", "-50", "0.001", "nan", "Infinity", "1000000000.01"):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                self.service.initialize_portfolio("A", "group-A", amount, "invalid")
        self.assertEqual(self.service.state("A")["account"]["id"], "group-A")
        self.assertEqual(self.service.portfolio_history("A"), [])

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
