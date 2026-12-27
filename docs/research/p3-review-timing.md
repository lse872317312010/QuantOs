# 配对报价到达时，人工审核最多还剩多久？

[SPYBUSDT 假设 v1](020-p3-hypothesis.md)要求双路健康、绝对基差非零。5 秒观察期从实际登记后才开始。若固定当时的报价，只考虑新鲜度，到哪一微秒两路还同时健康？这个上限还要容纳处理、展示、阅读和取得写锁的时间。新报价、修订或其他阻断可能更早终止审阅。

## 本地复算

使用 Python 3.12 和项目开发、研究依赖。每次只读一个获准留存、已经结束的 SPYBUSDT 采样批次。请使用本地普通文件，不接受指向文件的符号链接。按[配对导入规则](../architecture/analytical-data-plane.md#replaying-existing-captures)提供原始 CSV，最多 128 KiB、32 列和 512 条数据。已有 [#62 原件](015-p1-stream-replay.md)时，先按该文核验原包，取其中同一份 `observed.csv` 在仓库外复算。

```bash
PYTHONPATH=src python tools/p3_review_timing.py /path/to/observed.csv
python -m pytest -q tests/test_p3_review_timing.py
```

[工具](../../tools/p3_review_timing.py)用临时目录中的原字节副本、DuckDB 和 Parquet 重建数据，退出即清理。返回 0 表示生成历史诊断。返回 1 表示文件、批量上限、标的、未来可用时刻、必要报价或计算等有误，不返回部分结果。参数用法错误返回 2。按 `csv_sha256` 和从 1 起算的 `capture_sequence` 回查原件。摘要本身不能证明接收历史，CSV 外的未配对回调及连接状态要另查采集日志。

## 怎样读每一条

[导入器](../../src/bstocks_alpha/data_plane.py)确定 `available_at`，保留采样微秒，并计入晚到的可用时间。用该 UTC 时刻重建两路快照，按[严格配对规则](../../src/bstocks_alpha/evidence.py)核对同一采样、可用时间和质量，复算买卖中间价相对参考价的基差。只读取当时已可见的版本，后继采样不参与这一条的时限计算。

`health` 依次对应盘口、参考价，两路分别从本地盘口接收和参考价生效时刻计龄。现有[质量规则](../../src/quantos/data/quality.py)下，两路各自年龄恰为 3 秒仍健康。对双路健康的观测，用相同两条事件复核 `healthy_through` 当刻仍健康，后 1 微秒至少一路陈旧。`freshness_us` 是从共同可用到该点的整数微秒数。

| 状态 | 对应样本 | `review_upper_bound_us` |
| --- | --- | --- |
| `UNPAIRED` | 无可验证的共同可用时刻，或至少一路选中其他采样 | 空，不借用上一对 |
| `STALE` | 共同可用时至少一路已陈旧 | 空 |
| `ZERO_BASIS` | 双路健康，基差为零 | 空 |
| `AT_BOUNDARY` | 双路健康，基差非零，已到最后健康微秒 | 0 |
| `TIME_REMAINING` | 双路健康，基差非零，距时效边界仍有余量 | 等于 `freshness_us` |

## 固定样本复核

[三批留存行情](015-p1-stream-replay.md)中，83 对里有 37 对在共同可用时仅盘口陈旧。合并其余 46 对的 `freshness_us`，中位为 1,836,712 微秒，11 对不足 1 秒，24 对不足 2 秒。`healthy_pairs` 统计每批所有双路健康观测，包括零基差和边界样本。`healthy_nonzero_pairs` 仅统计双路健康且基差非零的样本，保留时效上限为 0 的记录。某组没有合格样本时，最小、中位及最大值为 `null`。偶数条的中位数可能有半微秒，计数按原值严格小于对应时长。

这些历史材料已经用于开发。没有测量人工耗时、评价预测或生成标签。工具不联网，不打开预测登记库，不签发审核、登记或交易许可。[工作台](../architecture/p3-workspace.md)仍需独立审核具体提案，首次登记在取得写锁后取时须严格早于另行指定的 `register_before`。时效上限不会自动设置该期限。回退时停止使用此工具，保留原件。
