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
