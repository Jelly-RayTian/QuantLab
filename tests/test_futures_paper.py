import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from quantlab import algorithms, futures_market as market, futures_paper as futures, markets, research
from quantlab.service import Service


class FuturesLedgerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.service = Service(Path(directory.name) / "paper.sqlite")
        self.paper = self.service.futures
        self.paper.steps = {"XRP":1, "DOGE":1, "PEPE":1000}
        self.hour = int(time.time()) // 3600 * 3600
        self.now = self.hour + 310
        self.end = int(self.now) // market.STEP * market.STEP
        bars = [markets.Bar(self.end - n * market.STEP, 100, 100.3, 99.7, 100, 10) for n in range(16, 0, -1)]
        self.service.store.save_bars(market.VENUE, "XRP", market.FRAME, bars)
        clock = patch("time.time", new=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def quote(self, mark, timestamp=None, asset="XRP"):
        self.paper.quotes[asset] = market.Quote(mark,mark,0.0001,0.01,self.now,time.monotonic(),False)
        at = self.now if timestamp is None else timestamp
        return markets.Book(market.VENUE, asset, self.now, 0, ((mark-.01,100),), ((mark+.01,100),),
                            "kraken_perpetual_rest", at, time.monotonic())

    def test_short_profit_and_prorated_funding_reconcile_independent_wallet(self):
        with patch.object(market,"book",return_value=self.quote(100)):
            entry = self.paper.enter("XRP",-1,"short",amount=250)
            duplicate = self.paper.enter("XRP",-1,"short",amount=250)
        self.assertEqual(entry,duplicate)
        self.assertGreater(entry["stop"],100)
        self.assertAlmostEqual(self.paper.snapshot()["account"]["reserved"],entry["notional"])
        with self.service.store.connection(write=True) as db:
            db.execute("INSERT INTO futures_rates VALUES ('XRP',?,?)",(self.hour,.01))
        self.now += 180
        with patch.object(market,"book",return_value=self.quote(99.5)):
            closed = self.paper.close("short","close")
            self.assertEqual(self.paper.close("short","close"), closed)
        expected_funding = entry["qty"] * .01 * 180/3600
        self.assertAlmostEqual(closed["funding"],expected_funding)
        expected = entry["qty"]*(entry["entry"]-closed["exit"])+expected_funding-entry["fee_in"]-closed["fee_out"]
        snapshot = self.paper.snapshot()
        self.assertAlmostEqual(snapshot["lots"][0]["net"],expected)
        self.assertAlmostEqual(snapshot["account"]["equity"],10000+expected)
        self.assertEqual(snapshot["account"]["reserved"],0)
        self.assertIsNone(snapshot["activity"]["last_auto"])
        self.assertEqual(self.service.state("A")["account"]["cash"],10000)
        self.assertEqual(self.service.state("B")["account"]["cash"],10000)

    def test_stale_books_and_budget_are_enforced(self):
        with patch.object(market,"book",return_value=self.quote(100,self.now-20)):
            with self.assertRaisesRegex(ValueError,"盘口过期"):
                self.paper.enter("XRP",1,"stale",amount=200)
        with patch.object(market,"book",return_value=self.quote(100)):
            with self.assertRaisesRegex(ValueError,"仓位上限"):
                self.paper.enter("XRP",1,"over",amount=3500)
        self.assertEqual(self.paper.snapshot()["lots"],[])

    def test_public_timestamps_allow_variable_fractional_width(self):
        for raw in ("2026-11-26T15:48:31.15Z", "2026-11-26T10:48:31.15000-05:00",
                    "2026-11-26T15:48:31.150000520+00:00"):
            with self.subTest(raw=raw):
                self.assertEqual(market.epoch(raw),market.epoch("2026-11-26T15:48:31.150000Z"))
        with self.assertRaisesRegex(ValueError,"no UTC offset"):
            market.epoch("2026-11-26T15:48:31")

    def test_setting_starting_funds_archives_closed_trades_and_pauses_new_cycle(self):
        self.paper.configure(True,3000,.10)
        with patch.object(market,"book",return_value=self.quote(100)):
            self.paper.enter("XRP",1,"entry",amount=250)
            with self.assertRaisesRegex(ValueError,"未平仓"):
                self.paper.initialize("1500.25","original","next")
        self.paper._risk(self.paper.quote_map())
        self.now += 1
        with patch.object(market,"book",return_value=self.quote(100.10)):
            self.paper.close("entry","close")
        before = self.paper.snapshot()
        result = self.paper.initialize("1500.25","original","next")
        self.assertEqual(result,self.paper.initialize("1500.25","original","next"))
        with self.assertRaisesRegex(ValueError,"切换"):
            self.paper.initialize(2000,"original","different")
        with self.assertRaisesRegex(ValueError,"切换"):
            self.paper.configure(True,1000,.1,"original")
        snapshot = self.paper.snapshot()
        self.assertEqual(snapshot["account"]["equity"],1500.25)
        self.assertEqual(snapshot["account"]["budget"],1500.25)
        self.assertFalse(snapshot["account"]["enabled"])
        self.assertEqual(snapshot["lots"],[])
        self.assertEqual(snapshot["archive_count"],1)
        archive = self.paper.history("original")
        self.assertAlmostEqual(archive["account"]["wallet"],before["account"]["equity"])
        self.assertEqual([row["id"] for row in archive["lots"]],["entry"])

    def test_reset_closes_both_positions_or_rolls_back(self):
        bars = self.service.store.history(market.VENUE,"XRP",market.FRAME)
        self.service.store.save_bars(market.VENUE,"DOGE",market.FRAME,bars)
        books = {asset:self.quote(100,asset=asset) for asset in ("XRP","DOGE")}
        self.paper.configure(True,3000,.10)
        with patch.object(market,"book",side_effect=books.__getitem__):
            self.paper.enter("XRP",1,"long",amount=250)
            self.paper.enter("DOGE",-1,"short",amount=250)
        before = self.paper.snapshot()["account"]["wallet"]
        self.now += 1
        books["XRP"] = self.quote(99.8,self.now-20)
        with patch.object(market,"book",side_effect=books.__getitem__):
            with self.assertRaisesRegex(ValueError,"XRP .*盘口过期"):
                self.paper.initialize(10000,"original","reset",close_open=True)
        snapshot = self.paper.snapshot()
        self.assertEqual(snapshot["account"]["wallet"],before)
        self.assertEqual(snapshot["archive_count"],0)
        self.assertTrue(all(lot["closed"] is None for lot in snapshot["lots"]))

        books["XRP"] = self.quote(99.8)
        books["DOGE"] = self.quote(99.8,asset="DOGE")
        with patch.object(market,"book",side_effect=books.__getitem__) as fetch:
            result = self.paper.initialize(10000,"original","reset",close_open=True)
            self.assertEqual(self.paper.initialize(10000,"original","reset",close_open=True),result)
            self.assertEqual(fetch.call_count,2)
        archive = self.paper.history("original")
        self.assertEqual(len(archive["lots"]),2)
        self.assertTrue(all(lot["reason"]=="reset" and lot["closed"]==self.now for lot in archive["lots"]))
        self.assertAlmostEqual(archive["account"]["wallet"],10000+sum(lot["net"] for lot in archive["lots"]))
        snapshot = self.paper.snapshot()
        self.assertEqual(snapshot["account"]["equity"],10000)
        self.assertEqual(snapshot["lots"],[])
        self.assertFalse(snapshot["account"]["enabled"])

    def test_manual_close_refreshes_missing_mark_on_demand(self):
        with patch.object(market,"book",return_value=self.quote(100)):
            self.paper.enter("XRP",1,"entry",amount=250)
        fresh_book = self.quote(99.9)
        fresh_quotes = self.paper.quote_map()
        self.paper.quotes.clear()
        with patch.object(market,"book",return_value=fresh_book), patch.object(market,"quotes",return_value=fresh_quotes) as fetch:
            self.assertEqual(self.paper.close("entry","manual-close")["reason"],"manual")
        fetch.assert_called_once()

    def test_stop_remains_active_after_pausing_entries(self):
        with patch.object(market,"book",return_value=self.quote(100)):
            entry = self.paper.enter("XRP",1,"entry",amount=250)
        self.paper.configure(False,3000,.10)
        self.now += 1
        with patch.object(market,"book",return_value=self.quote(entry["stop"]-.1)):
            self.paper._risk(self.paper.quote_map())
        rows = self.paper.snapshot()["lots"]
        self.assertEqual(rows[0]["reason"],"stop")
        self.assertLess(rows[0]["net"],0)

    def test_cost_assumptions_are_isolated_and_global_pause_stops_d_entries(self):
        models = futures.futures_strategies()
        self.assertIsNot(models["momentum"],algorithms.STRATEGIES["momentum"])
        self.assertEqual(algorithms.ROUND_TRIP_COST, .017)
        self.paper.configure(True,3000,.1)
        self.service.set_strategy_paused("all", True)
        self.assertFalse(self.paper.snapshot()["account"]["enabled"])

    def test_background_entries_and_exits_without_manual_order(self):
        targets = {1: .10, -1: None}
        def model(bars):
            return targets[1 if bars[-1].close > 1 else -1]

        strategy = algorithms.Strategy("test-v1", 15, model)
        fingerprint = research.code_hash()
        with self.service.store.connection(write=True) as db:
            for direction in (1,-1):
                result = {"plan":{"group":"D","venue":market.VENUE,"frame":market.FRAME,
                                  "fee":futures.FEE,"slippage":futures.HISTORICAL_SLIPPAGE,
                                  "direction":direction,"signal_version":futures.SHORT_SIGNAL_VERSION},
                          "results":[{"strategy":"momentum","asset":"XRP","version":"test-v1",
                                      "net_return":.01,"drawdown":.01,"entries":12,"exits":12,"passed":True}]}
                db.execute("INSERT INTO futures_studies VALUES (?,?,?,?)",(str(direction),fingerprint,self.now,json.dumps(result)))
        self.paper.configure(True,3000,.1)

        def next_bar():
            self.end += market.STEP
            self.now += market.STEP
            self.service.store.save_bars(market.VENUE,"XRP",market.FRAME,
                                         [markets.Bar(self.end-market.STEP,100,100.3,99.7,100,10)])

        with patch.object(futures,"futures_strategies",return_value={"momentum":strategy}):
            with patch.object(market,"book",return_value=self.quote(100)):
                self.paper._signals(self.end)
                self.paper._signals(self.end)
            self.assertEqual([lot["direction"] for lot in self.paper.snapshot()["lots"]],[1])
            next_bar()
            targets.update({1:0,-1:.10})
            with patch.object(market,"book",return_value=self.quote(100)):
                self.paper._signals(self.end)
            self.assertEqual(self.paper.snapshot()["lots"][0]["reason"],"signal")
            next_bar()
            with patch.object(market,"book",return_value=self.quote(100)):
                self.paper._signals(self.end)
            short = self.paper.snapshot()["lots"][0]
            self.assertEqual(short["direction"],-1)
            self.assertGreater(short["stop"],100)
            self.assertEqual(self.paper.snapshot()["decisions"][0]["status"],"opened_short")
            self.paper.configure(False,3000,.1)
            next_bar()
            targets[-1] = 0
            with patch.object(market,"book",return_value=self.quote(99.9)):
                self.paper._signals(self.end)
            self.assertEqual(self.paper.snapshot()["lots"][0]["reason"],"signal")
            next_bar()
            targets[-1] = .10
            with patch.object(market,"book",return_value=self.quote(100)):
                self.paper._signals(self.end)
            self.assertEqual(len(self.paper.snapshot()["lots"]),2)
            activity = self.paper.snapshot()["activity"]
            self.assertEqual(activity["last_auto"]["direction"],-1)
            self.assertEqual(activity["last_auto"]["closed"],self.now-market.STEP)
            self.assertAlmostEqual(activity["last_auto"]["net"],self.paper.snapshot()["lots"][0]["net"])
            self.assertEqual(activity["evaluated"],{"XRP":4})
