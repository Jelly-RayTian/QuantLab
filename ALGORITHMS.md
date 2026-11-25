# 算法接入

算法入口是 `quantlab/algorithms.py`。其中的 `STRATEGIES` 和 `REGIME` 留空，可以直接交给负责研究的模型。实时循环只调用本地确定性函数。

## 策略接口

- `Strategy(version, lookback, target)` 接收版本字符串、2–720 根的窗口长度和目标权重函数。输入为不可变的、按时间递增的已收盘 `Bar` 元组。字段为 UTC 开盘秒、open、high、low、close、volume。返回 `0.0 .. 1.0` 表示组合目标仓位权重，`0` 表示降至空仓，`None` 表示本次维持。账户执行层统一限制敞口、回撤、库存、现金和盘口新鲜度。
- 在 `STRATEGIES` 注册 `momentum`、`mean_reversion`、`trend_following`、`volume_breakout`、`volatility_breakout` 中已经审计的实现。修改后重启服务。版本或算法文件指纹变更会创建独立候选账户。保持所有可执行逻辑在算法文件内，以便现有源码指纹覆盖它。算法应是纯函数，不访问网络、本机状态、时钟、随机源或其他样本。
- `REGIME(window)` 可返回 `uptrend`、`downtrend`、`range`、`high_volatility`、`low_volatility`，或 `None`。状态按收益发生前可见的数据判定，归因收益为同标签区间复合值。标签之间存在重叠的研究定义时，由算法预先规定优先级。
- Statistical Arbitrage 需要对齐的多资产输入、做空或库存约束和联合成交模型。Order Flow Imbalance 需要带序列号的事件级盘口和逐笔成交。Cross-Exchange Arbitrage 需要同步盘口、每场所预分配库存和可实现的成本。Machine Learning Prediction 需要时序训练、样本清洗及冻结模型注册。目录保留四者的能力门槛，当前回放无法执行它们。资金费率、衍生品和杠杆也不在运行路径内。

## 登记与验证

先同步对应周期并确定窗口，再创建如下 JSON。时间示例使用 UTC，必须对每个所选周期对齐。每个评估窗都需要足够的连续 K 线。日频与分钟级建议分别登记，因为数据深度不同。

```json
{
  "group": "A",
  "assets": ["BTC", "ETH", "SOL"],
  "frames": ["1h", "4h"],
  "strategies": ["momentum", "mean_reversion"],
  "warmup_start": "2026-10-29T00:00:00+00:00",
  "validation_start": "2026-11-05T00:00:00+00:00",
  "holdout_start": "2026-11-15T00:00:00+00:00",
  "end": "2026-11-24T00:00:00+00:00",
  "historical_slippage_bps": 5
}
```

```sh
python3 -m quantlab seal /path/to/experiment.json
python3 -m quantlab validate EXPERIMENT_ID
python3 -m quantlab release-holdout EXPERIMENT_ID
```

冻结后，正常命令无法修改源码或替换快照。一根边界 K 线被隔离，最终测试从测试窗内独立预热，候选在同一单元使用相等起始资金。测试执行在调用算法之前先把窗口标记为已消耗。记录验证指标、候选单元数量、完整样本和指纹。汇总排行只比较同一登记的同一组实验单元。

当前排行是描述性统计。正式筛选策略时，应在锁定候选之前登记假设家族、试验次数、序列相关性下的推断方法以及多重比较校正，再用独立前向样本确认。当前版本没有提供显著性检验、自动超参数搜索或 ML 拟合。主流币结果只适用于目前登记的币种，不能推及已下架或历史全市场。DEX 上市时间和首次观测时间分别保存，历史回放须使用当时可观测的完整候选及退市记录。现有 DEX 发现源是样本，无法支持全市场推断。

保护区间约束生效于同一个 SQLite 实验目录及正常入口。研究者和载入的本地 Python 对本机文件具有访问权限，当前不是操作系统级数据沙箱；需要盲测时由独立持有人管理最终数据，不把该数据提供给研究模型。
