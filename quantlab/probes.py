"""Small, read-only connectivity samples, without saving raw market payloads."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from . import markets as m


def coverage(bars):
    return {"rows": len(bars), "first_utc": m.utc(bars[0].ts) if bars else None,
            "last_utc": m.utc(bars[-1].ts) if bars else None}


def run():
    def binance():
        data = {asset: coverage(list(m.binance_bars(asset, "1h", "2025-01"))) for asset in m.GROUPS["A"]}
        return {"jan_2025_archive": data,
                "market_data_rest": bool(m.get(f"{m.BINANCE}/klines", {"symbol": "BTCUSDT", "interval": "1m", "limit": 2}))}

    def coinbase():
        outcome = {}
        for asset in m.GROUPS["A"]:
            rows = m.coinbase_probe(asset)
            book = m.get(f"{m.COINBASE}/products/{asset}-USD/book", {"level": 1})
            outcome[asset] = {"recent_rows": len(rows), "two_sided": bool(book["bids"] and book["asks"])}
        return outcome

    def kraken():
        outcome = {}
        for asset in m.ASSETS:
            try:
                book = m.kraken_book(asset)
                outcome[asset] = {"two_sided": bool(book.bids and book.asks),
                                  "1m": coverage(m.kraken_candles(asset, "1m"))}
            except (ValueError, OSError, KeyError) as exc:
                outcome[asset] = {"error": str(exc)}
        outcome["BTC_intervals"] = {frame: coverage(m.kraken_candles("BTC", frame))
                                    for frame in m.FRAMES if frame != "1m"}
        return outcome

    def dex():
        return {"new_pairs_discovered": len(m.dex_pairs())}

    def jupiter():
        value = m.jupiter_price()
        return {"SOL_price_available": m.SOL_MINT in value and "usdPrice" in value[m.SOL_MINT]}

    def probe(task):
        try:
            return {"ok": True, "sample": task()}
        except (ValueError, OSError, KeyError, StopIteration) as exc:
            return {"ok": False, "error": str(exc)}

    tasks = {"binance": binance, "coinbase": coinbase, "kraken": kraken, "dex_screener": dex,
             "jupiter": jupiter, "solana": m.solana_state}
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = dict(zip(tasks, pool.map(probe, tasks.values())))
    return {"checked_at_utc": datetime.now(timezone.utc).isoformat(), "results": results}
