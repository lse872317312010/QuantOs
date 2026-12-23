# P1 Federal Reserve FOMC 声明溯源

[Issue #23](https://github.com/lse872317312010/QuantOs/issues/23) 记录了首期来源评估与真实数据验收条件。[2026-11-30 所有者批准](https://github.com/lse872317312010/QuantOs/issues/23#issuecomment-7266784304)限定为公开、低频、无账户的只读声明正文。源归属为 Board of Governors of the Federal Reserve System。按 Board 网站条款，除单独标注外，复制或传播需注明来源。归档范围限于获准声明正文的原始 HTML 字节和溯源元数据。入库前由操作人核对正文边界、署名、发布时刻与许可，排除网页模板、徽标、第三方材料和外链资源。 [Board 网站许可](https://www.federalreserve.gov/disclaimer.htm)

## 实际获取记录

2026-11-30T02:16:48.149809Z，Python `urllib.request` 公开 HTTPS GET 返回 `urllib.error.HTTPError: HTTP Error 403: Forbidden`。随后经所有者批准，使用 `curl` 对同一官方 URL 执行只读获取，返回 HTTP 200。本次归档使用既有响应文件，首次接收时间取自原始文件落盘的 UTC mtime。 [Federal Reserve 官方声明](https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm)

| 字段 | 核验结果 |
| --- | --- |
| 本地审计副本 | `E:/github_prj/QuantOs/data/p1-fomc/statement.html`，83,055 字节 |
| 完整页面 SHA-256 | `59c21dc7b8ee70bfdd9ef9de8a15b540fa7401bfd9a4379758f9926f3dc7ca1b` |
| 正文截取范围 | 零基、右开字节区间 `[71540:72722]`，1,182 字节 |
| 正文 SHA-256 / `version_id` | `c1a58ed9cf669a729807068c3d0eb8c903a6886d25f78aa7c6a00534a2b2552b` |
| `revision` / `supersedes_version_id` | `1` / `null` |
| `published_at` | `2026-10-28T18:00:00Z`（原页标注 2:00 p.m. EDT） |
| `first_seen_at` | `2026-11-30T02:36:09.263470Z` |
| `recorded_at` | `2026-11-30T02:46:00.268472Z` |
| `available_at` | `2026-11-30T02:46:00.268472Z` |
| 本地归档 BLOB | `E:/github_prj/QuantOs/data/p1-fomc/statements.duckdb`，`quantos_fomc_statements` |

连续片段从投票开场段起，到反对票段末尾止，保留原始换行、实体和 `<p>&nbsp;</p>` 排版段。原页副本、DuckDB 和样例输出 `evidence.json` 均位于本地忽略目录。归档回读的字节与片段一致，重复录入保留首次记录，在 `available_at` 前一微秒查询返回不可用。

按 `fomc-html-paragraph-v1` 的正文段落编号核对下列短引文。归属为 Board of Governors of the Federal Reserve System。 [声明原页](https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm)

| 段落 | 核对字段 | 短引文 |
| --- | --- | --- |
| 1 | 10–2 投票 | “10 – 2 vote” |
| 2 | 目标区间维持在 3.75%–4.00% | “maintain the target range for the federal funds rate at 3-3/4 to 4 percent” |
| 5 | 两名委员反对并倾向加息 0.25 个百分点 | “Lisa D. Cook and Beth M. Hammack” |

第 2 段生成的 `Evidence`（`EVENT`，方向分 0）与 `EvidenceLink`（`OBSERVATION` / `CONTEXT`）共用证据 ID `a5464a08efbd328c1577c930bdf146201d4220dc35da083b338e350884a74a9e`。以该段落序号构建 `FomcStatementEvidenceProvider`，可用 `collect_evidence(instrument="FOMC", as_of=version.available_at, context={})` 重读该观察，并用 `evidence_link(version.available_at, version_id=version.version_id)` 重读精确版本链接。

2026-10-28 FOMC 当日的同期行情仍缺失；2026-11-30 已另采集当前 SPYBUSDT 配对样本（见下节），可在同一 `as_of` 下与已归档声明联读，但它不是 FOMC 当日行情。2026-12-01，[所有者确认](https://github.com/lse872317312010/QuantOs/issues/23#issuecomment-7301677227)接受该共同截止点作为 P1 对应行情口径。

## 2026-11-30 当前配对行情样本

2026-11-30 06:46:08Z，使用仓库现有 bStocks 采集器，经所有者本机 Clash HTTPS 代理（`127.0.0.1:7897`；公开只读、无账户/密钥）采集 SPYBUSDT 的最新 `bookTicker` 与 `referencePrice`，并落盘为 `E:/github_prj/QuantOs/data/p1-fomc/live_snapshot.csv`（576 bytes，SHA-256 `d1544d946fe1c173daa72be4017b6e816cb914c8b24da1d5c22fe31aa142ca58`）。采集前修复了 SDK 14.0.0 模型列表兼容问题（[#54](https://github.com/lse872317312010/QuantOs/issues/54)，修复 [#55](https://github.com/lse872317312010/QuantOs/pull/55)），否则 `book_tickers` 返回模型而非 dict。

| 字段 | 值 |
| --- | --- |
| `observed_at_utc` | `2026-11-30T06:46:08.774783Z` |
| `available_timestamp_ms` | `1796021168774` |
| `bid` / `ask` / `mid` | `734.89` / `734.92` / `734.905` |
| `spread_bps` | `0.408216` |
| `reference_price` / `reference_timestamp_ms` | `735.04` / `1796021167474` |
| `reference_lag_ms` | `1300` |
| `book_age_ms` / `reference_receive_age_ms` | `150` / `0` |
| 注册 catalog | `E:/github_prj/QuantOs/data/p1-fomc/bstocks_live.duckdb` |
| book Parquet | `book-56289ae235906d821d64d844a026077821260c9d35d307d0d16eb4838a42febe.parquet` |
| reference Parquet | `reference-5a5e8e8bdafd7bde5efb97152e71921e451c516060bad1b4d65995c334324931.parquet` |
| `as_of` 快照 | `2026-11-30T06:46:08.775Z`：bid `734.89` / ask `734.92` / reference `735.04` |
| 质量 | book `HEALTHY`（freshness 0.151 s）、reference `HEALTHY`（1.301 s） |

在同一 `as_of` 下，已归档 FOMC 版本 `c1a58ed9cf669a729807068c3d0eb8c903a6886d25f78aa7c6a00534a2b2552b`（`available_at` 2026-11-30T02:46:00.268472Z）仍可读；第 2 段证据 ID 为 `a5464a08efbd328c1577c930bdf146201d4220dc35da083b338e350884a74a9e`。这证明来源与行情可以在同一截止点联读，但**行情是 2026-11-30 当前样本，不是 2026-10-28 FOMC 当日行情**，不能用于事件时点反应或因果结论。

## 故障与修订验证

- `tests/test_fomc_provenance.py` 覆盖晚到修订在可用边界前后的可见性、精确版本段落回链、转载来源家族和损坏输入的降级。
- `tests/test_streaming.py::test_flat_quotes_and_silent_streams_replay_with_distinct_freshness` 将价格固定，分别停止注入盘口与参考价消息。经过 CSV、Parquet 和快照读取，两路健康状态依次为健康/健康、陈旧/健康、陈旧/陈旧。
- 最后一项模拟消息停止，可验证报价年龄的降级。将静默归因于传输断开仍需独立的连接生命周期记录；仅凭报价年龄无法确认断开原因。既有试跑仍保留这一限制。
- 采集器将 SDK 的连接事件写入标准输出，每条带 UTC 观察时间和连接 ID。可观察打开、心跳、重连、错误和关闭；本地主动清理前另记 `cleanup_requested`。SDK 缺少连接回调、没有可用连接或注册监听时没有报告打开，采集器记录 `callbacks_unavailable` 并停止。SDK 报告关闭或重连时立即停止本次采样，防止替换期间继续写入旧连接的报价。另启采集须重新确认订阅并接收两路消息。单条报文错误仍单独记录。详见[采集边界](../research/002-websocket-collection.md)。
- 回环 WebSocket 集成测试使用真实 SDK 完成握手、两路订阅和心跳，分别验证对端关闭和本地主动清理时的事件顺序。交易所现场的传输证据须来自实际启用此版本后的日志。

## 2026-12-03 SPYBUSDT 现场核验

使用官方 SDK 读取 SPYBUSDT 盘口与外部参考价。启动参数为 `--symbols SPYBUSDT --duration-seconds 65 --sample-seconds 2 --discovery-timeout-ms 12000 --use-wss-proxy`。本次使用环境已有的 WSS 网关，未使用账户密钥。直连尝试在域名解析阶段失败，日志记录了连接请求、失败和本地清理。

| UTC 时间 | 现场记录 |
| --- | --- |
| 05:24:56.739653 | SDK 报告打开连接 |
| 05:25:05.479999、05:25:25.515174、05:25:45.450535 | 同一连接的三次 ping |
| 05:25:00.344470 至 05:26:04.483533 | 两路订阅产生 33 条配对快照。盘口接收年龄最高 15,617 ms，参考价接收年龄最高 738 ms |
| 05:26:04.484511 至 05:26:04.484945 | 采集器发起清理，SDK 随后报告关闭 |

把 CSV 注册到现有 Parquet/DuckDB，按 33 个采样截止点重建快照，盘口买卖价及参考价逐条与 CSV 一致。首样本前 1 微秒，两路均不可见。最后一条现场样本中盘口已陈旧、参考价仍健康。固定数据集，把截止点推进 30 秒，两路均陈旧。后一个截止点是回放假设。交易所主动断线和重连均未在本次时段内出现。11 月 30 日获准的 FOMC 同一截止点口径沿用原记录。

私有研究台提供 `p1-spybusdt-20261203.zip`，内含 CSV、连接日志和 35 个回放截止点。原件 SHA-256 如下。

| 文件 | SHA-256 |
| --- | --- |
| observed.csv | `120763cc91652cd6a4dcd229a6dc901be998cd2119f7bd1ac1abf0dca9ff41f8` |
| observed.log | `55ddefaef7e14c1e57f939a72820f7736bdf73ff26bdb8cd63870710c7e4df34` |

## 2026-12-12 SPYBUSDT 接收与采样核对

沿用 12 月 3 日的两路订阅，时长改为 40 秒，每 2 秒采样。使用已有环境和公开只读接口，无账户、无新增付费服务、未调用外部模型处理行情，结束后未保留后台任务。没有为本次试跑单独计量既有计算及网络成本。沿用 [#23](https://github.com/lse872317312010/QuantOs/issues/23) 的人工研究范围，不据此扩大对外分发、模型或账户权限。

- 01:58:10.494529 至 01:58:48.575708 UTC，采到 20 条配对快照。连接收到 2 次 ping，由本地计时器发起清理。
- [按回调分类](../research/002-websocket-collection.md#reading-callback-counts)汇总 20 个区间，盘口接受 8 次、参考价接受 40 次，未记录拒收。仅统计 SDK 交付的回调。12 月 3 日两批样本没有该计数，无法倒推。
- 价格保持不变，样本中有 8 个盘口更新 ID 和 20 个参考价有效时间。逐个采样截止点经 CSV → Parquet/DuckDB → SnapshotBuilder 回读，买卖价、盘口 ID 和参考价均与 CSV 一致。首条前 1 微秒均不可见，固定样本末条后推 30 秒均陈旧。
- 12 条双路健康，8 条盘口陈旧但参考价健康。01:58:44.564469 UTC 盘口距接收 10,157 ms，同一采样区间收到两条参考价，最近一条距接收 823 ms。仅凭陈旧盘口无法认定断线。重复、冲突和对端关闭另由离线测试验证。
- 在仓库根目录执行 `python tools/verify_p1_stream.py /path/to/p1-spybusdt-20261212.zip`，按[现场回放说明](../research/015-p1-stream-replay.md)核对私有研究台批次的输入摘要、分区间计数和全部 22 个截止点。直接读取压缩包中的数据，无需解压或运行包内脚本。此次采集仅验证数据质量，不替换 11 月 30 日共同截止点或补作事件日行情。

| 文件 | SHA-256 |
| --- | --- |
| observed.csv | `fe183b27c133220e7d0c59bab66d9a0c2dfc8e714a40bbec5b149211bc9e220e` |
| observed.log | `08a11fad43250b7cadfba6722f302832b23d53bb34672ad9bc309020c6763623` |

## 本地接口

`FomcArchive.record` 接受人工核对过的 UTF-8 正文片段，按原始字节计算 SHA-256 并保存。输入应为直接从响应截取的完整连续 HTML 段落，保留原始字节、实体和换行。提取时只给规范化后含内容的段落编号。只含空白段落的片段无法入库。操作人在完整接收时捕获真实 UTC `first_seen_at`，归档在写入时取得 `recorded_at`。正文片段 SHA-256 是版本 ID。规范 URI 与版本 ID 共同定位 DuckDB 表 `quantos_fomc_statements` 中的原始 BLOB。文件位于仓库忽略的 `data/` 目录，原文和版本元数据同一事务写入。行情继续由现有 Parquet 目录和 `AnalyticalCatalog.query_as_of` 读取。

归档比较前将时钟转为 UTC，按 `max(published_at, first_seen_at, recorded_at)` 控制可见性。新哈希的修订须显式引用当前版本，冲突写入由 DuckDB 唯一约束拒绝。相同 URI 和哈希的重试返回已有记录，保留原始时钟和版本关联。相同字节再现也复用原记录。可按截止点获取当时最新版本，或加上版本 ID 回读精确引文。

同一声明依次追加修订时，首次收到、实际写入和可用这三个时刻分别与前一版比较，允许持平，不能倒退。即使修订稿稍后才发布，实际写入时钟回拨时也应暂停追加，核对本机时钟后再重试。保留原有记录，不回填写入时间。

回读会核对正文哈希、来源家族、许可链接、署名和记录时序。按截止点查询时，若保存的可用时间或根据三个时钟算出的可用时间任一已到，先检查候选版本。两个时间不一致时报告来源不可用，不能提前展示修订稿，也不能静默退回旧稿。仍可按旧版本 ID 回读一致且当时可见的引文。相同内容重试会核验原记录，追加修订前会核验当前版本。遇到不一致，保留原件并对照采集记录排查，不自动改写历史。这些一致性检查不能证明来源真实，也无法识别所有字段同步变更的情况。

`FomcStatementEvidenceProvider` 在现有 `EvidenceEngine` 中按规范 URI 和从 1 起算的段落序号读取。生成的 `Evidence` 是背景观察，方向分为零。定位包括版本 ID、段落序号和 `fomc-html-paragraph-v1` 提取版本。`EvidenceLink` 在登记时保留相同的来源家族，使共同来源的转载在 `HypothesisSpec.source_family_count` 中只计一次。现有适配器仅登记官方声明 URL。缺失、不可用或哈希不符通过 `EvidenceFailure` 降级。发生故障的必需提供方应通过调用方已有的风险阻断处理。

## 可重读的合成样例

在已安装 `.[dev,research-core]` 的工作树运行以下 Python。输入是合成段落，独立使用 `data/p1-fomc-synthetic.duckdb`。输出会记录本次运行时刻。精确回链用引文版本，即使后续追加修订也指向同一正文位置。

```python
import json
from datetime import UTC, datetime, timedelta

from quantos.data import AnalyticalCatalog
from quantos.data.fomc import FomcArchive
from quantos.evidence.fomc import FomcStatementEvidenceProvider

path = "data/p1-fomc-synthetic.duckdb"
uri = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm"
archive = FomcArchive(AnalyticalCatalog(path))
seen = datetime.now(UTC)
published = seen - timedelta(days=1)
first = archive.record(
    uri, b"<p>Synthetic statement.</p><p>Synthetic value: A.</p>",
    published_at=published, first_seen_at=seen,
)
provider = FomcStatementEvidenceProvider(archive, uri, 2)
evidence, = provider.collect_evidence(instrument="SYNTHETIC", as_of=first.available_at, context={})
revised = archive.record(
    uri, b"<p>Synthetic statement.</p><p>Synthetic value: B.</p>",
    published_at=published, first_seen_at=datetime.now(UTC),
    supersedes_version_id=first.version_id,
)
meta = evidence.metadata
reopened = FomcArchive(AnalyticalCatalog(meta["raw_storage_path"]))
cited = reopened.as_of(uri, revised.available_at, version_id=meta["version_id"])
assert cited.paragraph(meta["paragraph_number"]) == evidence.summary == "Synthetic value: A."
assert reopened.as_of(uri, revised.available_at).paragraph(2) == "Synthetic value: B."
print(json.dumps(meta, indent=2))
print(json.dumps({"version_id": revised.version_id, "supersedes": revised.supersedes_version_id}))
```

## 2026-12-03 官方正文独立复验

北京时间 13:39，再次通过公开只读 HTTPS GET 取得同一官方页面，HTTP 200，共 81,941 字节，整页 SHA-256 为 `d49440253c7cd3979c5f6d9e4fc5f1d8569d26469bc3dc2652a3b12266ca00a9`。相较 11 月 30 日的记录，整页字节发生变化，区间 `[71540:72722]` 内的 1,182 字节仍与归档版本完全匹配。

在装有项目研究依赖的环境中运行以下命令。输入可以是保存的官方页面，也可以是在私有研究台下载的已核验正文。程序按归档哈希定位正文原始字节，在临时 DuckDB 中按本次实际时刻接收并记录。重新打开临时库后，分别核对最新版本和指定版本在可用前 1 微秒均不可见，在可用时刻按[共同截止点核验程序](../../tools/verify_p1_pair.py)的固定摘要和引用 ID 检查第 1、2、5 段，并逐条回链比对原文和证据元数据。

```bash
python tools/verify_p1_fomc.py statement.html
```

成功输出含三段原文和证据 ID，限获准的本地人工核对使用。读取或核验失败时仅报告异常类型，以非零状态退出。此命令只复验指定正文，不能确认整页来源或复原 11 月 30 日的历史时钟与关联行情。历史样本仍按[原件联读流程](../research/014-p1-pair-replay.md)核验。

12 月 3 日分别验证了实际页面、单独的正文和向页首添加模板内容的页面。将利率区间的一个字符改写后，当时的程序报告版本不匹配并以非零状态退出。研究台按相同正文哈希核对下载的原件，并提供段落选择与原站链接供人工抽查。
