"""Independent USD-collateralized linear perpetual paper ledger for group D."""
import importlib.util
import json
import math
import sys
import threading
import time
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor

from . import algorithms, futures_market as market, paper, research
from .markets import Bar
from .portfolio_auto import capital_value, mean_true_range, risk_value

FEE = 0.0005
HISTORICAL_SLIPPAGE = 0.0005
SHORT_SIGNAL_VERSION = "reciprocal-ohlc-v1"
ACTIVITY_WINDOW = 6 * 3600
SCHEMA = """
CREATE TABLE IF NOT EXISTS futures_account (
 id TEXT PRIMARY KEY CHECK(id='D'), initial REAL NOT NULL, wallet REAL NOT NULL,
 budget REAL NOT NULL, risk REAL NOT NULL, enabled INTEGER NOT NULL,
 peak REAL NOT NULL, max_dd REAL NOT NULL DEFAULT 0, halted INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO futures_account(id,initial,wallet,budget,risk,enabled,peak)
 VALUES ('D',10000,10000,3000,0.1,0,10000);
CREATE TABLE IF NOT EXISTS futures_lots (
 id TEXT PRIMARY KEY, asset TEXT NOT NULL, direction INTEGER NOT NULL,
 qty REAL NOT NULL, entry REAL NOT NULL, notional REAL NOT NULL, stop REAL NOT NULL,
 opened REAL NOT NULL, fee_in REAL NOT NULL, slip_in REAL NOT NULL, opening_quote REAL NOT NULL,
 strategy TEXT, bar_end INTEGER, funded_through REAL NOT NULL, funding REAL NOT NULL DEFAULT 0,
 closed REAL, exit REAL, fee_out REAL, slip_out REAL, closing_quote REAL,
 price_pnl REAL, reason TEXT, close_id TEXT UNIQUE
);
CREATE UNIQUE INDEX IF NOT EXISTS futures_open_asset ON futures_lots(asset) WHERE closed IS NULL;
CREATE TABLE IF NOT EXISTS futures_rates (
 asset TEXT NOT NULL, begins INTEGER NOT NULL, rate REAL NOT NULL, PRIMARY KEY(asset,begins)
);
CREATE TABLE IF NOT EXISTS futures_funding (
 lot TEXT NOT NULL REFERENCES futures_lots(id), begins REAL NOT NULL, ends REAL NOT NULL,
 usd REAL NOT NULL, PRIMARY KEY(lot,begins)
);
CREATE TABLE IF NOT EXISTS futures_decisions (
 asset TEXT NOT NULL, bar_end INTEGER NOT NULL, status TEXT NOT NULL, strategy TEXT, detail TEXT,
 PRIMARY KEY(asset,bar_end)
);
CREATE TABLE IF NOT EXISTS futures_studies (
 id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, created REAL NOT NULL, validation TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS futures_archives (
 cycle TEXT PRIMARY KEY, successor TEXT UNIQUE NOT NULL, next_initial REAL NOT NULL,
 archived_at REAL NOT NULL, initial REAL NOT NULL, wallet REAL NOT NULL, max_dd REAL NOT NULL
);
"""


@lru_cache(maxsize=1)
def strategy_module():
    # Load the existing strategy source with derivatives costs in a separate namespace.
    # The running spot workers retain their own constants and experiment fingerprints.
    name = __package__ + "._perpetual_signal_models"
    spec = importlib.util.spec_from_file_location(name, algorithms.__file__)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    module.ROUND_TRIP_COST = 2 * (FEE + HISTORICAL_SLIPPAGE)
    return module


def futures_strategies():
    return strategy_module().STRATEGIES


def signal_bars(bars, direction):
    if direction == 1:
        return bars
    # Falling prices form a rising series for the existing long/flat rules.
    # Actual order sizing, fills and funding always use the original contract prices.
    return tuple(Bar(bar.ts, 1/bar.open, 1/bar.low, 1/bar.high, 1/bar.close, bar.volume) for bar in bars)


def study(db):
    models = futures_strategies()
    proposals = {}
    validations, accepted = {}, set()
    rows = db.execute("SELECT * FROM futures_studies WHERE fingerprint=? ORDER BY created DESC", (research.code_hash(),))
    for row in rows:
        data = json.loads(row["validation"])
        plan = data["plan"]
        directions = plan.get("directions", [plan.get("direction", 1)])
        if ((plan["group"], plan["venue"], plan["frame"], plan["fee"], plan["slippage"]) != (
                    "D", market.VENUE, market.FRAME, FEE, HISTORICAL_SLIPPAGE)
                or not directions or any(side not in (-1,1) for side in directions)
                or (-1 in directions and plan.get("signal_version") != SHORT_SIGNAL_VERSION)):
            continue
        scope = {(cell["asset"],cell.get("direction",directions[0])) for cell in data["results"]}
        active_scope = scope - accepted
        if not active_scope:
            continue
        accepted.update(active_scope)
        cells = []
        for cell in data["results"]:
            key, asset = cell["strategy"], cell["asset"]
            direction = cell.get("direction", directions[0])
            if direction not in directions or (asset,direction) not in active_scope:
                continue
            cells.append(cell)
            if (asset in market.SYMBOLS and key in models and models[key].version == cell["version"]
                    and cell["entries"] > 0 and cell["exits"] > 0 and cell["net_return"] > 0
                    and cell["drawdown"] < paper.MAX_DRAWDOWN
                    and ((direction == 1 and "screen" not in plan) or cell.get("passed") is True)):
                proposals.setdefault(asset, []).append((key, direction, cell["net_return"]))
        validations[row["id"]] = {"id": row["id"], **data, "results":cells}
    ranked = {asset: [(key,direction) for key,direction,_ in sorted(candidates,key=lambda item: (-item[2],item[0],-item[1]))]
              for asset,candidates in proposals.items()}
    return validations, ranked


def account(db):
    return db.execute("SELECT * FROM futures_account WHERE id='D'").fetchone()


def open_lots(db):
    return db.execute("SELECT * FROM futures_lots WHERE closed IS NULL ORDER BY asset").fetchall()


def valuation(root, lots, quotes):
    reserved = sum(lot["notional"] for lot in lots)
    if any(lot["asset"] not in quotes or not quotes[lot["asset"]].fresh() for lot in lots):
        return None, None, reserved
    gross = sum(lot["qty"] * quotes[lot["asset"]].mark for lot in lots)
    equity = root["wallet"] + sum(lot["direction"] * lot["qty"] * (quotes[lot["asset"]].mark - lot["entry"])
                                 for lot in lots)
    return equity, gross, reserved


def fill_price(book, buy, qty):
    if (-2 <= time.time() - book.event_at <= market.MAX_AGE
            and 0 <= time.monotonic() - book.received_mono <= market.MAX_AGE):
        remaining, cost = qty, 0.0
        for price, available in (book.asks if buy else book.bids):
            fill = min(remaining, available)
            remaining -= fill
            cost += fill * price
            if remaining <= max(1e-12, qty * 1e-12):
                return cost / qty
        raise ValueError("合约盘口深度不足")
    raise ValueError("合约盘口过期，等待新报价")


def stop_loss_per_unit(entry, stop, direction):
    return direction*(entry-stop) + (entry+stop)*FEE + stop*HISTORICAL_SLIPPAGE


def settle(db, now):
    through_hour = int(now) // 3600 * 3600
    pending = db.execute("""
        SELECT * FROM futures_lots WHERE funded_through < CASE WHEN closed IS NULL THEN ? ELSE closed END
        """, (through_hour,)).fetchall()
    total = 0.0
    for lot in pending:
        cursor = lot["funded_through"]
        end = min(lot["closed"], now) if lot["closed"] is not None else through_hour
        paid = 0.0
        while cursor < end:
            period = int(cursor) // 3600 * 3600
            row = db.execute("SELECT rate FROM futures_rates WHERE asset=? AND begins=?", (lot["asset"], period)).fetchone()
            if row is None:
                break
            next_at = min(end, period + 3600)
            usd = -lot["direction"] * lot["qty"] * row["rate"] * (next_at - cursor) / 3600
            db.execute("INSERT INTO futures_funding VALUES (?,?,?,?)", (lot["id"], cursor, next_at, usd))
            paid += usd
            cursor = next_at
        if cursor > lot["funded_through"]:
            db.execute("UPDATE futures_lots SET funded_through=?,funding=funding+? WHERE id=?", (cursor, paid, lot["id"]))
            total += paid
    if total:
        db.execute("UPDATE futures_account SET wallet=wallet+? WHERE id='D'", (total,))


class FuturesPaper:
    def __init__(self, store, stop):
        self.store, self.stop = store, stop
        self.lock = threading.Lock()
        self.quotes, self.steps, self.errors = {}, {}, {}
        self.synced = {}
        self.candle_jobs = {}
        self.backfill_after = 0
        self.last_tick = None

    def configure(self, enabled, budget, risk, cycle=None):
        if type(enabled) is not bool:
            raise ValueError("无效的自动开仓设置")
        budget, risk = capital_value(budget), risk_value(risk)
        with self.store.connection(write=True) as db:
            if cycle is not None and account(db)["cycle"] != cycle:
                raise ValueError("模拟账本已切换，请刷新后再试")
            db.execute("UPDATE futures_account SET enabled=?,budget=?,risk=? WHERE id='D'", (enabled, budget, risk))
        return {"enabled": enabled, "budget": budget, "risk": risk}

    @staticmethod
    def _initialization_account(db, cycle, request_id, amount):
        prior = db.execute("SELECT cycle,next_initial FROM futures_archives WHERE successor=?", (request_id,)).fetchone()
        if prior is not None:
            if (prior["cycle"],prior["next_initial"]) != (cycle,amount):
                raise ValueError("初始化请求编号已经使用")
            return None
        root = account(db)
        if root["cycle"] != cycle:
            raise ValueError("模拟账本已切换，请刷新后再试")
        return root

    def initialize(self, initial, cycle, request_id, close_open=False):
        if type(close_open) is not bool:
            raise ValueError("无效的平仓设置")
        amount = capital_value(initial)
        result = {"cycle":request_id,"initial":amount}
        exits = {}
        if close_open:
            with self.store.connection() as db:
                if self._initialization_account(db,cycle,request_id,amount) is None:
                    return result
                positions = open_lots(db)
            if positions:
                assets = [lot["asset"] for lot in positions]
                quotes = self._exit_quotes(assets)
                with ThreadPoolExecutor(max_workers=min(4,len(assets))) as readers:
                    books = readers.map(market.book,assets)
                    exits = {lot["id"]: (book,quotes[lot["asset"]]) for lot,book in zip(positions,books)}
        with self.store.connection(write=True) as db:
            if self._initialization_account(db,cycle,request_id,amount) is None:
                return result
            positions = open_lots(db)
            if positions and not close_open:
                raise ValueError("请先平掉 D 组的未平仓合约，再设置起始资金")
            if any(lot["id"] not in exits for lot in positions):
                raise ValueError("确认期间仓位发生变化，请重新检查持仓后重试")
            now = time.time()
            for lot in positions:
                book,quote = exits[lot["id"]]
                self._book_close(db,lot,book,quote,"reset/"+request_id+"/"+lot["asset"],"reset",now)
            settle(db,now)
            if db.execute("SELECT 1 FROM futures_lots WHERE cycle=? AND funded_through<closed LIMIT 1",(cycle,)).fetchone():
                raise ValueError("上一轮还有资金费等待结算，请稍后再试")
            root = account(db)
            drawdown = max(root["max_dd"],1-root["wallet"]/root["peak"])
            db.execute("INSERT INTO futures_archives VALUES (?,?,?,?,?,?,?)",
                       (cycle,request_id,amount,now,root["initial"],root["wallet"],drawdown))
            db.execute("""
                UPDATE futures_account SET cycle=?,initial=?,wallet=?,peak=?,max_dd=0,halted=0,
                    enabled=0,budget=min(budget,?) WHERE id='D'
                """, (request_id,amount,amount,amount,amount))
        return result

    def history(self, cycle=None):
        with self.store.connection() as db:
            if cycle is None:
                return [dict(row) for row in db.execute("""
                    SELECT cycle,archived_at,initial,wallet,max_dd FROM futures_archives ORDER BY archived_at DESC
                    """)]
            archive = db.execute("SELECT cycle,archived_at,initial,wallet,max_dd FROM futures_archives WHERE cycle=?",(cycle,)).fetchone()
            if archive is None:
                raise ValueError("找不到这轮历史账本")
            rows = [dict(row) for row in db.execute("""
                SELECT *,price_pnl+funding-fee_in-fee_out AS net FROM futures_lots
                WHERE cycle=? ORDER BY opened DESC LIMIT 75
                """, (cycle,))]
        return {"account":dict(archive),"lots":rows}

    def quote_map(self):
        with self.lock:
            return dict(self.quotes)

    def _set_error(self, key, exc=None):
        with self.lock:
            if exc is None:
                self.errors.pop(key, None)
            else:
                self.errors[key] = str(exc)

    def _window(self, asset, end):
        bars = self.store.history(market.VENUE, asset, market.FRAME, end - 288 * market.STEP, end)
        if len(bars) < 15 or bars[-1].ts + market.STEP != end:
            return ()
        start = len(bars) - 1
        while start and bars[start].ts - bars[start-1].ts == market.STEP:
            start -= 1
        return bars[start:]

    def enter(self, asset, direction, request_id, amount=None, strategy=None, end=None, target=None, cycle=None):
        if asset not in market.SYMBOLS or type(direction) is not int or direction not in (-1, 1):
            raise ValueError("无效的合约或方向")
        if amount is not None and (not math.isfinite(amount) or amount < paper.MIN_TICKET):
            raise ValueError("名义金额须至少为 $10")
        with self.store.connection() as db:
            existing = db.execute("SELECT * FROM futures_lots WHERE id=?", (request_id,)).fetchone()
            if existing:
                if (existing["asset"], existing["direction"]) != (asset, direction):
                    raise ValueError("委托编号已经使用")
                return dict(existing)
        current_end = int(time.time()) // market.STEP * market.STEP
        bars = self._window(asset, current_end)
        if len(bars) < 15:
            raise ValueError("等待连续的 5 分钟收盘行情")
        book = market.book(asset)
        now = time.time()
        if end is not None and (now >= end + market.STEP or book.event_at < end):
            raise ValueError("等待本周期的新盘口")
        quotes = self.quote_map()
        quote = quotes.get(asset)
        if not quote or not quote.fresh() or quote.post_only:
            raise ValueError("合约暂停吃单或标记价不可用")
        step = self.steps.get(asset)
        if step is None:
            raise ValueError("等待合约交易规格")
        top = book.asks[0][0] if direction > 0 else book.bids[0][0]
        stop = top - direction * 2 * mean_true_range(bars)
        if stop <= 0 or direction * (quote.mark - stop) <= 0:
            raise ValueError("当前标记价与止损距离不适用")
        if (book.asks[0][0]-book.bids[0][0])/book.mid > paper.MAX_SPREAD:
            raise ValueError("当前合约价差超过 1%")
        with self.store.connection(write=True) as db:
            now = time.time()
            if not quote.fresh() or (end is not None and now >= end + market.STEP):
                raise ValueError("标记价或入场周期已过期")
            existing = db.execute("SELECT * FROM futures_lots WHERE id=?", (request_id,)).fetchone()
            if existing:
                if (existing["asset"], existing["direction"]) != (asset, direction):
                    raise ValueError("委托编号已经使用")
                return dict(existing)
            settle(db, now)
            root, lots = account(db), open_lots(db)
            if cycle is not None and root["cycle"] != cycle:
                raise ValueError("模拟账本已切换，请刷新后再试")
            if strategy and not root["enabled"]:
                raise ValueError("自动开仓已暂停")
            if any(lot["asset"] == asset for lot in lots):
                raise ValueError("该合约已有仓位")
            equity, gross, reserved = valuation(root, lots, quotes)
            if equity is None or equity <= 0 or root["halted"] or 1-equity/root["peak"] >= paper.MAX_DRAWDOWN:
                raise ValueError("净值不可用或账户已触发回撤限制")
            cap = min(root["budget"]-reserved, .35*equity, .80*equity-gross, equity-reserved)
            price_limit = book.asks[-1][0] if direction > 0 else top
            if amount is None:
                worst = book.asks[-1][0] if direction > 0 else book.bids[-1][0]
                loss = stop_loss_per_unit(worst, stop, direction)
                cap = min(cap, equity*target, min(root["budget"],equity)*root["risk"]/100/loss*price_limit)
                amount = .98*cap
            if amount < paper.MIN_TICKET or amount > cap:
                raise ValueError("止损预算或仓位上限不允许这笔委托")
            qty = math.floor(amount / price_limit / step) * step
            if qty <= 0 or qty*top < paper.MIN_TICKET:
                raise ValueError("按合约数量步长计算后低于最低名义金额")
            price = fill_price(book, direction > 0, qty)
            notional, fee = qty*price, qty*price*FEE
            post = equity + direction*qty*(quote.mark-price) - fee
            if (post <= 0 or gross+qty*quote.mark > .80*post or qty*quote.mark > .35*post
                    or notional+reserved > root["budget"]+1e-8):
                raise ValueError("成交后超出名义敞口上限")
            db.execute("""
                INSERT INTO futures_lots(id,asset,direction,qty,entry,notional,stop,opened,fee_in,slip_in,
                                         opening_quote,strategy,bar_end,funded_through,cycle)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (request_id,asset,direction,qty,price,notional,stop,now,fee,
                      direction*qty*(price-book.mid),book.event_at,strategy,end,now,root["cycle"]))
            db.execute("UPDATE futures_account SET wallet=wallet-? WHERE id='D'", (fee,))
            if end is not None:
                self.record(db,asset,end,"opened_long" if direction == 1 else "opened_short",strategy)
            return dict(db.execute("SELECT * FROM futures_lots WHERE id=?", (request_id,)).fetchone())

    def _exit_quotes(self, assets):
        quotes = self.quote_map()
        if any(asset not in quotes or not quotes[asset].fresh() for asset in assets):
            quotes = market.quotes()
        for asset in assets:
            quote = quotes.get(asset)
            if quote is None or not quote.fresh():
                raise ValueError(f"{asset} 平仓等待最新合约行情")
            if quote.post_only:
                raise ValueError(f"{asset} 合约当前暂停吃单，暂时无法平仓")
        return quotes

    @staticmethod
    def _book_close(db, lot, book, quote, request_id, reason, now):
        if quote.post_only or not quote.fresh():
            raise ValueError(f"{lot['asset']} 平仓行情已过期，请重试")
        if db.execute("SELECT 1 FROM futures_lots WHERE close_id=?", (request_id,)).fetchone():
            raise ValueError("平仓编号已经使用")
        try:
            close_price = fill_price(book,lot["direction"] < 0,lot["qty"])
        except ValueError as exc:
            raise ValueError(f"{lot['asset']} {exc}") from exc
        fee = close_price*lot["qty"]*FEE
        pnl = lot["direction"]*lot["qty"]*(close_price-lot["entry"])
        db.execute("""
            INSERT OR IGNORE INTO futures_rates VALUES (?,?,?)
            """, (lot["asset"],int(quote.at)//3600*3600,quote.absolute_funding))
        db.execute("""
            UPDATE futures_lots SET closed=?,exit=?,fee_out=?,slip_out=?,closing_quote=?,price_pnl=?,reason=?,close_id=?
            WHERE id=? AND closed IS NULL
            """, (now,close_price,fee,lot["direction"]*lot["qty"]*(book.mid-close_price),
                  book.event_at,pnl,reason,request_id,lot["id"]))
        db.execute("UPDATE futures_account SET wallet=wallet+? WHERE id='D'", (pnl-fee,))

    def close(self, lot_id, request_id, reason="manual"):
        with self.store.connection() as db:
            lot = db.execute("SELECT * FROM futures_lots WHERE id=?", (lot_id,)).fetchone()
        if lot is None:
            raise ValueError("找不到该合约仓位")
        if lot["closed"] is not None:
            return dict(lot)
        quote = self._exit_quotes([lot["asset"]])[lot["asset"]]
        book = market.book(lot["asset"])
        with self.store.connection(write=True) as db:
            lot = db.execute("SELECT * FROM futures_lots WHERE id=?", (lot_id,)).fetchone()
            if lot["closed"] is not None:
                return dict(lot)
            now = time.time()
            self._book_close(db,lot,book,quote,request_id,reason,now)
            settle(db, now)
            return dict(db.execute("SELECT * FROM futures_lots WHERE id=?", (lot_id,)).fetchone())

    @staticmethod
    def record(db, asset, end, status, strategy=None, detail=None):
        db.execute("INSERT OR IGNORE INTO futures_decisions VALUES (?,?,?,?,?)", (asset,end,status,strategy,detail))

    def _signals(self, end):
        with self.store.connection() as db:
            root = account(db)
            _, proposals = study(db)
            lots = {lot["asset"]:lot for lot in open_lots(db)}
            processed = {row[0] for row in db.execute("SELECT asset FROM futures_decisions WHERE bar_end=?", (end,))}
        for asset in sorted((set(proposals) | set(lots)) - processed):
            held = lots.get(asset)
            if not root["enabled"] and not (held and held["strategy"]):
                continue
            keys = [(held["strategy"], held["direction"])] if held and held["strategy"] else proposals.get(asset, [])
            if held and not held["strategy"]:
                status, selected, detail = "manual_holding", None, None
            else:
                bars = self._window(asset,end)
                status, selected, detail = "no_signal", None, None
                models = futures_strategies()
                keys = [(key,direction) for key,direction in keys if key in models and len(bars) >= models[key].lookback]
                if not keys:
                    continue
                windows = {direction: signal_bars(bars,direction) for direction in {side for _,side in keys}}
                targets = [(key,direction,models[key].target(windows[direction])) for key,direction in keys]
                if held:
                    selected = held["strategy"]
                    status = "holding"
                    if targets[0][2] == 0:
                        try:
                            self.close(held["id"], "signal/" + held["id"], "signal")
                            status = "closed"
                        except (ValueError,OSError,KeyError) as exc:
                            self._set_error(asset,exc)
                            continue
                else:
                    signals = [target for target in targets if target[2]]
                    if len({direction for _,direction,_ in signals}) > 1:
                        status = "conflicting"
                    elif signals:
                        selected, direction, weight = signals[0]
                        try:
                            self.enter(asset,direction,f"auto/{asset}/{end}",strategy=selected,end=end,target=weight,cycle=root["cycle"])
                            self._set_error(asset)
                            continue
                        except (ValueError,OSError,KeyError) as exc:
                            detail = str(exc)
                            if any(word in detail for word in ("盘口","等待","HTTP","标记价")):
                                self._set_error(asset,exc)
                                continue
                            status = "blocked"
            self._set_error(asset)
            with self.store.connection(write=True) as db:
                self.record(db,asset,end,status,selected,detail)

    def _risk(self, quotes):
        now = time.time()
        rates = [(asset,int(quote.at)//3600*3600,quote.absolute_funding)
                 for asset,quote in quotes.items() if quote.fresh()]
        with self.store.connection(write=True) as db:
            db.executemany("INSERT OR IGNORE INTO futures_rates VALUES (?,?,?)", rates)
            settle(db,now)
            root, lots = account(db), open_lots(db)
            equity,gross,_ = valuation(root,lots,quotes)
            if equity is not None:
                peak = max(root["peak"],equity)
                dd = 1-equity/peak
                db.execute("UPDATE futures_account SET peak=?,max_dd=max(max_dd,?),halted=max(halted,?) WHERE id='D'",
                           (peak,dd,int(dd>=paper.MAX_DRAWDOWN)))
        for lot in lots:
            quote = quotes.get(lot["asset"])
            if not quote or not quote.fresh():
                continue
            reason = ("exposure" if gross is not None and gross>equity
                      else "stop" if lot["direction"]*(quote.mark-lot["stop"])<=0 else None)
            if reason:
                try:
                    self.close(lot["id"], reason + "/" + lot["id"], reason)
                    # Revalue after each fill before forcing any further exits.
                    with self.store.connection() as db:
                        equity, gross, _ = valuation(account(db), open_lots(db), quotes)
                    self._set_error(lot["asset"])
                except (ValueError,OSError,KeyError) as exc:
                    self._set_error(lot["asset"],exc)

    def _refresh_candles(self, pool, end):
        for asset in market.SYMBOLS:
            job = self.candle_jobs.get(asset)
            if job is not None:
                if not job.done():
                    continue
                del self.candle_jobs[asset]
                try:
                    bars = job.result()
                    self.store.save_bars(market.VENUE,asset,market.FRAME,bars)
                    if bars and bars[-1].ts+market.STEP == end:
                        self.synced[asset] = end
                        self._set_error(asset+"-candles")
                    else:
                        self._set_error(asset+"-candles","等待本轮收盘 K 线")
                except (ValueError,OSError,KeyError,TypeError) as exc:
                    self._set_error(asset+"-candles",exc)
            if self.synced.get(asset) != end:
                self.candle_jobs[asset] = pool.submit(market.candles,asset,end)

    def run(self):
        threading.Thread(target=self._monitor, daemon=True, name="futures-risk").start()
        with ThreadPoolExecutor(max_workers=4) as readers:
            self._run(readers)

    def _monitor(self):
        while not self.stop.is_set():
            try:
                quotes = market.quotes()
                with self.lock:
                    self.quotes = quotes
                self._risk(quotes)
                self._set_error("feed")
            except (ValueError,OSError,KeyError,TypeError) as exc:
                self._set_error("feed",exc)
            self.stop.wait(3)

    def _run(self, readers):
        while not self.stop.is_set():
            if not self.steps:
                try:
                    self.steps = market.instruments()
                    self._set_error("instruments")
                except (ValueError,OSError,KeyError,TypeError) as exc:
                    self._set_error("instruments", exc)
                    self.stop.wait(3)
                    continue
            if not self.quote_map():
                self.stop.wait(.25)
                continue
            now = time.time()
            end = int(now)//market.STEP*market.STEP
            if self.stop.is_set():
                return
            self._refresh_candles(readers,end)
            if time.time() < end+market.STEP:
                try:
                    self._signals(end)
                    self._set_error("signals")
                except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
                    self._set_error("signals", exc)
            with self.lock:
                self.last_tick = time.time()
            self._repair_funding()
            self.stop.wait(3)

    def _repair_funding(self):
        now = time.time()
        if now < self.backfill_after:
            return
        self.backfill_after = now + 60
        hour = int(now)//3600*3600
        with self.store.connection() as db:
            missing = db.execute("""
                SELECT asset,min(funded_through) FROM futures_lots WHERE funded_through<
                CASE WHEN closed IS NULL THEN ? ELSE closed END GROUP BY asset
                """, (hour,)).fetchall()
        for asset, since in missing:
            try:
                rates = market.funding(asset,int(since)//3600*3600,hour)
                with self.store.connection(write=True) as db:
                    db.executemany("INSERT OR IGNORE INTO futures_rates VALUES (?,?,?)",
                                   [(asset,t,rate) for t,rate in rates.items()])
                    settle(db,time.time())
                self._set_error(asset+"-funding")
            except (ValueError,OSError,KeyError,TypeError) as exc:
                self._set_error(asset+"-funding",exc)

    def snapshot(self):
        now = time.time()
        latest_close = int(now)//market.STEP*market.STEP
        with self.lock:
            quotes, errors, last_tick = dict(self.quotes), dict(self.errors), self.last_tick
        with self.store.connection() as db:
            root, active = dict(account(db)), open_lots(db)
            equity,gross,reserved = valuation(root,active,quotes)
            validation, proposals = study(db)
            cycle = root["cycle"]
            rows = [dict(row) for row in db.execute("""
                SELECT * FROM futures_lots WHERE cycle=? ORDER BY closed IS NOT NULL,opened DESC LIMIT 75
                """,(cycle,))]
            decisions = [dict(row) for asset in market.SYMBOLS for row in db.execute("""
                SELECT * FROM futures_decisions WHERE asset=? ORDER BY bar_end DESC LIMIT 1
                """, (asset,))]
            booked = db.execute("""
                SELECT coalesce(sum(funding),0),coalesce(sum(fee_in+coalesce(fee_out,0)),0) FROM futures_lots WHERE cycle=?
                """,(cycle,)).fetchone()
            last_auto = db.execute("""
                SELECT id,asset,direction,strategy,opened,closed,notional,reason,
                       price_pnl+funding-fee_in-fee_out AS net
                FROM futures_lots WHERE strategy IS NOT NULL AND cycle=?
                ORDER BY coalesce(closed,opened) DESC, id LIMIT 1
                """,(cycle,)).fetchone()
            archive_count = db.execute("SELECT count(*) FROM futures_archives").fetchone()[0]
            # The current candle's evaluation window can still finish before the next close.
            evaluated = dict(db.execute("""
                SELECT asset,count(*) FROM futures_decisions
                WHERE bar_end>=? AND bar_end<? GROUP BY asset
                """, (latest_close-ACTIVITY_WINDOW,latest_close)))
        for row in rows:
            if row["closed"] is not None:
                row["net"] = row["price_pnl"]+row["funding"]-row["fee_in"]-row["fee_out"]
            else:
                quote = quotes.get(row["asset"])
                row["net"] = (row["direction"]*row["qty"]*(quote.mark-row["entry"])+row["funding"]-row["fee_in"]
                              if quote and quote.fresh() else None)
        coverage = {asset: sorted({direction for _,direction in candidates}, reverse=True)
                    for asset,candidates in proposals.items()}
        return {"account": {**root, "enabled":bool(root["enabled"]), "equity":equity, "gross":gross,
                            "reserved":reserved, "free":max(0,equity-reserved) if equity is not None else None,
                            "funding":booked[0],"fees":booked[1]},
                "markets":[{"asset":asset,"symbol":symbol,"mark":quote.mark if quote and quote.fresh() else None,
                            "index":quote.index if quote and quote.fresh() else None,
                            "funding":quote.relative_funding if quote and quote.fresh() else None}
                           for asset,symbol in market.SYMBOLS.items() for quote in (quotes.get(asset),)],
                "lots":rows,"studies":list(validation.values()),"archive_count":archive_count,
                "validation":next((s for s in validation.values() if s["plan"].get("direction",1)==1 and "directions" not in s["plan"]),None),
                "short_validation":next((s for s in validation.values() if s["plan"].get("direction")==-1),None),
                "eligible":sorted(proposals),"coverage":coverage,"decisions":decisions,
                "activity":{"last_auto":dict(last_auto) if last_auto else None,"hours":ACTIVITY_WINDOW//3600,
                            "cycles":ACTIVITY_WINDOW//market.STEP,
                            "evaluated":{asset:evaluated.get(asset,0) for asset in coverage}},
                "worker_at":last_tick,"next_close":latest_close+market.STEP,
                "fee":FEE,"at":now,"errors":errors}
