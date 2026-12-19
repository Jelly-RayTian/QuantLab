"""Screen perpetual candidates using Kraken public historical data."""
import argparse
import hashlib
import json
import math
from concurrent.futures import ThreadPoolExecutor

from . import futures_market as market, futures_paper as paper, paper as risk_limits, research
from .portfolio_auto import mean_true_range
from .store import Store

DAY = 86400
WEEK = 7*DAY
START = research.epoch("2026-10-02T00:00:00+00:00")
HOLDOUT = research.epoch("2026-10-30T00:00:00+00:00")
INITIAL, BUDGET, RISK = 10_000, 3_000, .001
MIN_EXITS, MIN_POSITIVE_WEEKS = 12, 3


def load_candles(asset, kind):
    start = START - 3*DAY
    output = []
    while start < HOLDOUT:
        count = min(720, (HOLDOUT-start)//market.STEP)
        end = start + count*market.STEP
        output.extend(market.candles(asset,end,count,kind))
        start = end
    if [bar.ts for bar in output] != list(range(START-3*DAY,HOLDOUT,market.STEP)):
        raise ValueError(f"Incomplete {asset} {kind} history; validation cannot proceed")
    return tuple(output)


def closed_bar_targets(series, key, direction):
    """Batch the finite-memory model, preserving the live decision zone at each close."""
    module = paper.strategy_module()
    plugin = module.STRATEGIES[key]
    model = plugin.target
    source = paper.signal_bars(series,direction)
    view = module._market(source,len(source))
    entries, exits = model.signals(view)
    out, last_action, is_long = [None]*len(series), -len(series), False
    for i, (enter, exit_) in enumerate(zip(entries,exits)):
        if exit_:
            last_action, is_long = i, False
            out[i] = 0.0
        elif enter:
            if i-last_action >= model.zone or not is_long:
                out[i] = module._entry_weight(view,i)
            last_action, is_long = i, True
        elif not is_long and i-last_action < model.zone:
            out[i] = 0.0
        if i+1 < plugin.lookback:
            out[i] = None
        elif i % 97 == 0 or i == len(source)-1:
            expected = plugin.target(source[i+1-plugin.lookback:i+1])
            if out[i] != expected:
                raise ValueError(f"{key} historical and live signals differ at {series[i].ts}")
    return out


def replay_week(series, marks, rates, signals, start, step_size, direction):
    first = (start-series[0].ts)//market.STEP
    last = first + WEEK//market.STEP
    cash = peak = INITIAL
    drawdown = qty = entry = stop = fees = funding = 0.0
    entries = exits = 0
    fee, slip = paper.FEE, paper.HISTORICAL_SLIPPAGE

    def close(price):
        nonlocal cash, qty, fees, exits
        price *= 1-direction*slip
        cost = qty*price*fee
        cash += direction*qty*(price-entry) - cost
        fees += cost
        qty = 0.0
        exits += 1

    for i in range(first,last):
        bar, mark, target = series[i], marks[i], signals[i-1]
        if qty and (target == 0 or direction*(mark.open-stop) <= 0):
            close(bar.open)
        elif not qty and target and drawdown < risk_limits.MAX_DRAWDOWN:
            entry = bar.open*(1+direction*slip)
            stop = bar.open-direction*2*mean_true_range(series[i-15:i])
            if stop > 0 and direction*(mark.open-stop) > 0:
                cap = min(BUDGET,cash*.35,cash*.80,cash*target,
                          min(BUDGET,cash)*RISK/paper.stop_loss_per_unit(entry,stop,direction)*bar.open)
                units = math.floor(.98*cap/bar.open/step_size)*step_size
                if units*entry >= risk_limits.MIN_TICKET:
                    qty = units
                    cost = qty*entry*fee
                    cash -= cost
                    fees += cost
                    entries += 1
        if qty:
            paid = -direction*qty*rates[bar.ts//3600*3600]*market.STEP/3600
            stop_hit = mark.low <= stop if direction > 0 else mark.high >= stop
            if stop_hit:
                # Do not credit full-bar funding when the intrabar stop time is unknown.
                paid = min(paid,0.0)
                close(min(bar.open,stop) if direction > 0 else max(bar.open,stop))
            cash += paid
            funding += paid
        if qty and i+1 == last:
            close(bar.close)
        equity = cash + direction*qty*(mark.close-entry)
        peak = max(peak,equity)
        drawdown = max(drawdown,1-equity/peak)
    return {"start":start,"entries":entries,"exits":exits,"net_return":cash/INITIAL-1,
            "drawdown":drawdown,"fees":fees,"funding":funding}


def validate(symbols, directions):
    strategies = paper.futures_strategies()
    plan = {"group":"D","venue":market.VENUE,"frame":market.FRAME,
            "signal_version":paper.SHORT_SIGNAL_VERSION,"fee":paper.FEE,"slippage":paper.HISTORICAL_SLIPPAGE,
            "symbols":symbols,"strategies":list(strategies),"initial":INITIAL,"budget":BUDGET,"risk":RISK,
            "validation_start":START,"holdout_start":HOLDOUT,"holdout_end":HOLDOUT+WEEK,
            "minimum_exits":MIN_EXITS,"minimum_positive_weeks":MIN_POSITIVE_WEEKS}
    if len(directions) == 1:
        plan["direction"] = directions[0]
    else:
        plan.update(directions=list(directions), screen="four-week-v1")
    steps = market.instruments()
    with ThreadPoolExecutor(max_workers=4) as readers:
        jobs = {asset:(readers.submit(load_candles,asset,"trade"),readers.submit(load_candles,asset,"mark"),
                       readers.submit(market.funding,asset,START,HOLDOUT-1)) for asset in symbols}
        sources = {asset:tuple(job.result() for job in group) for asset,group in jobs.items()}
    results = []
    for asset,(series,marks,rates) in sources.items():
        if set(rates) != set(range(START,HOLDOUT,3600)):
            raise ValueError(f"Incomplete {asset} hourly funding")
        for direction in directions:
            for key, plugin in strategies.items():
                targets = closed_bar_targets(series,key,direction)
                weeks = [replay_week(series,marks,rates,targets,start,steps[asset],direction)
                         for start in range(START,HOLDOUT,WEEK)]
                total = {name:sum(row[name] for row in weeks) for name in ("entries","exits","fees","funding")}
                net = math.fsum(row["net_return"] for row in weeks)/len(weeks)
                drawdown = max(row["drawdown"] for row in weeks)
                positive = sum(row["net_return"] > 0 for row in weeks)
                passed = total["exits"] >= MIN_EXITS and positive >= MIN_POSITIVE_WEEKS and net > 0 and drawdown < risk_limits.MAX_DRAWDOWN
                result = {"asset":asset,"strategy":key,"version":plugin.version,**total,"net_return":net,
                          "drawdown":drawdown,"positive_weeks":positive,"weeks":weeks,"passed":passed}
                if len(directions) > 1:
                    result["direction"] = direction
                results.append(result)
    return {"plan":plan,"code":research.code_hash(),"results":results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="Record results in a local research ledger")
    parser.add_argument("--expansion", action="store_true", help="Screen both sides of the six additional contracts")
    args = parser.parse_args()
    result = validate(market.EXPANSION_SYMBOLS,(1,-1)) if args.expansion else validate(market.ORIGINAL_SYMBOLS,(-1,))
    raw = json.dumps(result,sort_keys=True,separators=(",",":"),allow_nan=False)
    key = hashlib.sha256(raw.encode()).hexdigest()[:12]
    if args.db:
        with Store(args.db).connection(write=True) as db:
            db.execute("INSERT OR IGNORE INTO futures_studies VALUES (?,?,strftime('%s','now'),?)",(key,result["code"],raw))
    print(json.dumps({"id":key,**result},indent=2))


if __name__ == "__main__":
    main()
