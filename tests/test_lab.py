import json
import math
import tempfile
import unittest
from pathlib import Path

from quantlab import depth_replay, lab, markets
from quantlab.store import Store


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.rows = []
        for i in range(340):
            a = 100 + 5*math.sin(i/12) + i*.05
            b = 80 + 3*math.cos(i/15)
            self.rows.append((i*3600,a,a+1,a-1,a,100,i*3600,b,b+1,b-1,b,200))

    def test_report_and_reproducible_stress(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder)/"lab.db")
            for asset, col in (("BTC",0),("ETH",6)):
                store.save_bars("kraken", asset, "1h",
                                [markets.Bar(*r[col:col+6]) for r in self.rows])
            report = lab.report(store, {})
            json.dumps(report, allow_nan=False)
            self.assertEqual(report["results"], lab.simulate(self.rows)["results"])
            self.assertEqual(len(report["results"]), 12)
            with store.connection(write=True) as db:
                db.execute("DELETE FROM bars WHERE ts=?", (300*3600,))
            with self.assertRaises(ValueError):
                lab.report(store, {})

    def test_future_prices_do_not_change_past_equity(self):
        before = lab.simulate(self.rows)
        self.rows[-1] = self.rows[-1][:1]+(160,)+self.rows[-1][2:]
        after = lab.simulate(self.rows)
        for r in before["results"]:
            other = next(q for q in after["results"] if q["name"]==r["name"])
            self.assertEqual(r["curve"][:-1], other["curve"][:-1])

    def test_latency_and_impact(self):
        base = lab.simulate(self.rows, 0, 0)
        delayed = lab.simulate(self.rows, 2, 100)
        self.assertEqual(delayed["start"], base["start"]+2)
        high = lab.simulate(self.rows, 0, 100)
        slow = lab.simulate(self.rows, interval=24)
        self.assertTrue(all(r["trades"] <= 7 for r in slow["results"]))
        for row in high["results"]:
            low = next(x for x in base["results"] if x["name"]==row["name"])
            if row["trades"]:
                self.assertGreater(row["slips"], low["slips"])
            else:
                self.assertEqual(row["slips"], 0)

    def test_selection(self):
        result = lab.simulate(self.rows, strategies=["ridge","rsi","ridge"])
        self.assertEqual({r["key"] for r in result["results"]}, {"ridge","rsi"})
        for invalid in ([], ["unknown"]):
            with self.assertRaises(ValueError):
                lab.simulate(self.rows, strategies=invalid)

    def test_depth_and_drawdown(self):
        self.assertEqual(depth_replay.sweep([(10,1),(11,2)],2),21)
        self.assertIsNone(depth_replay.sweep([(10,1)],2))
        self.assertAlmostEqual(lab.drawdown([1,1.2,.9,1.1]),.25)
        self.assertIsNone(lab.metrics([0]*10)["sharpe"])
