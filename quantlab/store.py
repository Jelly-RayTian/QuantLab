"""SQLite state and point-in-time market observations."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from .dex_research import SCHEMA as DEX_RESEARCH_SCHEMA
from .futures_paper import SCHEMA as FUTURES_SCHEMA
from .markets import Bar, FRAMES, GROUPS
from .portfolio_auto import SCHEMA as PORTFOLIO_AUTO_SCHEMA

START_CASH = 10_000.0
SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
 id TEXT PRIMARY KEY, cohort TEXT NOT NULL, kind TEXT NOT NULL,
 strategy TEXT, version TEXT, asset TEXT, timeframe TEXT, cash REAL NOT NULL,
 initial REAL NOT NULL, peak REAL NOT NULL, max_dd REAL NOT NULL DEFAULT 0,
 halt INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS portfolio_cycles (
 account TEXT PRIMARY KEY REFERENCES accounts, cohort TEXT NOT NULL,
 previous_account TEXT REFERENCES accounts, archived_at REAL, archived_equity REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS portfolio_current
 ON portfolio_cycles(cohort) WHERE archived_at IS NULL;
CREATE TABLE IF NOT EXISTS portfolio_cycle_marks (
 account TEXT NOT NULL REFERENCES portfolio_cycles(account), asset TEXT NOT NULL, mark REAL NOT NULL,
 PRIMARY KEY(account,asset)
);
CREATE TABLE IF NOT EXISTS positions (
 account TEXT REFERENCES accounts, asset TEXT, qty REAL NOT NULL, basis REAL NOT NULL,
 PRIMARY KEY (account, asset)
);
CREATE TABLE IF NOT EXISTS fills (
 id TEXT PRIMARY KEY, account TEXT REFERENCES accounts, asset TEXT NOT NULL,
 side TEXT NOT NULL, qty REAL NOT NULL, price REAL NOT NULL, mid REAL NOT NULL,
 fee REAL NOT NULL, slip REAL NOT NULL, realized REAL NOT NULL, at REAL NOT NULL,
 feed_ms REAL NOT NULL, execution_ms REAL NOT NULL, amount REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS fill_account ON fills(account, at);
CREATE TABLE IF NOT EXISTS bars (
 venue TEXT, asset TEXT, frame TEXT, ts INTEGER, o REAL,h REAL,l REAL,c REAL,v REAL,
 PRIMARY KEY (venue, asset, frame, ts)
);
CREATE TABLE IF NOT EXISTS equity (
 account TEXT REFERENCES accounts, ts INTEGER, value REAL NOT NULL,
 PRIMARY KEY (account, ts)
);
CREATE TABLE IF NOT EXISTS decisions (
 account TEXT REFERENCES accounts, bar_end INTEGER, status TEXT NOT NULL,
 PRIMARY KEY (account, bar_end)
);
CREATE TABLE IF NOT EXISTS strategy_control (
 cohort TEXT PRIMARY KEY, paused INTEGER NOT NULL, resume_after REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS discovery (
 pair TEXT PRIMARY KEY, mint TEXT NOT NULL, symbol TEXT NOT NULL, dex TEXT NOT NULL,
 created INTEGER NOT NULL, first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL,
 price_usd TEXT, liquidity_usd REAL
);
CREATE TABLE IF NOT EXISTS discovery_observations (
 pair TEXT REFERENCES discovery, seen INTEGER NOT NULL, price_usd TEXT, liquidity_usd REAL,
 PRIMARY KEY (pair, seen)
);
CREATE TABLE IF NOT EXISTS experiments (
 id TEXT PRIMARY KEY, state TEXT NOT NULL, created REAL NOT NULL, plan TEXT NOT NULL,
 content_hash TEXT NOT NULL, snapshot TEXT NOT NULL, validation TEXT, final TEXT
);
CREATE TABLE IF NOT EXISTS holdouts (
 experiment TEXT PRIMARY KEY REFERENCES experiments, begins INTEGER NOT NULL, ends INTEGER NOT NULL
);
"""


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        setup = sqlite3.connect(str(self.path), timeout=15)
        try:
            setup.execute("PRAGMA journal_mode=WAL")
            setup.executescript(SCHEMA + PORTFOLIO_AUTO_SCHEMA + DEX_RESEARCH_SCHEMA + FUTURES_SCHEMA)
        finally:
            setup.close()
        with self.connection(write=True) as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(fills)")}
            for column, datatype in (
                ("quote_source", "TEXT"), ("quote_event_at", "REAL"), ("quote_received_at", "REAL"),
                ("quote_bid", "REAL"), ("quote_ask", "REAL"),
            ):
                if column not in columns:
                    db.execute(f"ALTER TABLE fills ADD COLUMN {column} {datatype}")
            for table, additions in (
                ("portfolio_auto_settings", (("capital_budget", "REAL"), ("startup_bar", "INTEGER"), ("ai", "INTEGER NOT NULL DEFAULT 0"),
                                             ("timeframe", "TEXT NOT NULL DEFAULT '1h'"))),
                ("portfolio_auto_lots", (("strategy", "TEXT NOT NULL DEFAULT 'momentum'"),
                                         ("timeframe", "TEXT NOT NULL DEFAULT '1h'"), ("last_signal_bar", "INTEGER"))),
                ("portfolio_auto_decisions", (("strategy", "TEXT"), ("entry_id", "TEXT REFERENCES fills(id)"),
                                              ("timeframe", "TEXT NOT NULL DEFAULT '1h'"))),
                ("futures_account", (("cycle", "TEXT NOT NULL DEFAULT 'original'"),)),
                ("futures_lots", (("cycle", "TEXT NOT NULL DEFAULT 'original'"),)),
            ):
                columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                for column, datatype in additions:
                    if column not in columns:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {datatype}")
            for group in GROUPS:
                account = f"group-{group}"
                self.add_account(db, account, group, "portfolio")
                db.execute("INSERT OR IGNORE INTO portfolio_cycles(account,cohort) VALUES (?,?)", (account, group))

    @contextmanager
    def connection(self, write=False):
        db = sqlite3.connect(str(self.path), timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def add_account(db, account, group, kind, strategy=None, version=None, asset=None, frame=None,
                    initial=START_CASH):
        db.execute("""
            INSERT OR IGNORE INTO accounts
            (id,cohort,kind,strategy,version,asset,timeframe,cash,initial,peak,created)
            VALUES (?,?,?,?,?,?,?,?,?,?,strftime('%s','now'))
            """, (account, group, kind, strategy, version, asset, frame, initial, initial, initial))

    def save_bars(self, venue, asset, frame, bars):
        rows = []
        for bar in bars:
            if bar.ts % FRAMES[frame]:
                raise ValueError("Misaligned candle")
            rows.append((venue, asset, frame, bar.ts, bar.open, bar.high, bar.low, bar.close, bar.volume))
        with self.connection(write=True) as db:
            db.executemany("INSERT OR IGNORE INTO bars VALUES (?,?,?,?,?,?,?,?,?)", rows)
        return len(rows)

    def history(self, venue, asset, frame, start=0, end=2**40):
        with self.connection() as db:
            rows = db.execute("""
                SELECT ts,o,h,l,c,v FROM bars WHERE venue=? AND asset=? AND frame=? AND ts>=? AND ts<?
                ORDER BY ts
                """, (venue, asset, frame, start, end)).fetchall()
        return tuple(Bar(*row) for row in rows)

    def save_discovery(self, observations):
        with self.connection(write=True) as db:
            for row in observations:
                db.execute("""
                    INSERT INTO discovery VALUES (:pair,:mint,:symbol,:dex,:created,:seen,:seen,:price_usd,:liquidity_usd)
                    ON CONFLICT(pair) DO UPDATE SET last_seen=excluded.last_seen,
                        price_usd=excluded.price_usd, liquidity_usd=excluded.liquidity_usd
                    WHERE excluded.last_seen >= discovery.last_seen
                    """, row)
                db.execute("""
                    INSERT OR IGNORE INTO discovery_observations VALUES (:pair,:seen,:price_usd,:liquidity_usd)
                    """, row)
