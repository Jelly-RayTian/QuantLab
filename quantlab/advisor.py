"""Hourly local ridge model for the opt-in paper portfolio."""
import math
import statistics
from functools import lru_cache

from . import paper
from .lab import ridge

KEY = "ridge_6h"
LENGTH = 384
HORIZON = 6
STEP = 3600


def signal(db, bars, end):
    window = bars[-LENGTH:]
    if (len(window) != LENGTH or window[-1].ts + STEP != end or
            any(b.ts-a.ts != STEP for a,b in zip(window,window[1:]))):
        return {"reason": "需要连续 384 根已收盘小时线"}
    if db.execute("SELECT 1 FROM holdouts WHERE begins<? AND ends>?", (end,window[0].ts)).fetchone():
        return {"reason": "覆盖保留测试期，暂不评估"}
    return dict(estimate(tuple((b.close,b.volume) for b in window)))


@lru_cache(maxsize=48)
def estimate(samples):
    prices, volumes = zip(*samples)
    if any(not math.isfinite(p) or p<=0 for p in prices) or any(
            not math.isfinite(v) or v<0 for v in volumes):
        return {"reason": "行情无效"}
    returns = [b/a-1 for a,b in zip(prices,prices[1:])]
    def features(i):
        vol = max(.001,statistics.pstdev(returns[i-24:i]))
        base = statistics.mean(volumes[i-24:i])
        x = [(prices[i]/prices[i-n]-1)/(vol*math.sqrt(n)) for n in (1,6,24)]
        return [1., *x, min(4,volumes[i]/max(base,1e-9))-1, vol*100]
    xs = {i:features(i) for i in range(24,len(prices))}
    labels = {i:prices[i+HORIZON]/prices[i]-1 for i in range(24,len(prices)-HORIZON)}
    def fit(indices):
        return ridge([xs[i] for i in indices],[labels[i] for i in indices])
    def predict(weights,i):
        return sum(a*b for a,b in zip(weights,xs[i]))
    # Freeze the validation model before the first validation feature.
    split = len(prices)-1-120
    frozen = fit(range(24,split-HORIZON))
    checks = range(split,len(prices)-HORIZON,HORIZON)
    error = statistics.mean(abs(predict(frozen,i)-labels[i]) for i in checks)
    naive = statistics.mean(abs(labels[i]) for i in checks)
    forecast = predict(fit(labels),len(prices)-1)
    threshold = (1+paper.KRAKEN_TAKER)/(1-paper.KRAKEN_TAKER)-1 + .001 + error
    if not all(math.isfinite(v) for v in (forecast,threshold,error,naive)):
        return {"reason": "模型输出无效"}
    if forecast <= 0:
        target, reason = 0., "预测非正，空仓观望或退出模型持仓"
    elif error >= naive:
        target, reason = None, "近期误差未优于零收益基准，不新开仓"
    elif forecast <= threshold:
        target, reason = None, "预期涨幅未覆盖双边费用、滑点缓冲与误差"
    else:
        target, reason = .15, "通过模型筛选，仍需通过盘口和账户风控"
    return dict(target=target, forecast=forecast, threshold=threshold, mae=error,
                baseline=naive, reason=reason, change24=prices[-1]/prices[-25]-1,
                volume24=sum(volumes[-24:]), volatility=statistics.pstdev(returns[-24:]))
