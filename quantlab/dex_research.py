"""Point-in-time Solana pool research from public, read-only market data."""
import re
import time

from . import markets

VENUE = "geckoterminal-solana"
POOLS_API = "https://api.geckoterminal.com/api/v2/networks/solana/pools"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
ADDRESS = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}\Z")
FRAME = "5m"
STEP = markets.FRAMES[FRAME]
PROBE_AMOUNT = 25_000_000  # USDC atomic units.
BATCH_SIZE = 4
OBSERVATION_WINDOW = 48 * 3600
SCHEMA = """
CREATE TABLE IF NOT EXISTS dex_research_checks (
 pair TEXT NOT NULL REFERENCES discovery(pair), checked_at INTEGER NOT NULL,
 history_status TEXT NOT NULL, closed_bars INTEGER NOT NULL, forward_bars INTEGER NOT NULL,
 latest_bar INTEGER, quote_status TEXT NOT NULL, quote_at INTEGER,
 buy_slot INTEGER, sell_slot INTEGER, return_usdc INTEGER,
 PRIMARY KEY(pair,checked_at)
);
"""


def candles(pool, mint, now):
    if not ADDRESS.fullmatch(pool) or not ADDRESS.fullmatch(mint):
        raise markets.MarketError("Invalid Solana pool or token address")
    result = markets.get(f"{POOLS_API}/{pool}/ohlcv/minute",
                         {"aggregate": 5, "limit": 600, "currency": "usd", "token": mint,
                          "include_empty_intervals": "false"})
    if mint not in (result["meta"]["base"]["address"], result["meta"]["quote"]["address"]):
        raise markets.MarketError("Candle source token does not match the discovered pool")
    rows = result["data"]["attributes"]["ohlcv_list"]
    parsed = [markets.Bar(int(ts), float(o), float(h), float(l), float(c), float(v))
              for ts, o, h, l, c, v in rows if int(ts) + STEP <= now]
    if any(row.ts % STEP for row in parsed) or len({row.ts for row in parsed}) != len(parsed):
        raise markets.MarketError("Invalid candle alignment")
    return sorted(parsed, key=lambda row: row.ts)


def contiguous(bars, end):
    count = 0
    for bar in reversed(bars):
        if bar.ts + STEP != end:
            break
        count += 1
        end -= STEP
    return count


def route(quote, pool, mint, side, amount):
    """Accept only quotes tied to the observed token pool, optionally via SOL/USDC."""
    inp, out = (USDC_MINT, mint) if side == "buy" else (mint, USDC_MINT)
    if (quote.get("swapMode") != "ExactIn" or quote.get("inputMint") != inp
            or quote.get("outputMint") != out or int(quote["inAmount"]) != amount):
        raise markets.MarketError("Quote does not match the probe")
    plan = quote["routePlan"]
    if len(plan) not in (1, 2) or any(leg["percent"] != 100 for leg in plan):
        return None
    legs = [leg["swapInfo"] for leg in plan]
    mints = [legs[0]["inputMint"], *(leg["outputMint"] for leg in legs)]
    if mints not in ([inp, out], [inp, markets.SOL_MINT, out]):
        return None
    if any(leg["inputMint"] != token for leg, token in zip(legs, mints)):
        return None
    candidate_leg = legs[-1] if side == "buy" else legs[0]
    if candidate_leg["ammKey"] != pool:
        return None
    received, slot = int(quote["outAmount"]), int(quote["contextSlot"])
    if received <= 0 or slot <= 0:
        raise markets.MarketError("Missing route output or slot")
    return received, slot


class DexResearch:
    def __init__(self, store, stop):
        self.store = store
        self.stop = stop
        self.last_quote = None

    def quote(self, pool, mint, side, amount):
        if self.last_quote is not None and self.stop.wait(max(0, 2.1 - (time.monotonic() - self.last_quote))):
            return None
        self.last_quote = time.monotonic()
        inp, out = (USDC_MINT, mint) if side == "buy" else (mint, USDC_MINT)
        payload = markets.get(f"{markets.JUPITER}/swap/v1/quote",
                              {"inputMint": inp, "outputMint": out, "amount": amount, "slippageBps": 50})
        return route(payload, pool, mint, side, amount)

    def scan(self):
        now = int(time.time())
        with self.store.connection() as db:
            pools = db.execute("""
                SELECT d.* FROM discovery d WHERE d.created>=? AND d.liquidity_usd>0
                ORDER BY coalesce((SELECT max(c.checked_at) FROM dex_research_checks c WHERE c.pair=d.pair),0),
                         d.liquidity_usd DESC, d.pair LIMIT ?
                """, (now - OBSERVATION_WINDOW, BATCH_SIZE)).fetchall()
        for item in pools:
            if self.stop.is_set():
                return
            with self.store.connection() as db:
                if is_paused(db):
                    return
            pool, mint = item["pair"], item["mint"]
            history_status, quote_status = "unavailable", "unavailable"
            count = forward = 0
            latest = quote_at = buy_slot = sell_slot = proceeds = None
            try:
                checked = int(time.time())
                bars = candles(pool, mint, checked)
                self.store.save_bars(VENUE, pool, FRAME, bars)
                first_close = (item["first_seen"] + STEP - 1) // STEP * STEP
                history_status = "available" if bars else "empty"
                cutoff = checked // STEP * STEP
                count = contiguous(bars, cutoff)
                forward = contiguous([bar for bar in bars if bar.ts >= first_close], cutoff)
                latest = bars[-1].ts + STEP if bars else None
            except (ValueError, OSError, KeyError, TypeError, IndexError):
                pass
            if ADDRESS.fullmatch(pool) and ADDRESS.fullmatch(mint):
                try:
                    before = time.monotonic()
                    buy = self.quote(pool, mint, "buy", PROBE_AMOUNT)
                    sell = self.quote(pool, mint, "sell", buy[0]) if buy else None
                    if buy and sell and time.monotonic() - before <= 12 and sell[1] >= buy[1]:
                        buy_slot, sell_slot, proceeds = buy[1], sell[1], sell[0]
                        quote_at, quote_status = int(time.time()), "same_pool"
                    elif buy and sell:
                        quote_status = "stale"
                    else:
                        quote_status = "pool_mismatch"
                except (ValueError, OSError, KeyError, TypeError, IndexError):
                    pass
            with self.store.connection(write=True) as db:
                db.execute("""
                    INSERT OR IGNORE INTO dex_research_checks
                      (pair,checked_at,history_status,closed_bars,forward_bars,latest_bar,quote_status,quote_at,
                       buy_slot,sell_slot,return_usdc)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    """, (pool, int(time.time()), history_status, count, forward, latest, quote_status, quote_at,
                          buy_slot, sell_slot, proceeds))


def is_paused(db):
    row = db.execute("SELECT paused FROM strategy_control WHERE cohort='C'").fetchone()
    return bool(row and row["paused"])


def snapshot(db, now):
    rows = [dict(row) for row in db.execute("""
        SELECT d.symbol,d.pair,d.mint,d.dex,d.price_usd,d.liquidity_usd,d.created,d.first_seen,d.last_seen,
               c.checked_at,c.history_status,c.closed_bars,c.forward_bars,c.latest_bar,c.quote_status,
               c.quote_at,c.return_usdc
        FROM discovery d LEFT JOIN dex_research_checks c
          ON c.pair=d.pair AND c.checked_at=(SELECT max(checked_at) FROM dex_research_checks WHERE pair=d.pair)
        WHERE d.created>=? ORDER BY d.last_seen DESC,d.pair LIMIT 50
        """, (int(now) - OBSERVATION_WINDOW,))]
    for item in rows:
        returned = item.pop("return_usdc")
        item["roundtrip_cost_pct"] = (1 - returned / PROBE_AMOUNT) * 100 if returned is not None else None
    return {"pools": rows, "probe_usdc": PROBE_AMOUNT / 1_000_000, "paused": is_paused(db)}
