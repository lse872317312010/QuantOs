# P1 Federal Reserve FOMC 声明溯源

[Issue #23](https://github.com/lse872317312010/QuantOs/issues/23) 记录了首期来源评估与真实数据验收条件。[2026-11-30 所有者批准](https://github.com/lse872317312010/QuantOs/issues/23#issuecomment-7266784304)限定为公开、低频、无账户的只读声明正文。源归属为 Board of Governors of the Federal Reserve System。按 Board 网站条款，除单独标注外，复制或传播需注明来源。归档范围限于获准声明正文的原始 HTML 字节和溯源元数据。入库前由操作人核对正文边界、署名、发布时刻与许可，排除网页模板、徽标、第三方材料和外链资源。 [Board 网站许可](https://www.federalreserve.gov/disclaimer.htm)

## 实际获取记录

2026-11-30T02:16:48.149809Z 从该 Windows 工作树向批准的规范 URL 发出一次公开 HTTPS GET，禁止重定向，无账户、密钥或重试。Python `urllib.request` 在打开响应时抛出完整异常消息 `urllib.error.HTTPError: HTTP Error 403: Forbidden`。真实正文缺失，`first_seen_at`、`recorded_at`、SHA-256 和原文保存位置均缺失。Issue 中记载的发布时刻为 2026-10-28T18:00:00Z。 [请求的官方声明](https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm)

现有工作树与主仓库的本地数据目录未找到可用的同期 bStocks 采集或 Parquet 数据。同期行情关联缺失，未发起行情请求。真实正文存档、人工定位核对与同期行情关联仍是 P1 验收阻断项。

## 本地接口

`FomcArchive.record` 接受人工核对过的 UTF-8 正文片段，按原始字节计算 SHA-256 并保存。输入应为直接从响应截取的完整连续 HTML 段落，保留原始字节、实体和换行。操作人在完整接收时捕获真实 UTC `first_seen_at`，归档在写入时取得 `recorded_at`。正文片段 SHA-256 是版本 ID。规范 URI 与版本 ID 共同定位 DuckDB 表 `quantos_fomc_statements` 中的原始 BLOB。文件位于仓库忽略的 `data/` 目录，原文和版本元数据同一事务写入。行情继续由现有 Parquet 目录和 `AnalyticalCatalog.query_as_of` 读取。

归档比较前将时钟转为 UTC，按 `max(published_at, first_seen_at, recorded_at)` 控制可见性。新哈希的修订须显式引用当前版本，冲突写入由 DuckDB 唯一约束拒绝。相同 URI 和哈希的重试返回已有记录，保留原始时钟和版本关联。相同字节再现也复用原记录。可按截止点获取当时最新版本，或加上版本 ID 回读精确引文。

`FomcStatementEvidenceProvider` 在现有 `EvidenceEngine` 中按规范 URI 和从 1 起算的段落序号读取。生成的 `Evidence` 是背景观察，方向分为零。定位包括版本 ID、段落序号和 `fomc-html-paragraph-v1` 提取版本。`EvidenceLink` 在登记时保留相同的来源家族，使共同来源的转载在 `HypothesisSpec.source_family_count` 中只计一次。现有适配器仅登记官方声明 URL。缺失、不可用或哈希不符通过 `EvidenceFailure` 降级。发生故障的必需提供方应通过调用方已有的风险阻断处理。

## 可重读的合成样例

在已安装 `.[dev,research-core]` 的工作树运行以下 Python。输入是合成段落，独立使用 `data/p1-fomc-synthetic.duckdb`。输出会记录本次运行时刻。精确回链用引文版本，即使后续追加修订也指向同一正文位置。

```python
import json
from datetime import UTC, datetime, timedelta

from quantos.data import AnalyticalCatalog
from quantos.data.fomc import FomcArchive
from quantos.evidence.fomc import FomcStatementEvidenceProvider

path = "data/p1-fomc-synthetic.duckdb"
uri = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm"
archive = FomcArchive(AnalyticalCatalog(path))
seen = datetime.now(UTC)
published = seen - timedelta(days=1)
first = archive.record(
    uri, b"<p>Synthetic statement.</p><p>Synthetic value: A.</p>",
    published_at=published, first_seen_at=seen,
)
provider = FomcStatementEvidenceProvider(archive, uri, 2)
evidence, = provider.collect_evidence(instrument="SYNTHETIC", as_of=first.available_at, context={})
revised = archive.record(
    uri, b"<p>Synthetic statement.</p><p>Synthetic value: B.</p>",
    published_at=published, first_seen_at=datetime.now(UTC),
    supersedes_version_id=first.version_id,
)
meta = evidence.metadata
reopened = FomcArchive(AnalyticalCatalog(meta["raw_storage_path"]))
cited = reopened.as_of(uri, revised.available_at, version_id=meta["version_id"])
assert cited.paragraph(meta["paragraph_number"]) == evidence.summary == "Synthetic value: A."
assert reopened.as_of(uri, revised.available_at).paragraph(2) == "Synthetic value: B."
print(json.dumps(meta, indent=2))
print(json.dumps({"version_id": revised.version_id, "supersedes": revised.supersedes_version_id}))
```
