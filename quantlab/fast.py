"""Independent event-driven L2 experiments. Never sends orders."""
import argparse
import json
import sqlite3
from contextlib import closing
import threading
import time
from pathlib import Path

from . import microstructure as tape, paper
from .depth_replay import sweep

NAMES = {"depth": "五档失衡", "micro": "微价格偏移", "pulse": "短线动量"}
MAX_AGE_MS = 3000
DELAY = .100
HOLD = 2.
USD = 100.


def pressure(bids, asks, n):
    buy = sum(q for _,q in bids[:n])
    sell = sum(q for _,q in asks[:n])
    return (buy-sell)/(buy+sell)


class Trial:
    def __init__(self):
        self.pending = self.position = None
        self.closed = self.rejected = self.interrupted = self.signals = 0
        self.gross = self.fees = self.wait = 0.

    def interrupt(self):
        self.interrupted += int(self.position is not None)
        self.pending = self.position = None

    def update(self, now, bids, asks, signal):
        if self.pending is not None:
            if now-self.pending < DELAY:
                return
            selling = self.position is not None
            qty = self.position[0] if selling else USD/asks[0][0]
            value = sweep(bids if selling else asks, qty)
            wait = now-self.pending
            self.pending = None
            if value is None:
                self.rejected += 1
                return
            if selling:
                self.closed += 1
                self.gross += value-self.position[1]
                self.fees += (value+self.position[1])*paper.KRAKEN_TAKER
                self.wait += wait+self.position[3]
                self.position = None
            else:
                self.position = (qty,value,now,wait)
        elif self.position is not None:
            if now-self.position[2] >= HOLD:
                self.pending = now
        elif signal:
            self.signals += 1
            self.pending = now

    def report(self):
        return dict(signals=self.signals, closed=self.closed, rejected=self.rejected,
                    gross=self.gross, fees=self.fees, net=self.gross-self.fees,
                    latency_ms=500*self.wait/self.closed if self.closed else None,
                    interrupted=self.interrupted, open=int(self.position is not None),
                    pending=self.pending is not None)


class Monitor:
    def __init__(self):
        self.lock = threading.Lock()
        self.trials = {a:{k:Trial() for k in NAMES} for a in tape.ASSETS}
        self.last = {}
        self.count = dict.fromkeys(tape.ASSETS,0)

    def reset(self):
        with self.lock:
            for trials in self.trials.values():
                for trial in trials.values():
                    trial.interrupt()
            self.last.clear()

    def tick(self, asset, now, bids, asks):
        if asset not in self.trials:
            return
        with self.lock:
            trials = self.trials[asset]
            mid = (asks[0][0]+bids[0][0])/2
            prev = self.last.get(asset)
            if prev and (now < prev[0] or now-prev[0] > 3):
                for trial in trials.values():
                    trial.interrupt()
                prev = None
            depth = pressure(bids, asks, 5)
            micro = pressure(bids, asks, 1)/2
            signals = dict(depth=depth>.35, micro=micro>.25,
                           pulse=bool(prev and mid/prev[1]-1>.00001))
            self.last[asset] = (now,mid,depth,micro)
            self.count[asset] += 1
            for key,trial in trials.items():
                trial.update(now,bids,asks,signals[key])

    def snapshot(self):
        with self.lock:
            result = {}
            for asset,trials in self.trials.items():
                last = self.last.get(asset)
                result[asset] = dict(events=self.count[asset],
                    age=time.monotonic()-last[0] if last else None,
                    depth=last[2] if last else None, micro=last[3] if last else None,
                    results=[dict(name=NAMES[k],key=k,**t.report()) for k,t in trials.items()])
            return result


def replay(path):
    monitor = Monitor()
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        tape.audit(db)
        for session, in db.execute("SELECT id FROM sessions ORDER BY id"):
            monitor.reset()
            books = tape.OrderBooks(tape.ASSETS)
            for received,mono,payload in db.execute(
                    "SELECT received_ns,monotonic_ns,payload FROM frames WHERE session=? AND channel='book' ORDER BY sequence",
                    (session,)):
                message = json.loads(payload, parse_float=tape.Decimal)
                for row in message["data"]:
                    book = books.apply(message["type"],row,received/1e9)
                    if book.latency_ms <= MAX_AGE_MS:
                        monitor.tick(book.asset,mono/1e9,book.bids,book.asks)
    result = monitor.snapshot()
    for item in result.values():
        item.pop("age")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("file",type=Path)
    print(json.dumps(replay(parser.parse_args().file),indent=2))
