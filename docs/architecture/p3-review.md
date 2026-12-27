# P3 工程复核与待办

**尚未验收。** 工作台可以展示真实调查卡。本地 SQLite 登记流程已用合成输入跑通。真实材料只支持调查，尚无独立的人工意见、获准的具体预测或真实登记。此前所有者确认的是 [P2](p2-acceptance.md)。

## 真实材料为什么停在调查

[假设卡 v1](../research/020-p3-hypothesis.md)讨论 SPYBUSDT 的绝对基差能否在 5 秒后收窄。基准是维持原值。若未来存在合格登记，在提议的窗口内先取同一标的第一条采样，再检查配对和可用性。合格且持平或扩大即推翻该次收窄判断。不能跳过不合格的首条去挑选结果。该窗口属于研究提议，仍需确认实际精度和适用范围。

| 复核项目 | 观察与限制 |
| --- | --- |
| 原文定位 | [10 月 28 日声明](p1-fomc-provenance.md)第 1、2、5 段来自同一家族。集体决定维持区间，两名反对者倾向加息 25 个基点，原文未明示理由。该反例排除全体一致的解读。三段对基差方向均只作背景。 |
| 行情与反例 | [三批实测](../research/015-p1-stream-replay.md)共 83 条，46 条两路健康，37 条仅盘口陈旧。在同批相邻观测均双路健康且前一次绝对基差非零时，按批次和方向各取首例，共见 2 次收窄、2 次扩大和 1 次持平。约 2 秒的相邻变化只能质疑每次更新都会立即收窄的解释，不能作为 5 秒标签或命中率。 |
| 真实卡 | 按采样时刻选 12 月 12 日批次的末条实测。第 20 条在 `2026-12-12T01:58:48.575708Z` 可用。当时新建临时库里的声明尚不可见。到本轮声明可见时，两路报价均陈旧。没有用于推断事件日反应。 |
| 已知限制 | 这些资料已参与开发，存在后见知识。11 月 30 日的原库和 CSV 仍缺失。[P1 的补核项目](p1-acceptance.md)保持原状态。无新增采集或模型调用。 |

首版复核材料在获准环境另存。JSON 卡片的 SHA-256 为 `794f87a6649e82a38de5504448cdc3ba2ba495db667265b0b6b8436309665965`，附相邻反例的 Markdown 为 `25a4ed313b5458a44851fe6ce274757e85fee8a9c43328cc1dfbb6c67688a420`。两份摘要只用于核对原件，不能代替人工意见或预测审批。重跑时可用时钟会变化，不能要求整份新卡与首版逐字节一致。

每批均按以下四个场景独立联读。依据当前写入时钟重建临时库，不能沿用其他运行或历史归档的时间。共 9 次阻断、3 次调查、0 次候选。

| 审阅截止点与输入 | 声明引用 | 每批结果 |
| --- | --- | --- |
| 本批最后一次实测 | 无 | 必需声明缺失，阻断 |
| 临时归档可用前 1 微秒 | 无 | 必需声明缺失，阻断 |
| 归档可用时仍传旧快照 | 第 1、2、5 段 | 行情快照与审阅时刻不一致，阻断 |
| 归档可用时重建快照 | 第 1、2、5 段 | 两路陈旧，只能调查 |

用[固定输入工具](../../tools/review_p3.py)可复验最后一批的第四种场景。退出码 0 仅表示生成调查卡，预测、提案摘要和工具记录的审核意见均为空。缺件返回 2，校验失败返回 1。真实原件须另行获准持有，仓库仅提供固定摘要、方法与合成测试。

## 登记流程验证了什么

1. [工作台](p3-workspace.md)复用 [#16 学习协议](https://github.com/lse872317312010/QuantOs/pull/16)，核对单一候选、引用、反证、基准和时点。完整提案绑定输入、规则、模型、提示、概率、事件和期限。候选置信度、决策分和优先级只用于审阅排序。必要证据缺失、风险检查异常或否决均不能被高分覆盖。
2. 使用[临时演练](../../tools/probe_p3_registration.py)模拟首版、重试、冲突、缺件、否决、修订和撤回。7 次操作只产生 3 个可恢复事件。另以 [真实接口联测](../../tests/test_workspace_forecast.py)核对原候选快照、卡片和 SQLite 内容。演练中的审批人、时间和概率均为合成。
3. 在事先选定的一个 [ForecastJournal](../../src/quantos/decision/registration.py) 中持久登记。首次写入在取得写锁后核对当前 UTC 时间严格早于提案截止点。已有成功请求在截止后原样重试，返回原回执。修订绑定前一版 ID 和登记摘要，撤回保留原件与原因。
4. [登记回归](../../tests/test_p3_registration.py)覆盖并发竞争、提交前后进程中断、未来证据、跨库混用、时钟倒退、期限不一致和备份恢复。恢复需要独立保存的完整有序回执。快照 JSONL 用于回看候选。摘要无法鉴别审核者身份，也无法抵御同时改写登记库和外部回执的行为。
5. 当前本地流程已有可重试事务和可重放状态，没有发现需要另引入 LangGraph 的编排缺口。外部身份核验、可信时钟和输入是否仍有效由调用方负责。没有部署或生产写入。

### 给首版留下独立意见

要判断的是谁、在什么时间、针对哪两份原件留下了什么意见。不能用重建的临时归档替换当时的卡。请只在获准环境操作，原件、生成页和意见都留在仓库外。从源码根目录运行 [P3 审阅工具](../../tools/p3_opinion.py)，使用 Python 3.12 标准库，无需安装行情或回测依赖。

```bash
python tools/p3_opinion.py --card /path/to/QuantOs-P3-Hypothesis-v1.json \
  --brief /path/to/QuantOs-P3-Hypothesis-v1.md --form /path/to/QuantOs-P3-v1-review.html
```

1. 工具使用[与 P2 共用的读取检查](../../tools/review_inputs.py)，核对原件长度和上方两个固定摘要。只新建 HTML，不覆盖文件。没有原件或内容不符时停止，不产生意见。
2. 审核者打开自己核对过的本地页面，阅读假设、反例及出处，选择保留观察、退回修改或否决，填写姓名或可回查代号及理由。两栏都须包含汉字、字母或数字。没有默认选择。主动下载才生成独立 JSON，另存导出时的 SHA-256。浏览器如不提供摘要，可在受信环境用 `sha256sum` 等工具核算。后续不同意见另存，保留旧件。
3. 复核时使用相同两份原件及本次下载的意见。把 `$DIGEST` 换成另存的 64 位小写十六进制摘要。

```bash
python tools/p3_opinion.py --card /path/to/QuantOs-P3-Hypothesis-v1.json \
  --brief /path/to/QuantOs-P3-Hypothesis-v1.md \
  --verify /path/to/downloaded-opinion.json --sha256 "$DIGEST"
```

退出码 0 表示完成所选操作。复核会核对版本、段落引用、反例定位、意见字段和设备声明的 UTC 时点，拒绝早于草拟或晚于复核时钟的意见。省略 `--sha256` 时 `compared_digest=false`，只能检查格式及材料绑定，不能发现仍符合格式的意见改写。错误返回 1，不回显姓名、意见或文件路径。工具不验证签名、身份、实际阅读行为或设备时钟。仍须人工经可信渠道核对作者和内容。意见文件没有预测审批效力，不写入预测登记库，也不能作为阶段验收凭证。

## 代码与检查

依据主线 C15 逐项复核受审提交、独立审查、分支检查和合并树。下表给出每次合并的主线检查。测试数按版本列示，不能相加。

| 变更 | 合并提交 | 独立审查 | 主线 Ruff 和测试 |
| --- | --- | --- | --- |
| [#135 保留独立风控与必要证据](https://github.com/lse872317312010/QuantOs/pull/135) | [`bb3c35c`](https://github.com/lse872317312010/QuantOs/commit/bb3c35ca9aec0a9a3af7f852143e1d8a3dc03851) | [`f7235cf`](https://github.com/lse872317312010/QuantOs/pull/135#issuecomment-8002985182) | [通过 1,158 项](https://github.com/lse872317312010/QuantOs/actions/runs/51401308282/job/158821081285) |
| [#136 恢复时核对时钟与期限](https://github.com/lse872317312010/QuantOs/pull/136) | [`1cc375f`](https://github.com/lse872317312010/QuantOs/commit/1cc375f66e5189db785f426f4e945a2de645f432) | [`e7f66f3`](https://github.com/lse872317312010/QuantOs/pull/136#issuecomment-8003010007) | [通过 1,163 项](https://github.com/lse872317312010/QuantOs/actions/runs/51401707014/job/158822458296) |
| [#137 绑定首次提交截止点](https://github.com/lse872317312010/QuantOs/pull/137) | [`bf290f2`](https://github.com/lse872317312010/QuantOs/commit/bf290f2cf26b018db125b58b77be9bf93931aba7) | [`9d59a88`](https://github.com/lse872317312010/QuantOs/pull/137#issuecomment-8003282517) | [通过 1,169 项](https://github.com/lse872317312010/QuantOs/actions/runs/51403161169/job/158827587960) |
| [#138 连接工作台与登记库](https://github.com/lse872317312010/QuantOs/pull/138) | [`93dd3f9`](https://github.com/lse872317312010/QuantOs/commit/93dd3f92c585d19ea8c01e3d4832659a0aebaca1) | [`4e2f238`](https://github.com/lse872317312010/QuantOs/pull/138#issuecomment-8003501478) | [通过 1,176 项](https://github.com/lse872317312010/QuantOs/actions/runs/51404700634/job/158832918667) |
| [#139 真实调查卡离线复验](https://github.com/lse872317312010/QuantOs/pull/139) | [`4d09914`](https://github.com/lse872317312010/QuantOs/commit/4d099147f6c43c72adc30cf1647ba66675c29da1) | [`452f44a`](https://github.com/lse872317312010/QuantOs/pull/139#issuecomment-8003731057) | [通过 1,182 项](https://github.com/lse872317312010/QuantOs/actions/runs/51405723410/job/158836485373) |
| [#140 隔离退出字段冲突](https://github.com/lse872317312010/QuantOs/pull/140) | [`8dd92b3`](https://github.com/lse872317312010/QuantOs/commit/8dd92b363558fd291e8f20ae7b1cd5dbb0bb37bf) | [`7455e0a`](https://github.com/lse872317312010/QuantOs/pull/140#issuecomment-8003881506) | [通过 1,196 项](https://github.com/lse872317312010/QuantOs/actions/runs/51406727600/job/158839993021) |
| [#141 报告可用时刻下界](https://github.com/lse872317312010/QuantOs/pull/141) | [`d9d56e3`](https://github.com/lse872317312010/QuantOs/commit/d9d56e3cd58159f8af846f8c44a7f34f5b65d04d) | [`843a498`](https://github.com/lse872317312010/QuantOs/pull/141#issuecomment-8004038586) | [通过 1,201 项](https://github.com/lse872317312010/QuantOs/actions/runs/51407827993/job/158843795401) |
| [#142 核对配对标的和接收时间](https://github.com/lse872317312010/QuantOs/pull/142) | [`d5b6e84`](https://github.com/lse872317312010/QuantOs/commit/d5b6e84e300ccd84480b011e140c8474d44e6317) | [`49882d2`](https://github.com/lse872317312010/QuantOs/pull/142#issuecomment-8004241648) | [通过 1,238 项](https://github.com/lse872317312010/QuantOs/actions/runs/51409118461/job/158848291862) |

最后三项为既有正确性回归及后续实验准备。已阻断[旧退出字段和跨日污染](../research/003-forward-outcomes.md)，[报告可用时刻](../research/008-research-promotion-gates.md)保留精确的有效采样时间，[配对导入](analytical-data-plane.md)核对标的原文及接收列。历史撮合仍按毫秒键。5 个合成边界对照中有 2 个改用微秒会选到不同结果，不能将这套历史标签直接当作精确前向结果。未使用真实输入运行 P4 实验或采纳新规则。

## 真实流程的两个待办

- **审核假设。** 单独保留审核材料版本、原文定位、反例、审核者、时点和意见。待观察、退回或否决均不签发预测回执。
- **审核具体预测。** 仅在权限范围内出现新鲜、合格、风险允许的候选时，基于当时可用的材料提出完整预测。人须核实提案、有效期与当前输入，明确同意该版本。若输入已变或截止点已到，停止首次写入。成功后独立保存回执，核对原件和备份恢复。不得回填登记时刻。

[逐条复算历史审核时效](../research/p3-review-timing.md)显示，三批留存行情的 46 次双路健康观测中，有 24 次距新鲜度边界不足 2 秒。该上限未扣除读写和人工审核耗时。5 秒假设的观察期从实际登记后才开始，不是可用的审核时间。

上述证据齐备后，再由所有者按[路线图](../../ROADMAP.md)和[系统架构](system-platform.md)决定 P3 验收。阶段验收、运行授权和交易权限分别处理。需要回退时暂停受影响的写入，保留原始材料、旧报告、登记和独立回执。按 PR 回退实现，在新目录从已核实原件重建，禁止用不认识新约束的旧版写入。
