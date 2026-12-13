# 逐人核对四份 FOMC 声明的表决标注

[冻结实验](https://github.com/lse872317312010/QuantOs/blob/2c6b84eca64334a5a3095265b8a08f1a3f59b6f4/docs/research/012-fomc-frozen-evaluation.md)的四个反对票段、四个集体行动方向和段号均有原文依据，保留四次漏检。**四个表决段合计有八人次投反对票。** 如果每段只记一个方案，10 月和 12 月都会漏掉持不同意见的委员。

2026-12-12 UTC，开发助手在读过原有结果后，另行比对美联储理事会公开的网页及其 PDF 声明，按姓名核算票数并复查 [COHORT](https://github.com/lse872317312010/QuantOs/blob/2c6b84eca64334a5a3095265b8a08f1a3f59b6f4/tools/evaluate_p2_dissent.py)。这是非盲的文档复查。仍缺第二位研究者在未见标注时的独立判读。两种载体来自同一发布者，证据来源数不增加。

## 逐份核对

日期均为 2025 年。表中列出每份公告第 3 段的集体决定和决定后的目标区间。表决见 PDF 第 2 页，段号沿用原实验的非空正文段。每位反对者的偏好相对于会前区间，1 bp 为 0.01 个百分点。

| 官方声明 | 第 3 段决定及区间 | 表决段 | 赞成 / 反对 / 缺席未投 | 反对者及各自偏好 |
| --- | --- | ---: | ---: | --- |
| [07-30](https://www.federalreserve.gov/newsevents/pressreleases/monetary20250730a.htm) · [PDF](https://www.federalreserve.gov/monetarypolicy/files/monetary20250730a1.pdf) | 维持，4.25%–4.50% | 5 | 9 / 2 / 1 | Bowman、Waller 均主张下调 25 bp |
| [09-17](https://www.federalreserve.gov/newsevents/pressreleases/monetary20250917a.htm) · [PDF](https://www.federalreserve.gov/monetarypolicy/files/monetary20250917a1.pdf) | 下调 25 bp，4.00%–4.25% | 5 | 11 / 1 / 0 | Miran 主张下调 50 bp |
| [10-29](https://www.federalreserve.gov/newsevents/pressreleases/monetary20251029a.htm) · [PDF](https://www.federalreserve.gov/monetarypolicy/files/monetary20251029a1.pdf) | 下调 25 bp，3.75%–4.00% | 5 | 10 / 2 / 0 | Miran 主张下调 50 bp，Schmid 主张维持 |
| [12-10](https://www.federalreserve.gov/newsevents/pressreleases/monetary20251210a.htm) · [PDF](https://www.federalreserve.gov/monetarypolicy/files/monetary20251210a1.pdf) | 下调 25 bp，3.50%–3.75% | 6 | 9 / 3 / 0 | Miran 主张下调 50 bp，Goolsbee、Schmid 主张维持 |

- 共 39 人次赞成、8 人次反对、1 人次缺席未投。7 月的 Kugler 只计入缺席。12 月最后两人共用一个偏好说明，两票均需保留。四份声明的表决段均未直接说明反对者的理由。
- 10 月第 3 段还谈及证券持有量。12 月第 5 段涉及准备金和证券购买。核对利率行动时只看联邦基金利率目标区间，后者也没有反对票。
- 依照原段号复查完整单词 `against`、`inflation`、`employment`，前三份各命中第 1–5 段，12 月命中第 1–4、6 段。仍是 21 段中 4 段命中目标、16 段误报、1 段正确排除。每个日期的表决段仅计一次。
- [冻结规则](https://github.com/lse872317312010/QuantOs/blob/2c6b84eca64334a5a3095265b8a08f1a3f59b6f4/tools/probe_p2_dissent.py)要求反对偏好匹配整段，但表决段以赞成者名单开头。四处集体决定前也都有引导语。空结果不能作为一致通过的证据。没有重跑归档程序，原结构检索的召回率仍为 0%。

## 两种载体如何核对

只取首段经济活动描述起至最后一句表决信息止。排除发布日期、页码、续页标记、联络信息和附件。将 U+2010、U+2011 替换为 ASCII 连字符，将 U+2019 替换为 ASCII 单引号。将连续空白折叠成单个空格，去除首尾空白。保留大小写、标点和姓名缩写。两个版本分别转换后逐字符相等。下列哈希按 UTF-8 编码，无末尾换行。

| 日期 | 字节数 | 网页与 PDF 的规范化文本 SHA-256 |
| --- | ---: | --- |
| 07-30 | 2111 | `16a735ee1b674ff412009683f9a9df660cf8781f4fd77c06a0d6ceff234b88ca` |
| 09-17 | 2137 | `e359690373b2894ea1b247400481844b4736b4214ce82f7de64e5299c2dc438c` |
| 10-29 | 2319 | `d01f7be68ade21bbf3a348bbcf7ff35c1490a5740a88fcf55df4f4490402bd38` |
| 12-10 | 2445 | `998aeedfd77d2d2b163d73b6c19fbf8244b9577aa56543995e9a2c567f171530` |

这些哈希只用于核查可见文字。折叠空白会丢失段落边界，不能据此验证原始 HTML 字节、提取器行为或当时的入库时间。时间与原始版本仍以[首次实验记录](012-fomc-frozen-evaluation.md)为准。这里未重建数据集，也未写入 P1。

后续独立标注时，可先只给出四份原文，分别登记集体决定、每位投票人及偏好、缺席者和原文位置，再同上表比对。若出现争议，保留不同标注和对应句子。这四份一旦用于改规则，就只作回归样本。未进行新的样本外、行情或收益评估。

## 双方案分句回归（2026-12-13，北京时间）

使用研究台原有的四份声明包，来源为 Board of Governors of the Federal Reserve System。各份官方链接见上表，[原始字节哈希和段号](012-fomc-frozen-evaluation.md)沿用首次实验。开发时已看过表决标注和原文，四份材料从此仅作回归，不能据此评估泛化能力。未使用新样本或外部模型推理，仍缺独立盲标。

[初版双方案探针](https://github.com/lse872317312010/QuantOs/blob/378e12c02cd4b7f7c8dac6c7d96c899607849e5e/tools/probe_p2_vote_groups.py)在 21 段均未返回分组。10 月和 12 月用 this action 指代集体决定，用 no change 表达维持，两个分句分别用逗号和分号连接。[本次候选](../../tools/probe_p2_vote_groups.py)只扩展这些句式。每段整段匹配，在提取器规范化后的段落内按字符定位，零起点、右端不含。两组共用一个段落引用。

| 日期与段号 | 下调 50 bp | 维持 | 段落 evidence ID |
| --- | --- | --- | --- |
| 2025-10-29 第 5 段 | Miran `[287,411)` | Schmid `[417,522)` | `088b420c3eec8c8ddb4a94837ee1afee54a42e730d51b239eaf8296b732fa9f0` |
| 2025-12-10 第 6 段 | Miran `[267,391)` | Goolsbee、Schmid `[397,525)` | `831f264a5471a89551506bd896cce862f7850747ad56b351fec07324142edc9a` |

另 19 段未返回分组，含 7 月和 9 月的单方案反对票段。空结果不能推断一致通过。未识别集体行动或推断理由。冻结结构规则仍漏检 4 段，关键词仍误报 16 段。两套方法的任务不同，双方案结果不计入冻结评分。

## 单方案与缺席逐人回归（2026-12-13，北京时间）

在同一批已标注材料上新增独立入口 `parse_roll_call`，只核对整段列出的姓名、反对方案和明示缺席。扫描全部 21 段后，4 个表决段与上表一致，共 39 人次赞成、8 人次反对、1 人次缺席。其余 17 段均不返回名单。7 月第 5 段的共同偏好位于 `[263,415)`，Kugler 只计缺席。9 月第 5 段的单人偏好位于 `[305,429)`。10 月、12 月各两组，位置和引文 ID 如上。重开临时归档后逐段一致。原双方案入口仍只返回两组的段落。冻结规则及其漏检、误报记录不变。

范围限于完整赞成名单、一至两组反对者和可选的单人缺席句。姓名按原文精确比较，不消解别名。不认识的句式、名单重叠、反对票单复数冲突均放弃整段，空结果不代表一致通过。未校验法定人数、独立身份或偏好理由。此为非盲回归，不用于独立评分或 P2 验收。

### 离线复验

从研究台的 P2 检索复验页下载 `p2-fomc-2025-h2.zip`（SHA-256 为 `0c2ad53ba32636c30a967afc60016166d009547d43642252d5d16658c17e9f78`），核对后解压到仓库外。安装项目开发与研究依赖后，在仓库根目录将下方路径换成解压目录运行。只在临时库登记本次读入时刻，不恢复为历史可用时间。按原材料包逐段比较冻结输出和证据 ID，重开归档检查两次分组、时刻与位置是否一致。

```bash
PYTHONPATH=tools python - /path/to/unpacked-folder <<'PY'
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from evaluate_p2_dissent import COHORT, ingest, project, score
from probe_p2_vote_groups import inspect_vote, parse_roll_call
from quantos.data import AnalyticalCatalog
from quantos.data.fomc import FomcArchive

folder = Path(sys.argv[1])
original = json.loads((folder / "evidence.json").read_text("utf-8"))["report"]
with TemporaryDirectory() as tmp:
    db = AnalyticalCatalog(Path(tmp) / "replay.duckdb")
    archive = FomcArchive(db)
    versions = [ingest(archive, folder, c) for c in COHORT]
    rows = [project(archive, v) for v in versions]
    assert rows == [d["rows"] for d in original["documents"]]
    assert score(rows, COHORT) == original["metrics"]

    def scan(source):
        results = []
        for v, paragraphs in zip(versions, rows, strict=True):
            for row in paragraphs:
                n = row["paragraph"]
                vote = inspect_vote(source, v.canonical_uri, v.available_at, n)
                assert vote.link.evidence_id == row["id"]
                assert vote.link.content_sha256 == v.version_id
                assert vote.link.available_at == v.available_at
                text = source.as_of(v.canonical_uri, v.available_at).paragraph(n)
                roll = parse_roll_call(text)
                groups = roll.groups if roll else ()
                assert vote.groups == (groups if len(groups) == 2 else ())
                for group in groups:
                    clause = text[slice(*group.span)]
                    names, choice = clause.split(", who preferred ")
                    assert names == " and ".join(group.voters)
                    assert choice.removeprefix("to ") == group.preference
                results.append((vote, roll))
        return results

    votes = scan(archive)
    assert votes == scan(FomcArchive(db))
    print("replayed", len(votes))
    hits = [(vote, roll) for vote, roll in votes if roll]
    assert [(v.link.source_uri, v.paragraph) for v, _ in hits] == [
        (v.canonical_uri, n)
        for v, case in zip(versions, COHORT, strict=True) for n in case.against
    ]
    counts = []
    for vote, roll in hits:
        dissent = sum(len(g.voters) for g in roll.groups)
        counts.append((len(roll.supporters), dissent, len(roll.absent)))
        print(vote.link.source_uri, vote.paragraph, vote.link.evidence_id, roll)
    assert counts == [(9, 2, 1), (11, 1, 0), (10, 2, 0), (9, 3, 0)]
PY
```

## 跨段核对明示票数和具名反对者（2026-12-13，北京时间）

[私有研究台的 P1 正文](https://quantos-research-desk.lse87231731.chatgpt.site/#roadmap/P1)是已用于开发的 2026 年 10 月 28 日声明。第 1 段的声明发布表决为 10 比 2。第 5 段列出两名反对政策行动的委员，共用一个偏好说明。按人计数得到 2，按方案计数会误得 1。两段的反对数相符，标为 `dissent-count-only-match`。正文没有给出赞成者名单，不能核实这 10 人的身份，也不推断缺席人数。数值相同不证明两种表决程序等同。

本次临时归档于北京时间 10:42:42.737908 可用。第 1、5 段的 ID 分别与[原件复验清单](../../tools/verify_p1_pair.py)一致。重新打开后结果相同。仅核对同一版本的文字，不重建 11 月 30 日行情或历史接收时刻，不替代第 2 段区间及其余人工抽查。四份 2025 年回归材料均有名单，但没有命中明示票数句式，全部保留为证据不足。冻结规则与原评分未改。

[核对函数](../../tools/probe_p2_vote_groups.py)扫描截止点生效版本的所有非空段落，沿用 8 KiB 和 16 段上限。仅在赞成和反对名单都列明且人数与票数一致时返回 `named-counts-match`。明示票数互相矛盾或唯一名单与对应票数不符时标记冲突。重复票数或多份名单保留歧义，不拼接。单边缺失或另有未解析的投票关键词段时不报告匹配。关键词可能漏掉改写或误拦背景句。只核对有限英文句式中的计数，不核实委员身份、投票动机或材料真实性。

在仓库根目录将路径换成从 P1 抽查页下载的正文。使用本次读入时间，保留原始字节，核对哈希后只写临时库。

```bash
PYTHONPATH=tools python - /path/to/p1-fomc-body.txt <<'PY'
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from probe_p2_graphiti import load_inputs, URI
from probe_p2_vote_groups import check_counts
from quantos.data import AnalyticalCatalog
from quantos.data.fomc import FomcArchive
from verify_p1_pair import CITATIONS

with TemporaryDirectory() as tmp:
    db = AnalyticalCatalog(Path(tmp) / "audit.duckdb")
    archive = FomcArchive(db)
    versions, _ = load_inputs(archive, Path(sys.argv[1]))
    cutoff = versions[0].available_at
    result = check_counts(archive, URI, cutoff)
    assert result == check_counts(FomcArchive(db), URI, cutoff)
    assert result["status"] == "dissent-count-only-match"
    assert result["tallies"] == [
        {"paragraph": 1, "id": CITATIONS[1], "for": 10, "against": 2}
    ]
    assert result["lists"] == [
        {"paragraph": 5, "id": CITATIONS[5], "for": None, "against": 2,
         "groups": 1, "absent": None}
    ]
    print(json.dumps(result, indent=2))
PY
```

## 票数相同的相反方案修订（2026-12-13，北京时间）

在合成声明中，两版都是 3 票赞成、3 票反对，均通过人数核对。初版一人主张下调 50 个基点，两人主张上调 50 个基点。修订版互换两组的方向，表决段由第 2 段移至第 3 段。逐人对比可找出三处变化，保留各版段落引用和分句字符区间。此处比较文字记录，不推断委员实际改变立场。

[离线探针](../../tools/probe_p2_vote_groups.py) 的 `compare_dissent(archive, uri, cutoff)` 按截止点解析生效版本，再按该版指明的前版 ID 回查。两版可以同时可用。只比较相邻两版，不汇总更早修订。按反对名单上的完整姓名精确比较。仅一侧出现的姓名单列为 `only_before` 和 `only_after`，不猜测其投票。两侧都有的姓名仅在方向或幅度变化时列入 `changed`。沿用有限句式，比较时将 no change 与 maintain 视为相同，忽略 at this meeting 和分句顺序，原文仍按各自引用核对。

无前版、任一版名单缺失或重复、计数冲突、重复票数或另有无法解析的投票关键词段时停止比较。没有明示票数仍可对比唯一名单，不代表票数核验通过。[合成回归](../../tests/test_p2_vote_groups.py) 可用 `pytest -q tests/test_p2_vote_groups.py` 复验，含同一可用时刻按原始字节和固定测试时钟重建两份临时归档。未读取独立材料，未改冻结规则、漏检或误报记录，未作阶段验收。
