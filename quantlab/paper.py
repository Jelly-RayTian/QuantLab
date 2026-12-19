"""Long-only local ledger, book walking and portfolio limits."""
import math
import time

KRAKEN_TAKER = 0.008   # Fixed conservative Kraken Pro Tier 1, effective in the source report.
MAX_ASSET_WEIGHT = 0.35
MAX_GROSS_WEIGHT = 0.80
MAX_CORRELATED_WEIGHT = 0.60
CORRELATION_THRESHOLD = 0.80
MAX_DRAWDOWN = 0.15
BOOK_MAX_AGE = 12
MIN_TICKET = 10
MAX_SPREAD = 0.01


def fresh(book, now):
    if book is None or book.venue != "kraken" or book.source != "kraken_ws_v2":
        return False
    return (book.event_at is not None and book.received_mono is not None
            and -2 <= now - book.event_at <= BOOK_MAX_AGE
            and 0 <= time.monotonic() - book.received_mono <= BOOK_MAX_AGE)


def account_positions(db, account):
    return {row["asset"]: row for row in db.execute("SELECT * FROM positions WHERE account=?", (account,))}


def mark(cash, positions, books, now):
    if any(not fresh(books.get(asset), now) for asset in positions):
        return None
    return cash + sum(p["qty"] * books[asset].mid for asset, p in positions.items())


def update_equity(db, account, equity, now):
    if equity is None:
        return
    row = db.execute("SELECT peak,max_dd FROM accounts WHERE id=?", (account,)).fetchone()
    peak = max(row["peak"], equity)
    drawdown = max(row["max_dd"], 1 - equity / peak)
    db.execute("UPDATE accounts SET peak=?,max_dd=?,halt=max(halt,?) WHERE id=?",
               (peak, drawdown, int(drawdown >= MAX_DRAWDOWN), account))
    db.execute("""
        INSERT INTO equity VALUES (?,?,?) ON CONFLICT(account,ts) DO UPDATE SET value=excluded.value
        """, (account, int(now) // 15 * 15, equity))


def _buy_limits(asset, positions, book_map, equity, cash, correlations):
    book = book_map[asset]
    held = positions.get(asset)
    own = (held["qty"] if held else 0.0) * book.mid
    related = (correlations or {}).get("values", {})
    cluster = own + sum(
        position["qty"] * book_map[other].mid
        for other, position in positions.items()
        if other != asset and (related.get(f"{asset}/{other}") or 0) >= CORRELATION_THRESHOLD
    )
    return (
        ("asset", MAX_ASSET_WEIGHT, own),
        ("gross", MAX_GROSS_WEIGHT, equity - cash),
        ("correlated", MAX_CORRELATED_WEIGHT, cluster),
    )


def buy_capacity(account, positions, asset, books, now, correlations):
    """Cent-denominated notional the current visible asks and ledger can support."""
    book = books.get(asset)
    if not fresh(book, now):
        return {"maximum": None, "reason": "book"}
    if (book.asks[0][0] - book.bids[0][0]) / book.mid > MAX_SPREAD:
        return {"maximum": None, "reason": "spread"}
    cash = account["cash"]
    equity = mark(cash, positions, books, now)
    if equity is None:
        return {"maximum": None, "reason": "valuation"}
    if account["halt"] or 1 - equity / account["peak"] >= MAX_DRAWDOWN:
        return {"maximum": 0, "reason": "drawdown"}

    constraints = _buy_limits(asset, positions, books, equity, cash, correlations)
    qty = 0.0
    notional = 0.0
    reason = "depth"
    for price, depth in book.asks:
        unit_cost = price * (1 + KRAKEN_TAKER)
        equity_after = equity + qty * book.mid - notional * (1 + KRAKEN_TAKER)
        choices = [(depth, "depth"), ((cash - notional * (1 + KRAKEN_TAKER)) / unit_cost, "cash")]
        for name, limit, existing in constraints:
            additional = (limit * equity_after - existing - qty * book.mid)
            per_unit = book.mid + limit * (unit_cost - book.mid)
            choices.append((additional / per_unit, name))
        size, reason = min(choices, key=lambda item: item[0])
        size = max(0.0, size)
        qty += size
        notional += size * price
        if reason != "depth":
            break
    maximum = math.floor(notional * 100) / 100
    return {"maximum": maximum, "reason": reason}


def order(db, account, universe, asset, side, amount, book_map, request_id,
          seen_at=None, correlations=None, close_qty=None):
    """Simulate a USD-notional buy or sell against one observed L2 snapshot."""
    now = time.time()
    amount = float(amount)
    if asset not in universe or side not in ("buy", "sell"):
        raise ValueError("Invalid market, side or USD amount")
    if close_qty is None:
        if not math.isfinite(amount) or amount < MIN_TICKET:
            raise ValueError("Invalid market, side or USD amount")
    elif side != "sell" or not math.isfinite(close_qty) or close_qty <= 0:
        raise ValueError("Invalid position size")
    prior = db.execute("SELECT * FROM fills WHERE id=?", (request_id,)).fetchone()
    if prior:
        expected = (account, asset, side)
        prior_size_matches = prior["amount"] == amount if close_qty is None else prior["qty"] == close_qty
        if (prior["account"], prior["asset"], prior["side"]) != expected or not prior_size_matches:
            raise ValueError("Order ID is already bound to a different request")
        return dict(prior)

    started = time.monotonic()
    row = db.execute("SELECT * FROM accounts WHERE id=?", (account,)).fetchone()
    positions = account_positions(db, account)
    book = book_map.get(asset)
    if not fresh(book, now) or book.asset != asset or (seen_at is not None and book.event_at < seen_at):
        raise ValueError("No fresh, eligible Kraken order book")
    if (book.asks[0][0] - book.bids[0][0]) / book.mid > MAX_SPREAD:
        raise ValueError("Spread exceeds 1%")
    held = positions.get(asset)
    old_qty, old_basis = (held["qty"], held["basis"]) if held else (0.0, 0.0)
    if close_qty is not None and close_qty != old_qty:
        raise ValueError("The position changed; reopen the confirmation to review it")
    equity = mark(row["cash"], positions, book_map, now)
    qty = 0.0
    cost = 0.0
    remaining_dollars = math.inf if close_qty is not None else amount
    remaining_units = old_qty
    levels = book.asks if side == "buy" else book.bids
    for price, depth in levels:
        units = min(remaining_dollars / price, depth)
        if side == "sell":
            units = min(units, remaining_units)
            remaining_units -= units
        qty += units
        cost += units * price
        remaining_dollars -= units * price
        if remaining_dollars <= 1e-7 or (side == "sell" and remaining_units <= 1e-12):
            break
    if qty <= 0 or (remaining_dollars > 1e-7 and (side == "buy" or remaining_units > 1e-12)):
        raise ValueError("Insufficient position or visible order book depth")
    if close_qty is not None:
        # A complete close records the actual USD notional and canonical holding quantity.
        qty, amount = old_qty, cost
    fee = cost * KRAKEN_TAKER
    slip = (cost - qty * book.mid) * (1 if side == "buy" else -1)
    realized = 0.0
    if side == "buy":
        if equity is None:
            raise ValueError("A held asset does not have a fresh valuation")
        if row["halt"] or 1 - equity / row["peak"] >= MAX_DRAWDOWN:
            raise ValueError("New exposure paused by the maximum drawdown limit")
        if cost + fee > row["cash"]:
            raise ValueError("Insufficient paper cash")
        post_equity = equity - slip - fee
        for name, limit, existing in _buy_limits(asset, positions, book_map, equity, row["cash"], correlations):
            if existing + qty * book.mid > post_equity * limit:
                raise ValueError(f"Order breaches the {name} exposure limit")
        cash = row["cash"] - cost - fee
        new_qty, new_basis = old_qty + qty, old_basis + cost + fee
    else:
        released = old_basis * qty / old_qty
        realized = cost - fee - released
        cash = row["cash"] + cost - fee
        new_qty, new_basis = old_qty - qty, old_basis - released
    db.execute("UPDATE accounts SET cash=? WHERE id=?", (cash, account))
    if new_qty > 1e-12:
        db.execute("INSERT OR REPLACE INTO positions VALUES (?,?,?,?)", (account, asset, new_qty, new_basis))
    else:
        db.execute("DELETE FROM positions WHERE account=? AND asset=?", (account, asset))
    db.execute("""
        INSERT INTO fills (id,account,asset,side,qty,price,mid,fee,slip,realized,at,feed_ms,execution_ms,amount,
         quote_source,quote_event_at,quote_received_at,quote_bid,quote_ask)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (request_id, account, asset, side, qty, cost / qty, book.mid, fee, slip, realized,
              now, book.latency_ms, (time.monotonic() - started) * 1000, amount,
              book.source, book.event_at, book.seen, book.bids[0][0], book.asks[0][0]))
    update_equity(db, account, mark(cash, account_positions(db, account), book_map, now), now)
    return dict(db.execute("SELECT * FROM fills WHERE id=?", (request_id,)).fetchone())
