import json
import sqlite3
import tempfile
from pathlib import Path
import time
import unittest
from decimal import Decimal

from quantlab import depth_replay, live_book, markets, microstructure


class MarketRecordingTests(unittest.TestCase):
    def test_recorder_lock_excludes_second_writer_until_close(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "market.lock"
            with path.open("a+b") as first, path.open("a+b") as second:
                microstructure.lock_recorder(first)
                with self.assertRaises(BlockingIOError):
                    microstructure.lock_recorder(second)
            with path.open("a+b") as reopened:
                microstructure.lock_recorder(reopened)

    def test_replay_keeps_wire_order_and_validates_price_precision(self):
        received = time.time_ns()
        timestamp = markets.utc(received / 1e9)
        price = Decimal("100.10")
        bid = Decimal("100.00")
        quantity = Decimal("0.2500")
        crc = live_book.checksum(((price, quantity),), ((bid, quantity),))
        data = {"symbol": "BTC/USD", "timestamp": timestamp, "checksum": crc,
                "asks": [{"price": str(price), "qty": str(quantity)}],
                "bids": [{"price": str(bid), "qty": str(quantity)}]}
        book = json.dumps({"channel": "book", "type": "snapshot", "data": [data]})
        trades = json.dumps({"channel": "trade", "type": "update", "data": [
            {"symbol": "BTC/USD", "timestamp": timestamp, "side": "buy", "trade_id": 17,
             "price": str(price), "qty": str(quantity)}]})
        with sqlite3.connect(":memory:") as db:
            db.executescript(microstructure.SCHEMA)
            db.execute("INSERT INTO sessions(id,started_ns) VALUES (?,?)", (1, received))
            batch = [
                (1, 1, received, 100, "book", "snapshot", 1, book),
                (1, 2, received + 1, 101, "trade", "update", 1, trades),
            ]
            microstructure.flush(db, batch)
            self.assertEqual(microstructure.audit(db), {
                "sessions:open": 1, "book:snapshot:BTC/USD": 1, "trade:update:BTC/USD": 1,
            })
            microstructure.flush(db, [(1, i+2, received+i*10**9, 100+i*10**9,
                                       "book", "snapshot", 1, book) for i in (1, 2)])
            self.assertEqual(depth_replay.replay(db, "BTC", .1, 0, 1)["round_trips"], 1)
            self.assertEqual(depth_replay.replay(db, "BTC", .1, 250, 1)["round_trips"], 0)
            db.execute("UPDATE frames SET sequence=5 WHERE sequence=2")
            with self.assertRaisesRegex(ValueError, "incomplete"):
                microstructure.audit(db)

    def test_corrupt_frames_and_invalid_trades_are_rejected(self):
        books = live_book.OrderBooks(("BTC",))
        now = time.time_ns()
        with self.assertRaisesRegex(markets.MarketError, "WebSocket object"):
            microstructure.decode("[]", books, now)
        with self.assertRaisesRegex(markets.MarketError, "trade size or price"):
            microstructure.trade_timestamp({"symbol": "BTC/USD", "side": "buy",
                                            "price": "NaN", "qty": "1"}, books.symbols)


if __name__ == "__main__":
    unittest.main()
