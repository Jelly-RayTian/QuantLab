"""Verified live books, isolated strategy accounts, and dashboard projections."""
import hashlib
import itertools
import json
import statistics
import threading
import time

from . import catalog, live_book, markets as m, paper, research
from .store import Store


def pearson(x, y):
    mx, my = statistics.mean(x), statistics.mean(y)
    return sum((a - mx) * (b - my) for a, b in zip(x, y)) / ((len(x) - 1) * statistics.stdev(x) * statistics.stdev(y))


def correlations(store, assets):
    history = {}
    for asset in assets:
        step = m.FRAMES["1h"]
        start = int(time.time()) // step * step - 73 * step
        bars = store.history("kraken", asset, "1h", start=start)
        history[asset] = {b.ts: b.close / a.close - 1 for a, b in zip(bars, bars[1:]) if b.ts - a.ts == step}
    shared = sorted(set.intersection(*(set(v) for v in history.values()))) if history else []
    data = {}
    for a, b in itertools.product(assets, repeat=2):
        x, y = ([history[k][t] for t in shared] for k in (a, b))
        data[f"{a}/{b}"] = (pearson(x, y) if len(shared) >= 24 and min(max(x)-min(x), max(y)-min(y)) > 0
                            else None)
    return {"assets": assets, "samples": len(shared), "values": data}


class Service:
    def __init__(self, path, group_b=False):
        self.store = Store(path)
        self.group_b = group_b
        self.active = m.GROUPS["A"] + (m.GROUPS["B"] if group_b else ())
        self.books = {}
        self.errors = {}
        self.correlation_cache = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def book_map(self):
        with self.lock:
            return dict(self.books)

    def _put_book(self, book):
        with self.lock:
            self.books[book.asset] = book
            self.errors.pop("kraken_stream", None)

    def _invalidate_books(self, reason):
        with self.lock:
            self.books.clear()
            self.errors["kraken_stream"] = reason

    def quotes(self, group):
        with self.lock:
            books = dict(self.books)
            problem = self.errors.get("kraken_stream")
        now = time.time()
        rows = []
        for asset in m.GROUPS[group]:
            book = books.get(asset)
            fresh = paper.fresh(book, now)
            rows.append({
                "asset": asset, "bid": book.bids[0][0] if book else None,
                "ask": book.asks[0][0] if book else None, "mid": book.mid if book else None,
                "spread_bps": (book.asks[0][0] - book.bids[0][0]) / book.mid * 10_000 if book else None,
                "fresh": fresh, "seen": book.seen if book else None,
                "event_at": book.event_at if book else None,
                "latency_ms": book.latency_ms if book else None,
                "source": book.source if book else None,
            })
        return {"group": group, "markets": rows, "at": now, "error": problem, "enabled": self.enabled(group)}

    def market_series(self, group, asset):
        if not self.enabled(group) or asset not in m.GROUPS[group]:
            raise ValueError("Market series is unavailable for this group or asset")
        start = int(time.time()) // 60 * 60 - 30 * 60
        return [[b.ts + 60, b.close] for b in self.store.history("kraken", asset, "1m", start)]

    def enabled(self, group):
        return group == "A" or group == "B" and self.group_b

    def _candidates(self):
        return [(group, asset, key) for group in ("A", "B") if self.enabled(group)
                for asset in m.GROUPS[group] for key in catalog.CATALOG if catalog.strategy_state(key) == "enabled"]

    def run_strategy(self, group, asset, key, frame, bars):
        plugin = catalog.require(key)
        step = m.FRAMES[frame]
        window = bars[-plugin.lookback:]
        if len(window) < plugin.lookback or any(b.ts - a.ts != step for a, b in zip(window, window[1:])):
            return
        end = window[-1].ts + step
        books = self.book_map()
        now = time.time()
        if not 0 <= now - end <= min(120, step):
            return
        signature = research.code_hash()[:12]
        account = f"{group}:{key}:{plugin.version}:{signature}:{asset}:{frame}"
        book = books.get(asset)
        if not paper.fresh(book, now) or book.event_at < end:
            return
        with self.store.connection() as db:
            if db.execute("SELECT 1 FROM decisions WHERE account=? AND bar_end=?", (account, end)).fetchone():
                return
            reserved = db.execute("SELECT 1 FROM holdouts WHERE begins<? AND ends>?", (end, window[0].ts)).fetchone()
            if reserved:
                return
        weight = catalog.target_weight(plugin, window)
        with self.store.connection(write=True) as db:
            # A research process may have reserved a holdout since the initial read.
            if db.execute("SELECT 1 FROM holdouts WHERE begins<? AND ends>?", (end, window[0].ts)).fetchone():
                return
            self.store.add_account(db, account, group, "strategy", key, plugin.version, asset, frame)
            status = "no_signal"
            registered = db.execute("INSERT OR IGNORE INTO decisions VALUES (?,?,?)", (account, end, status))
            if registered.rowcount != 1 or weight is None:
                return
            with self.lock:
                book = self.books.get(asset)
                now = time.time()
                if not paper.fresh(book, now) or book.event_at < end:
                    # No decision consumed until a valid executable observation is available.
                    db.execute("DELETE FROM decisions WHERE account=? AND bar_end=?", (account, end))
                    return
                cash = db.execute("SELECT cash FROM accounts WHERE id=?", (account,)).fetchone()[0]
                positions = paper.account_positions(db, account)
                qty = positions[asset]["qty"] if asset in positions else 0
                equity = paper.mark(cash, positions, self.books, now)
                if equity is None:
                    db.execute("DELETE FROM decisions WHERE account=? AND bar_end=?", (account, end))
                    return
                delta = min(weight, paper.MAX_ASSET_WEIGHT) * equity - qty * book.mid
                if abs(delta) >= paper.MIN_TICKET:
                    order_id = hashlib.sha256(f"{account}/{end}".encode()).hexdigest()
                    # Size buys slightly inside the limit to cover visible spread and taker fees.
                    amount = abs(delta) * (0.98 if delta > 0 else 1)
                    if amount >= paper.MIN_TICKET:
                        try:
                            paper.order(db, account, (asset,), asset, "buy" if delta > 0 else "sell",
                                        amount, self.books, order_id, end)
                            status = "filled"
                        except ValueError as exc:
                            status = f"rejected: {exc}"
            db.execute("UPDATE decisions SET status=? WHERE account=? AND bar_end=?", (status, account, end))

    def _sample_equity(self):
        if self.stop.is_set():
            return
        books = self.book_map()
        now = time.time()
        with self.store.connection(write=True) as db:
            for row in db.execute("SELECT id,cash FROM accounts").fetchall():
                value = paper.mark(row["cash"], paper.account_positions(db, row["id"]), books, now)
                paper.update_equity(db, row["id"], value, now)

    def candle_loop(self):
        last = {}
        windows = {}
        while not self.stop.is_set():
            now = int(time.time())
            candidates = self._candidates()
            subscriptions = {(asset, frame) for _, asset, _ in candidates for frame in m.FRAMES}
            subscriptions |= {(asset, frame) for asset in self.active for frame in ("1m", "1h")}
            pending = [(asset, frame) for asset, frame in sorted(subscriptions)
                       if now // m.FRAMES[frame] != last.get((asset, frame))]
            for asset, frame in pending:
                if self.stop.is_set():
                    return
                bucket = int(time.time()) // m.FRAMES[frame]
                try:
                    bars = m.kraken_candles(asset, frame)
                    self.store.save_bars("kraken", asset, frame, bars)
                    if not bars or bars[-1].ts < (bucket - 1) * m.FRAMES[frame]:
                        continue
                    last[(asset, frame)] = bucket
                    windows[(asset, frame)] = bars
                    with self.lock:
                        self.errors.pop(f"{asset}/{frame}", None)
                except (ValueError, OSError, KeyError, StopIteration) as exc:
                    with self.lock:
                        self.errors[f"{asset}/{frame}"] = str(exc)
            for group, asset, key in candidates:
                for frame in m.FRAMES:
                    try:
                        self.run_strategy(group, asset, key, frame, windows.get((asset, frame), ()))
                        with self.lock:
                            self.errors.pop(f"{asset}/{key}/{frame}", None)
                    except Exception as exc:
                        with self.lock:
                            self.errors[f"{asset}/{key}/{frame}"] = str(exc)
            if any(frame == "1h" for _, frame in pending):
                for group in ("A", "B"):
                    if self.enabled(group):
                        value = correlations(self.store, m.GROUPS[group])
                        with self.lock:
                            self.correlation_cache[group] = value
            self.stop.wait(12)

    def discovery_loop(self):
        while not self.stop.is_set():
            try:
                self.store.save_discovery(m.dex_pairs())
                with self.lock:
                    self.errors.pop("dex_screener", None)
            except (ValueError, OSError, KeyError) as exc:
                with self.lock:
                    self.errors["dex_screener"] = str(exc)
            self.stop.wait(180)

    def start(self):
        def equity():
            while not self.stop.is_set():
                self._sample_equity()
                self.stop.wait(5)

        def stream():
            live_book.follow(self.active, self.stop, self._put_book, self._invalidate_books)

        for task in (stream, equity, self.candle_loop, self.discovery_loop):
            threading.Thread(target=task, daemon=True, name=task.__name__).start()

    def manual(self, group, asset, side, amount, request_id):
        if not self.enabled(group):
            raise ValueError("This group is not enabled for paper execution")
        if asset not in m.GROUPS[group]:
            raise ValueError("Asset is outside this group")
        with self.store.connection(write=True) as db:
            with self.lock:
                return paper.order(db, f"group-{group}", m.GROUPS[group], asset, side, amount,
                                   self.books, request_id, correlations=self.correlation_cache.get(group))

    def state(self, group):
        now = time.time()
        with self.lock:
            books, errors = dict(self.books), dict(self.errors)
            correlation = self.correlation_cache.get(group, {})
        account = f"group-{group}"
        with self.store.connection() as db:
            root = dict(db.execute("SELECT * FROM accounts WHERE id=?", (account,)).fetchone())
            positions = paper.account_positions(db, account)
            equity = paper.mark(root["cash"], positions, books, now)
            root["equity"] = equity
            root["return"] = equity / root["initial"] - 1 if equity is not None else None
            cost = db.execute("SELECT coalesce(sum(fee),0),coalesce(sum(slip),0) FROM fills WHERE account=?",
                              (account,)).fetchone()
            root["fees"], root["slippage"] = cost
            root["positions"] = []
            for item in db.execute("""
                SELECT asset,sum(realized) AS realized FROM fills WHERE account=? GROUP BY asset ORDER BY asset
                """, (account,)):
                asset = item["asset"]
                holding = positions.get(asset)
                value = 0.0 if holding is None else (holding["qty"] * books[asset].mid if fresh_asset(books, asset, now) else None)
                basis = holding["basis"] if holding else 0
                root["positions"].append({"asset": asset, "value": value, "qty": holding["qty"] if holding else 0,
                                          "pnl": None if value is None else item["realized"] + value - basis,
                                          "weight": value / equity if equity and value is not None else None})
            curve = [list(r) for r in reversed(db.execute(
                "SELECT ts,value FROM equity WHERE account=? ORDER BY ts DESC LIMIT 600", (account,)).fetchall())]
            days = [list(row) for row in db.execute("""
                SELECT e.ts,e.value FROM equity e JOIN (
                    SELECT max(ts) AS ts FROM equity WHERE account=? GROUP BY ts / 86400
                    ORDER BY ts DESC LIMIT 367
                ) d ON d.ts=e.ts WHERE e.account=? ORDER BY e.ts
                """, (account, account))]
            candidates = [dict(r) for r in db.execute("""
                SELECT a.id,a.strategy,a.version,a.asset,a.timeframe,a.cash,a.max_dd,a.halt,
                   (SELECT count(*) FROM fills f WHERE f.account=a.id) AS fills,
                   (SELECT d.status FROM decisions d WHERE d.account=a.id ORDER BY d.bar_end DESC LIMIT 1) AS status
                FROM accounts a WHERE a.cohort=? AND a.kind='strategy' ORDER BY a.id
                """, (group,))]
            for candidate in candidates:
                value = paper.mark(candidate["cash"], paper.account_positions(db, candidate["id"]), books, now)
                candidate["return"] = value / 10_000 - 1 if value is not None else None
            trades = [dict(r) for r in db.execute(
                "SELECT * FROM fills WHERE account=? ORDER BY at DESC LIMIT 50", (account,))]
            discovery = [dict(r) for r in db.execute("SELECT * FROM discovery ORDER BY last_seen DESC LIMIT 50")]
            experiments = []
            for row in db.execute("SELECT id,state,created,plan,content_hash,validation,final FROM experiments ORDER BY created DESC"):
                plan = json.loads(row["plan"])
                result = json.loads(row["validation"]) if row["validation"] else []
                experiments.append({"id": row["id"], "state": row["state"], "created": row["created"],
                                    "group": plan["group"], "cells": plan["hypothesis_count"],
                                    "validation": result, "ranking": research.ranking(result),
                                    "holdout": json.loads(row["final"]) if row["final"] else [],
                                    "fingerprint": row["content_hash"][:12]})
        return {"group": group, "account": root, "curve": curve, "sharpe": research.daily_sharpe(days),
                "correlations": correlation, "paper_enabled": self.enabled(group),
                "candidates": candidates, "fills": trades, "discovery": discovery,
                "experiments": experiments, "timeframes": list(m.FRAMES),
                "catalog": [{"name": name, "id": key, "state": catalog.strategy_state(key), "requires": deps}
                            for key, (name, deps) in catalog.CATALOG.items()],
                "markets": self.quotes(group)["markets"],
                "errors": errors, "at": now}


def fresh_asset(books, asset, now):
    return paper.fresh(books.get(asset), now)
