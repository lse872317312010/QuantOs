# 对照同一次会议中的利率方案

**要查的是同一份声明里，委员会和明确提出替代方案的人分别选择了怎样的调整。** 例如，委员会选择下调 25 个基点，一组人偏好下调 50 个基点，另一组人希望维持。第一个问题是哪些立场支持下调 25 个基点。第二个问题换成哪些立场支持下调 50 个基点。两次查询应能回到相同的决定句和表决段，只有相对问题的角色发生变化。

## 使用已有归档

在研究环境把仓库的 `src` 与 `tools` 放到模块路径，传入已核验的 `FomcArchive`、标准 URI 和带时区的截止时刻。示例仅显示段号、位置与方案。

```python
from p2_policy import policy_positions

for change in (-25, -50):
    answer = policy_positions(archive, uri, cutoff, change_bps=change)
    print(answer["version"], answer["query_bps"], answer["status"])
    for item in answer["positions"]:
        print(item["origin"], item["role"], item["change_bps"])
        print(item["paragraph"], item["span"], item["id"])
```

[查询](../../tools/p2_policy.py)先取[时间线](../architecture/p2-fomc-timeline.md)当前版，逐段回查原文，最后再次核对快照。不会借用旧版偏好或把原标注套到新版。时间线限制为 8 版，每版 8 KiB 和 16 段。引用损坏、超限、尚不可见及读取中途换版时停止。程序只在本机运行，不调用外部工具、网络或模型，也不输出人名、原句或本地路径。

- `change_bps` 为相对会前的有符号整数，可选 −50、−25、0、25、50。省略时查询委员会选定的调整。完全相同为 `SUPPORTS`，选择其他幅度或方向为 `CONTRADICTS`。这只比较立场，不能推断假设方案曾单独付诸表决。
- `positions` 为事后规则解释，类别为 `INTERPRETATION`。每个字符区间 `[start, end)` 均基于指定版本的 `paragraph(n)` 规范化字符串。用段号和 ID 对照时间线的 `active.citations`，再按原时点调用 `resolve_fomc_link`。原始引用保留 `OBSERVATION / CONTEXT`。同一段可以定位两个不同方案，仍来自同一发布者。
- `compared` 表示识别了决定和至少一个不同的明确偏好。只有决定时为 `decision_only`。发布票数的核对状态 `count_status` 另列。没有明示数字时可以引用完整的表决段，不能据此补出发布票数。冲突、重复决定、撤回或不完整时会返回 `conflict`、`ambiguous` 或 `insufficient`，只保留待查线索和原段定位。
- `background` 定位涉及通胀或就业的背景。只有一句话同时指明反对者、偏好和明确的因为关系，才保留 `stated_reason` 的候选位置。当前仅识别明确说明通胀仍偏高或就业走弱的两种句式。理由句本身无法用普通表决分组完整核对，此时不输出比较结论。缺失保持未知。

## 已知边界

[合成测试](../../tests/test_p2_policy.py)覆盖不同调整幅度、相同段落内的两组偏好、改问另一个方案、两类直接理由、冲突、撤回及夏令时回拨处的修订。执行 `pytest -q tests/test_p2_policy.py` 复跑。当前规则只接收有限的英文首句、目标区间和完整表决措辞。其他时态、指代、否定或转述仍可能误判。无关的反对措辞也可能让程序保守弃答，审阅时须回查引用。

已知的五份获准副本都参与了规则开发。后续复核与[冻结失败案例](017-fomc-failure-cases.md)分开记录，不能改变原有得分。时点仅限定来源可见性，规则解释本身没有历史可用时间，不能用于证明当时已知的投票动机、市场影响或投资效果。
