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
