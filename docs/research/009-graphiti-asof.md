# P2 离线实验 · 在某一时刻可以引用哪版证据

本实验对应 [路线图 P2](../../ROADMAP.md) 和 C03–C07、C12–C16。要核对的判断是，一份后来才接收的材料，能否被系统错误地引用到过去。实验时 P1 尚未验收，后续决定见 [P1 验收记录](../architecture/p1-acceptance.md)。实验不接入决策、评分或采集服务，不构成对后端或 P2 的采纳。

## 选择与边界

| 组件 | 实测版本 | 许可与作用 |
| --- | --- | --- |
| [Graphiti](https://pypi.org/project/graphiti-core/0.32.1/) | graphiti-core 0.32.1 | Apache-2.0。使用 EntityNode、EntityEdge 和带时间过滤的一跳检索。 |
| [Relate](https://pypi.org/project/relate-db/1.0.1/) | relate-db 1.0.1 | Apache-2.0。Graphiti 这个版本的 relate 可选项指定的嵌入式后端。图在单个进程内，关闭后销毁。 |
| [QuantOs 归档](../architecture/p1-fomc-provenance.md) | DuckDB 1.5.6 | 继续由 FomcArchive 提供原文与权威版本。EvidenceLink 保留时钟和共同来源。 |

在这个固定问题上，直接查归档足以确定可用版本。图仅用于实测引用检索和修订后的反证保留。每轮只读取一份固定正文或两版合成片段，最多 8 个引用，一跳，检索上限多取 1 条用于发现溢出。无向量、模型、远程图服务或常驻进程。没有改动项目依赖。只为核对候选执行一次性独立安装。生产接入前须另评估数据规模、平台兼容、维护与退出方案。

## 方法与预期

1. [实验程序](../../tools/probe_p2_graphiti.py) 在临时 DuckDB 写入样本。真实模式只接受 P1 归档的 1,182 字节正文，SHA-256 为 `c1a58ed9cf669a729807068c3d0eb8c903a6886d25f78aa7c6a00534a2b2552b`。每次使用本次读入与记录时刻。正文不写入图或终端输出。
2. 一条边指向一个指定版本的段落。实验以声明的发布时间作为该观察的 `valid_at`，用 QuantOs 三时钟最大值设置关系的逻辑 `created_at`。两个字段在这里对应不同的问题。前者单独查询只用于暴露偏差。后者决定哪些历史版本已被系统知道。图实际构建时间不冒充原始接收时间。
3. 将 Graphiti 返回的 ID 集合和元数据与固定清单逐项对照。按截止点向归档查询当前版，验证段落回链。集合不完整、重复、过早命中、来源或角色不符、归档损坏均应失败。旧版保留在历史中，当前引用只取生效版本。关闭内存图，重新打开临时归档，以同一组版本、段落和固定角色重建，再比较所有输出帧。
4. 合成样本在独立临时库借用 FOMC 适配器，输出标注为 synthetic。支持和反对标签是预先写定的测试输入，修订后撤回支持并保留反证。真实材料的第 1、2、5 段都只标为背景。三段出自同一来源，不会变成三份独立证据。

## 本地复验

在仓库根目录使用 Python 3.12，以空白环境运行。安装时需访问包仓库。下面的运行命令针对 Linux，隔离常用凭证、关闭遥测和 dotenv 读取，每次最多 60 秒。不要提供账户密钥。以下目录可在复验结束后丢弃。

```bash
python3.12 -m venv /tmp/quantos-p2-lab
/tmp/quantos-p2-lab/bin/python -m pip install --only-binary=:all: 'graphiti-core[relate]==0.32.1' 'duckdb==1.5.6'
/tmp/quantos-p2-lab/bin/python -m pip check
env -i PATH=/usr/bin:/bin PYTHONPATH="$PWD/src" GRAPHITI_TELEMETRY_ENABLED=false PYTHON_DOTENV_DISABLED=1 OPENBLAS_NUM_THREADS=1 RAYON_NUM_THREADS=2 timeout 60 /tmp/quantos-p2-lab/bin/python tools/probe_p2_graphiti.py
```

如已在本机保存获准的正文，在最后一条命令末尾追加 `--body /path/to/p1-fomc-body.txt`。不接受完整网页或其他文档。默认 CI 在现有研究环境执行 `pytest -q tests/test_p2_graphiti_probe.py tests/test_fomc_provenance.py`，用固定返回对象验证引用与时间边界，不安装图依赖。上面的独立命令才会实跑上游。具体写入时间每次不同，比较相对边界、版本、证据 ID、角色和来源数。

## 2026-12-12 复验结果

| 独立样本与截止时刻 | 仅按发布筛选 | 按可用时刻筛选 | 当前有效 | 独立来源 |
| --- | ---: | ---: | ---: | ---: |
| 合成 · 首版前 1 微秒 | 4 | 0 | 0 | 0 |
| 合成 · 首版写入 | 4 | 2 | 2 | 1 |
| 合成 · 修订前 1 微秒 | 4 | 2 | 2 | 1 |
| 合成 · 修订写入 | 4 | 4 | 2 | 1 |
| P1 正文副本 · 本次写入前 1 微秒 | 3 | 0 | 0 | 0 |
| P1 正文副本 · 本次写入 | 3 | 3 | 3 | 1 |

两次独立运行的重建结果均一致。3 个真实段落的 ID 与 P1 离线清单一致。Linux x86-64、Python 3.12.16 上两次冷启动运行各约 2.1 秒，单进程峰值 RSS 约 179 MiB，独立环境约 235 MiB。未调用模型或付费接口。计算与下载未单独计费核算。仅为小样本单次测量。

本次只检验指定段落的精确检索，不能证明开放式反证召回、海量索引性能或模型无后见偏差。反证的语义识别、失败案例与替代解释的检索尚待单独评估。保留直接归档查询作为对照。回退时停用实验并移除独立环境即可，任何历史原件均不需要迁移。
