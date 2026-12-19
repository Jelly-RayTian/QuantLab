"""Read-only, rolling hourly experiments. No orders or account access."""
import math
import random
import statistics as st
import time

from . import paper

TRAIN, TEST = 168, 48
STRATEGIES = {
    "pair": ("配对价差", "两资产对数价差偏离均值 1 个标准差时反向配对"),
    "factor": ("多因子", "趋势、短期动量、相对成交量按 7:2:1 加权"),
    "ridge": ("岭回归", "滚动拟合下一小时开盘到开盘收益，预测为正时持有"),
    "sma": ("均线趋势", "6 小时均价高于 24 小时均价"),
    "momentum": ("动量延续", "过去 12 小时涨幅超过 1%"),
    "breakout": ("通道突破", "收盘高于此前 20 根最高价"),
    "rsi": ("RSI 反转", "14 期简单 RSI 低于 30"),
    "band": ("布林回归", "收盘低于 20 期均值减 2 倍标准差"),
    "volume": ("放量上涨", "成交量超过此前 20 期均量 1.5 倍且收阳"),
    "vwap": ("量价趋势", "收盘高于 24 期成交量加权典型价格"),
    "relative": ("相对强度", "24 小时涨幅为正且超过配对资产"),
    "quiet": ("低波趋势", "近 6 小时波动低于全天且 24 小时上涨"),
}


def signals(hist):
    close = [r[4] for r in hist]
    last = close[-1]
    changes = [b-a for a,b in zip(close,close[1:])][-14:]
    movement = sum(map(abs, changes))
    rsi = sum(max(0,x) for x in changes)/movement if movement else .5
    ret = [b/a-1 for a,b in zip(close,close[1:])]
    typical = sum(sum(r[2:5])*r[5]/3 for r in hist[-24:])
    volume = sum(r[5] for r in hist[-24:])
    return {
        "sma": st.mean(close[-6:]) > st.mean(close[-24:]),
        "momentum": last/close[-13] > 1.01,
        "breakout": last > max(r[2] for r in hist[-21:-1]),
        "rsi": rsi < .30,
        "band": last < st.mean(close[-20:])-2*st.pstdev(close[-20:]),
        "volume": hist[-1][5] > 1.5*st.mean(r[5] for r in hist[-21:-1]) and last > hist[-1][1],
        "vwap": last*volume > typical,
        "relative": last/close[0] > max(1.,hist[-1][10]/hist[0][10]),
        "quiet": st.pstdev(ret[-6:]) < st.pstdev(ret) and last > close[0],
    }


def drawdown(curve):
    peak = curve[0]
    worst = 0
    for x in curve:
        peak = max(peak, x)
        worst = max(worst, 1 - x / peak)
    return worst


def metrics(returns):
    curve = [1.]
    for r in returns:
        curve.append(curve[-1] * (1 + r))
    mean = st.mean(returns)
    vol = st.pstdev(returns)
    downside = math.sqrt(st.mean(min(r, 0)**2 for r in returns))
    rng = random.Random(42)
    losses = []
    for _ in range(300):
        path = [1.]
        while len(path) <= len(returns):
            j = rng.randrange(len(returns) - 5)
            for r in returns[j:j+6]:
                if len(path) <= len(returns):
                    path.append(path[-1] * (1 + r))
        losses.append(drawdown(path))
    return dict(curve=curve, net=curve[-1]-1, dd=drawdown(curve),
                sharpe=mean / vol * math.sqrt(8760) if vol else None,
                sortino=mean / downside * math.sqrt(8760) if downside else None,
                stress=sorted(losses)[284])


def ridge(xs, ys):
    # Solve (X'X + I)b = X'y by elimination on a positive definite matrix.
    cols = list(zip(*xs))
    def dot(x, y):
        return sum(a*b for a, b in zip(x, y))
    matrix = [[dot(x, z) + (i == j) for j, z in enumerate(cols)] + [dot(x, ys)]
              for i, x in enumerate(cols)]
    for i, row in enumerate(matrix):
        matrix[i] = [v / row[i] for v in row]
        for j, other in enumerate(matrix):
            if j != i:
                matrix[j] = [a - other[i]*b for a, b in zip(other, matrix[i])]
    return [row[-1] for row in matrix]


def features(rows, i):
    # Only completed candles before the execution window.
    hist = rows[i-25:i]
    prices = [r[4] for r in hist]
    spread = [math.log(r[4]/r[10]) for r in hist]
    z = (spread[-1]-st.mean(spread)) / max(st.pstdev(spread), 1e-8)
    changes = [b/a-1 for a, b in zip(prices, prices[1:])]
    vol = max(st.pstdev(changes), .001)
    trend = (prices[-1]/prices[0]-1)/(vol*math.sqrt(24))
    volume = min(3, hist[-1][5]/max(st.mean(r[5] for r in hist), 1e-9))
    return (trend, changes[-1]/vol, volume-1, -z), min(.35, .002/vol)


def simulate(rows, delay=0, impact=10, interval=1, strategies=None):
    selected = list(STRATEGIES) if strategies is None else list(dict.fromkeys(strategies))
    if not selected or any(key not in STRATEGIES for key in selected):
        raise ValueError("请至少选择一个有效策略")
    # One extra hour of lag per delay unit. Labels end before each fit.
    first = 25 + delay
    start = first + TRAIN + 1
    if len(rows) < start + 2*TEST + 1:
        raise ValueError(f"至少需要 {start+2*TEST+1} 根连续且同步的小时线，当前 {len(rows)} 根")
    feats = [None]*first + [features(rows, i-delay) for i in range(first, len(rows))]
    labels = [b[1]/a[1]-1 for a, b in zip(rows, rows[1:])]
    rules = [None]*first + [signals(rows[i-delay-25:i-delay]) for i in range(first,len(rows))]
    results = []
    for model in selected:
        name, description = STRATEGIES[model]
        returns, folds, train_scores = [], [], []
        weights = [0., 0.]
        fees = slips = 0.
        balance = 1.
        trades = 0
        for k in range(start, len(rows)-1, TEST):
            train = range(k-TRAIN-1, k-1)
            if model == "ridge":
                coef = ridge([feats[i][0] for i in train], [labels[i] for i in train])

            def target(i):
                x, cap = feats[i]
                if model in rules[i]:
                    return [cap if rules[i][model] else 0., 0.]
                if model == "pair":
                    side = math.copysign(cap, x[3]) if abs(x[3]) >= 1 else 0.
                    return [side, -side]
                score = (.7*x[0] + .2*x[1] + .1*x[2] if model == "factor"
                         else sum(a*b for a, b in zip(coef, x)))
                return [cap if score > 0 else 0., 0.]

            def step(i, old, origin, last=False):
                new = target(i) if (i-origin) % interval == 0 else old
                fee = slip = gross = 0.
                moved = []
                for j, w in enumerate(new):
                    col = 1+6*j
                    change = rows[i+1][col]/rows[i][col]-1
                    gross += w*change
                    moved.append(w*(1+change))
                    liquidity = rows[i-1][col+4]*rows[i-1][col+3]
                    for size in (abs(w-old[j]), abs(moved[-1]) if last else 0):
                        fee += size * paper.KRAKEN_TAKER
                        if size:
                            slip += size * (2 + impact*math.sqrt(size*10000/max(1, liquidity)))/10000
                net = gross-fee-slip
                if net <= -1:
                    raise ValueError("模拟账户净值耗尽")
                return net, [v/(1+net) for v in moved], fee, slip

            old = [0., 0.]
            trial = []
            for i in train:
                r, old, _, _ = step(i, old, train.start, i == train.stop-1)
                trial.append(r)
            train_scores.append(st.mean(trial))
            block = []
            for i in range(k, min(k+TEST, len(rows)-1)):
                r, weights, f, s = step(i, weights, start, i == len(rows)-2)
                block.append(r)
                fees += balance*f
                slips += balance*s
                balance *= 1+r
                trades += int(f > 0)
            returns.extend(block)
            folds.append(math.prod(1+r for r in block)-1)
        stats = metrics(returns)
        gap = st.mean(train_scores)-st.mean(returns)
        warning = st.mean(train_scores)>0 >= st.mean(returns) or sum(x>0 for x in folds)*2 <= len(folds)
        eligible = not warning and stats["net"]>0 and stats["dd"]<paper.MAX_DRAWDOWN and trades>=5
        results.append(dict(key=model, name=name, description=description, folds=folds, gap=gap, warning=warning, eligible=eligible,
                            fees=fees, slips=slips, trades=trades, **stats))
    results.sort(key=lambda r:(r["eligible"], r["net"]-r["dd"]), reverse=True)
    return dict(bars=[r[:6] for r in rows], start=start, results=results)


def report(store, params):
    asset = params.get("asset", ["BTC"])[0]
    delay = int(params.get("delay", ["0"])[0])
    impact = int(params.get("impact", ["10"])[0])
    interval = int(params.get("interval", ["1"])[0])
    if interval not in (1, 4, 12, 24):
        raise ValueError("调仓间隔无效")
    if asset not in ("BTC", "ETH", "SOL") or delay not in (0,1,2) or not 0 <= impact <= 500:
        raise ValueError("参数超出范围")
    peer = "ETH" if asset == "BTC" else "BTC"
    with store.connection() as db:
        rows = db.execute("""SELECT a.ts,a.o,a.h,a.l,a.c,a.v,b.ts,b.o,b.h,b.l,b.c,b.v
            FROM bars a JOIN bars b USING(venue,frame,ts)
            WHERE a.venue='kraken' AND a.frame='1h' AND a.asset=? AND b.asset=? AND a.ts<=?
            ORDER BY a.ts DESC LIMIT 1440""", (asset, peer, time.time()-3600)).fetchall()
    data = []
    for row in rows:
        if data and data[-1][0]-row[0] != 3600:
            break
        if any(not math.isfinite(v) or v<=0 for v in tuple(row)[1:5]+tuple(row)[7:11]):
            raise ValueError("价格数据无效")
        data.append(tuple(row))
    return dict(asset=asset, peer=peer, **simulate(data[::-1], delay, impact, interval, params.get("strategy")))
