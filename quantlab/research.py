"""Pre-registered experiment cohorts and sealed, single-release holdouts."""
import hashlib
import itertools
import json
import math
import statistics
import time
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from . import algorithms, catalog, markets, paper

DAY = 86400
MIN_EVAL = 30
ALGORITHM_HASH = hashlib.sha256(Path(algorithms.__file__).read_bytes()).hexdigest()
ENGINE_HASH = hashlib.sha256(b"".join(
    Path(module).read_bytes() for module in (__file__, catalog.__file__, markets.__file__, paper.__file__)
)).hexdigest()


def dumps(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(dumps(value).encode()).hexdigest()


def code_hash():
    return ALGORITHM_HASH


def epoch(value):
    time_value = datetime.fromisoformat(value)
    if time_value.tzinfo is None:
        raise ValueError("Supply an ISO date/time with a UTC offset")
    return int(time_value.astimezone(timezone.utc).timestamp())


def matrix(plan):
    return itertools.product(plan["strategies"], plan["assets"], plan["frames"])


def prepare(store, raw):
    if raw.get("group") not in ("A", "B"):
        raise ValueError("Only Kraken groups A and B have research-ready OHLCV inputs")
    group = raw["group"]
    for field, allowed in (("assets", markets.GROUPS[group]), ("frames", markets.FRAMES),
                           ("strategies", catalog.CATALOG)):
        entries = raw[field]
        if not isinstance(entries, list) or not entries or len(set(entries)) != len(entries) or not set(entries) <= set(allowed):
            raise ValueError(f"Invalid {field}")
    if len(list(matrix(raw))) > 108:
        raise ValueError("Use no more than 108 cells per registered cohort")
    plugins = {key: catalog.require(key) for key in raw["strategies"]}
    bounds = [epoch(raw[key]) for key in ("warmup_start", "validation_start", "holdout_start", "end")]
    if bounds != sorted(set(bounds)) or bounds[-1] > time.time():
        raise ValueError("Split boundaries must be strictly increasing and end in the past")
    warm, valid, holdout, end = bounds
    slip = float(raw.get("historical_slippage_bps", 5))
    if not math.isfinite(slip) or not 0 <= slip <= 100:
        raise ValueError("Invalid historical slippage assumption")
    steps = [markets.FRAMES[frame] for frame in raw["frames"]]
    if any(ts % step for ts in bounds for step in steps):
        raise ValueError("Split boundaries must align to every chosen timeframe")
    snapshot = {}
    lookback = max(item.lookback for item in plugins.values())
    for asset, frame in itertools.product(raw["assets"], raw["frames"]):
        step = markets.FRAMES[frame]
        bars = store.history("kraken", asset, frame, warm, end)
        if any(b.ts != warm + index * step for index, b in enumerate(bars)) or len(bars) != (end - warm) // step:
            raise ValueError(f"Incomplete same-venue data for {asset}/{frame}; gaps are never filled synthetically")
        # Embargo the candle preceding each evaluation split, then warm up strictly inside that split.
        if (valid - warm) // step < lookback + 1 or min(holdout - valid, end - holdout) // step < lookback + MIN_EVAL + 1:
            raise ValueError(f"Too few independent evaluation bars for {asset}/{frame}")
        snapshot[f"{asset}/{frame}"] = [asdict(bar) for bar in bars]
    plan = {"group": group, "assets": raw["assets"], "frames": raw["frames"], "strategies": raw["strategies"],
            "venue": "kraken", "bounds": bounds, "lookback": lookback, "fee_bps": paper.KRAKEN_TAKER * 10_000,
            "slip_bps": slip, "code": code_hash(), "engine": ENGINE_HASH, "versions": {k: p.version for k, p in plugins.items()},
            "ranking": "validation mean within-cell net return rank, full common cell set",
            "risk_free_rate": 0, "hypothesis_count": len(list(matrix(raw)))}
    key = uuid.uuid4().hex[:12]
    with store.connection(write=True) as db:
        if db.execute("SELECT 1 FROM holdouts WHERE begins<? AND ends>?", (end, warm)).fetchone():
            raise ValueError("Plan overlaps an existing protected holdout")
        prior = [json.loads(row[0])["bounds"] for row in db.execute("SELECT plan FROM experiments")]
        if any(other[0] < end and other[2] > holdout for other in prior):
            raise ValueError("Holdout overlaps an interval already available to another validation")
        db.execute("INSERT INTO experiments VALUES (?,?,?,?,?,?,NULL,NULL)",
                   (key, "sealed", time.time(), dumps(plan), digest(snapshot), dumps(snapshot)))
        db.execute("INSERT INTO holdouts VALUES (?,?,?)", (key, holdout, end))
    return key


def daily_sharpe(curve):
    closes = {}
    for ts, value in curve:
        closes[(ts - 1) // DAY] = value
    if len(closes) < 32:   # First/last day can be partial.
        return None
    complete = list(closes.items())[1:-1]
    if any(b - a != 1 for (a, _), (b, _) in zip(complete, complete[1:])):
        return None
    values = [value for _, value in complete]
    returns = [b / a - 1 for a, b in zip(values, values[1:])]
    deviation = statistics.stdev(returns)
    return statistics.mean(returns) / deviation * math.sqrt(365) if deviation else None


def replay(bars, plugin, step, fee, slip, lookback, eval_start):
    cash, qty, peak = 10_000.0, 0.0, 10_000.0
    total_fee = total_slip = max_dd = 0.0
    orders = 0
    halt = False
    curve, regimes = [], {}
    previous = peak
    for index in range(lookback, len(bars)):
        bar = bars[index]
        if bar.ts < eval_start:
            continue
        history = tuple(bars[index - lookback:index])
        desired = catalog.target_weight(plugin, history)
        regime = algorithms.REGIME(history) if algorithms.REGIME else None
        if regime is not None and regime not in algorithms.REGIME_LABELS:
            raise ValueError("Unknown regime label")
        at_open = cash + qty * bar.open
        halt = halt or 1 - at_open / peak >= paper.MAX_DRAWDOWN
        if desired is not None:
            target = min(desired, paper.MAX_ASSET_WEIGHT)
            units = target * at_open / bar.open - qty
            if halt:
                units = min(0, units)
            # With a buy, reserve costs inside the post-fill exposure budget.
            if units > 0:
                units /= 1 + target * (slip + fee * (1 + slip))
            if abs(units * bar.open) >= paper.MIN_TICKET:
                price = bar.open * (1 + slip if units > 0 else 1 - slip)
                commission = abs(units * price) * fee
                cash -= units * price + commission
                qty += units
                total_fee += commission
                total_slip += abs(units * (price - bar.open))
                orders += 1
        equity = cash + qty * bar.close
        peak = max(peak, at_open)
        max_dd = max(max_dd, 1 - at_open / peak, 1 - equity / peak)
        peak = max(peak, equity)
        halt = halt or max_dd >= paper.MAX_DRAWDOWN
        curve.append((bar.ts + step, equity))
        label = regime or "unclassified"
        aggregate = regimes.setdefault(label, {"growth": 1.0, "bars": 0})
        aggregate["growth"] *= equity / previous
        aggregate["bars"] += 1
        previous = equity
    return {"return": previous / 10_000 - 1, "fees": total_fee, "slippage": total_slip,
            "max_drawdown": max_dd, "sharpe": daily_sharpe(curve), "fills": orders, "bars": len(curve),
            "regimes": {key: {"return": value["growth"] - 1, "bars": value["bars"]}
                        for key, value in regimes.items()}}


def evaluate(store, experiment, final):
    with store.connection(write=True) as db:
        row = db.execute("SELECT * FROM experiments WHERE id=?", (experiment,)).fetchone()
        expected = "validated" if final else "sealed"
        if row is None or row["state"] != expected:
            raise ValueError(f"Experiment must be in state {expected}")
        plan, snapshot = json.loads(row["plan"]), json.loads(row["snapshot"])
        if code_hash() != plan["code"] or ENGINE_HASH != plan["engine"] or digest(snapshot) != row["content_hash"]:
            raise ValueError("Algorithm source, replay engine or frozen dataset changed")
        plugins = {key: catalog.require(key) for key in plan["strategies"]}
        if {key: plugin.version for key, plugin in plugins.items()} != plan["versions"]:
            raise ValueError("Frozen plugin versions changed")
        if final:
            # Commit the consumption before giving any test data to plugin code.
            db.execute("UPDATE experiments SET state='holdout_consumed' WHERE id=?", (experiment,))
    warm, valid, holdout, end = plan["bounds"]
    results = []
    for strategy, asset, frame in matrix(plan):
        step = markets.FRAMES[frame]
        start, stop = (holdout, end) if final else (warm, holdout - step)
        eval_start = (holdout + (plan["lookback"] + 1) * step) if final else valid
        bars = [markets.Bar(**r) for r in snapshot[f"{asset}/{frame}"] if start <= r["ts"] < stop]
        result = replay(bars, plugins[strategy], step, plan["fee_bps"] / 10_000, plan["slip_bps"] / 10_000,
                        plan["lookback"], eval_start)
        results.append({"strategy": strategy, "asset": asset, "frame": frame, "venue": "Kraken Spot", **result})
    with store.connection(write=True) as db:
        column, status = ("final", "released") if final else ("validation", "validated")
        updated = db.execute(f"UPDATE experiments SET {column}=?,state=? WHERE id=? AND state=?",
                             (dumps(results), status, experiment, "holdout_consumed" if final else "sealed"))
        if updated.rowcount != 1:
            raise ValueError("Another process evaluated this experiment")
    return results


def ranking(rows):
    points = {}
    for _, cells in itertools.groupby(sorted(rows, key=lambda r: (r["asset"], r["frame"])),
                                       key=lambda r: (r["asset"], r["frame"])):
        ordered = sorted(cells, key=lambda r: r["return"], reverse=True)
        for index, cell in enumerate(ordered):
            first = next(i for i, other in enumerate(ordered) if other["return"] == cell["return"])
            last = len(ordered) - 1 - next(i for i, other in enumerate(reversed(ordered)) if other["return"] == cell["return"])
            points.setdefault(cell["strategy"], []).append((first + last) / 2 + 1)
    return sorted(({"strategy": key, "mean_rank": statistics.mean(ranks), "cells": len(ranks)}
                   for key, ranks in points.items()), key=lambda r: (r["mean_rank"], r["strategy"]))
