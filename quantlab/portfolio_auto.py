"""Deterministic risk sizing and execution for the active paper portfolio."""
import json
import math
import time
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation, ROUND_DOWN

from . import advisor, catalog, markets, paper

STRATEGY = "momentum"
FRAME = "1h"
PORTFOLIO_FRAMES = ("5m", "15m", FRAME)
ATR_BARS = 14
STOP_ATR = 2
STOP_BUFFER = 0.0005
DEFAULT_RISK_PCT = 0.1
RECOMMENDED_MAX_LOSS = 3
RISK_STEP = Decimal("0.00000001")
MAX_SIGNAL_AGE = 120

SCHEMA = """
CREATE TABLE IF NOT EXISTS portfolio_auto_settings (
 account TEXT PRIMARY KEY REFERENCES accounts(id),
 enabled INTEGER NOT NULL, risk_pct REAL NOT NULL, start_after REAL NOT NULL, capital_budget REAL,
 startup_bar INTEGER, ai INTEGER NOT NULL DEFAULT 0, timeframe TEXT NOT NULL DEFAULT '1h'
);
CREATE TABLE IF NOT EXISTS portfolio_auto_lots (
 account TEXT NOT NULL REFERENCES accounts(id), asset TEXT NOT NULL,
 entry_id TEXT NOT NULL REFERENCES fills(id), stop REAL NOT NULL,
 exit_reason TEXT, exit_error TEXT, strategy TEXT NOT NULL DEFAULT 'momentum',
 timeframe TEXT NOT NULL DEFAULT '1h', last_signal_bar INTEGER,
 PRIMARY KEY(account,asset)
);
CREATE TABLE IF NOT EXISTS portfolio_auto_decisions (
 account TEXT NOT NULL REFERENCES accounts(id), asset TEXT NOT NULL, bar_end INTEGER NOT NULL,
 status TEXT NOT NULL, budget REAL, amount REAL, stop REAL, estimated_loss REAL,
 strategy TEXT, entry_id TEXT REFERENCES fills(id), timeframe TEXT NOT NULL DEFAULT '1h',
 PRIMARY KEY(account,asset,bar_end)
);
CREATE INDEX IF NOT EXISTS portfolio_auto_decisions_bar ON portfolio_auto_decisions(account,bar_end);
"""


@dataclass(frozen=True)
class Entry:
    budget: float
    amount: float
    stop: float
    estimated_loss: float


def risk_value(value):
    try:
        percent = Decimal(str(value))
        if percent.is_finite() and RISK_STEP <= percent <= 100 and percent.quantize(RISK_STEP) == percent:
            return float(percent)
    except InvalidOperation:
        pass
    raise ValueError("Risk must be 0.00000001% to 100% with at most eight decimals")


def recommended_risk(capital_budget):
    limit = Decimal(str(DEFAULT_RISK_PCT))
    if capital_budget is not None:
        limit = min(limit, Decimal(RECOMMENDED_MAX_LOSS * 100) / Decimal(str(capital_budget)))
    return float(limit.quantize(RISK_STEP, rounding=ROUND_DOWN))


def capital_value(value):
    try:
        capital = Decimal(str(value))
        if capital.is_finite() and Decimal("0.01") <= capital <= 1_000_000_000 and capital.quantize(Decimal("0.01")) == capital:
            return float(capital)
    except InvalidOperation:
        pass
    raise ValueError("Automation budget must be USD 0.01 to 1,000,000,000 with at most two decimals")


def validated_strategies(db, group, as_of, frame=FRAME):
    """Use the latest comparable validation cohort and never read its holdout."""
    cohorts = []
    for row in db.execute("SELECT id,created,plan,validation FROM experiments WHERE validation IS NOT NULL AND created<=?",
                          (as_of,)):
        plan = json.loads(row["plan"])
        if (plan["group"] == group and plan["venue"] == "kraken" and frame in plan["frames"]
                and plan["fee_bps"] == paper.KRAKEN_TAKER * 10_000 and plan["bounds"][2] <= as_of):
            cohorts.append((plan["bounds"][2], row["created"], row["id"], plan, row["validation"]))
    if not cohorts:
        return {}
    _, _, _, plan, validation = max(cohorts, key=lambda record: record[:3])
    versions = {key: catalog.require(key).version for key in catalog.CATALOG
                if catalog.strategy_state(key) == "enabled"}
    by_asset = {}
    for cell in json.loads(validation):
        asset, key = cell["asset"], cell["strategy"]
        net, drawdown = cell["return"], cell["max_drawdown"]
        if (asset in markets.GROUPS[group] and cell["frame"] == frame and cell["venue"] == "Kraken Spot"
                and key in versions and versions[key] == plan["versions"].get(key)
                and cell["fills"] > 0 and math.isfinite(net) and net > 0
                and math.isfinite(drawdown) and 0 <= drawdown < paper.MAX_DRAWDOWN):
            by_asset.setdefault(asset, []).append((-net, drawdown, key))
    return {asset: sorted(ranks) for asset, ranks in by_asset.items()}


def mean_true_range(window):
    pairs = list(zip(window, window[1:]))[-ATR_BARS:]
    return math.fsum(max(bar.high - bar.low, abs(bar.high - prev.close), abs(bar.low - prev.close))
                     for prev, bar in pairs) / ATR_BARS


def size_entry(window, book, equity, cash, exposure, related, risk_pct, strategy_weight, capital_budget=None):
    risk_base = min(equity, capital_budget) if capital_budget is not None else equity
    budget = risk_base * risk_pct / 100
    stop = book.asks[0][0] - STOP_ATR * mean_true_range(window)
    if not 0 < stop < book.bids[0][0]:
        raise ValueError("Stop distance is not usable on this book")
    fee = paper.KRAKEN_TAKER
    estimated_proceeds = stop * (1 - STOP_BUFFER) * (1 - fee)
    worst_ask = book.asks[-1][0]
    loss_fraction = 1 + fee - estimated_proceeds / worst_ask
    cap = min(budget / loss_fraction, cash / (1 + fee), equity * strategy_weight,
              equity * paper.MAX_ASSET_WEIGHT, equity * paper.MAX_GROSS_WEIGHT - exposure,
              equity * paper.MAX_CORRELATED_WEIGHT - related,
              math.fsum(price * qty for price, qty in book.asks))
    # Reserve 2% of the limit for the effects of market-order fees and spread on equity.
    amount = math.floor(max(0, cap) * 0.98 * 100) / 100
    return Entry(budget, amount, stop, amount * loss_fraction)


class Automation:
    def __init__(self, service):
        self.service = service

    def configure(self, group, account, enabled, risk_pct, capital_budget=None, start_now=False, timeframe=None, ai=None):
        if (type(enabled) is not bool or type(start_now) is not bool or (start_now and not enabled)
                or not self.service.enabled(group)):
            raise ValueError("This group cannot configure portfolio automation")
        risk_pct = risk_value(risk_pct)
        if capital_budget is not None:
            capital_budget = capital_value(capital_budget)
        with self.service.store.connection(write=True) as db:
            if self.service._portfolio_account(db, group) != account:
                raise ValueError("This portfolio has changed; reload and try again")
            previous = db.execute("SELECT capital_budget,startup_bar,timeframe,ai FROM portfolio_auto_settings WHERE account=?",
                                  (account,)).fetchone()
            if capital_budget is None and previous:
                capital_budget = previous["capital_budget"]
            if enabled and capital_budget is None:
                catalog.require(STRATEGY)
            now = time.time()
            prior_frame = previous["timeframe"] if previous else FRAME
            frame = prior_frame if timeframe is None else timeframe
            previous_ai = bool(previous and previous["ai"])
            if ai is None:
                ai = previous_ai
            if type(ai) is not bool or (ai and (group != "A" or frame != FRAME or capital_budget is None)):
                raise ValueError("AI 模拟只支持 A 组、1 小时线和已设置预算的账户")
            if frame != FRAME and db.execute(
                    "SELECT 1 FROM portfolio_auto_lots WHERE account=? AND strategy=?", (account,advisor.KEY)).fetchone():
                raise ValueError("模型持仓退出前请保留 1 小时周期")
            if frame not in PORTFOLIO_FRAMES:
                raise ValueError("Unknown portfolio timeframe")
            if enabled and frame != FRAME and (capital_budget is None or not validated_strategies(db, group, now, frame)):
                raise ValueError("No eligible validation results for this group's timeframe")
            changed = frame != prior_frame or ai != previous_ai
            startup_bar = previous["startup_bar"] if previous and enabled else None
            if start_now:
                if capital_budget is None:
                    raise ValueError("Set an automation budget before starting")
                self.service._set_strategy_control(db, (group,), False, now)
            if start_now or (enabled and changed):
                step = markets.FRAMES[frame]
                end = int(now) // step * step
                evaluated = db.execute("SELECT 1 FROM portfolio_auto_decisions WHERE account=? AND bar_end=?",
                                       (account, end)).fetchone()
                startup_bar = None if evaluated else end
            db.execute("""
                INSERT INTO portfolio_auto_settings(account,enabled,risk_pct,start_after,capital_budget,startup_bar,timeframe)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(account) DO UPDATE SET enabled=excluded.enabled,risk_pct=excluded.risk_pct,
                  capital_budget=excluded.capital_budget,startup_bar=excluded.startup_bar,timeframe=excluded.timeframe,
                  start_after=CASE WHEN portfolio_auto_settings.enabled=excluded.enabled
                                   AND (portfolio_auto_settings.capital_budget IS NULL)=(excluded.capital_budget IS NULL)
                                   AND portfolio_auto_settings.timeframe=excluded.timeframe
                                   THEN portfolio_auto_settings.start_after ELSE excluded.start_after END
                """, (account, int(enabled), risk_pct, now, capital_budget, startup_bar, frame))
            db.execute("UPDATE portfolio_auto_settings SET ai=? WHERE account=?", (int(ai), account))
        return {"enabled": enabled, "ai": ai, "risk_pct": risk_pct, "capital_budget": capital_budget,
                "startup_bar": startup_bar, "timeframe": frame}

    def lot(self, db, account, asset):
        return db.execute("SELECT * FROM portfolio_auto_lots WHERE account=? AND asset=?", (account, asset)).fetchone()

    def forget(self, db, account, asset):
        db.execute("DELETE FROM portfolio_auto_lots WHERE account=? AND asset=?", (account, asset))

    def snapshot(self, db, group, account, available, group_paused, equity, cash):
        config = db.execute("SELECT * FROM portfolio_auto_settings WHERE account=?", (account,)).fetchone()
        risk_pct = config["risk_pct"] if config else DEFAULT_RISK_PCT
        frame = config["timeframe"] if config else FRAME
        recent = [dict(row) for row in db.execute("""
            SELECT * FROM portfolio_auto_decisions WHERE account=? AND timeframe=? AND bar_end=(
                SELECT max(bar_end) FROM portfolio_auto_decisions WHERE account=? AND timeframe=?)
            ORDER BY (status='bought') DESC, (amount IS NOT NULL) DESC, asset
            """, (account, frame, account, frame))]
        capital_budget = config["capital_budget"] if config else None
        capital_used = self.capital_used(db, account)
        now = time.time()
        coverage = {cycle: sorted(validated_strategies(db, group, now, cycle)) if available else []
                    for cycle in PORTFOLIO_FRAMES}
        insights = {}
        if group == "A" and available:
            end = int(now)//advisor.STEP*advisor.STEP
            for asset in markets.GROUPS[group]:
                rows = db.execute("""SELECT ts,o,h,l,c,v FROM bars WHERE venue='kraken' AND asset=?
                    AND frame='1h' AND ts<? ORDER BY ts DESC LIMIT ?""", (asset,end,advisor.LENGTH)).fetchall()
                insights[asset] = advisor.signal(db, [markets.Bar(*r) for r in reversed(rows)],end)
        step = markets.FRAMES[frame]
        startup_pending = bool(config and config["enabled"] and not group_paused
                               and config["startup_bar"] == int(now) // step * step)
        risk_base = min(equity, capital_budget) if equity is not None and capital_budget is not None else equity
        return {
            "available": available, "ai": bool(config and config["ai"]), "insights": insights,
            "enabled": bool(config and config["enabled"]), "group_paused": group_paused, "risk_pct": risk_pct,
            "risk_configured": config is not None, "recommended_risk_pct": recommended_risk(capital_budget),
            "risk_recommendation": {"max_pct": DEFAULT_RISK_PCT, "max_loss": RECOMMENDED_MAX_LOSS,
                                    "step": str(RISK_STEP.normalize())},
            "startup_pending": startup_pending,
            "budget": risk_base * risk_pct / 100 if risk_base is not None else None,
            "capital_budget": capital_budget, "capital_used": capital_used,
            "capital_available": self.capital_available(capital_budget, capital_used, cash),
            "validated_assets": coverage[frame], "validated_timeframes": coverage,
            "strategy": STRATEGY if capital_budget is None else None, "timeframe": frame,
            "latest": recent[0] if recent else None, "allocations": recent,
            "lots": [dict(row) for row in db.execute(
                "SELECT asset,strategy,timeframe,stop,exit_reason,exit_error FROM portfolio_auto_lots WHERE account=? ORDER BY asset",
                (account,))],
        }

    @staticmethod
    def capital_used(db, account):
        return db.execute("""
            SELECT coalesce(sum(p.basis),0) FROM portfolio_auto_lots l
            JOIN positions p ON p.account=l.account AND p.asset=l.asset WHERE l.account=?
            """, (account,)).fetchone()[0]

    @staticmethod
    def capital_available(budget, used, cash):
        return None if budget is None else min(cash, max(0.0, budget - used))

    @staticmethod
    def _record(db, account, asset, end, status, strategy=None, plan=None, entry_id=None, frame=FRAME):
        db.execute("""
            INSERT INTO portfolio_auto_decisions(account,asset,bar_end,status,budget,amount,stop,estimated_loss,strategy,entry_id,timeframe)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """, (account, asset, end, status, plan.budget if plan else None, plan.amount if plan else None,
                  plan.stop if plan else None, plan.estimated_loss if plan else None, strategy, entry_id, frame))

    def _eligible(self, db, group, asset, window, end):
        account = self.service._portfolio_account(db, group)
        config = db.execute("""
            SELECT * FROM portfolio_auto_settings WHERE account=? AND enabled=1 AND start_after<?
            """, (account, end)).fetchone()
        if config is None or config["capital_budget"] is not None or not self.service._can_run_strategy(db, group, end):
            return None
        if db.execute("SELECT 1 FROM holdouts WHERE begins<? AND ends>?", (end, window[0].ts)).fetchone():
            return None
        if db.execute("SELECT 1 FROM portfolio_auto_decisions WHERE account=? AND asset=? AND bar_end=?",
                      (account, asset, end)).fetchone():
            return None
        return config

    def on_candle(self, group, asset, bars):
        if not bars or catalog.strategy_state(STRATEGY) != "enabled":
            return
        step = markets.FRAMES[FRAME]
        end = bars[-1].ts + step
        if not 0 <= time.time() - end <= MAX_SIGNAL_AGE:
            return
        plugin = catalog.require(STRATEGY)
        length = max(plugin.lookback, ATR_BARS + 1)
        window = bars[-length:]
        if len(window) != length or any(b.ts - a.ts != step for a, b in zip(window, window[1:])):
            return
        with self.service.store.connection() as db:
            observed = self._eligible(db, group, asset, window, end)
        if observed is None:
            return
        target = catalog.target_weight(plugin, window)
        with self.service.store.connection(write=True) as db:
            config = self._eligible(db, group, asset, window, end)
            if config is None or config["account"] != observed["account"]:
                return
            account = config["account"]
            holdings = paper.account_positions(db, account)
            lot = self.lot(db, account, asset)
            plan = None
            entry_id = None
            status = "no_signal"
            if lot:
                status = "holding"
                if target == 0:
                    db.execute("UPDATE portfolio_auto_lots SET exit_reason=coalesce(exit_reason,'signal') WHERE account=? AND asset=?",
                               (account, asset))
                    status = "exit_requested"
            elif target and asset in holdings:
                status = "manual_holding"
            elif target:
                with self.service.lock:
                    books = self.service.books
                    book = books.get(asset)
                    now = time.time()
                    if not paper.fresh(book, now) or book.event_at < end or now - end > MAX_SIGNAL_AGE:
                        return
                    cash = db.execute("SELECT cash FROM accounts WHERE id=?", (account,)).fetchone()["cash"]
                    equity = paper.mark(cash, holdings, books, now)
                    if equity is None:
                        return
                    correlations = self.service.correlation_cache.get(group)
                    related = (correlations or {}).get("values", {})
                    related_amount = sum(pos["qty"] * books[symbol].mid for symbol, pos in holdings.items()
                                         if (related.get(f"{asset}/{symbol}") or 0) >= paper.CORRELATION_THRESHOLD)
                    try:
                        plan = size_entry(window, book, equity, cash, equity - cash, related_amount,
                                          config["risk_pct"], target)
                        status = "below_minimum"
                        if plan.amount >= paper.MIN_TICKET:
                            trade_id = f"auto/{account}/{asset}/{end}"
                            fill = paper.order(db, account, markets.GROUPS[group], asset, "buy", plan.amount,
                                               books, trade_id, end, correlations=correlations)
                            db.execute("INSERT INTO portfolio_auto_lots(account,asset,entry_id,stop) VALUES (?,?,?,?)",
                                       (account, asset, fill["id"], plan.stop))
                            entry_id = fill["id"]
                            status = "bought"
                    except ValueError as exc:
                        status = f"rejected: {exc}"
            self._record(db, account, asset, end, status, STRATEGY, plan, entry_id)

    @staticmethod
    def _window(db, bars, end, key, frame=FRAME):
        if key == advisor.KEY:
            result = advisor.signal(db, bars, end)
            return (bars[-advisor.LENGTH:], result["target"]) if "target" in result else ((), None)
        plugin = catalog.require(key)
        length = max(plugin.lookback, ATR_BARS + 1)
        window = bars[-length:]
        step = markets.FRAMES[frame]
        if (len(window) != length or any(b.ts - a.ts != step for a, b in zip(window, window[1:]))
                or db.execute("SELECT 1 FROM holdouts WHERE begins<? AND ends>?", (end, window[0].ts)).fetchone()):
            return (), None
        return window, catalog.target_weight(plugin, window)

    def _can_evaluate(self, db, group, config, end, now):
        if (config is None or config["capital_budget"] is None or not config["enabled"]
                or not end <= now < end + markets.FRAMES[config["timeframe"]]
                or db.execute("SELECT 1 FROM portfolio_auto_decisions WHERE account=? AND bar_end=?",
                              (config["account"], end)).fetchone()):
            return False
        if config["startup_bar"] == end:
            control = db.execute("SELECT paused FROM strategy_control WHERE cohort=?", (group,)).fetchone()
            return control is None or not control["paused"]
        # The latest closed bar remains eligible until the next close. After a late
        # data response or restart we still execute against a fresh book, once only.
        return config["start_after"] < end and self.service._can_run_strategy(db, group, end)

    def process_carried_signals(self, group):
        """A position keeps the strategy and candle period used at its entry."""
        query = """
            SELECT l.*, f.at AS opened_at FROM portfolio_auto_lots l
            JOIN portfolio_auto_settings s ON s.account=l.account AND s.enabled=1 AND s.timeframe<>l.timeframe
            JOIN portfolio_cycles c ON c.account=l.account AND c.archived_at IS NULL AND c.cohort=?
            JOIN fills f ON f.id=l.entry_id
            LEFT JOIN strategy_control x ON x.cohort=c.cohort
            WHERE l.exit_reason IS NULL AND coalesce(x.paused,0)=0
        """
        with self.service.store.connection() as db:
            lots = db.execute(query, (group,)).fetchall()
            now = time.time()
            updates = []
            for lot in lots:
                frame, strategy = lot["timeframe"], lot["strategy"]
                if strategy not in catalog.CATALOG or catalog.strategy_state(strategy) != "enabled":
                    continue
                step = markets.FRAMES[frame]
                end = int(now) // step * step
                if end <= max(lot["opened_at"], lot["last_signal_bar"] or 0) or not self.service._can_run_strategy(db, group, end):
                    continue
                bars = tuple(markets.Bar(*row) for row in reversed(db.execute("""
                    SELECT ts,o,h,l,c,v FROM bars WHERE venue='kraken' AND asset=? AND frame=? AND ts<?
                    ORDER BY ts DESC LIMIT ?
                    """, (lot["asset"], frame, end, max(catalog.require(strategy).lookback, ATR_BARS + 1))).fetchall()))
                if not bars or bars[-1].ts + step != end:
                    continue
                window, target = self._window(db, bars, end, strategy, frame)
                if window:
                    updates.append((lot["entry_id"], end, "signal" if target == 0 else None))
        if updates:
            with self.service.store.connection(write=True) as db:
                current = {lot["entry_id"]: lot for lot in db.execute(query, (group,))}
                for entry_id, end, exit_reason in updates:
                    lot = current.get(entry_id)
                    if (lot and end > (lot["last_signal_bar"] or 0)
                            and time.time() < end + markets.FRAMES[lot["timeframe"]]
                            and self.service._can_run_strategy(db, group, end)):
                        db.execute("UPDATE portfolio_auto_lots SET last_signal_bar=?,exit_reason=? WHERE entry_id=?",
                                   (end, exit_reason, entry_id))

    def process_ready_bar(self, group):
        if not self.service.enabled(group):
            return
        now = time.time()
        self.process_carried_signals(group)
        with self.service.store.connection() as db:
            account = self.service._portfolio_account(db, group)
            config = db.execute("SELECT * FROM portfolio_auto_settings WHERE account=?", (account,)).fetchone()
            if config is None:
                return
            frame = config["timeframe"]
            step = markets.FRAMES[frame]
            end = int(now) // step * step
            if not self._can_evaluate(db, group, config, end, now):
                return
            ranked = ({asset: [(0, advisor.KEY)] for asset in markets.GROUPS[group]} if config["ai"]
                      else validated_strategies(db, group, now if config["startup_bar"] == end else end, frame))
            lots = {row["asset"] for row in db.execute(
                "SELECT asset FROM portfolio_auto_lots WHERE account=? AND timeframe=?", (account, frame))}
            held = paper.account_positions(db, account)
            needed = (set(ranked) - set(held)) | lots
            ready = {asset for asset in needed if db.execute("""
                SELECT 1 FROM bars WHERE venue='kraken' AND asset=? AND frame=? AND ts=?
                """, (asset, frame, end - step)).fetchone()}
            if ready != needed and not (ready & lots):
                return
        if ranked or lots:
            bars = {asset: self.service.store.history("kraken", asset, frame, end - 720 * step, end)
                    for asset in ready}
            self.service.refresh_correlations(group)
            return self.on_group_candle(group, bars, frame)

    def on_group_candle(self, group, bars_by_asset, expected_frame=None):
        now = time.time()
        if not self.service.enabled(group):
            return
        with self.service.store.connection() as db:
            account = self.service._portfolio_account(db, group)
            config = db.execute("SELECT * FROM portfolio_auto_settings WHERE account=?", (account,)).fetchone()
            if config is None or (expected_frame and expected_frame != config["timeframe"]):
                return
            frame = config["timeframe"]
            step = markets.FRAMES[frame]
            end = int(now) // step * step
            if not self._can_evaluate(db, group, config, end, now):
                return
            ranked = ({asset: [(0, advisor.KEY)] for asset in markets.GROUPS[group]} if config["ai"]
                      else validated_strategies(db, group, now if config["startup_bar"] == end else end, frame))
            holdings = paper.account_positions(db, account)
            lots = {row["asset"]: dict(row) for row in db.execute(
                "SELECT * FROM portfolio_auto_lots WHERE account=?", (account,))}
            tracked = (set(ranked) - set(holdings)) | {asset for asset, lot in lots.items() if lot["timeframe"] == frame}
            closed = {asset for asset in tracked if bars_by_asset.get(asset) and bars_by_asset[asset][-1].ts + step == end}
            if not closed and (tracked or not ranked):
                return

            decisions = {}
            candidates = {}
            for asset in sorted(set(ranked) | set(lots)):
                bars = bars_by_asset.get(asset, ()) if asset in closed else ()
                lot = lots.get(asset)
                if lot:
                    key = lot["strategy"]
                    target = (self._window(db, bars, end, key, frame)[1] if asset in closed and
                              (key == advisor.KEY or (key in catalog.CATALOG and catalog.strategy_state(key) == "enabled")) else None)
                    decisions[asset] = ("exit_requested" if target == 0 or lot["exit_reason"] else "holding", key)
                elif asset in holdings:
                    decisions[asset] = ("manual_holding", None)
                elif asset in closed:
                    decisions[asset] = ("no_signal", advisor.KEY if config["ai"] else None)
                    for rank in ranked[asset]:
                        key = rank[-1]
                        window, target = self._window(db, bars, end, key, frame)
                        if not window:
                            decisions[asset] = ("unavailable_window", None)
                        elif target:
                            candidates[asset] = (rank, window, target)
                            break

        with self.service.store.connection(write=True) as db, self.service.lock:
            latest = db.execute("SELECT * FROM portfolio_auto_settings WHERE account=?", (account,)).fetchone()
            current = paper.account_positions(db, account)
            current_lots = {row["asset"]: dict(row) for row in db.execute(
                "SELECT * FROM portfolio_auto_lots WHERE account=?", (account,))}
            now = time.time()
            if (self.service._portfolio_account(db, group) != account or latest != config
                    or current != holdings or current_lots != lots
                    or not self._can_evaluate(db, group, config, end, now)):
                return
            books = self.service.books
            root = db.execute("SELECT * FROM accounts WHERE id=?", (account,)).fetchone()
            for asset, (status, _) in decisions.items():
                if status == "exit_requested" and current_lots[asset]["exit_reason"] is None:
                    db.execute("UPDATE portfolio_auto_lots SET exit_reason='signal' WHERE account=? AND asset=?",
                               (account, asset))
            if closed != tracked:
                return
            if candidates and (any(not paper.fresh(books.get(asset), now) or books[asset].event_at < end
                                   for asset in candidates)
                               or paper.mark(root["cash"], holdings, books, now) is None):
                return
            for asset, (status, key) in decisions.items():
                if asset not in candidates:
                    self._record(db, account, asset, end, status, key, frame=frame)
            self._allocate(db, group, config, end, candidates, books, now)
            db.execute("UPDATE portfolio_auto_settings SET startup_bar=NULL WHERE account=? AND startup_bar IS NOT NULL",
                       (account,))
            return True

    def _allocate(self, db, group, config, end, candidates, books, now):
        account = config["account"]
        frame = config["timeframe"]
        correlations = self.service.correlation_cache.get(group)
        related = (correlations or {}).get("values", {})
        pending = sorted(candidates, key=lambda asset: (candidates[asset][0], asset))
        while pending:
            root = db.execute("SELECT * FROM accounts WHERE id=?", (account,)).fetchone()
            positions = paper.account_positions(db, account)
            cash = root["cash"]
            equity = paper.mark(cash, positions, books, now)
            available = self.capital_available(config["capital_budget"], self.capital_used(db, account), cash)
            cents = math.floor(available / (1 + paper.KRAKEN_TAKER) * 100)
            tickets = {}
            for asset in pending:
                rank, window, target = candidates[asset]
                capacity = paper.buy_capacity(root, positions, asset, books, now, correlations)
                maximum = capacity["maximum"]
                if cents < paper.MIN_TICKET * 100 or maximum is None or maximum < paper.MIN_TICKET:
                    status = "budget_used" if cents < paper.MIN_TICKET * 100 else f"limit: {capacity['reason']}"
                    self._record(db, account, asset, end, status, rank[-1], frame=frame)
                    continue
                related_amount = sum(pos["qty"] * books[symbol].mid for symbol, pos in positions.items()
                                     if (related.get(f"{asset}/{symbol}") or 0) >= paper.CORRELATION_THRESHOLD)
                try:
                    plan = size_entry(window, books[asset], equity, cash, equity - cash, related_amount,
                                      config["risk_pct"], target, config["capital_budget"])
                except ValueError as exc:
                    self._record(db, account, asset, end, f"rejected: {exc}", rank[-1], frame=frame)
                    continue
                # Scale new risk down between 5% and the existing 15% halt.
                dd = max(0., 1 - equity / root["peak"])
                scale = min(1., max(0., (paper.MAX_DRAWDOWN-dd) / .10))
                cap_cents = round(min(plan.amount * scale, maximum) * 100)
                if cap_cents < paper.MIN_TICKET * 100:
                    self._record(db, account, asset, end, "below_minimum", rank[-1], frame=frame)
                else:
                    tickets[asset] = (cap_cents, plan)
            pending = list(tickets)
            if not pending:
                break
            funded = pending[:cents // (paper.MIN_TICKET * 100)]
            share = cents // len(funded)
            # Place constrained orders first so their unspent share goes to the remaining candidates.
            asset = min(funded, key=lambda item: min(tickets[item][0], share))
            cap, plan = tickets[asset]
            amount = min(cap, share) / 100
            plan = replace(plan, amount=amount, estimated_loss=plan.estimated_loss * amount / plan.amount)
            key = candidates[asset][0][-1]
            trade_id = f"auto/{account}/{asset}/{end}"
            try:
                fill = paper.order(db, account, markets.GROUPS[group], asset, "buy", amount,
                                   books, trade_id, end, correlations=correlations)
            except ValueError as exc:
                self._record(db, account, asset, end, f"rejected: {exc}", key, plan, frame=frame)
            else:
                db.execute("INSERT INTO portfolio_auto_lots(account,asset,entry_id,stop,strategy,timeframe) VALUES (?,?,?,?,?,?)",
                           (account, asset, fill["id"], plan.stop, key, frame))
                self._record(db, account, asset, end, "bought", key, plan, fill["id"], frame)
            pending.remove(asset)

    def _exit(self, db, lot, book):
        account, asset = lot["account"], lot["asset"]
        reason = lot["exit_reason"]
        if reason is None:
            if book.bids[0][0] > lot["stop"]:
                return
            reason = "stop"
            db.execute("UPDATE portfolio_auto_lots SET exit_reason=? WHERE account=? AND asset=?",
                       (reason, account, asset))
        holding = db.execute("SELECT qty FROM positions WHERE account=? AND asset=?", (account, asset)).fetchone()
        if holding is None:
            self.forget(db, account, asset)
            return
        try:
            paper.order(db, account, markets.GROUPS[lot["cohort"]], asset, "sell", 0, self.service.books,
                        f"auto-{reason}/{lot['entry_id']}", close_qty=holding["qty"])
        except ValueError as exc:
            if lot["exit_error"] != str(exc):
                db.execute("UPDATE portfolio_auto_lots SET exit_error=? WHERE account=? AND asset=?",
                           (str(exc), account, asset))
        else:
            self.forget(db, account, asset)

    def process_exits(self):
        query = """
            SELECT l.*,c.cohort FROM portfolio_auto_lots l
            JOIN portfolio_auto_settings s ON s.account=l.account AND s.enabled=1
            JOIN portfolio_cycles c ON c.account=l.account AND c.archived_at IS NULL
            LEFT JOIN strategy_control x ON x.cohort=c.cohort
            WHERE coalesce(x.paused,0)=0
        """
        with self.service.store.connection() as db:
            pending = db.execute(query).fetchall()
        observed = self.service.book_map()
        if not any(paper.fresh(observed.get(lot["asset"]), time.time())
                   and (lot["exit_reason"] or observed[lot["asset"]].bids[0][0] <= lot["stop"])
                   for lot in pending):
            return
        with self.service.store.connection(write=True) as db, self.service.lock:
            for lot in db.execute(query).fetchall():
                book = self.service.books.get(lot["asset"])
                if self.service.enabled(lot["cohort"]) and paper.fresh(book, time.time()):
                    self._exit(db, lot, book)
