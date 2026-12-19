import tempfile
import time
import unittest
from pathlib import Path
from quantlab.markets import Bar
from quantlab.service import Service


class ChartTests(unittest.TestCase):
    def test_closed_only_and_market_isolation(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Service(Path(folder)/'prices.sqlite')
            now = int(time.time())//300*300
            for venue, price in [('kraken', 100), ('kraken-perpetual', 105)]:
                bars = [Bar(now-i*300,price,price+1,price-1,price,10) for i in (0,1,2)]
                app.store.save_bars(venue, 'BTC', '5m', bars)
                data = app.chart({'frame':['5m'],'venue':[venue]})
                self.assertEqual([r[0] for r in data['bars']], [now-600,now-300])
                self.assertEqual(data['bars'][0][4],price)
            self.assertRaises(ValueError, app.chart, {'frame':['2m']})
            self.assertRaises(ValueError, app.chart, {'venue':['kraken-perpetual'],'frame':['1h']})
            self.assertRaises(ValueError, app.chart, {'asset':['invalid']})
