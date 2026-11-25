import argparse
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import markets, probes, research
from .service import Service
from .store import Store

STATIC = Path(__file__).parent / "static"
FILES = {"/": ("index.html", "text/html"), "/style.css": ("style.css", "text/css"),
         "/app.js": ("app.js", "application/javascript")}


def serve(path, port, group_b):
    try:
        import websocket  # Required only by the dashboard service.
    except ImportError as exc:
        raise ValueError("Install the live feed dependency with: python3 -m pip install -r requirements.txt") from exc
    service = Service(path, group_b)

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
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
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
            if url.path in FILES:
                name, mime = FILES[url.path]
                self.respond((STATIC / name).read_bytes(), mime)
            elif url.path in ("/api/state", "/api/quotes", "/api/market-series"):
                query = parse_qs(url.query)
                group = query.get("group", ["A"])[0]
                if group not in markets.GROUPS:
                    self.json({"error": "Unknown group"}, 400)
                    return
                if url.path == "/api/quotes":
                    self.quote_events(group)
                elif url.path == "/api/market-series":
                    try:
                        self.json(service.market_series(group, query.get("asset", [""])[0]))
                    except ValueError as exc:
                        self.json({"error": str(exc)}, 400)
                else:
                    self.json(service.state(group))
            else:
                self.json({"error": "Unknown path"}, 404)

        def do_POST(self):
            if not self.local():
                return
            if self.path != "/api/paper-order":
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
                if not re.fullmatch(r"[A-Za-z0-9-]{16,80}", request["request_id"]):
                    raise ValueError("Invalid request ID")
                self.json(service.manual(request["group"], request["asset"], request["side"],
                                         request["amount"], request["request_id"]))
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
        serve(args.db, args.port, args.group_b)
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
