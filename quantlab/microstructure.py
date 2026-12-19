"""Record public Kraken trades and verified L2 messages for later event replay."""
import argparse
import errno
import os
import json
import signal
import sqlite3
import threading
import time
from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from .live_book import DEPTH, SOCKET_TIMEOUT, URL, OrderBooks
from .markets import GROUPS, MarketError

ASSETS = GROUPS["A"]
SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY, started_ns INTEGER NOT NULL, ended_ns INTEGER, reason TEXT
);
CREATE TABLE IF NOT EXISTS frames (
    session INTEGER NOT NULL REFERENCES sessions(id),
    sequence INTEGER NOT NULL, received_ns INTEGER NOT NULL, monotonic_ns INTEGER NOT NULL,
    channel TEXT NOT NULL, type TEXT NOT NULL, item_count INTEGER NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (session, sequence)
) WITHOUT ROWID;
"""


def trade_timestamp(row, symbols):
    if row["symbol"] not in symbols or row["side"] not in ("buy", "sell"):
        raise MarketError("Unexpected Kraken trade market or side")
    for key in ("price", "qty"):
        value = Decimal(row[key])
        if not value.is_finite() or value <= 0:
            raise MarketError("Invalid Kraken trade size or price")
    if type(row["trade_id"]) is not int:
        raise MarketError("Invalid Kraken trade ID")
    timestamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        raise MarketError("Kraken trade timestamp has no UTC offset")
    return timestamp


def decode(payload, books, received_ns):
    message = json.loads(payload, parse_float=Decimal)
    if not isinstance(message, dict):
        raise MarketError("Expected a Kraken WebSocket object")
    if message.get("success") is False:
        raise MarketError(message.get("error", "Kraken subscription rejected"))
    channel = message.get("channel")
    if channel == "status" and message["data"][0]["system"] != "online":
        raise MarketError("Kraken Spot is not online")
    if channel not in ("book", "trade"):
        return None
    kind, rows = message["type"], message["data"]
    if not rows or kind not in ("snapshot", "update"):
        raise MarketError("Unexpected Kraken market frame")
    for row in rows:
        if channel == "book":
            books.apply(kind, row, received_ns / 1e9)
        else:
            trade_timestamp(row, books.symbols)
    return channel, kind, rows


def flush(db, batch):
    if batch:
        with db:
            db.executemany("INSERT INTO frames VALUES (?,?,?,?,?,?,?,?)", batch)
        batch.clear()


def size_bytes(path):
    candidates = (path, path.with_name(path.name + "-wal"))
    return sum(item.stat().st_size for item in candidates if item.exists())


def record(db, path, stop, seconds, size_limit):
    import websocket

    end = time.monotonic() + seconds
    delay = 1
    while not stop.is_set() and time.monotonic() < end:
        if size_bytes(path) >= size_limit:
            return "size_limit"
        books = OrderBooks(ASSETS)
        socket = None
        batch = []
        sequence = 0
        reason = "stopped"
        with db:
            session = db.execute("INSERT INTO sessions(started_ns) VALUES (?)", (time.time_ns(),)).lastrowid
        try:
            socket = websocket.create_connection(URL, timeout=SOCKET_TIMEOUT)
            for channel in ("book", "trade"):
                params = {"channel": channel, "symbol": list(books.symbols), "snapshot": channel == "book"}
                if channel == "book":
                    params["depth"] = DEPTH
                socket.send(json.dumps({"method": "subscribe", "params": params}))
            last_flush = started = time.monotonic()
            acknowledged = set()
            while not stop.is_set() and time.monotonic() < end:
                payload = socket.recv()
                mono_ns, wall_ns = time.monotonic_ns(), time.time_ns()
                if not payload:
                    raise MarketError("Kraken closed the recording connection")
                result = decode(payload, books, wall_ns)
                if result:
                    channel, kind, rows = result
                    sequence += 1
                    batch.append((session, sequence, wall_ns, mono_ns, channel, kind, len(rows), payload))
                else:
                    status = json.loads(payload)
                    if status.get("method") == "subscribe" and status.get("success"):
                        item = status["result"]
                        acknowledged.add((item["channel"], item["symbol"]))
                now = time.monotonic()
                if len(books.levels) == len(ASSETS) and len(acknowledged) == len(ASSETS) * 2:
                    delay = 1
                elif now - started > 10:
                    raise MarketError("Missing subscription confirmation or opening snapshot")
                if len(batch) >= 256 or now - last_flush >= 0.5:
                    flush(db, batch)
                    last_flush = now
                    if size_bytes(path) >= size_limit:
                        reason = "size_limit"
                        break
            if not stop.is_set() and time.monotonic() >= end:
                reason = "duration_limit"
        except (OSError, ValueError, ArithmeticError, KeyError, TypeError, IndexError,
                websocket.WebSocketException) as exc:
            reason = f"gap: {exc}"
        finally:
            if socket is not None:
                socket.shutdown()
            flush(db, batch)
            with db:
                db.execute("UPDATE sessions SET ended_ns=?,reason=? WHERE id=?",
                           (time.time_ns(), reason, session))
        if not reason.startswith("gap:"):
            return reason
        print(reason, flush=True)
        stop.wait(min(delay, max(0, end - time.monotonic())))
        delay = min(delay * 2, 30)
    return "stopped" if stop.is_set() else "duration_limit"


def audit(db):
    """Re-decode captured input in receive order, resetting the book at each session."""
    counts = Counter()
    sessions = db.execute("SELECT id,reason FROM sessions ORDER BY id").fetchall()
    for session, reason in sessions:
        counts[f"sessions:{reason.split(':', 1)[0] if reason else 'open'}"] += 1
        books = OrderBooks(ASSETS)
        last_mono = 0
        query = """SELECT sequence,received_ns,monotonic_ns,channel,type,item_count,payload
                   FROM frames WHERE session=? ORDER BY sequence"""
        for expected, (sequence, received, mono, channel, kind, count, payload) in enumerate(db.execute(query, (session,)), 1):
            if sequence != expected or mono < last_mono:
                raise ValueError(f"Recording sequence is incomplete in session {session}")
            last_mono = mono
            result = decode(payload, books, received)
            if result is None or result[:2] != (channel, kind) or len(result[2]) != count:
                raise ValueError(f"Recording metadata disagrees with payload in session {session}")
            for row in result[2]:
                counts[f"{channel}:{kind}:{row['symbol']}"] += 1
    return dict(counts)


def lock_recorder(lock):
    """Keep an exclusive nonblocking lock until the caller closes the file."""
    if os.name == "nt":
        import msvcrt

        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno != errno.EACCES:
                raise
            raise BlockingIOError("Recorder already running") from exc
    else:
        import fcntl

        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def main():
    parser = argparse.ArgumentParser(description="Read-only Kraken L2 and trade recorder")
    parser.add_argument("--db", type=Path, default=Path("data/kraken-ticks.sqlite"))
    sub = parser.add_subparsers(dest="action", required=True)
    capture = sub.add_parser("record")
    capture.add_argument("--seconds", type=int, default=3600)
    capture.add_argument("--max-mib", type=int, default=512)
    sub.add_parser("audit")
    args = parser.parse_args()
    path = args.db.resolve()
    if args.action == "audit":
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            db.execute("BEGIN")
            print(json.dumps(audit(db), indent=2, sort_keys=True))
        return
    if args.seconds <= 0 or args.max_mib <= 0:
        parser.error("Recording duration and size limit must be positive")
    path.parent.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, lambda *_: stop.set())
    with path.with_suffix(".lock").open("a+b") as lock:
        try:
            lock_recorder(lock)
        except BlockingIOError:
            parser.error("A recorder already owns this database")
        with sqlite3.connect(path) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(SCHEMA)
            with db:
                db.execute("UPDATE sessions SET ended_ns=?, reason=? WHERE ended_ns IS NULL",
                           (time.time_ns(), "gap: previous recorder exited without a closing record"))
            print(f"Recording Kraken {', '.join(ASSETS)} into {path}", flush=True)
            outcome = record(db, path, stop, args.seconds, args.max_mib * 1024 * 1024)
            print(f"Recording finished: {outcome}", flush=True)


if __name__ == "__main__":
    main()
