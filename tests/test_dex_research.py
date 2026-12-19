import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from quantlab import dex_research as dex, markets
from quantlab.service import Service


class DexResearchTests(unittest.TestCase):
    pool = "CixcofsPwHnYWjsoDxXxvLd6uM5fH7w8MFPL9mpQpqtX"
    mint = "3Tg6YnNrfPdFfsY14MaNsDMWLseAyrUDS3myJtbaJN6f"

    def test_quote_must_resolve_to_the_same_observed_token_pool(self):
        def leg(pool, inp, out):
            return {"percent": 100, "swapInfo": {"ammKey": pool, "inputMint": inp, "outputMint": out}}
        data = {"swapMode": "ExactIn", "inputMint": dex.USDC_MINT, "outputMint": self.mint,
                "inAmount": "25000000", "outAmount": "10000", "contextSlot": 999,
                "routePlan": [leg("other", dex.USDC_MINT, markets.SOL_MINT),
                              leg(self.pool, markets.SOL_MINT, self.mint)]}
        self.assertEqual(dex.route(data, self.pool, self.mint, "buy", dex.PROBE_AMOUNT), (10000, 999))
        self.assertIsNone(dex.route(data, "unobserved", self.mint, "buy", dex.PROBE_AMOUNT))
        data["routePlan"][-1]["swapInfo"]["inputMint"] = dex.USDC_MINT
        self.assertIsNone(dex.route(data, self.pool, self.mint, "buy", dex.PROBE_AMOUNT))

    def test_public_scan_archives_closed_bars_and_quote_provenance_without_fills(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(Path(directory) / "watch.sqlite")
            observation = {"pair": self.pool, "mint": self.mint, "symbol": "TEST", "dex": "raydium",
                           "created": 900, "seen": 1790, "price_usd": "1", "liquidity_usd": 5000}
            service.store.save_discovery([observation])
            payload = {"meta": {"base": {"address": self.mint}, "quote": {"address": markets.SOL_MINT}},
                       "data": {"attributes": {"ohlcv_list": [
                           [2400, 1, 1, 1, 1, 10], [2100, 1, 1, 1, 1, 20],
                           [1800, 1, 1, 1, 1, 30], [1200, 1, 1, 1, 1, 20],
                       ]}}}
            with patch("time.time", return_value=2401), patch.object(markets, "get", return_value=payload), \
                    patch.object(service.dex_research, "quote", side_effect=((100000, 500), (24_000_000, 502))):
                service.dex_research.scan()
                candles = service.store.history(dex.VENUE, self.pool, dex.FRAME)
                self.assertEqual([bar.ts for bar in candles], [1200,1800,2100])
                state = service.state("C")
                pool = state["dex_watch"]["pools"][0]
                self.assertEqual((pool["closed_bars"], pool["forward_bars"]), (2, 2))
                self.assertAlmostEqual(pool["roundtrip_cost_pct"], 4)
                self.assertFalse(state["paper_enabled"])
                self.assertEqual(state["fills"], [])
                service.set_strategy_paused("C", True)
                self.assertTrue(service.state("C")["dex_watch"]["paused"])
