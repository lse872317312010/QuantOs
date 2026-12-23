# 按截止时刻查阅一份 FOMC 声明的表决名单

[离线探针](../../tools/probe_p2_vote_groups.py) 的 `cited_roll_call(archive, uri, cutoff)`
只选取一次截止时可见的声明版本。赞成者、反对者的各项偏好和明示缺席者共用
`vote.link`。如有明确的声明发布票数，另附同版的 `tally.link`。两段可以分别回读。

## 合成示例

在已有开发依赖的仓库根目录运行。下例只写入临时 DuckDB，网址仅作归档键，姓名和票数均为虚构。

```bash
PYTHONPATH="$PWD/src:$PWD/tools" python - <<'PY'
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from probe_p2_vote_groups import cited_roll_call
from quantos.data import AnalyticalCatalog
from quantos.data.fomc import FomcArchive
from quantos.evidence.fomc import resolve_fomc_link

uri = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20200101a.htm"
body = (
    b"<p>The Committee approved the following statement for release by a 2-1 vote.</p>"
    b"<p>Voting for the monetary policy action were Alice Blue, Chair; and Bob Gray. "
    b"Voting against this action was Cara Green, who preferred no change to "
    b"the target range for the federal funds rate.</p>"
)
with TemporaryDirectory() as folder:
    archive = FomcArchive(AnalyticalCatalog(Path(folder) / "example.duckdb"))
    now = datetime.now(UTC)
    cutoff = archive.record(uri, body, published_at=now, first_seen_at=now).available_at
    result = cited_roll_call(archive, uri, cutoff)
    assert result is not None and result.count_status == "named-counts-match"
    assert result.supporters == ("Alice Blue", "Bob Gray") and result.absent is None
    assert (result.tally.votes_for, result.tally.votes_against) == (2, 1)
    vote = resolve_fomc_link(archive, result.vote.link, as_of=cutoff)
    tally = resolve_fomc_link(archive, result.tally.link, as_of=cutoff)
    print(result.tally.paragraph, tally.summary)
    for group in result.vote.groups:
        print(result.vote.paragraph, group.voters, vote.summary[slice(*group.span)])
PY
```

## 解释结果

| `count_status` | 允许的结论 |
| --- | --- |
| `insufficient` | 可以逐人引用唯一的表决段。没有明示数字，`tally` 为 `None`，票数尚未核对。 |
| `dissent-count-only-match` | 反对者人数与明示反对票数相符。赞成者姓名未知。 |
| `named-counts-match` | 赞成者和反对者人数分别与明示数字相符。缺席者不参与计数。 |

- 未披露的 `supporters` 或 `absent` 为 `None`，不能记为零人。两人共享一句偏好时保留两个姓名。
  `group.span` 是表决段提取文本内左闭右开的字符区间。数字相符仅表示人数核对，不能据此认定声明发布与政策行动是同一表决，或推断委员动机。
- 整个结果为 `None` 代表无法确定唯一名单，包括缺少可解析的反对段、票数冲突、名单或票数重复，以及存在无法解析的投票关键词段。可用 `check_counts` 查看原因。不能据此断言全票通过。
- 归档不可见、损坏、提取版本不支持或超过 8192 字节、16 个非空段的上限时抛出异常。修订各自独立，不从前版补齐缺项。

执行 `pytest -q tests/test_p2_cited_roll_call.py tests/test_p2_vote_groups.py` 可复验合成用例。
沿用[既有有限句式](013-fomc-vote-audit.md)，未修改[冻结评测](012-fomc-frozen-evaluation.md)或重评漏检。此处仅验证离线查询和回读，未作 P2 验收。

## 2026-12-23 的五份本地副本复验

用已知答案的材料检查引用与时序。四份 [2025 年正文](013-fomc-vote-audit.md)按 `evaluate_p2_dissent.COHORT` 逐份核验摘要，一份 [2026 年 10 月正文](014-p1-pair-replay.md)用 `probe_p2_graphiti.load_inputs` 核验。在临时归档中以本次实际接收和记录时刻写入。每份在可用前 1 微秒均拒绝检索，在可用时刻以 `cited_roll_call` 取得名单，再按 `resolve_fomc_link` 回读整段、核对姓名和偏好区间。重开临时库后五份结果一致。

| 声明日期 | 名单段 | 列名赞成 | 列名反对 | 列名缺席 | 明示的声明发布票数 |
| --- | ---: | ---: | ---: | ---: | --- |
| 2025-07-30 | 5 | 9 | 2 | 1 | 未列 |
| 2025-09-17 | 5 | 11 | 1 | 未列 | 未列 |
| 2025-10-29 | 5 | 10 | 2 | 未列 | 未列 |
| 2025-12-10 | 6 | 9 | 3 | 未列 | 未列 |
| 2026-10-28 | 5 | 未列 | 2 | 未列 | 第 1 段，10 票赞成、2 票反对 |

前四份均为 `insufficient`，只有名单可核对。末份为 `dissent-count-only-match`，第 5 段两位反对者共用一处偏好说明，字符区间为 `[47, 187)`。第 1 段的 10 票不能补成十个姓名。重新核对末份第 1、2、5 段的固定引用与段落摘要也通过。

这是已知样本的工程回归。四份旧材料共 21 段，原冻结程序的逐段结果及评分与留存报告一致，结构规则的 4 次漏检和关键词的 16 次误报都保留。没有新增盲测、历史可用时刻、投资效果或人工验收结论。

## 离线复验决定与反对意见

要核对「委员会作了什么决定，反对者偏好什么，是否说明原因」，在已安装项目和 `research-core` 的仓库根目录执行以下命令。输入仅限本地保存的 [P1 声明正文](014-p1-pair-replay.md)（1,182 字节），整页 HTML 不能直接传入。

```bash
python tools/verify_p2_fomc.py --body "/path/to/p1-fomc-body.txt"
```

[复验程序](../../tools/verify_p2_fomc.py) 先核对固定版本，再用本次读入和记录时刻写入临时 DuckDB。它检查反对意见检索和名单查询在可用时间前 1 微秒都读不到声明，到了可用时刻才返回结果。随后核对全部五段的编号与引用，从原文回读三处关键证据，并重开临时库复查。三处引用只计一个来源。

| 段落 | 可核对的内容 | 保留的未知项 |
| --- | --- | --- |
| 1 | 声明发布表决为 10 票赞成、2 票反对 | 赞成者姓名和缺席情况 |
| 2 | 委员会决定维持目标区间 | 不能用邻近经济描述推定委员动机 |
| 5 | 两名反对者偏好上调，姓名与共同偏好的字符区间为 `[47, 187)` | 声明未明示反对理由 |

成功退出码为 0，JSON 列出引用 ID、段内区间、版本及 UTC 时钟，未知项为 `null`。读入或一致性检查失败返回 1，参数有误返回 2。输出不含姓名、正文和本地路径。程序不联网，不需要图数据库或模型。临时库用后删除。

这次重放仅复验已看过的单份材料。可用时刻属于本次运行，不能回填为历史观察。它不改变[冻结评测](012-fomc-frozen-evaluation.md)的误报和漏检，不能证明开放式检索质量、消除模型后见知识或代替 P2 验收。[图投影的时点与重建实验](009-graphiti-asof.md)单独运行。
