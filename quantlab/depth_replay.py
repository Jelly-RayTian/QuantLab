"""Replay delayed, fully marketable round trips against captured Kraken L2."""
import argparse
import json
import math
import sqlite3
from pathlib import Path

from . import microstructure as tape, paper


def sweep(levels, qty):
    cost = 0.
    for price, size in levels:
        take = min(qty, float(size))
        cost += take*float(price)
        qty -= take
        if qty <= 0:
            return cost
    return None


def replay(db, asset, qty, delay_ms, hold_s):
    if not math.isfinite(qty) or qty <= 0 or delay_ms < 0 or hold_s < 1:
        raise ValueError("Invalid order parameters")
    tape.audit(db)
    symbol = asset + "/USD"
    closed = rejected = unfinished = 0
    pnl = fees = impact = 0.
    for session, in db.execute("SELECT id FROM sessions ORDER BY id"):
        books = tape.OrderBooks(tape.ASSETS)
        due = entry = None
        query = """SELECT received_ns,monotonic_ns,payload FROM frames
                   WHERE session=? AND channel='book' ORDER BY sequence"""
        for received, mono, payload in db.execute(query, (session,)):
            _, _, rows = tape.decode(payload, books, received)
            if not any(row["symbol"] == symbol for row in rows):
                continue
            levels = books.levels[symbol]
            mid = float(levels["asks"][0][0]+levels["bids"][0][0])/2
            if due is None:
                due = mono + delay_ms*10**6
                reference = mid
            if mono < due:
                continue
            value = sweep(levels["asks" if entry is None else "bids"], qty)
            if value is None:
                rejected += 1
                if entry is None:
                    due = None
                continue
            if entry is None:
                entry = value
                entry_impact = entry-reference*qty
                due = mono + (hold_s*1000+delay_ms)*10**6
            else:
                fee = (entry+value)*paper.KRAKEN_TAKER
                fees += fee
                pnl += value-entry-fee
                impact += entry_impact + mid*qty-value
                closed += 1
                entry = due = None
        unfinished += int(entry is not None)
    return dict(round_trips=closed, rejected_attempts=rejected, unfinished=unfinished,
                net_usd=pnl, fees_usd=fees, entry_delay_and_book_cost_usd=impact)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("db", type=Path)
    parser.add_argument("--asset", choices=tape.ASSETS, default="BTC")
    parser.add_argument("--qty", type=float, required=True)
    parser.add_argument("--delay-ms", type=int, default=250)
    parser.add_argument("--hold-s", type=int, default=60)
    args = parser.parse_args()
    with sqlite3.connect(args.db.resolve().as_uri()+"?mode=ro", uri=True) as db:
        db.execute("BEGIN")
        print(json.dumps(replay(db, args.asset, args.qty, args.delay_ms, args.hold_s), indent=2))
