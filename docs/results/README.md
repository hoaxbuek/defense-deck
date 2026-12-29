# 评测与证明链

所有数字均来自本仓库的可运行脚本；历史关键报告同步到本目录，最新可复现原始产物保存在 `var/eval-v2/`（本地运行目录，不提交 Git）。

## 自动与人工评测

- 合成用例：10/10 结构通过
- 真实 arXiv：10/10 结构通过（2026-12-20 扩展集，新增 BERT、CLIP）
- 内部人工初评：仅原 8 篇已填，平均加权总分 **2.55/5**，通过 **0/8**
- 维度均分：证据忠实度 2.50、叙事结构 2.75、页面可读性 2.13、预答辩质量 3.63、可直接使用度 1.88

这说明自动指标（引用覆盖、QA、溢出）只能证明“流程完整”，不能证明“答辩好看”。10 篇结构报告保存在 `var/eval-v2/real-report.json/.md`，记录代码 commit/dirty、Python、核心源码 SHA-256，以及每篇 PDF/证据缓存的输入 SHA-256。它使用离线 Heuristic Writer；人工初评仍只覆盖原 8 篇，主要问题是原文摘录、图表占位和排版可读性。详见 [real-eval.md](real-eval.md) 与 [human-score.xlsx](human-score.xlsx)。

![人工评分](../images/human-scores.png)

## 单 Agent vs 多角色 Writer（历史单次基线）

3 篇真实论文、同一大纲、同一模型、每种模式 1 次：

| 模式 | 失败率 | 成功运行平均时延 | 成功运行质量分 | 失败计零质量分 | 平均 token |
| --- | ---: | ---: | ---: | ---: | ---: |
| 单 Agent（1 次调用） | 33% | 52.09s | 0.975 | 0.650 | 5,042 |
| 多角色并行（11 次调用） | 0% | 48.58s | 0.937 | 0.937 | 18,298 |

结论：多角色并没有在“成功运行质量”上碾压单 Agent，但把 RAG 长 deck 的一次性 JSON 失败率从 1/3 降到 0/3，并在失败计零时明显更稳；代价是约 3.6 倍 token。详见 [writer-baseline.md](writer-baseline.md)。

### 双模型重复矩阵（2026-12-20）

实际范围为 **2 篇（Attention、RAG）× 2 模型 × 2 模式 × 2 trials = 16 次运行**，不是 10 篇全集在线评测。共 **9 成功、7 失败**；失败计入时延、Token 和失败计零质量分，没有用重试覆盖失败记录。

| 模型 | 模式 | 运行 | 失败率 | 全量平均时延 | P95 | 成功质量分 | 失败计零质量分 | 平均 token |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| qwen3.8-flash-next | 单 Agent | 4 | 0% | 33.44s | 60.01s | 0.975 | 0.975 | 5,877 |
| qwen3.8-flash-next | 多角色并行 | 4 | 25% | 38.36s | 45.54s | 1.000 | 0.750 | 17,419 |
| deepseek-flash-3 | 单 Agent | 4 | 100% | 240.08s | 240.10s | - | 0.000 | 0 |
| deepseek-flash-3 | 多角色并行 | 4 | 50% | 485.59s | 806.97s | 1.000 | 0.500 | 12,842 |

7 次失败包括 6 次 DeepSeek 读取超时和 1 次 Qwen VisualAgent 429 限流。9 份成功运行的 `deck.json` 均已逐文件核验存在，16 条结果都带 PDF/证据缓存 SHA-256，报告中的 10 个源码哈希也与执行结束时的文件匹配。

这组小样本只能说明本次供应商/模型/超时配置下的表现：Qwen 单 Agent 4/4 最稳，多角色并行受到一次限流；DeepSeek 单 Agent 4 次均在约 240 秒超时，多角色仅 RAG 的两次成功。规则质量分不是外部答辩评分，样本量也不足以做普遍模型排名。原始报告：`var/eval-v2/writer-matrix.json/.md`，deck：`var/eval-v2/writer-runs/`。

## 串行 vs 并行 Writer（历史单次基线）

2 篇真实论文、每种模式 1 次，固定 3 个 Worker：

| 模式 | 失败率 | 平均时延 | 质量分 | token/次 |
| --- | ---: | ---: | ---: | ---: |
| 串行（1 Worker） | 0% | 139.95s | 0.975 | 18,322 |
| 并行（3 Worker） | 0% | 50.41s | 1.000 | 18,342 |

- 时延加速比：**2.78x**
- 证据一致性：0.969
- 结构一致率：0.875
- 内容词面一致性：0.442（模型生成有随机性，不能把它当成并行导致的退化）

详见 [parallel.md](parallel.md)。

## 自动修订闭环

离线复现：S02 初始 2400 字单条要点触发 QA 溢出，`RevisionLoop` 只重写 S02，round-01 重新渲染后 QA 阻塞从 1 降到 0。

![修订前后](../screenshots/revision-before-after.png)

## 表格 → 图表基准

当前 8/8 通过，覆盖双层表头、百分比、稀疏值、密集表和非结果页。详见 [chart-benchmark.md](chart-benchmark.md)。

扩展的 `evals/table_benchmark.py` 另有 28 个整理用例（合并/多行表头、稀疏值、百分比、科学计数法、密集表、非结果页、图表类型和系列选择），当前 28/28 通过，并按 `decision`、`header_depth`、`chart_type`、`series`、`categories`、`values` 字段报告通过率；`--cache-dir` 可在真实缓存表格上做观察性统计。

> 这是图表规划正确率，不是 PDF 表格 OCR 的字形准确率。

## Claim 级语义证据校验基准（2026-12-23）

自建 16 条带标签 claim（6 条支持，含派生差值；10 条数值矛盾、方向错误、越界外推、首创性夸大等）：

| Profile | 精确标签率 | 坏 claim 阻断率 | 误拦好 claim | 完整完成 |
| --- | ---: | ---: | ---: | --- |
| 离线数值基线 | 0.250 | 0.400 | 0 | False（仅做数值） |
| `qwen3.8-flash-next` 3 trials 均值 | **0.9792** | **1.000** | **0** | **True（3/3）** |
| `qwen3.8-flash-next` 3 trials 最低 | **0.9375** | **1.000** | **0** | **True（3/3）** |

`partial`（部分支持/范围夸大）与 `unsupported/contradicted` 同样阻断导出，因为它们都要求收窄或改写原句；只有 `unverified` 默认非阻塞。模型 `reason` 出现未转义双引号时，只恢复结构化 verdict 和 evidence_ids，仍严格检查 claim 覆盖和证据归属。

原始报告：`var/claim-audit/report.json/.md`；保留的早期失败/策略演进报告为 `report-before-json-recovery.json`（坏 claim 阻断率 0.600）与 `report-before-partial-block.json`（3 trials 阻断率均值 0.967、最低 0.900）。
