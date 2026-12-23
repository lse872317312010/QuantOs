# P1 原件复验：同一截止点的声明与行情

[所有者在 #23 确认的口径](https://github.com/lse872317312010/QuantOs/issues/23#issuecomment-7301677227)是截至 2026-11-30T06:46:08.775Z 同时可读的两个来源。时间为北京时间 11 月 30 日 14:46:08.775。10 月 28 日事件日行情仍缺失，不作事件反应判断。

## 在原件所在机器运行

使用[原始采集记录](../architecture/p1-fomc-provenance.md)中的可信本地目录。确认写入进程已正常退出，目录中有原始 `statements.duckdb` 和 `live_snapshot.csv`。不要删除 WAL，不要用重新录入的正文、摘要拼接的 CSV 或 12 月采样代替原件。原件留在本机，不提交到仓库。

使用只有一个文件名的普通数据库文件。目录链接可指向存放原件的目录。文件级符号链接和硬链接可能让校验程序看不到写入端同名的预写日志（WAL），从而遗漏已提交的修改。遇到这类文件，保留原件、链接和日志，回到原始写入位置核对数据库状态。不要移除日志或只复制主文件来消除报错。即使 WAL 是断开的符号链接，程序也会停止。

程序在复制前后核对设备、文件标识、字节数、修改及状态变更时间。元数据检查无法证明写入进程已结束，也不能证明库的真实性。使用可信来源并正常关闭数据库仍是复核前提。

安装项目开发与研究依赖后，在仓库根目录运行以下命令。若原件目录在别处，将末尾参数换为该目录。

```bash
python tools/verify_p1_pair.py data/p1-fomc
```

[复验程序](../../tools/verify_p1_pair.py)只在临时目录打开声明库副本、重建行情目录和 Parquet。输入缺失、摘要不符、存在 WAL、复制时检测到文件变化或核验失败均以非零状态退出。文件属性检查不能替代停止写入。只使用可信、自有的已关闭数据库。

- 以声明归档的原有时钟检索生效版本。核对正文 SHA-256、版本链起点、发布与首次接收时间、记录时间、可用前一微秒和边界，以及第 1、2、5 段引用。截止点有新修订时阻断，不按旧 ID 跳过修订。
- 对 576 字节 CSV 核对完整 SHA-256，使用通过校验的同一份字节重建两路行情。回读盘口、参考价两项登记，逐一核对其 `capture_sha256` 与原始 CSV 的固定摘要。任一缺失或不符均停止复验，即使报价相同。采样前一微秒应无观测。采样瞬间和共同截止点均应读出 SPYBUSDT 买一 734.89、卖一 734.92 和参考价 735.04。共同截止点两路新鲜度应为 0.151 秒、1.301 秒。固定输入再推进 30 秒，两路应均陈旧，不能据此诊断断流。
- 成功时标准输出为 JSON。保留运行提交、输出或失败记录。输出中的 Parquet 文件名含本次重建摘要，随 DuckDB 版本或写出方式可能变化，不冒充原始 Parquet。测试只用临时合成数据，见[失败与边界用例](../../tests/test_p1_pair.py)。

## 核对两路行情的采样行和时钟

同一份 CSV 的盘口和参考价按各自的事件时间查询，最新值可能来自不同采样行。对 #23 固定样例，复验程序把采样行号、可用时刻和接收年龄与价格一同读出。两路的 `capture_sequence` 必须相同，`ts_available` 必须都等于 06:46:08.774783Z。行号是本次 CSV 导入时的记录序号，不是交易所更新 ID。采样瞬间、共同截止点和固定输入再过 30 秒的投影值须一致，质量状态仍按各自时点核对。

成功时 JSON 的 `market` 保留原有价格与新鲜度，并列出 `capture_sequence` 和以下三项。数值只对照[原始采集记录](../architecture/p1-fomc-provenance.md)，不作为通用行情阈值。

| 字段 | 此样例的毫秒数 | 核对内容 |
| --- | ---: | --- |
| `book_age_ms` | 150 | 采样时盘口的接收年龄 |
| `reference_receive_age_ms` | 0 | 采样时参考价的接收年龄 |
| `reference_lag_ms` | 1300 | 采样毫秒时刻与参考价源事件时刻的差 |

2026-12-14 的合成回归在临时目录重新固定测试 CSV 摘要。两行同价、同一采样时刻，第二行参考价的源事件早 1 毫秒。盘口选中第二行，参考价选中第一行，原有报价和新鲜度核对均无法识别。另两例各改变参考价接收年龄或滞后 1 毫秒。旧程序三例均放行，当前核对拒绝这三例及采样后 1 微秒被同价新行替换的情况。未改真实摘要，未推断原始文件存在这些问题。

### 两路行号相同仍须回查原始记录

合成回放中，第 1 条记录属于其他标的，第 2 条才属于 SPYBUSDT，两行同价且同一时刻采样。把两个快照序号都改为 1 后，`a555d9f` 的复验仍成功。现在从已核对摘要的同一份 CSV 字节回查标的、采样时刻、毫秒字段和报价。符合样例的记录若事件时刻和可用时刻都相同，按目录规则选较大的记录序号。不能直接取文件首行或末行。

复验在四个时点分别核对标的、截止时刻、实际使用的来源和完整质量报告。按本样例的整毫秒时钟，盘口事件为 `06:46:08.624Z`，参考价源事件为 `06:46:07.474Z`。事件时刻用于复算新鲜度，采样可见时刻仍保留微秒。两路沿用导入器登记的 1 秒预期间隔。序号与接收年龄必须是整数，布尔标记不能充当测量值。

以上回归只用临时合成数据，可运行 `pytest -q tests/test_p1_pair.py` 复验。真实文件摘要、成功报告字段和原件核验范围均未改变。

## 核对审阅时读取的三段文字

引用 ID 由来源 URI、正文版本、段号和提取版本生成。同一版本号下若段落提取行为改变，ID 仍可能相同。普通模式和报告模式都会在已有正文及时间核验后，重读第 1、2、5 段，逐段核对以下内容。

- 对 `fomc-html-paragraph-v1` 提取的完整段落按 UTF-8 计算 SHA-256，不追加换行，不再次折叠空白。基准来自[私有研究台](https://quantos-research-desk.lse87231731.chatgpt.site/#roadmap/P1)已存的三段审阅文字，对应[美联储理事会的同一份声明正文](../architecture/p1-fomc-provenance.md)。这份副本仅用于文字对照，不作原始响应文件或独立来源。
- 在共同截止点分别调用 `evidence_link` 和 `collect_evidence`。每段必须恰有一条背景观察，文字与归档段落完全一致，引用、版本、段号、来源和时钟必须对应。错位、缺失或重复均阻断联读。
- 成功时 `statement.paragraph_sha256` 按段号列出实测摘要，可逐项对照 `paragraph_ids`。报告模式在 `result.statement` 中读取。报告不包含段落原文或本地库路径。

2026-12-13，以已核过正文摘要的 1,182 字节研究台副本，在临时库按新时钟单独核验三个段落的证据输出，均相符。未复用旧时钟、未联读行情。文字一致只能说明处理结果可复现，仍须人工对照原文判断事实。

仅复验上面的文字对照时，可对已持有的获准正文副本运行以下命令。该次临时归档的可用时刻为 2026-12-13T14:43:45.819146Z，提前一微秒不可读，重开后结果一致。重新运行会取得新的可用时刻。

```bash
PYTHONPATH=tools python - /path/to/p1-fomc-body.txt <<'PYTHON'
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from probe_p2_graphiti import load_inputs, TICK
from quantos.data import AnalyticalCatalog
from quantos.data.catalog import SourceAvailabilityError
from quantos.data.fomc import FomcArchive
from verify_p1_pair import _check_paragraphs

with TemporaryDirectory() as tmp:
    db = Path(tmp) / "review.duckdb"
    archive = FomcArchive(AnalyticalCatalog(db))
    (version,), _ = load_inputs(archive, Path(sys.argv[1]))
    at = version.available_at
    try:
        _check_paragraphs(archive, version, at - TICK)
    except SourceAvailabilityError as error:
        if "no matching FOMC statement version" not in str(error):
            raise
    else:
        raise ValueError("early observation")
    result = _check_paragraphs(archive, version, at)
    reopened = FomcArchive(AnalyticalCatalog(db))
    if _check_paragraphs(reopened, version, at) != result:
        raise ValueError("review changed after reopening")
    print(at.isoformat(), result)
PYTHON
```

## 可选核对原页与归档正文

仅当原件所在机器仍保有[采集时的本地审计副本](../architecture/p1-fomc-provenance.md) `statement.html` 时，在同一目录上运行以下命令。无需先跑普通模式。不要重新下载、拼接或上传页面。

```bash
python tools/verify_p1_pair.py --check-page --report data/p1-fomc
```

程序只读本地副本，不渲染网页或访问外链。先核对原页 83,055 字节和完整 SHA-256，再从同一份字节取零基左闭右开区间 `[71540:72722]`，与共同截止点生效版本的 1,182 字节原始正文直接比较。按字节定位，不转换换行、解码实体或搜索替代段落。成功时 `result.statement.source_page` 列出原页摘要、长度、区间、来源署名与许可链接，不输出页面内容。

指定此选项后，缺页返回 `MissingOriginals`，页面或区间不符返回 `PageMismatch`，均退出 2 且无联读结果。不指定时沿用两份输入，不能据此声称核过原页。此检查仅说明本地副本、已记摘要和归档正文相符，不能证明网络来源真实或许可已复核。

人工抽查时，按 `paragraph_ids` 回到同一版本的第 1、2、5 段，分别比对表决票数、利率区间和反对者及其偏好。保留对应证据 ID、审阅人、实际审阅时刻与不一致项。程序不签发审阅结论。

## 计量单次离线复验

```bash
python tools/verify_p1_pair.py --report data/p1-fomc
```

在原件所在机器上可以直接选用这条命令，无需先跑普通模式。保留提交号、退出码与本地 JSON，按以下规则读取。

- 退出码 0 时，`result` 是普通模式的完整复验结果。缺件或校验失败退出 2，文件系统或 DuckDB 异常退出 1，失败时 `result` 为 `null`。报告只给出异常类型和缺件名。本机排查详细原因可用普通模式。遇到中断或未处理异常，缺少完整报告也按失败保留。
- `elapsed_ns` 为一次 `verify` 的单调时钟耗时，`process_cpu_ns` 为这段时间内整个进程的 CPU 时间，单位均为纳秒。包括发生的临时文件清理，不含启动、导入和输出报告。多线程 CPU 时间可能超过耗时。比较前核对机器负载、缓存、Python 与 DuckDB 版本，分开记录成功和失败。
- `unmeasured` 列出未计量的原始采集、网络、人工抽查与货币费用。不能记作零，也不能从本次耗时倒推。缺件时只测到了输入检查。

## 尚未完成的核验

2026-12-13，研究台正文的 1,182 字节哈希、第 1、2、5 段文字及证据 ID 与重新提取结果一致。重读使用新的接收与记录时刻。当前复验环境缺少上列两份原件，命令退出码为 2，真实共同截止点尚未在该环境重建。

程序不代替人工抽查、来源许可和费用核验，也不判定 P1 通过。没有新增付费调用，既有计算、网络与人工成本未独立计量。未恢复 12 月 1 日试跑。
