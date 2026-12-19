import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from quantlab import advisor, markets
from quantlab.service import Service


class ModelTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = Service(Path(folder.name)/'paper.sqlite')
        self.end = int(time.time())//3600*3600
        self.bars = [markets.Bar(self.end-i*3600,100,101,99,100,10) for i in range(384,0,-1)]
        self.auto = self.app.portfolio_auto
        self.account = self.app.state("A")["account"]["id"]

    def test_flat_missing_and_unsupported(self):
        with self.app.store.connection() as db:
            self.assertEqual(advisor.signal(db,self.bars,self.end)["target"],0)
            self.assertNotIn("target",advisor.signal(db,self.bars[:-1],self.end))
        with self.assertRaises(ValueError):
            self.auto.configure("A",self.account,True,1,900,True,"5m",True)
        self.assertFalse(self.app.state("A")["portfolio_auto"]["ai"])

    def test_paper_entry_duplicate_guard_and_signal_exit(self):
        for asset in markets.GROUPS["A"]:
            self.app.store.save_bars("kraken",asset,"1h",self.bars)
        def book():
            self.app.books["BTC"]=markets.Book("kraken","BTC",time.time(),1,
                ((99.99,30),),((100.01,30),),"kraken_ws_v2",time.time(),time.monotonic())
        with patch("time.time",return_value=self.end+10):
            book()
            self.auto.configure("A",self.account,True,1,900,True,"1h",True)
            with patch.object(advisor,"signal",side_effect=[{"target":.15},{"target":None},{"target":0}]):
                self.auto.process_ready_bar("A")
            self.auto.process_ready_bar("A")
            result=self.app.state("A")
            self.assertEqual(len(result["fills"]),1)
            self.assertEqual(result["portfolio_auto"]["lots"][0]["strategy"],advisor.KEY)
        with patch("time.time",return_value=self.end+3610):
            book()
            for asset in markets.GROUPS["A"]:
                self.app.store.save_bars("kraken",asset,"1h",[markets.Bar(self.end,100,101,99,100,10)])
            self.auto.process_ready_bar("A")
            self.auto.process_exits()
            self.assertEqual(len(self.app.state("A")["fills"]),2)
