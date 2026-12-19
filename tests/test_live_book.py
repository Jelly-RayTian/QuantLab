import json
import threading
import time
import unittest
from decimal import Decimal
from unittest.mock import Mock, patch

from quantlab import live_book, markets, paper


class KrakenBookTests(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.timestamp = markets.utc(self.now)
        self.book = live_book.OrderBooks(("BTC",))

    def test_official_snapshot_and_atomic_deletions(self):
        # Reference fixture from Kraken's WebSocket v2 checksum documentation.
        asks = [
            ("45285.2", "0.00100000"), ("45286.4", "1.54571953"),
            ("45286.6", "1.54571109"), ("45289.6", "1.54560911"),
            ("45290.2", "0.15890660"), ("45291.8", "1.54553491"),
            ("45294.7", "0.04454749"), ("45296.1", "0.35380000"),
            ("45297.5", "0.09945542"), ("45299.5", "0.18772827"),
        ]
        bids = [
            ("45283.5", "0.10000000"), ("45283.4", "1.54582015"),
            ("45282.1", "0.10000000"), ("45281.0", "0.10000000"),
            ("45280.3", "1.54592586"), ("45279.0", "0.07990000"),
            ("45277.6", "0.03310103"), ("45277.5", "0.30000000"),
            ("45277.3", "1.54602737"), ("45276.6", "0.15445238"),
        ]

        def levels(values):
            return [{"price": Decimal(p), "qty": Decimal(q)} for p, q in values]

        snapshot = {"symbol": "BTC/USD", "timestamp": self.timestamp, "asks": levels(asks),
                    "bids": levels(bids), "checksum": 3310070434}
        local = self.book.apply("snapshot", snapshot, self.now)
        self.assertEqual((local.bids[0][0], local.asks[0][0]), (45283.5, 45285.2))
        self.assertTrue(paper.fresh(local, self.now))
        self.assertFalse(paper.fresh(local, self.now + 13))
        next_asks = ((Decimal("45286.0"), Decimal("0.00300000")),
                     *(tuple(map(Decimal, row)) for row in asks[1:]))
        expected = live_book.checksum(next_asks, tuple(tuple(map(Decimal, row)) for row in bids))
        event = {"symbol": "BTC/USD", "timestamp": self.timestamp, "checksum": expected,
                 "asks": levels([("45285.2", "0"), ("45286.0", "0.00400000"), ("45286.0", "0.00300000")])}
        with self.assertRaisesRegex(markets.MarketError, "checksum"):
            self.book.apply("update", dict(event, checksum=0), self.now)
        local = self.book.apply("update", event, self.now)
        self.assertEqual(local.asks[0], (45286, 0.003))

    def test_update_before_snapshot_and_rest_never_executable(self):
        with self.assertRaisesRegex(markets.MarketError, "before its snapshot"):
            self.book.apply("update", {"symbol": "BTC/USD"}, self.now)
        rest = markets.Book("kraken", "BTC", self.now, 3, ((10, 50),), ((11, 50),),
                            source="kraken_rest")
        self.assertFalse(paper.fresh(rest, self.now))

    def test_heartbeat_without_book_updates_invalidates_the_stream(self):
        stop = threading.Event()
        socket = Mock()
        snapshot = {"symbol":"BTC/USD", "timestamp":self.timestamp,
                    "asks":[{"price":"101","qty":"1"}], "bids":[{"price":"100","qty":"1"}],
                    "checksum":live_book.checksum(((Decimal("101"), Decimal("1")),),
                                                   ((Decimal("100"), Decimal("1")),))}
        socket.recv.side_effect = [json.dumps({"channel":"book", "type":"snapshot", "data":[snapshot]}),
                                   '{"channel":"heartbeat"}']
        reasons = []
        def invalidate(reason):
            reasons.append(reason)
            stop.set()
        published = []
        with patch("websocket.create_connection", return_value=socket), patch("time.time", return_value=self.now), \
                patch("time.monotonic", side_effect=(0, 1, 1, 14)):
            live_book.follow(("BTC",), stop, published.append, invalidate)
        self.assertEqual(len(published), 1)
        self.assertEqual(reasons, ["Kraken stopped publishing fresh verified order books"])
        socket.shutdown.assert_called_once()
