"""Allowlisted public Kraken perpetual market data for the D ledger."""
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime

from . import markets

BASE = "https://futures.kraken.com"
ORIGINAL_SYMBOLS = {"XRP": "PF_XRPUSD", "DOGE": "PF_DOGEUSD", "PEPE": "PF_PEPEUSD"}
EXPANSION_SYMBOLS = {"BTC": "PF_XBTUSD", "ETH": "PF_ETHUSD", "SOL": "PF_SOLUSD", "AVAX": "PF_AVAXUSD",
                     "LINK": "PF_LINKUSD", "SUI": "PF_SUIUSD"}
SYMBOLS = {**ORIGINAL_SYMBOLS, **EXPANSION_SYMBOLS}
VENUE = "kraken-perpetual"
FRAME = "5m"
STEP = markets.FRAMES[FRAME]
MAX_AGE = 12


def epoch(value):
    # Kraken emits variable-width fractional seconds. Python 3.9 accepts only 3 or 6 digits.
    value = re.sub(r"\.(\d+)(?=(?:Z|[+-]\d{2}:\d{2})$)",
                   lambda fraction: "." + fraction[1][:6].ljust(6,"0"), value)
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Kraken timestamp has no UTC offset")
    return result.timestamp()


@dataclass(frozen=True)
class Quote:
    mark: float
    index: float
    relative_funding: float
    absolute_funding: float
    at: float
    received: float
    post_only: bool

    def fresh(self):
        return -2 <= time.time() - self.at <= MAX_AGE and 0 <= time.monotonic() - self.received <= MAX_AGE


def quotes():
    body = markets.get(BASE + "/derivatives/api/v3/tickers")
    at, received = epoch(body["serverTime"]), time.monotonic()
    by_symbol = {row["symbol"]: row for row in body["tickers"]}
    result = {}
    for asset, symbol in SYMBOLS.items():
        row = by_symbol.get(symbol)
        if not row or row.get("tag") != "perpetual" or row.get("suspended"):
            continue
        mark, index = float(row["markPrice"]), float(row["indexPrice"])
        absolute = float(row["fundingRate"])
        if all(map(math.isfinite, (mark, index, absolute))) and min(mark, index) > 0:
            result[asset] = Quote(mark, index, absolute / index, absolute, at, received, bool(row.get("postOnly")))
    return result


def instruments():
    rows = markets.get(BASE + "/derivatives/api/v3/instruments")["instruments"]
    by_symbol = {row["symbol"]: row for row in rows}
    result = {}
    for asset, symbol in SYMBOLS.items():
        row = by_symbol[symbol]
        if row["contractSize"] != 1 or row["type"] != "flexible_futures" or not row["tradeable"]:
            raise ValueError("Unsupported linear contract")
        result[asset] = 10.0 ** -row["contractValueTradePrecision"]
    return result


def book(asset):
    body = markets.get(BASE + "/derivatives/api/v3/orderbook", {"symbol": SYMBOLS[asset]})
    at, seen = epoch(body["serverTime"]), time.time()
    depth = body["orderBook"]
    bids = tuple(sorted(((float(p), float(q)) for p, q in depth["bids"]), reverse=True)[:10])
    asks = tuple(sorted((float(p), float(q)) for p, q in depth["asks"])[:10])
    if (not bids or not asks or bids[0][0] >= asks[0][0]
            or any(not math.isfinite(p) or not math.isfinite(q) or min(p, q) <= 0 for p, q in bids + asks)):
        raise ValueError("Invalid derivatives order book")
    return markets.Book(VENUE, asset, seen, (seen-at)*1000, bids, asks, "kraken_perpetual_rest", at, time.monotonic())


def candles(asset, end, count=288, kind="trade"):
    if kind not in ("trade", "mark") or not 1 <= count <= 720 or end % STEP:
        raise ValueError("Invalid public candle request")
    start = end - count * STEP
    url = f"{BASE}/api/charts/v1/{kind}/{SYMBOLS[asset]}/{FRAME}"
    rows = markets.get(url, {"from": start, "to": end-1, "count": count})["candles"]
    samples = [markets.Bar(row["time"]//1000, *(float(row[key]) for key in ("open","high","low","close","volume")))
               for row in rows if start*1000 <= row["time"] < end*1000 and row["time"] % (STEP*1000) == 0]
    samples.sort(key=lambda bar: bar.ts)
    if len({bar.ts for bar in samples}) != len(samples):
        raise ValueError("Duplicate futures candles")
    return samples


def funding(asset, start, end):
    body = markets.get(BASE + "/derivatives/api/v4/historicalfundingrates", {"symbol": SYMBOLS[asset]})
    rates = {}
    for row in body["rates"]:
        at = epoch(row["timestamp"])
        if start <= at <= end and at % 3600 == 0:
            rate = float(row["fundingRate"])
            if math.isfinite(rate):
                rates[int(at)] = rate
    return rates
