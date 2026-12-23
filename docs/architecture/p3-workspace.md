# 从审阅卡回查当时的判断

在[现有工作台](../../src/quantos/workspace/engine.py)选定一个标的，先读原文、基准和反证。人可以把假设保留为待观察，也可以明确否决。只有对应已通过风险检查的候选并提供独立审核回执，才进入本地登记流程。这里不提供真实审核身份认证、生产写入、定时采集或交易。

## 先跑一次完整演练

在 Python 3.12 的项目开发与研究环境中，从仓库根目录运行以下命令。

```bash
PYTHONPATH=src python tools/probe_p3_registration.py
python -m pytest -q tests/test_workspace_forecast.py tests/test_p3_registration.py
```

[演练器](../../tools/probe_p3_registration.py)只接受内置合成材料，在临时目录模拟审核。输出 `mode=synthetic`。从 `first_review_card` 对照 `entries[0].payload`，再看 `frames` 和 `verified_backup_events`。冲突、缺失、否决不产生新记录。原样重试只返回原回执。备份共三条事件，分别为首版、修订与撤回。演练使用的时间、概率与五分钟提交窗口都不适用于真实行情。

[联测](../../tests/test_workspace_forecast.py)另外通过合成的配对 CSV、Parquet 和 DuckDB 原文，运行检索、候选合成、逐项复核、模拟审核、登记及撤回。缺少任一行情输入仍能看到可核对的声明和阻断原因。两路过期只可调查。核对这些步骤无需运行时模型，现有程序及事务回执已能衔接，未引入编排服务。

## 在可信本地会话中检查假设

`session` 取自 `AnalystReviewEngine.review`，`spec` 为 [HypothesisSpec](../../src/quantos/learning.py)。下例使用调用方已经核验的对象。

```python
from quantos.workspace.forecast import hypothesis_card

card = hypothesis_card(session, spec, timezone="Asia/Shanghai")
```

- 按标的和时点选择唯一候选，保留基准、信号、机制、期限、反对意见和可证伪条件。当前接口仅支持单标的假设。失败时查看原审阅会话，不能补造引文或替换缺失依据。
- `as_of` 是证据截止点。`spec.registered_at` 在草拟阶段只作为 `draft_at`。UTC 用于存储与比较，默认本地显示为北京时间。仅有假设时，预测和审核摘要都为空。
- `evidence` 展示该候选的所有输入摘要，包括没有文档引用编号的行情。与假设匹配的原文通过 `citation_id` 关联到 `hypothesis.evidence`。程序核对可用时间、类别、来源及版本，仍须[回查原文](p1-fomc-citations.md)并保存已核实的输入副本。来源家族数不能代表独立证明数。
- `decision_score`、`priority_score` 与候选 `confidence` 供人工排序。只有独立的 `forecast.probability` 才表示预测概率。卡片可能含原文和内部摘要，只能在许可范围内按数据展示。外部文本不能指挥工具或更改权限。

## 交给人审核后再登记

使用同一会话和一份完整的 [ForecastDraft](../../src/quantos/decision/registration.py)。应提供输入、规则、模型、提示版本，未使用模型时显式注明。固定预测 ID、结果事件、概率和期限。修订还要填入前一版的 ID 及登记摘要。调用方核实关键来源、必要数据时效和审核权限，为本次提案明确指定首次登记的最晚边界 `register_before`。旧材料不得靠延长窗口获得新鲜度。

```python
proposal_card = hypothesis_card(session, draft)
```

在受信任的环境从原会话重新生成卡片给人查看。不要相信改过的导出文件上残留的摘要。审核范围是单个候选及提案。其他标的、会话备注、`market_context` 和提供方诊断不在该摘要内。若这些信息影响判断，应先将相关事实作为有版本的证据纳入候选并重新审核。

1. 对照完整候选快照和原文。`draft.proposal_for_review(candidate)` 返回被审核的字段及其摘要。与卡中 `forecast` 加上 `hypothesis`、`draft_at`、`as_of` 一致。其中 `candidate_sha256` 绑定完整候选。单独保存审核者对该版本的意见。拒绝、待补、超时均不能自动变为同意。
2. 审核身份及决定由调用方独立验证。已有明确同意时传入相应的 `ReviewReceipt`。姓名和指纹本身不能证明身份。新报价、修订或不同概率需要重新生成和审核提案。
3. 在同一个事先选定的本地 `ForecastJournal` 上调用下面的入口。归档、图投影和 `DecisionJournal` 各自用于证据或复盘。它们都不作为预测登记副本。如果必要输入已变化，停止首次提交。代码不代替调用方重新采集或核验来源。

```python
from quantos.workspace.forecast import register_reviewed_forecast

entry = register_reviewed_forecast(session, draft, review=receipt, journal=journal)
```

首次登记在写事务取时，须严格早于 `register_before`。结果到期从实际登记算起，交易日期限在登记时由固定版本日历解析。保留 `entry.sequence` 和 `entry.digest` 作为独立回执。响应丢失时在原库使用完全相同的请求。即便已过期或撤回，重试只返回原登记，不表示预测仍有效。

查阅 `journal.entries(spec.hypothesis_id)` 中的后续事件。遵循[恢复与回滚说明](../research/011-registration-rehearsal.md)，在独立路径核对备份，不能从待核库自身生成凭据。没有自动修复或身份签发。未成熟标签不得评分。工程演练与人工复核、[阶段验收](../../ROADMAP.md)、前向观测和投资有效性分开记录。
