# QuantLab

Multi-Asset Autonomous Quant Research & Paper Trading System

QuantLab 是本机运行的多资产研究终端。行情来自公开市场接口。撮合、余额、仓位和成交都写入本机 SQLite。现货与线性永续合约使用独立账本。启动无需安装交易所 SDK、输入密钥、连接钱包或支付费用。

## 启动

在本目录运行以下命令，再打开 [本地仪表板](http://127.0.0.1:8875)。macOS 也可以双击 `启动 QuantLab.command`。需要 Python 3.9 或更高版本。macOS 启动脚本首次运行会在项目内创建虚拟环境并安装公开行情连接依赖。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m quantlab serve
```

| 组 | 独立组合资金 | 当前可用功能 |
| --- | ---: | --- |
| A · BTC、ETH、SOL | $10,000 | Kraken USD WebSocket 盘口、历史 K 线、模拟交易、多资产组合 |
| B · XRP、DOGE、PEPE、AVAX、LINK、SUI | $10,000 | 同一 Kraken 模拟链路，启动时加 `--group-b` 启用 |
| C · Solana DEX | $10,000 | 动态发现新池，采集同池 5 分钟收盘行情，核对公开双向报价。策略验证和成交成本模型待完成 |
| D · Kraken 永续 | $10,000 | 九个合约。5 分钟后台自动评估，首批自动候选为 PEPE 做多和 LINK 做空。起始资金可自定义，上一轮已结清账本保留在历史记录中 |

所有策略账户由组、策略、版本、源码指纹、币种和周期区分，每个以 $10,000 独立起步。组合账户独立记录手动委托和自动模拟。研究回放使用独立临时账本。仪表板分别显示账本净值、敞口、已实现与未实现损益、同窗小时收益相关性，以及策略研究和模拟账户结果。策略注册表已接入动量、均值回归、趋势跟踪、量能突破和波动率突破五个现货策略及市场状态识别（见 [ALGORITHMS.md](ALGORITHMS.md)）。

在「组合自动模拟」中可设置全组自动交易预算、每笔风险比例及入场评估周期。5 分钟、15 分钟短周期按组开放已通过筛选的组合。每根 K 线收盘后，系统用同组、同市场、同周期的验证集结果给各币种的候选策略排序，并从当前发出买入信号的候选中选择。多个机会分配预算时会考虑策略目标、可用现金、最大仓位、相关性、止损预算和真实 Kraken 盘口深度。买入费用计入占用，卖出后释放额度。持仓沿用开仓策略及其周期，逐笔记录显示开仓策略、周期及盈亏。每笔风险比例以预算和当前组合净值中较小的一项为基准。

## 盘口时间口径

- A、B 组订阅 Kraken Spot [WebSocket v2 L2 盘口](https://docs.kraken.com/exchange/api-reference/spot-websocket-v2/book)，保留每侧十档。快照和增量按到达顺序处理，每条消息以十进制定点数做 [CRC32 校验](https://docs.kraken.com/exchange/guides/websockets/book-checksum-v2)。校验或连接异常使现有盘口失效，重新订阅并等待校验通过的快照。
- 浏览器每约 250 ms 收到一次当前已校验盘口。买一和卖一是报价，中间价是两者的算术平均。主图使用已收盘的 1 分钟历史 K 线，小图使用页面收到的近端盘口中间价。每笔模拟委托使用后端当时已通过校验的盘口。
- 盘口页显示交易所事件时间与本机接收时间，两者之差含本机时钟误差。界面时间为多伦多时间。单个市场盘口事件或接收已满 12 秒即停止报价及新委托，直到收到新的可用事件。
- DEX Screener 是定时发现源。Kraken 的 HTTP 深度端点仍用于诊断。两个来源都不会当作 WebSocket 盘口驱动成交。

## 数据和实验

```sh
python3 -m quantlab probe
python3 -m quantlab sync --group A
python3 -m quantlab sync --group B --frame 1h
python3 -m quantlab import-kraken BTC 1m /path/to/XBTUSD_1.csv
python3 -m quantlab import-binance BTC 1h 2025-01
```

- Kraken REST 提供近端已收盘 K 线。长样本可从官方 OHLCVT 下载提取对应 USD 产品和周期的 CSV。市场、交易对和费率假设需要在实验登记时一致。Binance Vision USDT 归档独立存储并校验 SHA-256，当前 Kraken 回放只读取 Kraken USD。
- 实验矩阵支持 1m、5m、15m、1h、4h、1d，单次登记由组、币种、周期和策略共同组成。历史回放用上一根已收盘 K 线及更早窗口计算信号，下一根开盘模拟执行。历史模型采用固定 80 bps 单边费率和可登记的滑点假设，盘口回放尚未实现。
- 实时模拟以 Kraken L2 快照逐档吃单，按成交额计 80 bps 固定 taker 费率，滑点以同一快照中间价为参照，包含价差和可见深度冲击。记录盘口的交易所事件时间、本机接收时间、买一卖一和本地撮合耗时。低于 $10、盘口未通过校验或过期、深度不足或价差超过 1% 的委托会被拒绝。单币上限 35%，总敞口上限 80%。共同小时样本不少于 24 个时，买入币种及与其相关系数至少 0.80 的持仓合计上限 60%。采样最大回撤达到 15% 后暂停加仓。固定费率采用 Kraken Pro 入门档，实时撮合为快照近似，未模拟账户费率折扣、最小成交数量精度、交易所队列或延迟引起的市场移动。
- 每次登记冻结原始窗口、候选组合、算法文件哈希、费率及样本边界。验证与最终测试结果独立保存。最终测试集只释放一次，且对已登记的保护区间进行全局重叠检查。最终结果用于一次确认，排行榜按同一实验的验证结果做描述性比较。
- 账户和实验在 `data/quantlab.sqlite` 持久化。可用 `.venv/bin/python -m quantlab --db /path/to/local.sqlite serve --port 8766` 启动隔离实例。服务监听本机回环地址。

[数据源核验与使用范围](reports/DATA_SOURCES.md) · [算法接入与实验约定](ALGORITHMS.md)

## 验证

```sh
python3 -m unittest discover -s tests -v
```

## 超短线数据采集

Kraken BTC、ETH、SOL 的逐笔成交和经过校验的 L2 盘口消息可独立录制。原始消息与本机墙钟、单调时钟接收时间一起保存，每次断线重连开始一个新会话。审计命令按会话接收顺序回放并重新校验 CRC32。应在会话边界清空订单簿状态。

```sh
.venv/bin/python -m quantlab.microstructure record --seconds 3600 --max-mib 512
.venv/bin/python -m quantlab.microstructure audit
```

默认数据库为 `data/kraken-ticks.sqlite`，可在子命令前用 `--db` 指定另一个本地文件。少量尾部数据按批写入。采集器是只读行情程序，秒级策略执行、排队、部分成交及事件级时延模型需要独立验证后接入。
