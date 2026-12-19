"""Verified Kraken Spot WebSocket v2 market data."""
import json
import time
import zlib
from datetime import datetime
from decimal import Decimal

from .markets import Book, MarketError
from .paper import BOOK_MAX_AGE

URL = "wss://ws.kraken.com/v2"
DEPTH = 10
SOCKET_TIMEOUT = 5
MAX_FUTURE_SECONDS = 2


def digits(value):
    return format(value, "f").replace(".", "").lstrip("0")


def checksum(asks, bids):
    value = "".join(digits(price) + digits(qty) for price, qty in (*asks, *bids))
    return zlib.crc32(value.encode("ascii"))


class OrderBooks:
    """Apply atomic messages in arrival order, with exchange-precision decimals."""

    def __init__(self, assets):
        self.symbols = {f"{asset}/USD": asset for asset in assets}
        self.levels = {}

    def apply(self, message_type, row, received):
        symbol = row["symbol"]
        if symbol not in self.symbols:
            raise MarketError("Received an unexpected market symbol")
        if message_type == "snapshot":
            previous = {"bids": (), "asks": ()}
        elif message_type == "update" and symbol in self.levels:
            previous = self.levels[symbol]
        else:
            raise MarketError("Received a book update before its snapshot")

        updated = {}
        for side in ("asks", "bids"):
            levels = dict(previous[side])
            for item in row.get(side, ()):
                price, quantity = Decimal(item["price"]), Decimal(item["qty"])
                if not price.is_finite() or not quantity.is_finite() or price <= 0 or quantity < 0:
                    raise MarketError("Invalid L2 price level")
                if quantity == 0:
                    levels.pop(price, None)
                else:
                    # Preserve the exact decimal representation of the newest event.
                    levels.pop(price, None)
                    levels[price] = quantity
            updated[side] = sorted(levels.items(), reverse=side == "bids")[:DEPTH]
        bids, asks = updated["bids"], updated["asks"]
        if not bids or not asks or bids[0][0] >= asks[0][0]:
            raise MarketError(f"Empty or crossed order book: {symbol}")
        if checksum(asks, bids) != row["checksum"]:
            raise MarketError(f"Kraken L2 CRC32 checksum failed: {symbol}")

        timestamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            raise MarketError("Kraken event timestamp has no UTC offset")
        event_at = timestamp.timestamp()
        if event_at - received > MAX_FUTURE_SECONDS:
            raise MarketError("Exchange timestamp is ahead of the system clock")
        self.levels[symbol] = updated
        return Book(
            "kraken", self.symbols[symbol], received, (received - event_at) * 1000,
            tuple((float(p), float(q)) for p, q in bids),
            tuple((float(p), float(q)) for p, q in asks),
            source="kraken_ws_v2", event_at=event_at, received_mono=time.monotonic(),
        )


def follow(assets, stop, publish, invalidate):
    import websocket

    delay = 1
    while not stop.is_set():
        socket = None
        settings = OrderBooks(assets)
        try:
            socket = websocket.create_connection(URL, timeout=SOCKET_TIMEOUT)
            socket.send(json.dumps({
                "method": "subscribe", "params": {
                    "channel": "book", "symbol": list(settings.symbols),
                    "depth": DEPTH, "snapshot": True,
                },
            }))
            snapshots_by = time.monotonic() + 10
            fresh_book_by = snapshots_by + BOOK_MAX_AGE
            while not stop.is_set():
                raw = socket.recv()
                received = time.time()
                if not raw:
                    raise MarketError("Kraken closed the WebSocket")
                message = json.loads(raw, parse_float=Decimal)
                if message.get("success") is False:
                    raise MarketError(message.get("error", "Kraken rejected the subscription"))
                if message.get("channel") == "status" and message["data"][0]["system"] != "online":
                    raise MarketError("Kraken Spot is not online")
                if message.get("channel") == "book":
                    for row in message["data"]:
                        book = settings.apply(message["type"], row, received)
                        if received - book.event_at <= BOOK_MAX_AGE:
                            fresh_book_by = book.received_mono + BOOK_MAX_AGE
                        publish(book)
                if len(settings.levels) == len(assets):
                    if time.monotonic() >= fresh_book_by:
                        raise MarketError("Kraken stopped publishing fresh verified order books")
                    delay = 1
                elif time.monotonic() > snapshots_by:
                    raise MarketError("Kraken L2 snapshot timed out")
        except (OSError, ValueError, KeyError, TypeError, IndexError, ArithmeticError, websocket.WebSocketException) as exc:
            invalidate(str(exc))
        finally:
            if socket is not None:
                try:
                    socket.shutdown()
                except (OSError, websocket.WebSocketException):
                    pass
        if stop.wait(delay):
            break
        delay = min(delay * 2, 30)
