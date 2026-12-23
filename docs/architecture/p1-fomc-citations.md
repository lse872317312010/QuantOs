# 从已保存的引用重读 FOMC 原段

复盘时，声明可能已经修订，原来的段号也可能指向另一段。[来源适配器](../../src/quantos/evidence/fomc.py)的 `resolve_fomc_link` 只需要可信的本地声明归档、已保存的 `EvidenceLink` 和当时的审阅截止点。返回的 `Evidence` 包含原段文字、段号、正文版本、提取版本和来源时钟。

```python
from quantos.evidence.fomc import resolve_fomc_link

row = resolve_fomc_link(archive, link, as_of=review_cutoff)
print(row.metadata["version_id"], row.metadata["paragraph_number"], row.summary)
```

[归档](../../src/quantos/data/fomc.py)按来源 URI、正文摘要和截止点读取精确版本，检查该版及前版的修订链。程序按原提取规则逐段重算证据 ID，同文的两段也能区分。发布、首次接收、记录时刻和来源家族必须全部匹配。只看 ID 与可用时刻会漏掉一种错配，例如首次接收时间相差一秒，但两次都早于记录时间。缺失、尚未可用或校验不符时停止回读，不改取最新稿。

如果在[离线登记演练](../research/011-registration-rehearsal.md)中复查，使用已核对的登记事件内 `proposal.as_of`。假设可以把观察用作支持或反证，源段本身始终按 `OBSERVATION / CONTEXT` 展示。下面的 `index` 指定假设引用列表中的 FOMC 项。

```python
import json
from datetime import datetime

from quantos.evidence.fomc import resolve_fomc_link
from quantos.learning import EvidenceLink, EvidenceRole, KnowledgeKind

proposal = json.loads(entry.payload)["proposal"]
raw = proposal["hypothesis"]["evidence"][index]
for field in ("published_at", "first_seen_at", "recorded_at"):
    raw[field] = datetime.fromisoformat(raw[field])
raw["kind"], raw["role"] = KnowledgeKind(raw["kind"]), EvidenceRole(raw["role"])
link = EvidenceLink(**raw)
review_cutoff = datetime.fromisoformat(proposal["as_of"])
row = resolve_fomc_link(archive, link, as_of=review_cutoff)
```

从仓库根目录运行 `pytest -q tests/test_fomc_links.py`。[演练](../../tests/test_fomc_links.py)使用合成正文和模拟审核，重开 SQLite 登记与 DuckDB 归档后核对原段。回读不能证明归档真实性、审核者身份或提取实现从未变化。核对真实样例仍需[原件、独立段落摘要和人工抽查](../research/014-p1-pair-replay.md)。

## 登记前核对知识类别

[登记演练](../../src/quantos/decision/registration.py)在生成审核指纹和登记前都会比对候选证据的 `metadata["kind"]` 与引用的 `EvidenceLink.kind`。同一段 FOMC 原文的类别始终是观察。假设可以选择支持、反对或背景角色。若要提出解释或因果假设，应另行记录推断，保留原观察的引用。

旧适配器未提供 `kind` 时仅兼容 `OBSERVATION`。显式空值、未知类别或不一致的类别都会被拒绝。自定义适配器应在生成候选快照前，按实际来源将 [KnowledgeKind](../../src/quantos/learning.py) 的值写入证据元数据。统计关联应写入 `metadata["kind"] = KnowledgeKind.STATISTICAL_ASSOCIATION.value`，引用使用 `kind=KnowledgeKind.STATISTICAL_ASSOCIATION`。解释和因果假设分别使用 `INTERPRETATION` 和 `CAUSAL_HYPOTHESIS`。使用不同角色不改变这些类别。

检查只确认引用与候选证据的声明一致。若两者同时标错，仍需独立核对原始来源、候选快照及统计计算。已有登记按原样保留，不重写、不重新评价。再次提交不合规的旧请求也会被拒绝，可通过原登记回执查阅历史。
