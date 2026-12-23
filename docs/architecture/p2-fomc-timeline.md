# 在同一截止点查看 FOMC 声明和修订

同一段号在修订后可能指向不同内容。要核对当时正在使用的版本和已经撤下的说法，可从[权威归档](../../src/quantos/data/fomc.py)生成一份临时时间线。输入是已经打开的 `FomcArchive`、规范声明 URI 和带时区的审阅时刻。不查询网络或预测记录。

```python
from quantos.evidence.fomc import fomc_timeline, resolve_fomc_link

view = fomc_timeline(archive, uri, cutoff)
current = view.active
for ref in current.citations:
    evidence = resolve_fomc_link(archive, ref.link, as_of=view.as_of)
    print(ref.paragraph, ref.link.evidence_id, evidence.metadata["version_id"])
```

- `entity` 是联邦公开市场委员会。每个 `event_uri` 对应一次声明发布，`revision` 和 `supersedes_version_id` 描述该事件的修订关系。内容相同的不同段落保留不同引用。
- `valid_at` 取这一版的公开发布时间，仅指发布这项观察。实际政策生效日、投票过程和市场反应须另证。可用于研究的起点 `available_at` 取发布、首次接收、记录三者的最大值。三个原始时钟均在 `ref.link` 中。
- `history` 按修订顺序只列截止时已经被替换的版本。它们当时作为当前版本的区间为 `[available_at, superseded_at)`。同时可见时以修订序号最大的为准，其余仍可精确回读。尚未可见的下一版不会提前填入替换时刻。
- 源引用保持 `OBSERVATION / CONTEXT`。时间线不带原文。授权的本机审阅可通过上例的 `evidence.summary` 查看[原段](p1-fomc-citations.md)。相同来源的多版或多段只计一个来源家族。支持、反对和解释须关联到具体问题。

DuckDB 归档的时间精度为微秒。提供的发布与接收时刻若含不足 1 微秒的尾数，[写入检查](../../tests/test_fomc_precision.py)会拒绝，避免把尚未到期的记录提前暴露。微秒对齐的时刻仍可写入。已有档案不会改写，曾经丢失的精度只能回查原始时钟。

[投影](../../src/quantos/evidence/fomc.py)通过一条 DuckDB 查询读取可见链，最多 8 版，每版 8,192 字节和 16 个非空段。无可见版本、超限、修订链损坏或提取版本不支持时停止，不返回截断结果。计时与限额只作用于本次查询。投影可丢弃后从原库重建，不能恢复缺失的原件。运行 `pytest -q tests/test_fomc_timeline.py` 可检查[合成场景](../../tests/test_fomc_timeline.py)。
