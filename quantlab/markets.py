"""Public, read-only market data. No trading or wallet clients."""
import csv
import hashlib
import io
import json
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, Tuple
from urllib.parse import urlencode
from urllib.request import Request, HTTPRedirectHandler, build_opener
from zipfile import ZipFile

FRAMES = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
GROUPS = {"A": ("BTC", "ETH", "SOL"), "B": ("XRP", "DOGE", "PEPE", "AVAX", "LINK", "SUI"), "C": ()}
ASSETS = GROUPS["A"] + GROUPS["B"]
SOL_MINT = "So11111111111111111111111111111111111111112"

KRAKEN = "https://api.kraken.com/0/public"
COINBASE = "https://api.exchange.coinbase.com"
BINANCE = "https://data-api.binance.vision/api/v3"
VISION = "https://data.binance.vision/data/spot"
DEX = "https://api.dexscreener.com"
JUPITER = "https://api.jup.ag"
SOLANA = "https://api.mainnet.solana.com"
RPC_METHODS = {"getHealth", "getSlot", "getFirstAvailableBlock"}


class MarketError(ValueError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(url, query=None, rpc=None, limit=2_000_000):
    if rpc is not None and (url != SOLANA or rpc not in RPC_METHODS):
        raise MarketError("RPC method is outside the read-only allowlist")
    if query:
        url += "?" + urlencode(query)
    body = None if rpc is None else json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": rpc,
        "params": [{"commitment": "finalized"}] if rpc == "getSlot" else [],
    }).encode()
    req = Request(url, data=body, headers={
        "User-Agent": "QuantLab-local-research/1.0", "Content-Type": "application/json",
    })
    try:
        with build_opener(NoRedirect()).open(req, timeout=12) as response:
            data = response.read(limit + 1)
    except OSError as exc:
        raise MarketError(str(exc)) from exc
    if len(data) > limit:
        raise MarketError("Public response exceeds the size limit")
    return data


def get(url, query=None, rpc=None):
    data = json.loads(request(url, query, rpc))
    if isinstance(data, dict) and data.get("error"):
        raise MarketError(str(data["error"]))
    return data


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Bar:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float

    def __post_init__(self):
        values = (self.open, self.high, self.low, self.close, self.volume)
        if (not all(map(math.isfinite, values)) or self.low <= 0 or self.volume < 0
                or not self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high):
            raise MarketError("Invalid OHLCV")


@dataclass(frozen=True)
class Book:
    venue: str
    asset: str
    seen: float
    latency_ms: float
    bids: Tuple[Tuple[float, float], ...]
    asks: Tuple[Tuple[float, float], ...]
    source: str = "unknown"
    event_at: Optional[float] = None
    received_mono: Optional[float] = None

    @property
    def mid(self):
        return (self.bids[0][0] + self.asks[0][0]) / 2


def pair(asset):
    if asset not in ASSETS:
        raise MarketError("Unknown asset")
    return ("XBT" if asset == "BTC" else asset) + "USD"


def kraken_result(method, **query):
    if method not in ("Depth", "OHLC"):
        raise MarketError("Kraken method is outside the public market-data allowlist")
    return get(f"{KRAKEN}/{method}", query)["result"]


def kraken_book(asset):
    started = time.monotonic()
    result = next(iter(kraken_result("Depth", pair=pair(asset), count=20).values()))
    bids, asks = (tuple((float(row[0]), float(row[1])) for row in result[side])
                  for side in ("bids", "asks"))
    for levels in (bids, asks):
        if not levels or any(not math.isfinite(p) or not math.isfinite(q) or p <= 0 or q <= 0 for p, q in levels):
            raise MarketError("Invalid order book")
    if bids[0][0] >= asks[0][0] or sorted(bids, reverse=True) != list(bids) or sorted(asks) != list(asks):
        raise MarketError("Crossed or unordered book")
    return Book("kraken", asset, time.time(), (time.monotonic() - started) * 1_000, bids, asks, source="kraken_rest")


def kraken_candles(asset, frame, since=None):
    query = {"pair": pair(asset), "interval": FRAMES[frame] // 60}
    if since is not None:
        query["since"] = since
    result = kraken_result("OHLC", **query)
    rows = next(value for key, value in result.items() if key != "last")
    cutoff = int(time.time()) // FRAMES[frame] * FRAMES[frame]
    # Kraken documents the final item as the mutable, current candle.
    return [Bar(int(r[0]), *map(float, (*r[1:5], r[6]))) for r in rows[:-1] if int(r[0]) < cutoff]


def kraken_csv(path, frame):
    """Import a single extracted, headerless Kraken OHLCVT CSV for one pair."""
    step = FRAMES[frame]
    cutoff = int(time.time()) // step * step
    with open(path, newline="", encoding="utf-8") as handle:
        for row in csv.reader(handle):
            if len(row) != 7:
                raise MarketError("Expected seven Kraken OHLCVT CSV columns")
            ts = int(row[0])
            if ts % step or ts >= cutoff or int(row[6]) <= 0:
                raise MarketError("Misaligned, unclosed or empty Kraken CSV candle")
            yield Bar(ts, *map(float, row[1:6]))


def coinbase_probe(asset, frame="1m"):
    """Connectivity diagnostics only. Coinbase data is excluded from the engines."""
    pair(asset)
    now = int(time.time()) // FRAMES[frame] * FRAMES[frame]
    return get(f"{COINBASE}/products/{asset}-USD/candles", {
        "granularity": FRAMES[frame], "start": utc(now - 12 * FRAMES[frame]), "end": utc(now),
    })


def binance_bars(asset, frame, month):
    pair(asset)
    if frame not in FRAMES or not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", month):
        raise MarketError("Expected a supported timeframe and YYYY-MM")
    symbol = asset + "USDT"
    name = f"{symbol}-{frame}-{month}"
    url = f"{VISION}/monthly/klines/{symbol}/{frame}/{name}.zip"
    expected = request(url + ".CHECKSUM", limit=4096).decode().split()[0]
    data = request(url, limit=24_000_000)
    if hashlib.sha256(data).hexdigest() != expected:
        raise MarketError("Binance archive checksum mismatch")
    with ZipFile(io.BytesIO(data)) as archive:
        with archive.open(name + ".csv") as handle:
            for row in csv.reader(io.TextIOWrapper(handle, encoding="utf-8")):
                raw = int(row[0])
                ts = raw // (1_000_000 if raw >= 10**15 else 1_000)
                yield Bar(ts, *map(float, row[1:6]))


def dex_pairs():
    """Sample newly launched Solana pairs from the latest profile feed, timestamped at observation."""
    profiles = get(f"{DEX}/token-profiles/latest/v1")
    mints = list(dict.fromkeys(p["tokenAddress"] for p in profiles if p.get("chainId") == "solana"))[:30]
    if not mints:
        return []
    pairs = get(f"{DEX}/tokens/v1/solana/{','.join(mints)}")
    now = int(time.time())
    return [{
        "pair": p["pairAddress"], "mint": p["baseToken"]["address"], "symbol": p["baseToken"]["symbol"],
        "dex": p["dexId"], "created": p["pairCreatedAt"] // 1000, "seen": now,
        "price_usd": p.get("priceUsd"), "liquidity_usd": (p.get("liquidity") or {}).get("usd"),
    } for p in pairs if p["baseToken"]["address"] in mints and p.get("pairCreatedAt")
        and 0 <= now - p["pairCreatedAt"] // 1000 <= 48 * 3600]


def jupiter_price():
    return get(f"{JUPITER}/price/v3", {"ids": SOL_MINT})


def solana_state():
    return {method: get(SOLANA, rpc=method)["result"] for method in ("getHealth", "getSlot", "getFirstAvailableBlock")}
