"""Attribute each entry's P&L using the ledger's proportional average-cost exits."""
from dataclasses import asdict, dataclass


@dataclass
class Entry:
    asset: str
    at: float
    qty: float
    price: float
    cost: float
    remaining_qty: float
    remaining_cost: float
    origin: str
    strategy: str = None
    timeframe: str = None
    realized: float = 0.0
    last_exit: float = None


def origin(fill_id):
    return "auto" if fill_id.startswith(("auto/", "auto-stop/", "auto-signal/")) else "manual"


def entries(fills, marks, as_of, automated_entries=None):
    all_entries = []
    live = {}
    automated_entries = automated_entries or {}
    for fill in fills:
        asset, qty = fill["asset"], fill["qty"]
        active = live.setdefault(asset, [])
        if fill["side"] == "buy":
            cost = qty * fill["price"] + fill["fee"]
            source = origin(fill["id"])
            strategy, frame = (automated_entries.get(fill["id"], ("momentum", "1h"))
                               if source == "auto" else (None, None))
            entry = Entry(asset, fill["at"], qty, fill["price"], cost, qty, cost, source, strategy, frame)
            all_entries.append(entry)
            active.append(entry)
            continue
        outstanding = sum(entry.remaining_qty for entry in active)
        if not outstanding:
            continue
        proportion = min(1, qty / outstanding)
        proceeds = qty * fill["price"] - fill["fee"]
        closed = outstanding - qty <= 1e-12
        for entry in active:
            released = entry.remaining_cost if closed else entry.remaining_cost * proportion
            entry.realized += proceeds * entry.remaining_qty / outstanding - released
            entry.remaining_qty = 0.0 if closed else entry.remaining_qty * (1 - proportion)
            entry.remaining_cost -= released
            entry.last_exit = fill["at"]
        if closed:
            active.clear()

    rows = []
    for entry in reversed(all_entries):
        mark = marks.get(entry.asset)
        unrealized = (0.0 if not entry.remaining_qty else
                      entry.remaining_qty * mark - entry.remaining_cost if mark is not None else None)
        end = as_of if entry.remaining_qty else entry.last_exit
        rows.append({
            **asdict(entry), "duration": max(0, (end or entry.at) - entry.at),
            "unrealized": unrealized, "net": entry.realized + unrealized if unrealized is not None else None,
            "status": ("partial" if entry.last_exit else "open") if entry.remaining_qty else "closed",
        })
    return rows
