import argparse
import json
import re
import sys
import threading
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import fast, lab, live_book, markets, probes, research
from .service import Service
from .store import Store

STATIC = Path(__file__).parent / "static"
FILES = {"/": ("index.html", "text/html"), "/style.css": ("style.css", "text/css"),
         "/chart": ("chart.html", "text/html"), "/chart.css": ("chart.css", "text/css"),
         "/chart.js": ("chart.js", "application/javascript"),
         "/lab": ("lab.html", "text/html"), "/lab.js": ("lab.js", "application/javascript"),
         "/lab.css": ("lab.css", "text/css"),
         "/app.js": ("app.js", "application/javascript"), "/futures": ("futures.html", "text/html"),
         "/futures.js": ("futures.js", "application/javascript")}


class ResearchOnly:
    """Sidecar for an already running terminal. No account or order access."""
    def __init__(self, path):
        self.uri = Path(path).resolve().as_uri() + "?mode=ro"
        self.stop = threading.Event()
        self.fast = fast.Monitor()
        self.store = self

    def connection(self):
        return closing(sqlite3.connect(self.uri, uri=True))

    def start(self):
        def publish(book):
            if book.latency_ms <= fast.MAX_AGE_MS:
                self.fast.tick(book.asset, book.received_mono, book.bids, book.asks)
        threading.Thread(target=live_book.follow, daemon=True,
                         args=(markets.GROUPS["A"], self.stop, publish, lambda _: self.fast.reset())).start()


def serve(path, port, group_b, research_only=False):
    try:
        import websocket  # Required only by the dashboard service.
    except ImportError as exc:
        raise ValueError("Install the live feed dependency with: python3 -m pip install -r requirements.txt") from exc
    service = ResearchOnly(path) if research_only else Service(path, group_b)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            if self.command == "POST":
                super().log_message(format, *args)

        def respond(self, content, mime, status=200):
            self.send_response(status)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            ancestors = "'self'" if urlsplit(self.path).path == "/chart" else "'none'"
            self.send_header("Content-Security-Policy",
                             f"default-src 'self'; frame-ancestors {ancestors}; object-src 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(content)

        def json(self, value, status=200):
            self.respond(json.dumps(value, allow_nan=False).encode(), "application/json", status)

        def local(self):
            if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                self.json({"error": "Dashboard only accepts the local host"}, 403)
                return False
            return True

        def quote_events(self, group):
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.connection.settimeout(3)
            try:
                while not service.stop.is_set():
                    payload = json.dumps(service.quotes(group), allow_nan=False)
                    self.wfile.write(f"data: {payload}\n\n".encode())
                    self.wfile.flush()
                    service.stop.wait(.25)
            except (ConnectionError, TimeoutError):
                pass

        def do_GET(self):
            if not self.local():
                return
            url = urlsplit(self.path)
            if research_only and url.path not in ("/lab","/lab.js","/lab.css","/style.css",
                                                   "/api/lab","/api/fast","/api/strategies"):
                if url.path in ("/", "/chart", "/futures") and port != 8875:
                    self.send_response(302)
                    self.send_header("Location","http://127.0.0.1:8875"+self.path)
                    self.end_headers()
                else:
                    self.json({"error":"Research only"},404)
                return
            if url.path in FILES:
                name, mime = FILES[url.path]
                self.respond((STATIC / name).read_bytes(), mime)
            elif url.path == "/api/chart":
                try:
                    self.json(service.chart(parse_qs(url.query)))
                except ValueError as exc:
                    self.json({"error": str(exc)}, 400)
            elif url.path == "/api/strategies":
                self.json(lab.STRATEGIES)
            elif url.path == "/api/fast":
                self.json(service.fast.snapshot())
            elif url.path == "/api/lab":
                try:
                    self.json(lab.report(service.store, parse_qs(url.query)))
                except (ValueError, ArithmeticError) as exc:
                    self.json({"error": str(exc)}, 400)
            elif url.path == "/api/futures-state":
                self.json(service.futures.snapshot())
            elif url.path == "/api/futures-history":
                try:
                    self.json(service.futures.history(parse_qs(url.query).get("cycle", [None])[0]))
                except ValueError as exc:
                    self.json({"error": str(exc)}, 404)
            elif url.path in ("/api/state", "/api/quotes", "/api/market-series", "/api/paper-history", "/api/paper-trade-pnl"):
                query = parse_qs(url.query)
                group = query.get("group", ["A"])[0]
                if url.path == "/api/state" and group == "D":
                    self.json(service.futures.snapshot())
                    return
                if group not in markets.GROUPS:
                    self.json({"error": "Unknown group"}, 400)
                    return
                if url.path == "/api/quotes":
                    if query.get("snapshot") == ["1"]:
                        self.json(service.quotes(group))
                    else:
                        self.quote_events(group)
                elif url.path == "/api/market-series":
                    try:
                        self.json(service.market_series(group, query.get("asset", [""])[0]))
                    except ValueError as exc:
                        self.json({"error": str(exc)}, 400)
                elif url.path == "/api/paper-trade-pnl":
                    try:
                        self.json(service.entry_pnl(group, query.get("account", [""])[0], int(query.get("page", ["1"])[0])))
                    except ValueError as exc:
                        self.json({"error": str(exc)}, 400)
                elif url.path == "/api/paper-history":
                    try:
                        self.json(service.portfolio_history(group, query.get("account", [None])[0]))
                    except ValueError as exc:
                        self.json({"error": str(exc)}, 404)
                else:
                    self.json(service.state(group))
            else:
                self.json({"error": "Unknown path"}, 404)

        def do_POST(self):
            if research_only:
                self.json({"error":"Research only"},403)
                return
            if not self.local():
                return
            if self.path not in ("/api/paper-order", "/api/paper-close", "/api/paper-automation",
                                 "/api/paper-initialize", "/api/paper-auto-settings", "/api/futures-settings",
                                 "/api/futures-order", "/api/futures-close", "/api/futures-initialize"):
                self.json({"error": "Unknown path"}, 404)
                return
            origin = self.headers.get("Origin")
            if (origin not in (None, f"http://127.0.0.1:{port}", f"http://localhost:{port}")
                    or self.headers.get("X-QuantLab") != "paper"
                    or self.headers.get_content_type() != "application/json"):
                self.json({"error": "Invalid local paper request"}, 403)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 4096:
                    raise ValueError("Invalid request size")
                request = json.loads(self.rfile.read(length))
                if self.path == "/api/futures-settings":
                    self.json(service.futures.configure(request["enabled"],request["budget"],request["risk"],request.get("cycle")))
                    return
                if self.path == "/api/paper-automation":
                    self.json(service.set_strategy_paused(request["group"], request["paused"]))
                    return
                if self.path == "/api/paper-auto-settings":
                    self.json(service.portfolio_auto.configure(request["group"], request["account"],
                                                              request["enabled"], request["risk_pct"],
                                                              request.get("capital_budget"), request.get("start_now", False),
                                                              request.get("timeframe"), request.get("ai")))
                    return
                if not re.fullmatch(r"[A-Za-z0-9-]{16,80}", request["request_id"]):
                    raise ValueError("Invalid request ID")
                if self.path == "/api/futures-order":
                    self.json(service.futures.enter(request["asset"],request["direction"],request["request_id"],
                                                    amount=float(request["amount"]),cycle=request.get("cycle")))
                elif self.path == "/api/futures-close":
                    self.json(service.futures.close(request["lot"],request["request_id"]))
                elif self.path == "/api/futures-initialize":
                    self.json(service.futures.initialize(request["initial"],request["cycle"],request["request_id"],
                                                         close_open=request.get("close_open",False)))
                elif self.path == "/api/paper-initialize":
                    self.json(service.initialize_portfolio(request["group"], request["account"], request["initial"],
                                                           request["request_id"]))
                elif self.path == "/api/paper-close":
                    self.json(service.close_position(request["group"], request["account"], request["asset"],
                                                     request["quantity"], request["request_id"]))
                else:
                    self.json(service.manual(request["group"], request["asset"], request["side"],
                                             request["amount"], request["request_id"], request.get("account")))
            except (KeyError, TypeError, ValueError) as exc:
                self.json({"error": str(exc)}, 400)

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        service.start()
        print(f"QuantLab paper-only dashboard: http://127.0.0.1:{port}", flush=True)
        try:
            server.serve_forever()
        finally:
            service.stop.set()


def main():
    parser = argparse.ArgumentParser(description="Multi-Asset Autonomous Quant Research & Paper Trading System")
    parser.add_argument("--db", default="data/quantlab.sqlite", help="Local SQLite database")
    sub = parser.add_subparsers(dest="command", required=True)
    web = sub.add_parser("serve")
    web.add_argument("--port", type=int, default=8875)
    web.add_argument("--research-only", action="store_true", help="Read-only lab alongside the running terminal")
    web.add_argument("--group-b", action="store_true", help="Enable Kraken Group B polling and paper execution")
    sub.add_parser("probe")
    sync = sub.add_parser("sync", help="Load recent Kraken closed candles")
    sync.add_argument("--group", choices=["A", "B"], default="A")
    sync.add_argument("--frame", choices=list(markets.FRAMES), action="append")
    archive = sub.add_parser("import-kraken", help="Load a Kraken OHLCVT CSV for a specific USD product")
    archive.add_argument("asset", choices=markets.ASSETS)
    archive.add_argument("frame", choices=list(markets.FRAMES))
    archive.add_argument("csv_file")
    vision = sub.add_parser("import-binance", help="Load checksum-verified Binance USDT research archive")
    vision.add_argument("asset", choices=markets.ASSETS)
    vision.add_argument("frame", choices=list(markets.FRAMES))
    vision.add_argument("month")
    seal = sub.add_parser("seal", help="Pre-register one group and a candidate matrix before evaluation")
    seal.add_argument("plan")
    for name in ("validate", "release-holdout"):
        cmd = sub.add_parser(name)
        cmd.add_argument("experiment")
    args = parser.parse_args()
    if args.command == "serve":
        serve(args.db, args.port, args.group_b, args.research_only)
        return
    if args.command == "probe":
        print(json.dumps(probes.run(), indent=2))
        return
    store = Store(args.db)
    if args.command == "sync":
        for asset in markets.GROUPS[args.group]:
            for frame in args.frame or markets.FRAMES:
                count = store.save_bars("kraken", asset, frame, markets.kraken_candles(asset, frame))
                print(f"{asset}/USD {frame}: {count} closed rows received")
    elif args.command == "import-kraken":
        print(store.save_bars("kraken", args.asset, args.frame, markets.kraken_csv(args.csv_file, args.frame)))
    elif args.command == "import-binance":
        print(store.save_bars("binance-usdt", args.asset, args.frame, markets.binance_bars(args.asset, args.frame, args.month)))
    elif args.command == "seal":
        print(research.prepare(store, json.loads(Path(args.plan).read_text())))
    else:
        print(json.dumps(research.evaluate(store, args.experiment, args.command == "release-holdout"), indent=2))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (ValueError, OSError, KeyError) as exc:
        sys.exit(str(exc))
