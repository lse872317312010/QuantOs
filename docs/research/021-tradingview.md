# 币安现货看盘与回测

## 先看这张图能回答什么

最近这段行情里，价格和成交量如何变化？使用同一组已收盘 K 线、相同持仓数量和成本，双均线策略与买入持有的账户权益有何差异？验收时核对图上每根 K 线与币安现货 OHLCV，确认实时更新不会重复累加成交量，逐笔核对回测成交、时间和基准。

## 启动与操作

在仓库根目录的 Python 3.12 虚拟环境中运行以下命令。

```bash
python -m pip install -e '.[chart]'
quantos-chart --symbol BTCUSDT --interval 1m
```

1. 打开 `http://127.0.0.1:8765/`。本地端口被占用时可用 `--port 8766`，并修改浏览器地址。无需注册 TradingView 或提供币安密钥。
2. 点左上角切换币安现货 USDT 交易对，可选 BTCUSDT、ETHUSDT、SPYBUSDT、SOLUSDT 或自行输入。周期为 `1m`、`5m`、`15m`、`1h`、`4h` 和 `1d`。是否可用取决于交易所及当地的访问条件。
3. 上方显示最新一根的价格和当期涨跌幅。十字线移到旧 K 线时，图内读数显示对应时间、收盘状态、开高低收和成交量。下方柱高为当根的基础资产成交量，例如 BTCUSDT 的单位是 BTC。绿色表示收盘价不低于开盘价，红色表示下跌。
4. 可以先点「保存行情快照」，独立保存当前窗口的已收盘量价与每根接收时刻。图表只在连接有效且有已收盘数据时提供下载。无需先运行回测。
5. 在「历史回测」填入参数，点「运行回测」。主图的买卖标记落在模拟成交的 K 线上。下方可对照两条权益曲线，展开成交明细核对信号时间和成交时间，或下载 OHLC 和完整 JSON。
6. 页面进入后台会断开订阅，回到前台重新拉取历史。关闭页面停止本次接收，终端按 Ctrl+C 退出。本地程序只监听 `127.0.0.1`，最多同时打开四条行情流，一次运行一个回测。只在自己信任的计算机上使用。

## 一根 K 线如何更新

- [币安 Spot 适配器](../../src/bstocks_alpha/klines.py)经官方 SDK 先读服务器时钟，再请求[现货历史 K 线](https://github.com/binance/binance-spot-api-docs/blob/master/rest-api.md#klinecandlestick-data)。首次最多 300 根。历史行的结束毫秒必须严格早于取数截止点才算已收盘。逐根校验 UTC 起止、连续性、标的、价格关系和非负成交量。
- 订阅[币安 UTC K 线流](https://github.com/binance/binance-spot-api-docs/blob/master/web-socket-streams.md#klinecandlestick-streams-for-utc)，核对订阅回执。`k.t` 是 UTC 开盘毫秒，`k.v` 是该根截至当前的累计成交量，`k.x` 才是交易所的收盘标志。图中使用成交 K 线，盘口最优买卖报价和参考价仍在原有研究流程中。页面标注北京时间，所以日线从北京时间 08:00 起算。
- [滚动窗口](../../src/quantos/chart/window.py)更新同一根时替换成交量，保留至多 300 根已收盘数据和一根形成中的 K 线。乱序旧消息与相同重复消息不覆盖新值。缺口、漏收收盘消息、成交量倒退或已收盘数据发生冲突会令本次窗口失效，随后从币安重新同步。没有本地补造的 K 线。
- 图下方计数从当前连接载入历史后开始，只统计图表实际接纳的更新，收盘次数是其中带有正式收盘标记的条数。心跳、未改变窗口的重复消息和历史加载都不算推送。切换、断开及重新同步时清零。最近延迟为该条交易所事件到本地服务接收的时差，受两端时钟影响。间隔变长时应结合事件时刻、接收时刻与独立查询排查，计数无法证明逐包完整。
- 上方「等待推送」表示已加载历史。收到新事件后显示交易所时刻和本机接收时刻，延迟超过 8 秒时标记「推送延迟」。超过 8 秒未收到新行情显示「等待新行情」。冷清时段允许没有成交，连接仍要有心跳。45 秒没有心跳或有效更新，或超过预期收盘时间仍缺最终消息时，停止当前流。收盘检查保留 15 秒传输余量。
- 短暂故障按 1、2、4、8 秒退避，持续 30 秒后收到及时行情会恢复重试额度。历史查询或 WebSocket 握手被拒绝、限流时停止自动重试。切换浏览器标签或网络恢复不会解除该状态。检查交易对、系统时钟、网络与公开行情可用性后，点右上角重新同步。只有已配置合规网络网关时才添加 `--use-wss-proxy`，该选项读取不含凭据、路径和查询串的 HTTP(S) `WSS_PROXY`。不在页面输入代理、签名或账户信息。

## 如何核对回测

[图表回测](../../src/quantos/chart/replay.py)直接调用[现有 Backtrader 适配器](013-backtrader.md)。浏览器只提交本次行情窗口的标识与六个参数。服务端从内存取已收盘数据，不接收浏览器传入的价格、策略脚本或文件路径。未收盘部分持续变化时保留结果。新收盘、修改参数、切换交易对或周期、失去当前行情连接时清空旧标记和报告。新收盘前可下载留存。

默认快慢线为 5 和 15，初始资金 1,000,000 USDT，持有 1 个基础资产单位，单边费率 5 bp、滑点 2 bp，均为演示参数。快线严格高于慢线时持有，否则空仓。至少需要慢线周期加一根已收盘数据。假定当根信号在下一根开盘前已知，模拟成交在下一根开盘。末根信号可能尚未成交。历史拉取时间无法证明当时的消息可用性。零量 K 线保留在时间序列中，若策略或基准的模拟成交落在零量 K 线上，本次比较失败。未模拟盘口深度、排队或真实下单延迟。

下载的 CSV 为引擎实际使用的 UTC 开盘时刻及 OHLC。JSON 还包含参数、输入摘要、引擎版本、买卖明细、逐根权益和 `chart` 中的来源、标的、时段、接收时间、成交量序列及同一份 CSV。将所下载的 CSV 文件命名为 `chart.csv`，按网页运行时的参数复验。若使用默认值，可以执行以下命令。

```bash
quantos-backtest --input chart.csv --output checked.json \
  --fast 5 --slow 15 --cash 1000000 --units 1 --fee-bps 5 --slip-bps 2
```

将同次下载的 JSON 命名为 `report.json`，运行 `quantos-verify-replay --input chart.csv --report report.json --require-chart` 可按原参数[复算图表及完整模拟账目](replay-verification.md)。只有 OHLC 的 CSV 无法独立证实报告中的成交量。若另存了同一窗口的[行情快照](replay-verification.md#另存行情快照)，加 `--snapshot bars.snapshot.json` 比较每根开高低收及成交量，并用每根时钟重建报告中的时间上限。本页限单标的、单币种的历史探索，不写正式预测、风险状态或交易账户，不构成样本外证明或路线图阶段验收。

## 依赖与维护

- [TradingView Lightweight Charts™ 5.4.0](https://www.npmjs.com/package/lightweight-charts/v/5.4.0) 提供 K 线、成交量、权益曲线、标记和交互。采用 npm 原版 `dist/lightweight-charts.standalone.production.js`，在[本地静态目录](../../src/quantos/chart/static/vendor/)改名为 `lightweight-charts.js`，SHA-256 为 `c46c8cf0ece6dbb2c827220ac3c4f530b839766b3f87ec604c6e4a4587f48cbd`。保留 Apache-2.0 许可证、[上游 NOTICE](https://github.com/tradingview/lightweight-charts/blob/09f8159f48e7ce48472c8f15a8d99c7d5240fd74/NOTICE)、页面署名和 [TradingView](https://www.tradingview.com/) 链接。包内 fancy-canvas 2.1.0 的 [MIT 许可证](https://github.com/tradingview/fancy-canvas/blob/a5e954d0d8da5835ac22a5114e65c1e8c227ed66/LICENSE) 一并提供。浏览器从本机加载图表和数据，不需要 CDN、TradingView 行情服务或 Pine Script。
- [Binance Spot Python SDK](https://pypi.org/project/binance-sdk-spot/) 14 至 15 系列及 binance-common（MIT）沿用公开传输。服务器时间通过 SDK 的无签名通道读取原始值，避免时间模型宽松转换类型。当前 SDK 没有公开 REST 会话关闭方法，适配器使用其 `_session` 读取和释放连接。升级前复验控制回执、心跳、断流、时间类型与资源释放。
- [aiohttp.web](https://docs.aiohttp.org/en/stable/web.html) 3.x 用于本机网页及服务器发送事件，实测 3.14.5（Apache-2.0 AND MIT）。Backtrader 1.9.78.123（GPL-3.0-or-later）为可选依赖。没有新增托管服务、引擎分支、后台任务、付费数据或模型。

安装 `.[dev,chart]` 后运行 `pytest -q tests/test_binance_klines.py tests/test_chart*.py`。测试使用本地行情夹具。浏览器测试还需 Python 包 `playwright` 及 PATH 上的 `chromium`，缺少时仅跳过该项。升级图表时，以 `npm pack --ignore-scripts lightweight-charts@5.4.0` 的方式从 npm 核对目标版本、原始文件、许可证和摘要，同步更新署名与资产测试。停用时退出本地命令即可，已下载的 CSV 和 JSON 可独立复核。
