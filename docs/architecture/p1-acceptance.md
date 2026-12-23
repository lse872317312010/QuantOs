# P1 来源与证据复核

[路线图](../../ROADMAP.md)要求一份真实原文及对应行情、人工事实抽查和故障场景的集成证据。按[所有者在 #23 确认的范围](https://github.com/lse872317312010/QuantOs/issues/23#issuecomment-7301677227)，两份材料须在 **2026-11-30T06:46:08.775Z** 同时可读。11 月 30 日的 SPYBUSDT 报价不能用来判断 10 月 28 日声明发布时的市场反应。

## 在保存原件的机器复核

在已安装项目开发和研究依赖的仓库根目录执行。只使用自己保管的可信本地原件。先正常关闭原库的写入程序，确认写入已完成。保留原文件和 WAL，按[原件联读步骤](../research/014-p1-pair-replay.md)查明任何未完成的写入。数据库文件须为单一链接的普通文件，文件别名可能隐藏对应的 WAL。数据库引擎只打开临时副本。复核不需要账户、密钥、外部模型或网络。

```bash
python tools/review_p1.py --originals data/p1-fomc
```

- `--originals` 目录应包含 11 月 30 日的 `statements.duckdb` 和 `live_snapshot.csv`。不传此参数就不探测历史目录。需要额外核对当时的整页审计副本时，再加 `--check-page`，此时也须有原 `statement.html`。
- `--body` 接受已获准的原始正文片段或保存的官方页面。程序按固定摘要定位正文，在临时库按本次时钟回读第 1、2、5 段。输出中的 `temporary_archive_this_run` 表示本次重建。它不能复原历史接收时间。
- 每个 `--stream` 指向一个已有的 [#62 现场包](../research/015-p1-stream-replay.md)。按输入顺序分别验证，即使一个包失败也继续检查后续包。重复的完整有效批次只计一次。正文和 ZIP 输入均须为普通文件。程序从包中读取数据，不运行包内脚本。

例如在拥有对应材料时，可一次检查历史原件、正文和三次现场采样。将示例路径换成本机位置，保留每次输出和 `git rev-parse HEAD` 的结果。原件、报告和人工记录留在获准位置，不提交仓库。

```bash
python tools/review_p1.py --originals data/p1-fomc --body /path/to/p1-fomc-body.txt \
  --stream /path/to/p1-spybusdt-20261203.zip \
  --stream /path/to/p1-spybusdt-after-fix.zip \
  --stream /path/to/p1-spybusdt-20261212.zip
```

[离线程序](../../tools/review_p1.py)输出一份 JSON。保留 `originals`、`body`、`streams` 各自的结果。未提供的材料为 `not_provided`，缺件为 `missing`，不符或读取失败为 `failed`。只有实测通过的输入才标为 `verified`。重复批次标为 `duplicate`。统计只覆盖成功且不重复的批次，缺少回调记录时保留 `null`。不同材料不能互相替代。

| 退出码 | 含义 |
| --- | --- |
| 0 | 已核对历史联读和全部主动提供的材料。仍需人工核对和阶段决定。 |
| 1 | 校验不符、读取失败或指定的补充材料缺失。即使历史件也缺失，优先返回 1，逐项结果保留。 |
| 2 | 历史目录未提供或缺少所需原件。参数格式错误也返回 2，这种情况只显示用法，不生成报告。 |

成功的历史项包括声明的四个时钟、正文版本、配对 CSV 摘要、采样时间和行号。报告不附原文、报价、路径或连接 ID。`review_started_at_utc`、`elapsed_ns` 和 `process_cpu_ns` 只描述本次离线复核。原始采集、人工、网络和金额未单独计量，不据此推算为零。

## 2026-12-23 证据清单

| 核对内容 | 本轮可复现的事实 | 仍须分开判断的事项 |
| --- | --- | --- |
| 共同截止点 | [#56](https://github.com/lse872317312010/QuantOs/pull/56) 记录声明可用时刻 02:46:00.268472 UTC，行情采样 06:46:08.774783 UTC。 | 本次环境缺原库及原 CSV，历史重跑未完成。不能照抄已知数字补作原件。 |
| 原文、定位和版本 | [获准正文](p1-fomc-provenance.md)共 1,182 字节。三个段落的文字、固定引用和[精确版本回链](p1-fomc-citations.md)一致，可用前 1 微秒不可见。 | 对照下表人工抽查。另次获取或临时重建的时钟不能写入 11 月 30 日的历史。 |
| 修订、晚到和转载 | [集成测试](../../tests/test_fomc_provenance.py)覆盖跨夏令时、修订可见边界、旧版精确引用、同源转载计数和损坏归档。 | 官方原文和同源转载只算一个来源家族。声明原文是背景观察，不自动产生交易判断或因果结论。 |
| 报价与连接健康 | [三场回放](../research/015-p1-stream-replay.md)核对了 83 次实测，另有 6 个边界点。46 次双路健康，37 次仅盘口陈旧。共 8 次 ping。 | 三场均先发起本地清理。对端关闭、订阅拒绝及迟到关闭由[本地回环](../../tests/test_stream_transport_edges.py)和[相邻会话测试](../../tests/test_stream_late_close.py)验证。未实测交易所主动断开。 |
| 失败降级 | [连接与静止报价测试](../../tests/test_streaming.py)和[接收时钟测试](../../tests/test_stream_receipts.py)覆盖重复、迟到、回拨和单路静默。[配对审阅](https://github.com/lse872317312010/QuantOs/pull/119)覆盖错行和旧快照。 | 已过期的可用报价按原有规则降级。需要某项证据的判断须将该提供方配置为必需，才能在缺失时阻断。 |

## 人工核对记录

对照 [Board of Governors of the Federal Reserve System 的 2026-10-28 声明](https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm)及已核验的同版本正文。按 `fomc-html-paragraph-v1` 的非空段落编号定位。页头、导航和空白段落不计入。保留核对时间、审阅人、版本、各项结论及差异。程序不会代填。

| 位置 | 核对的事实 | 人工记录 |
| --- | --- | --- |
| 第 1 段 | 委员会以 10 比 2 批准发布声明。 | 待核 |
| 第 2 段 | 联邦基金利率目标区间维持 3.75%–4.00%。 | 待核 |
| 第 5 段 | Lisa D. Cook 与 Beth M. Hammack 倾向在本次会议上调 25 个基点。 | 待核 |
| 许可与费用 | 分别核实 FOMC 正文和 SPYBUSDT 在当时所在地的访问、本地保存、署名、外部处理许可及费用，未计量部分明确保留。 | 待核 |

[既有来源批准](https://github.com/lse872317312010/QuantOs/issues/23#issuecomment-7266784304)限低频、无账户的公开只读用途。复核不扩大采集、分发、外部处理、付费、部署或交易权限。`manual_review_pending` 列出机器无法代办的事项。已有的人工记录另行保存，程序不会据此宣布 P1 通过。
