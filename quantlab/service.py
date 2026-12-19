"""Verified live books, isolated strategy accounts, and dashboard projections."""
import hashlib
import itertools
import json
import statistics
import threading
import time

from decimal import Decimal, InvalidOperation

from . import catalog, dex_research, live_book, markets as m, paper, research, trade_pnl
from .store import Store
from .fast import Monitor, MAX_AGE_MS
from .portfolio_auto import Automation, FRAME as PORTFOLIO_FRAME, PORTFOLIO_FRAMES
from .futures_paper import FuturesPaper


def pearson(x, y):
    mx, my = statistics.mean(x), statistics.mean(y)
    return sum((a - mx) * (b - my) for a, b in zip(x, y)) / ((len(x) - 1) * statistics.stdev(x) * statistics.stdev(y))


def correlations(store, assets):
    history = {}
    for asset in assets:
        step = m.FRAMES["1h"]
        end = int(time.time()) // step * step
        bars = store.history("kraken", asset, "1h", start=end - 73 * step, end=end)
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
        self.fast = Monitor()
        self.errors = {}
        self.correlation_cache = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.book_changed = threading.Event()
        self.portfolio_auto = Automation(self)
        self.dex_research = dex_research.DexResearch(self.store, self.stop)
        self.futures = FuturesPaper(self.store, self.stop)
        self.discovery_wake = threading.Event()

    def book_map(self):
        with self.lock:
            return dict(self.books)

    def refresh_correlations(self, group):
        value = correlations(self.store, m.GROUPS[group])
        with self.lock:
            self.correlation_cache[group] = value

    def _put_book(self, book):
        with self.lock:
            self.books[book.asset] = book
            self.errors.pop("kraken_stream", None)
        self.book_changed.set()
        if book.received_mono is not None and book.latency_ms <= MAX_AGE_MS:
            self.fast.tick(book.asset, book.received_mono, book.bids, book.asks)

    def _invalidate_books(self, reason):
        self.fast.reset()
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
        return {"group": group, "markets": rows, "at": now, "error": problem,
                "enabled": self.enabled(group), "book_max_age": paper.BOOK_MAX_AGE}

    def chart(self, params):
        asset = params.get("asset", ["BTC"])[0]
        frame = params.get("frame", ["1h"])[0]
        venue = params.get("venue", ["kraken"])[0]
        if (asset not in m.ASSETS or frame not in m.FRAMES or
                venue not in ("kraken", "kraken-perpetual") or
                (venue == "kraken-perpetual" and frame != "5m")):
            raise ValueError("不支持的市场、币种或周期")
        now = int(time.time())
        step = m.FRAMES[frame]
        with self.store.connection() as db:
            rows = db.execute("""SELECT ts,o,h,l,c,v FROM bars
                WHERE venue=? AND asset=? AND frame=? AND ts<=?
                ORDER BY ts DESC LIMIT 1500""", (venue,asset,frame,now-step)).fetchall()
        return dict(asset=asset, frame=frame, step=step, venue=venue, now=now,
                    bars=[list(row) for row in reversed(rows)])

    def market_series(self, group, asset):
        if not self.enabled(group) or asset not in m.GROUPS[group]:
            raise ValueError("Market series is unavailable for this group or asset")
        start = int(time.time()) // 60 * 60 - 30 * 60
        return [[b.ts + 60, b.close] for b in self.store.history("kraken", asset, "1m", start)]

    def enabled(self, group):
        return group == "A" or group == "B" and self.group_b

    @staticmethod
    def _can_run_strategy(db, group, bar_end):
        control = db.execute("SELECT paused,resume_after FROM strategy_control WHERE cohort=?", (group,)).fetchone()
        return control is None or (not control["paused"] and bar_end > control["resume_after"])

    @staticmethod
    def _set_strategy_control(db, groups, paused, now):
        db.executemany("""
            INSERT INTO strategy_control VALUES (?,?,?)
            ON CONFLICT(cohort) DO UPDATE SET paused=excluded.paused,resume_after=excluded.resume_after
            WHERE strategy_control.paused<>excluded.paused
            """, [(item, int(paused), 0 if paused else now) for item in groups])
        if paused:
            db.executemany("""
                UPDATE portfolio_auto_settings SET startup_bar=NULL WHERE startup_bar IS NOT NULL
                AND account IN (SELECT account FROM portfolio_cycles WHERE cohort=? AND archived_at IS NULL)
                """, ((item,) for item in groups))

    def set_strategy_paused(self, group, paused):
        if type(paused) is not bool or (group == "all" and not paused):
            raise ValueError("Invalid automation setting")
        if group not in ("all", "C") and not self.enabled(group):
            raise ValueError("This group is not enabled for paper execution")
        groups = tuple(m.GROUPS) if group == "all" else (group,)
        with self.store.connection(write=True) as db:
            self._set_strategy_control(db, groups, paused, time.time())
            if group == "all":
                db.execute("UPDATE futures_account SET enabled=0 WHERE id='D'")
        if "C" in groups:
            self.discovery_wake.set()
        return {"paused": paused, "groups": groups}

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
            if not self._can_run_strategy(db, group, end):
                return
            if db.execute("SELECT 1 FROM decisions WHERE account=? AND bar_end=?", (account, end)).fetchone():
                return
            reserved = db.execute("SELECT 1 FROM holdouts WHERE begins<? AND ends>?", (end, window[0].ts)).fetchone()
            if reserved:
                return
        weight = catalog.target_weight(plugin, window)
        with self.store.connection(write=True) as db:
            if not self._can_run_strategy(db, group, end):
                return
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
            for row in db.execute("""
                SELECT a.id,a.cash FROM accounts a LEFT JOIN portfolio_cycles c ON c.account=a.id
                WHERE c.archived_at IS NULL
            """).fetchall():
                value = paper.mark(row["cash"], paper.account_positions(db, row["id"]), books, now)
                paper.update_equity(db, row["id"], value, now)

    def candle_loop(self):
        last = {}
        windows = {}
        priority = {frame: index for index, frame in enumerate(PORTFOLIO_FRAMES)}
        while not self.stop.is_set():
            now = int(time.time())
            candidates = self._candidates()
            subscriptions = {(asset, frame) for _, asset, _ in candidates for frame in m.FRAMES}
            subscriptions |= {(asset, frame) for asset in self.active for frame in ("1m", "1h")}
            pending = [(asset, frame) for asset, frame in sorted(
                subscriptions, key=lambda item: (priority.get(item[1], len(priority)), item))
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
            for group in ("A", "B"):
                if self.enabled(group):
                    for asset in m.GROUPS[group]:
                        try:
                            self.portfolio_auto.on_candle(group, asset, windows.get((asset, PORTFOLIO_FRAME), ()))
                            with self.lock:
                                self.errors.pop(f"portfolio/{asset}", None)
                        except (ValueError, ArithmeticError, KeyError) as exc:
                            with self.lock:
                                self.errors[f"portfolio/{asset}"] = str(exc)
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
                        self.refresh_correlations(group)
            self.stop.wait(12)

    def discovery_loop(self):
        while not self.stop.is_set():
            self.discovery_wake.clear()
            with self.store.connection() as db:
                paused = dex_research.is_paused(db)
            if paused:
                self.discovery_wake.wait(10)
                continue
            try:
                self.store.save_discovery(m.dex_pairs())
                with self.lock:
                    self.errors.pop("dex_screener", None)
            except (ValueError, OSError, KeyError) as exc:
                with self.lock:
                    self.errors["dex_screener"] = str(exc)
            self.dex_research.scan()
            self.discovery_wake.wait(180)

    def start(self):
        def equity():
            while not self.stop.is_set():
                self._sample_equity()
                self.stop.wait(5)

        def stream():
            live_book.follow(self.active, self.stop, self._put_book, self._invalidate_books)

        def monitor_stops():
            while not self.stop.is_set():
                self.book_changed.wait(1)
                self.book_changed.clear()
                self.portfolio_auto.process_exits()
                self.stop.wait(.1)

        def portfolio_orders():
            while not self.stop.is_set():
                for group in ("A", "B"):
                    try:
                        if self.portfolio_auto.process_ready_bar(group):
                            with self.lock:
                                self.errors.pop(f"portfolio/start-{group}", None)
                    except (ValueError, ArithmeticError, KeyError) as exc:
                        with self.lock:
                            self.errors[f"portfolio/start-{group}"] = str(exc)
                self.stop.wait(1)

        for task in (stream, equity, monitor_stops, portfolio_orders, self.candle_loop, self.discovery_loop, self.futures.run):
            threading.Thread(target=task, daemon=True, name=task.__name__).start()

    @staticmethod
    def _portfolio_account(db, group):
        return db.execute("SELECT account FROM portfolio_cycles WHERE cohort=? AND archived_at IS NULL",
                          (group,)).fetchone()["account"]

    def initialize_portfolio(self, group, expected_account, initial, request_id):
        if group not in m.GROUPS:
            raise ValueError("Unknown group")
        try:
            capital = Decimal(str(initial))
            valid = capital.is_finite() and Decimal("0.01") <= capital <= 1_000_000_000
            if not valid or capital.quantize(Decimal("0.01")) != capital:
                raise ValueError("Enter an initial amount between $0.01 and $1,000,000,000 with up to two decimals")
        except InvalidOperation as exc:
            raise ValueError("Invalid starting capital") from exc
        amount = float(capital)
        new_account = f"group-{group}-{request_id}"
        with self.store.connection(write=True) as db:
            prior = db.execute("""
                SELECT a.initial,c.previous_account FROM accounts a JOIN portfolio_cycles c ON c.account=a.id
                WHERE a.id=?
                """, (new_account,)).fetchone()
            if prior is not None:
                if (prior["initial"], prior["previous_account"]) != (amount, expected_account):
                    raise ValueError("Initialization ID is already bound to a different request")
            else:
                account = self._portfolio_account(db, group)
                if account != expected_account:
                    raise ValueError("This portfolio has changed; reload and try again")
                cash = db.execute("SELECT cash FROM accounts WHERE id=?", (account,)).fetchone()["cash"]
                holdings = paper.account_positions(db, account)
                with self.lock:
                    now = time.time()
                    equity = paper.mark(cash, holdings, self.books, now)
                    marks = [(account, asset, self.books[asset].mid) for asset in holdings
                             if paper.fresh(self.books.get(asset), now)]
                db.executemany("INSERT INTO portfolio_cycle_marks VALUES (?,?,?)", marks)
                db.execute("UPDATE portfolio_cycles SET archived_at=?,archived_equity=? WHERE account=?",
                           (now, equity, account))
                self.store.add_account(db, new_account, group, "portfolio", initial=amount)
                db.execute("INSERT INTO portfolio_cycles(account,cohort,previous_account) VALUES (?,?,?)",
                           (new_account, group, account))
        return {"id": new_account, "initial": amount}

    def portfolio_history(self, group, account=None):
        with self.store.connection() as db:
            if account is None:
                return [dict(row) for row in db.execute("""
                    SELECT a.id,a.initial,a.cash,c.archived_at,c.archived_equity,
                        (SELECT count(*) FROM fills WHERE account=a.id) AS fills,
                        (SELECT coalesce(sum(basis),0) FROM positions WHERE account=a.id) AS invested
                    FROM portfolio_cycles c JOIN accounts a ON a.id=c.account
                    WHERE c.cohort=? AND c.archived_at IS NOT NULL ORDER BY c.archived_at DESC
                    """, (group,))]
            if db.execute("SELECT 1 FROM portfolio_cycles WHERE account=? AND cohort=? AND archived_at IS NOT NULL",
                          (account, group)).fetchone() is None:
                raise ValueError("Archived portfolio not found")
            return {
                "positions": [dict(holding) for holding in paper.account_positions(db, account).values()],
                "fills": [dict(row) for row in db.execute(
                    "SELECT * FROM fills WHERE account=? ORDER BY at DESC LIMIT 50", (account,))],
            }

    def entry_pnl(self, group, account, page):
        if page < 1:
            raise ValueError("Invalid trade page")
        with self.store.connection() as db:
            info = db.execute("""
                SELECT a.kind,c.archived_at FROM accounts a LEFT JOIN portfolio_cycles c ON c.account=a.id
                WHERE a.cohort=? AND a.id=?
                """, (group, account)).fetchone()
            if info is None:
                raise ValueError("Trading account not found")
            fills = db.execute("SELECT * FROM fills WHERE account=? ORDER BY rowid", (account,)).fetchall()
            automated_entries = {entry: (strategy, frame) for entry, strategy, frame in db.execute(
                "SELECT entry_id,strategy,timeframe FROM portfolio_auto_decisions WHERE account=? AND entry_id IS NOT NULL",
                (account,))}
            if info["archived_at"] is not None:
                as_of = info["archived_at"]
                marks = dict(db.execute("SELECT asset,mark FROM portfolio_cycle_marks WHERE account=?", (account,)))
            else:
                books = self.book_map()
                as_of = time.time()
                marks = {symbol: book.mid for symbol, book in books.items() if paper.fresh(book, as_of)}
        rows = trade_pnl.entries(fills, marks, as_of, automated_entries)
        size = 25
        page = min(page, max(1, (len(rows) + size - 1) // size))
        return {"entries": rows[(page - 1) * size:page * size], "total": len(rows), "page": page, "limit": size,
                "archived": info["archived_at"] is not None, "comparison": info["kind"] == "strategy"}

    def manual(self, group, asset, side, amount, request_id, expected_account=None):
        if not self.enabled(group):
            raise ValueError("This group is not enabled for paper execution")
        if asset not in m.GROUPS[group]:
            raise ValueError("Asset is outside this group")
        with self.store.connection(write=True) as db:
            account = self._portfolio_account(db, group)
            previous_fill = db.execute("""
                SELECT f.account FROM fills f JOIN portfolio_cycles c ON c.account=f.account
                WHERE f.id=? AND c.cohort=? AND (? IS NULL OR f.account=?)
                """, (request_id, group, expected_account, expected_account)).fetchone()
            if previous_fill:
                account = previous_fill["account"]
            elif expected_account is not None and expected_account != account:
                raise ValueError("This portfolio has changed; reload and try again")
            elif self.portfolio_auto.lot(db, account, asset):
                raise ValueError("Use full close to exit a position managed by portfolio automation")
            with self.lock:
                return paper.order(db, account, m.GROUPS[group], asset, side, amount,
                                   self.books, request_id, correlations=self.correlation_cache.get(group))

    def close_position(self, group, account, asset, quantity, request_id):
        if not self.enabled(group) or asset not in m.GROUPS[group]:
            raise ValueError("This market is not available to close")
        close_id = f"close/{request_id}"
        with self.store.connection(write=True) as db:
            row = db.execute("SELECT cohort,kind,asset FROM accounts WHERE id=?", (account,)).fetchone()
            if row is None or row["cohort"] != group or (row["kind"] == "strategy" and row["asset"] != asset):
                raise ValueError("The position is outside this account")
            already_filled = db.execute("SELECT 1 FROM fills WHERE id=?", (close_id,)).fetchone()
            if row["kind"] == "portfolio" and account != self._portfolio_account(db, group) and not already_filled:
                raise ValueError("This portfolio has changed; reload and try again")
            if row["kind"] == "strategy":
                control = db.execute("SELECT paused FROM strategy_control WHERE cohort=?", (group,)).fetchone()
                if not already_filled and not (control and control["paused"]):
                    raise ValueError("Pause this group before closing a strategy position")
            with self.lock:
                fill = paper.order(db, account, m.GROUPS[group], asset, "sell", 0, self.books, close_id,
                                   close_qty=float(quantity))
                if not already_filled:
                    self.portfolio_auto.forget(db, account, asset)
                return fill

    def state(self, group):
        now = time.time()
        with self.lock:
            books, errors = dict(self.books), dict(self.errors)
            correlation = self.correlation_cache.get(group, {})
        with self.store.connection() as db:
            account = self._portfolio_account(db, group)
            archives = [dict(row) for row in db.execute("""
                SELECT account,archived_at FROM portfolio_cycles WHERE cohort=? AND archived_at IS NOT NULL
                ORDER BY archived_at DESC
                """, (group,))]
            archive_count = len(archives)
            root = dict(db.execute("SELECT * FROM accounts WHERE id=?", (account,)).fetchone())
            positions = paper.account_positions(db, account)
            equity = paper.mark(root["cash"], positions, books, now)
            root["equity"] = equity
            root["invested"] = sum(p["basis"] for p in positions.values())
            buy_capacity = {}
            if self.enabled(group):
                for asset in m.GROUPS[group]:
                    buy_capacity[asset] = ({"maximum": 0, "reason": "managed"} if self.portfolio_auto.lot(db, account, asset)
                                           else paper.buy_capacity(root, positions, asset, books, now, correlation))
            controls = {row["cohort"]: bool(row["paused"]) for row in db.execute("SELECT * FROM strategy_control")}
            strategies_ready = any(catalog.strategy_state(key) == "enabled" for key in catalog.CATALOG)
            automation = {
                "available": group == "C" or self.enabled(group),
                "configured": group == "C" or strategies_ready,
                "paused": controls.get(group, False),
                "any_running": any((item == "C" or (strategies_ready and self.enabled(item)))
                                   and not controls.get(item, False) for item in m.GROUPS),
            }
            portfolio_auto = self.portfolio_auto.snapshot(db, group, account, self.enabled(group),
                                                          controls.get(group, False), equity, root["cash"])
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
                                          "invested": basis, "pnl": None if value is None else item["realized"] + value - basis,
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
                SELECT a.id,a.strategy,a.version,a.asset,a.timeframe,a.cash,a.initial,a.max_dd,a.halt,
                   (SELECT count(*) FROM fills f WHERE f.account=a.id) AS fills,
                   (SELECT d.status FROM decisions d WHERE d.account=a.id ORDER BY d.bar_end DESC LIMIT 1) AS status
                FROM accounts a WHERE a.cohort=? AND a.kind='strategy' ORDER BY a.id
                """, (group,))]
            for candidate in candidates:
                holdings = paper.account_positions(db, candidate["id"])
                value = paper.mark(candidate["cash"], holdings, books, now)
                candidate["invested"] = sum(p["basis"] for p in holdings.values())
                holding = holdings.get(candidate["asset"])
                candidate["qty"] = holding["qty"] if holding else 0
                candidate["return"] = value / candidate["initial"] - 1 if value is not None else None
            trades = [dict(r) for r in db.execute(
                "SELECT * FROM fills WHERE account=? ORDER BY at DESC LIMIT 50", (account,))]
            discovery = [dict(r) for r in db.execute("SELECT * FROM discovery ORDER BY last_seen DESC LIMIT 50")]
            dex_watch = dex_research.snapshot(db, now) if group == "C" else None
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
                "automation": automation, "portfolio_auto": portfolio_auto, "taker_fee": paper.KRAKEN_TAKER,
                "buy_capacity": buy_capacity, "maximum_weights": {"asset": paper.MAX_ASSET_WEIGHT,
                    "gross": paper.MAX_GROSS_WEIGHT, "correlated": paper.MAX_CORRELATED_WEIGHT}, "archive_count": archive_count, "archives": archives,
                "candidates": candidates, "fills": trades, "discovery": discovery, "dex_watch": dex_watch,
                "experiments": experiments, "timeframes": list(m.FRAMES),
                "catalog": [{"name": name, "id": key, "state": catalog.strategy_state(key), "requires": deps}
                            for key, (name, deps) in catalog.CATALOG.items()],
                "markets": self.quotes(group)["markets"],
                "errors": errors, "at": now}


def fresh_asset(books, asset, now):
    return paper.fresh(books.get(asset), now)
