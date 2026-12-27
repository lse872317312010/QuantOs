# 用原始 CSV 核对回测报告

下载报告后，怎样判断这份结果能否用手里的行情重新算出？验收时固定一份本地 CSV，用报告中的参数重跑 [Backtrader](013-backtrader.md)。策略、买入持有、逐笔成交、权益曲线、末行未成交指令及全部成本场景都要一致。[图表下载](021-tradingview.md)还要核对 UTC 周期、已收盘范围和零成交量限制。

## 运行

在 Python 3.12 虚拟环境中安装当前项目的 `.[backtest]` 或 `.[chart]`。更新已有安装后，在本地执行以下命令。第一条用网页下载的同一对文件，后两条用仓库合成样例。

```bash
quantos-verify-replay --input chart.csv --report report.json --require-chart
quantos-backtest --input examples/backtrader_demo.csv --output costs.json --compare-costs
quantos-verify-replay --input examples/backtrader_demo.csv --report costs.json
```

普通回测也用第三条命令，换成相应 CSV 和 JSON 即可。保留原始文件，避免用表格软件另存 CSV。每项参数只写一次，使用完整名称。输入上限为 4 MiB、20,000 根，报告上限为 32 MiB。命令只读取本地文件并打印核对结果，无需启动行情页或连接币安。

## 怎样读结果

- 退出码 0 表示完整重现。核对 CSV 的原始字节摘要，按字段和列表顺序对比报告，包括引擎和适配器版本。浏览器导出时数值 `1.0` 可能写成 `1`，布尔值不能替代数字。
- 退出码 1 表示重现了成本对比中的失败。查看 `run_status` 和 `failed_cases`，保留 `partial` 或 `failed` 的原报告及原因。
- 退出码 2 表示无法核对或发现不一致。检查两个文件是否配对、软件版本与本机时钟是否正确，保留原件排查。

## 能确认什么

CSV 的 SHA-256 只绑定该文件的字节。图表 CSV 只有 UTC 开盘时间和开高低收，`chart.base_volumes` 仅来自报告。核对会检查成交量数量、取值和零量统计，并拒绝策略或基准在零量行的模拟成交。加 `--require-chart` 可防止整段图表信息遗失后按普通报告核对。

交易对、来源、正成交量、汇总时钟及参数无法单靠 OHLC 独立证实。若另有可信保存的报告 SHA-256，在命令后加 `--report-sha256` 和该摘要，可发现任何字节变动。首次核对输出的摘要可另存供将来比对，无法追溯此前的变动。还应独立保存代码版本、参数和获准的原始行情记录。

图表检查汇总的交易所时间和接收时间，不恢复每根 K 线当时的实际可用时刻。缺少 `available_at` 时仍假设下根开盘前可用。即便提供该列，程序也无法排除信号生成时使用未来数据或资料后来被修订。结论只限历史探索，不作样本外验证、预测登记、策略晋级或资金操作。
