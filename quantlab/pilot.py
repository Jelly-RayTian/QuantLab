"""Export the exploratory study from a frozen hourly window and a local L2 tape."""
import argparse
import csv
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from . import lab, fast


def save(folder, name, records):
    with (folder/name).open("w", encoding="utf-8-sig", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)


def study(database, tape, folder, end):
    folder.mkdir(parents=True, exist_ok=True)
    stats, inputs, ticks = [], [], []
    with closing(sqlite3.connect(database.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        for asset in ("BTC","ETH","SOL"):
            peer = "ETH" if asset == "BTC" else "BTC"
            rows = db.execute("""SELECT a.ts,a.o,a.h,a.l,a.c,a.v,b.ts,b.o,b.h,b.l,b.c,b.v
                FROM bars a JOIN bars b USING(venue,frame,ts)
                WHERE a.venue='kraken' AND a.frame='1h' AND a.asset=? AND b.asset=?
                AND a.ts BETWEEN ? AND ? ORDER BY a.ts""",(asset,peer,end-719*3600,end)).fetchall()
            if len(rows)!=720 or any(b[0]-a[0]!=3600 for a,b in zip(rows,rows[1:])):
                raise ValueError("Expected 720 consecutive hourly candles")
            inputs.extend(dict(asset=asset,ts=r[0],open=r[1],high=r[2],low=r[3],close=r[4],volume=r[5]) for r in rows)
            for interval in (1,24):
                experiment = lab.simulate(rows,interval=interval)
                start = experiment["start"]
                for r in experiment["results"]:
                    stats.append(dict(asset=asset,interval=interval,first=rows[start][0],last=end,
                                      hold=rows[-1][1]/rows[start][1]-1,
                                      **{k:r[k] for k in ("key","name","net","dd","fees","slips","trades","eligible")}))
    save(folder,"hourly.csv",stats)
    save(folder,"candles.csv",inputs)
    for asset,summary in fast.replay(tape).items():
        ticks.extend(dict(asset=asset,events=summary["events"],**r) for r in summary["results"])
    save(folder,"fast.csv",ticks)
    with closing(sqlite3.connect(tape.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        first,last,n = db.execute("SELECT min(received_ns),max(received_ns),count(*) FROM frames").fetchone()
    meta = dict(start_ns=first,end_ns=last,frames=n,sha256=hashlib.sha256(tape.read_bytes()).hexdigest())
    (folder/"sample.json").write_text(json.dumps(meta, indent=2),encoding="utf8")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    for name in ("database","tape","folder"):
        parser.add_argument(name,type=Path)
    parser.add_argument("--end",type=int,required=True)
    args=parser.parse_args()
    study(args.database,args.tape,args.folder,args.end)
