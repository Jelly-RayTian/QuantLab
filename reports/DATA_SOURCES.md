# 公开数据源核验

2026 年 11 月 25 日，多伦多时间。通过本机网络做无凭证公开读取，结果仅代表本次观测和所测端点。探针的原始摘要见 [api-probe.json](api-probe.json)，可用 `python3 -m quantlab probe` 复测。未测试私有账户、订单端点、其他国家出口或交易资格。

| 来源 | 本机实测和覆盖 | 使用范围 |
| --- | --- | --- |
| Kraken Spot | A、B 共九个 USD 现货交易对均返回双边盘口及近期 1m K 线。BTC 六个周期均可读。REST 只返回滚动近端窗口，最后一根是未收盘 K 线。官方另有 OHLCVT 与 Time & Sales 季度归档，历史 L2 事件未接入。当前仪表板实时链路使用逐消息校验的 [WebSocket v2 L2 盘口](https://docs.kraken.com/exchange/api-reference/spot-websocket-v2/book)。 | 核心套件使用同场所 Kraken USD 历史和实时数据。本地个人研究遵循加拿大交易所条款和 API 文档，非个人商业使用公开数据需事先联系 Kraken。固定模拟 taker 费用按 2026 年 11 月所见 Kraken Pro 普通现货 Tier 1 的 0.80% 设置。公共读取可用性和加拿大账户／资产资格分别判断。 [OHLC](https://docs.kraken.com/api-reference/market-data/get-ohlc-data) · [加拿大条款入口](https://www.kraken.com/ca/legal/ca-terms) · [API 使用说明](https://docs-legacy.kraken.com/api/docs/guides/global-intro/) · [费率](https://support.kraken.com/articles/cross-platform-fee-tier-changes) · [历史 K 线](https://support.kraken.com/articles/360047124832-downloadable-historical-ohlcvt-open-high-low-close-volume-trades-data) |
| Binance Public Data | BTC、ETH、SOL 的 USDT 现货 1h 归档均通过 2025-01 文件 SHA-256 验证，每个 744 根。独立 market-data-only REST 成功返回 BTCUSDT K 线。Binance 的现货归档自 2025-01 起可用微秒时间戳。 | Vision 条款对用途有限定，包含非商业个人研究与历史回测，改编和再分发有署名及相同方式共享要求。OSC 文件记录了安省 Binance.com 开户和交易限制。归档独立导入，USDT 数据与 Kraken USD 数据隔离。 [公开数据](https://github.com/binance/binance-public-data) · [归档条款](https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md) · [仅行情 REST](https://github.com/binance/binance-spot-api-docs/blob/master/faqs/market_data_only.md) · [OSC 加拿大安省文件](https://www.osc.ca/sites/default/files/2022-03/20220316-Binance-Undertaking-and-Acknowledgement.pdf) |
| Coinbase Exchange | BTC、ETH、SOL 的 USD 现货公共 K 线和 L1 盘口均可读，抽样各 13 根分钟线。官方 K 线接口单次最多 300 桶。 | 加拿大用户协议与市场数据条款适用范围各异。市场数据条款限制向组织外分发原始数据和衍生物，也明确限制未经书面同意将数据用于开发、验证或改善 AI、ML、算法、代理及其他自动化系统。此项目只做连通性诊断，无持久化或信号接入。 [K 线](https://docs.cdp.coinbase.com/api-reference/exchange-api/rest-api/products/get-product-candles) · [市场数据条款](https://www.coinbase.com/en-ca/legal/market_data) · [加拿大用户协议](https://www.coinbase.com/legal/user_agreement/canada) |
| DEX Screener | 最新资料和按 mint 查询池子均成功。此次筛得 23 个创建不超过 48 小时的 Solana 池候选。可读取价格和流动性快照。方案基于最新资料抽样，未验证代币是否为 Meme，也没有完整历史 OHLCV 或全部上币记录。 | 只进行本地候选发现，遵守官方 API 速率限制及竞争用途、转售限制。公开文档未确认特定省份的额外 API 限制，本次仅验证本机出口连通。 [API](https://docs.dexscreener.com/api/reference) · [条款](https://docs.dexscreener.com/api/api-terms-and-conditions) |
| Jupiter | Price V3 无凭证返回 SOL 当前价格。该接口是经过覆盖筛选的现价来源，不提供历史盘口或可成交价格。官方注明无密钥模式为每秒 0.5 次请求。 | 保留只读价格诊断。官方界面条款对美国、新加坡及其他列明地区的钱包交互有限制。界面限制与此次公开价格读取分别记录。本机仅测试价格读取。 [Price V3](https://developers.jup.ag/docs/price) · [API 许可](https://developers.jup.ag/docs/legal/sdk-api-license-agreement) · [服务条款](https://developers.jup.ag/docs/legal/terms-of-use) |
| Solana 公共 RPC | 主网节点返回健康状态、finalized slot 和最早可用区块指示。最早槽位返回 0，不能据此确认任一历史交易都可回放。 | 公共端点限流且没有 SLA。只允许三种查询方法，当前没有用于回补 DEX 历史。本机公开读取成功，其他地区和节点提供者的可达性及条款应分别核对。 [公共节点](https://solana.com/developers/docs/references/clusters) · [RPC 方法](https://solana.com/docs/rpc/http) |

## 盘口链路复核

新版 L2 盘口测试使用 Kraken 公布的 CRC32 样例检查十进制保真、同条消息内重复档位更新和删除。另开一条 Kraken L2 连接，以交易所事件时间对照仪表板推送，BTC 55、ETH 51、SOL 56 条可对齐双边样本全部一致。此为本机短时抽样。浏览器另验证了推送中断时的提示及委托禁用、恢复后的启用，以及三种资产的六笔本地模拟成交。 [Kraken L2 协议](https://docs.kraken.com/exchange/api-reference/spot-websocket-v2/book) · [校验示例](https://docs.kraken.com/exchange/guides/websockets/book-checksum-v2)

另外订阅 Kraken Ticker 的 `bbo` 通道进行交叉核对。按交易所时间对齐，在距离 Ticker 两侧更新时间至少 20 ms 的窗口比较买一卖一，BTC 41/41、ETH 29/29、SOL 22/22 一致。 [Kraken Ticker 协议](https://docs.kraken.com/exchange/api-reference/spot-websocket-v2/ticker)

## B 组验证与 C 组采集

B 组从 Kraken 2026 Q2 OHLCVT 归档导入六个 USD 现货产品，每个读取 2,184 根 1 小时 K 线。实验 `8260f40f0f5b` 使用四月预热、五月验证和独立的六月最终测试。五种策略共 30 个验证单元，最终测试尚未执行。 [Kraken 历史归档](https://support.kraken.com/ca/articles/360047124832-downloadable-historical-ohlcvt-open-high-low-close-volume-trades-data)

C 组在本机无凭证读取 DEX Screener 发现的池子，逐池从 GeckoTerminal 读取已收盘的 5 分钟 K 线，区分发现前后的覆盖并保留时间缺口。Jupiter 的公开 GET 报价以 25 USDC 抽样，仅当买卖两向均通过该池才记录同池成本。报价采样不包含链上网络费、优先费或成交确认。三项接入用于本机研究，服务条款和限流按来源分别适用。 [GeckoTerminal API](https://api.geckoterminal.com/docs/index.html) · [API 条款](https://www.coingecko.com/en/api_terms) · [Jupiter 报价 API](https://developers.jup.ag/docs/guides/how-to-build-a-custom-swap-with-metis)

## D 组线性永续

2026 年 11 月 26 日在本机验证了 Kraken Futures 的 XRP、DOGE、PEPE USD 永续合约规格、盘口、标记价、交易 K 线和历史资金费。实时纸上成交走盘口深度，按成交金额计单边 0.05% 吃单费。资金费按持仓数量、每小时绝对资金费率和持仓时长记账。Kraken 对加拿大客户的衍生品交易限制与本机公开行情读取分别核验。 [盘口](https://docs.kraken.com/api-reference/market-data/get-orderbook) · [费率表](https://support.kraken.com/articles/360048917612-fee-schedule) · [合约及资金费](https://support.kraken.com/articles/4844359082772-linear-multi-collateral-derivatives-contract-specifications) · [地域覆盖](https://support.kraken.com/articles/where-is-kraken-licensed-or-regulated)

实验 `130d07e9beaf` 评估 15 个 5 分钟做多组合，使用 10 月 20–23 日预热、10 月 23–30 日验证，10 月 30 日至 11 月 6 日最终测试仍封存，均为 UTC。验证使用每边 0.05% 的滑点假设及历史资金费，历史盘口队列未建模。自动开仓只覆盖通过这轮验证的 PEPE 候选。

做空实验 `18645717b9d7` 复用策略规则，并用倒数 OHLC 生成方向信号。2026 年 10 月 2–30 日 UTC 的四个独立验证周各以 $10,000 开始，使用 $3,000 预算、0.10% 每笔风险。回放计入双边吃单费、假设滑点、历史资金费及标记价止损。加入自动开仓要求至少 12 笔平仓、至少三个净盈利周、平均净收益为正且未突破回撤阈值。15 个做空组合均未通过。最终测试区间仍封存。可用 `.venv/bin/python -m quantlab.futures_research` 复现做空验证。

扩展实验 `a3254b0cab1e` 以同样的四周窗口、费用和筛选条件评估了 BTC、ETH、SOL、AVAX、LINK、SUI 的 60 个多空组合，最终测试保持封存。LINK 动量做空是唯一达到筛选门槛的新增组合，共 39 笔平仓、三个净盈利周。可用 `.venv/bin/python -m quantlab.futures_research --expansion` 复现。
