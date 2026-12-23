# 在截止时刻找回漏检、误报和相反的利率方案

[冻结评测](012-fomc-frozen-evaluation.md)记录了四份声明的失败结果。现在可以从同一批获准原文中逐条找回这些失败，并对照[表决分组](016-fomc-cited-roll-call.md)查看原来的检索遗漏了什么。原规则和计分保持冻结，后续分组只作已知材料的复核。

## 查询已归档的材料

在有项目研究依赖的环境中，将仓库的 `src` 和 `tools` 放到 Python 模块路径。以下代码使用已经保存了核验副本的 `FomcArchive` 和带时区的截止时刻。输入要求和摘要见[原评测](012-fomc-frozen-evaluation.md#来源与时点)。

```python
from p2_failure_cases import failure_cases

report = failure_cases(archive, cutoff)
print(report["coverage"])
for document in report["documents"]:
    print(document["day"], document["keyword_false_positives"])
    print(document["structure_misses"], document["decision"]["matched"])
    print(document["vote"]["count_status"], document["vote"]["groups"])
```

[查询](../../tools/p2_failure_cases.py)先选取截止时可见的版本，再做冻结检索，最后比对原有标注。每份最多 8 KiB、16 个非空段。缺件和未可见的材料一律不列出。覆盖状态为 `none_visible`、`partial` 或 `complete`。已发生修订、内容损坏或查询期间选中的版本改变时，会停止整组复核。不会将原标注套到修订稿，或用旧版代替当前稿。

| 字段 | 如何判读 |
| --- | --- |
| `keyword_false_positives` | 命中 against、inflation 或 employment，但不属于原标注反对票段的引用。 |
| `structure_misses` | 原标注中明确反对、冻结结构规则未返回的段落。 |
| `decision` | 原标注的段号和方向、原规则实际候选、二者是否匹配。 |
| `vote.groups` | 按共同偏好分别列出人数、相对会前的有符号基点变化和规范化段内字符区间。没有唯一可信名单时留空。 |

同一投票段可在多个字段出现。引用按文档版本及段号去重，来源按原始归属计数。未列赞成者、缺席者、明示票数或理由时保留 `null`，不能据此判断全票通过。每份报告的 `uri`、`version`、时钟、来源家族、观察类别及背景角色配合各段 `id` 可重建 [EvidenceLink 并回读原段](../architecture/p1-fomc-citations.md)。

四份材料共 21 段。复跑保留 16 次关键词误报、4 次结构漏检、4 次集体决定未命中。10 月和 12 月分别有两个不同的反对方案。12 月 1 人偏好下调 50 个基点，另 2 人偏好维持。三人共用一个表决段。8 人次反对来自同一发布者的四份声明，不能据此增加独立信息源数。

截止时刻只限制可读取的原文。失败标签、方案分组及比对均为事后分析。没有独立盲标，不能推断开放式检索质量、当时已知的标签或投资效果。执行 `pytest -q tests/test_p2_failure_cases.py` 可重跑[合成对照](../../tests/test_p2_failure_cases.py)。
