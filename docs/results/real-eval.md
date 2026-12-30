# 答辩 PPT 多 Agent 评测报告

- 用例：8
- 通过：8（100.0%）
- 平均大纲页数：8.0
- 平均预答辩问题：5.0
- 平均引用覆盖：100.0%
- QA 阻塞问题：0
- 溢出轨数：0
- 人工已评分：8
- 人工通过：0（0.0%）
- 人工平均总分：2.55

| 用例 | 通过 | 页数 | 问题 | 引用覆盖 | QA 错误 | 溢出 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| attention | 是 | 8 | 5 | 100.0% | 0 | 0 |
| rag | 是 | 8 | 5 | 100.0% | 0 | 0 |
| react | 是 | 8 | 5 | 100.0% | 0 | 0 |
| lora | 是 | 8 | 5 | 100.0% | 0 | 0 |
| dpo | 是 | 8 | 5 | 100.0% | 0 | 0 |
| flashattention | 是 | 8 | 5 | 100.0% | 0 | 0 |
| self-rag | 是 | 8 | 5 | 100.0% | 0 | 0 |
| toolformer | 是 | 8 | 5 | 100.0% | 0 | 0 |

## 人工评分

| 用例 | 加权总分 | 结论 | 评分人 |
| --- | ---: | --- | --- |
| attention | 3.00 | 需修改 | 内部初评（AI 辅助） |
| rag | 2.80 | 需修改 | 内部初评（AI 辅助） |
| react | 1.50 | 需修改 | 内部初评（AI 辅助） |
| lora | 2.15 | 需修改 | 内部初评（AI 辅助） |
| dpo | 2.80 | 需修改 | 内部初评（AI 辅助） |
| flashattention | 2.80 | 需修改 | 内部初评（AI 辅助） |
| self-rag | 3.00 | 需修改 | 内部初评（AI 辅助） |
| toolformer | 2.35 | 需修改 | 内部初评（AI 辅助） |

> 本表人工评分为内部初评（AI 辅助），用于验证评分和合并链路，不等同外部答辩评委的独立评分。

---

## 附：自动 8/8 与人工 0/8（均分 2.55、`react` 1.50）倒挂的代码层归因

> 归因日期：2026-12-30。**上方所有自动指标与人工评分原样保留、未做任何改动，也未编造任何改进后分数。**
> 以下根因来自代码走读、本地留存的历史评测产物（2026-12-04 的 PPTX 与证据缓存、`human-score.xlsx`）交叉核对与一次 `python-pptx` 内存序列化实验；所有改进方向均为**待人工 / 真实 LLM 复核的代码层假设**。

### 0. 先看两套“通过”口径：判定对象根本不是同一个东西

- **自动通过口径**（`evals/run.py` 的 `evaluate_case`）：页数在 6–12、引用的证据类型覆盖预期类型、预期关键词覆盖 `>= 0.5`、无未绑定/无出处数值论断（后加门禁）、照抄重合率不越限（后加门禁）、`RenderQA(require_screenshots=False)` 无 `ERROR` 阻塞、无溢出页、回执页数一致。它证明的是“流程跑通、引用存在、文字没溢出框”，不证明“内容讲清楚了、页面能上台”。
- **版本口径注意**：本文件表格与 `human-score.xlsx` 是 **2026-12-04 的 8 用例离线快照**（本地留存的 `report.json` 尚无 `verbatim_overlap` / `numeric_grounding` 字段，说明当时 `evaluate_case` 还没有后来加入的照抄率与 claim 数值审计门禁；`evals/real_cases.py` 现为 10 篇扩展集）。该离线分支固定实例化 `HeuristicDirector`、`HeuristicSlideWriter`、`HeuristicExaminer`（`evals/run.py` L174–176），**不调用 `RevisionLoop`**。
- **人工通过口径**（`evals/human.py` L99–103 与 `human-score.xlsx` 公式）：加权总分 `>= 3.5` **且** 五个维度最小值 `> 2`（`total >= 3.5 and min(values.values()) > 2`）。8 篇的“可直接使用度”维度为 **7 篇 2 分、`react` 1 分**（均值 15/8 = 1.875，约 1.88），因此 `min > 2` 一项就把 8 篇全部否决；加权总分最高的 attention 与 self-rag 也只有 `3*0.3 + 3*0.2 + 3*0.2 + 4*0.15 + 2*0.15 = 3.00`，同样低于 3.5。`react` 五维 `(证据 1, 叙事 2, 可读 1, 预答辩 3, 可用 1)` 对应加权 `0.30 + 0.40 + 0.20 + 0.45 + 0.15 = 1.50`，与表中一致。此外评分人是“内部初评（AI 辅助）”，非独立外部评委。

### 1. 代码层根因（共 5 条，均待人工 / 真实 LLM 复核）

#### 根因一：PDF 字体编码乱码与 C0 控制字符全链路无清洗，落盘成 `_x0003_` 字面乱码（直接解释 `react` 1.50）

- **现象与逐环实证**（每一环均已实际验证，非推测）：
  1. 抽取乱码：本地留存的 `react` 证据缓存第 2 页多条证据（EV-004 至 EV-014 等）的 `quote` 与 `summary` 为 `7KRXJKW ...`、`$FW` 类字符串。逐字符做 ASCII 码位 `+29` 偏移即可还原为 `Thought ...`（如 `'K'` 码位 75，`75 + 29 = 104` 即 `'h'`），而空格与数字被映射成 `\x03`、`\x14`、`\x15`、`\x11` 等 C0 控制字符。这是该 PDF 子集字体自定义编码 / ToUnicode 映射错位导致的**文本层抽取乱码**——评分表批注写“OCR 乱码”，但离线评测并未调用 OCR（`table_ocr` 默认关闭），走的是 `LocalPaperExtractor` 的 PyMuPDF `page.get_text("blocks", sort=True)` 文本层。
  2. 清洗漏过控制字符：`paper.py` 的 `_normalize`（L1013–1017）只替换 `\u3000`/`\xa0`、压缩 `[ \t]+`、按 `splitlines()` 切行去空行。`\x03`（ETX）、`\x14`（DC4）等既不被正则 `\s` 匹配，也不是 Python `splitlines()` 的行分隔符，因此原样保留进 `EvidenceItem.quote/summary`；`_summary`（L1113–1127）同样只做 `re.sub(r"\s+", " ", ...)`。
  3. 落盘变成可见乱码串：渲染器把要点写入 PPTX 时，`python-pptx` 会把 XML 1.0 不允许的 C0 控制字符序列化为下划线转义字面量写入 `<a:t>`。内存实验实测：向文本框写入 `"7KRXJKW\x03\x14 QHHG"` 保存后，slide XML 与重新读取的文本都是字面字符串 `7KRXJKW_x0003__x0014_ QHHG`，在 PowerPoint 里直接显示 `_x0003_`。本地留存的历史 `react` PPTX 第 S01、S02、S05 页（共 **3 页**）正文确实含成串 `7KRXJKW_x0003__x0014_...`。
  4. 自动门禁全部放行：`keyword_coverage`（`evals/run.py` L218–228）是在**整份证据库** `evidence.items` 的 `summary + quote` 上匹配关键词子串，不是在生成的幻灯片正文上统计，且只有 `< 0.5` 才判失败（`react` 为 `0.8`，远高于阈值）；`RenderQA` 只检查几何框溢出、重叠与出界，乱码字符串长度正常就不触发任何 `ERROR`。
- **已落地止血与待复核项**：`paper.py`（`_XML_CONTROL_RE` 应用于 `_normalize`、`_summary`、`_clip` 与 DOCX 表格单元格）已落地 XML 非法 C0/DEL 控制字符清洗，并用 `tests/test_extractors.py` 端到端验证落盘 PPTX 不再产生 `_x0003_` 字面乱码（上方 2026-12-04 历史评分表保持原样不改写）。后续仍待复核：对照 `react.pdf` 第 2 页原始页面截图人工确认字体编码错位范围；清理旧证据缓存后重抽并评估不可映射乱码块转图片视觉转录的效果。

#### 根因二：离线写作器不生成原生图表，视觉页退化为文字占位框，而占位只是 warning、QA 又关闭了截图检查

- **现象实证**：本地留存的历史 8 篇 PPTX 共 **64 页**，逐 shape 统计图片（`PICTURE`）、原生图表（`has_chart`）、原生表格（`has_table`）——**三者合计为 0 的页面是 64/64 页，真实视觉对象总数为 0**；其中 **24 页（每篇固定 3 页）**出现占位文字（历史产物中为 `[图表占位] <证据摘录>`、`[表格占位] <表格标题>`），`react` S06、`dpo` S06 甚至出现正文空页。这与评分表里“图表页没有实际图形”（attention）、“缺少视觉锚点”（self-rag）、“缺少图例解释”（flashattention）完全对应。
- **当前代码机制**（该结构性缺陷在现有代码中仍然存在）：
  - 原生图表规划器 `NativeChartPlanner`（`rendering/charts.py` L99）**只在 `features/writing/slide_agents.py` 中被调用**；离线 `HeuristicSlideWriter`（`slide_writer.py`）从不调用它，因此 `VisualSpec.chart` 恒为 `None`。
  - `HeuristicSlideWriter._visual`（`slide_writer.py` L100–146）：`FIGURE` 布局找不到 `EvidenceKind.FIGURE` 证据时退而取 `RESULT` 甚至 `items[0]` 文本证据，把 `kind` 标成 `CHART`/`DIAGRAM`，但只填 `description=chosen.summary or chosen.quote` 和 `asset_path`——一旦 `asset_path` 为空或证据只是文本 caption，交给渲染器的就是“有 visual 对象、无任何视觉资产”的空壳；`TABLE` 布局若没找到带 `table_rows` 的 `TABLE` 证据也只生成文字 `description`。
  - 渲染与 QA 放行：`renderer.py` `_render_figure_or_table` 只有在 `spec.visual.chart` 或有效 `asset_path` / `table_page` 存在时才画原生图表/图片/表格，否则走 `_placeholder_text` / `_add_placeholder`（L960–985）；`warning_for_slide`（L1402–1407）只产出 `"视觉对象使用固定模板占位"` 警告，落入 `SlideReceipt.warnings`（`domain/models.py` L394），而 `RenderQA`（`rendering/qa.py` L84–92）只把 `rendered.errors` 转成 `ERROR` 阻塞项，warnings 不进 `blocking`、`qa.passed` 不受影响（`domain/models.py` `QAReport.passed` 只看 `blocking`）。且 `evaluate_case` 显式用 `RenderQA(require_screenshots=False)`（`evals/run.py` L201），连截图可读性/非空白检查都未开启。
- **待复核项**：核对当前 `paper.py` 对这 8 篇抽出的 `asset_path` / `table_rows` 命中率，区分“PDF 图裁切资产未关联到证据”与“大纲/Writer 选证据没选到带资产的条目”；决定离线档是否也接入确定性 `NativeChartPlanner` 并把“整页纯占位且无正文要点”升级为 QA 阻塞或强警告（规则变更需同步评审现有测试与导出体验）。

#### 根因三：抽取未剥离脚注/页眉/公式残片，Heuristic Writer 直接截取证据原文当要点，而照抄率检测的基准与窗口覆盖不到这种“摘录拼装”

- **现象实证**（取自本地留存历史 PPTX 的真实文本）：
  - `attention`：S01 要点为 `†Work performed while at Google Brain...`，S02 含 `31st Conference on Neural Information Processing Systems (NIPS 2017)...`，S03 含 `∗Equal contribution. Listing order is random.`，S08 以半句小写 `length n is smaller than...` 开头；
  - `dpo`：S02 为 `i=1 sampled from p∗, we can parametrize...`（公式碎片）、S05 为 `∗Equal contribution...`；
  - `react`：S08 混入 `RESULTS AND OBSERVATIONS` 章节标题。
  - 这类页面内容“确实出自论文原文”（所以引用覆盖率 100%、数值都有出处），但根本不是答辩结论句，对应人工叙事均分 2.75、可读性均分 2.125。
- **代码机制**：
  - 抽取端：`paper.py` `_is_noise`（L1020–1023）只剔除长度 `< 6` 或纯数字/页码连字符文本；`_FRONT_MATTER_RE` 仅在 `section == "前置部分"` 且命中特定模式时过滤；跨栏排序（`page.get_text("blocks", sort=True)` 后按 y/x 重排）把脚注、页眉和断行公式并入普通段落块，未被 `_skip_section` 拦住就进入 `_candidates`。
  - 写作端：`HeuristicSlideWriter.write`（`slide_writer.py` L67–83）的 `key_message` 直接沿用大纲 `item.key_message`，`bullets` 调 `_bullets`（L87–97）取每条证据的 `item.summary or item.quote` 经 `clip_text` 截到 `bullet_limit`（英文 120 字符，`language.py` L43–45），最多拼 4 条——本质是“前 4 条证据的截断原文”，没有判断句式转换、因果/对比提炼，也不检查截断后是否为完整句子（省略号 `…` 直接结尾）。
  - 照抄检测端：`quality.py` 的 `_slide_sources`（L68–79）**只取 `item.quote` 与 `table_rows` 作为比对基准，明确排除了 `summary`**，而 Heuristic Writer 的 bullets 恰恰取自 `item.summary`！`_summary` 先截取前两句再截 180 字符，`_bullets` 又二次截到 120 字符并加 `…`，截断边界的词窗口与 `quote` 对齐率下降；同时 `_grams`（L40–52）拉丁文按 5 词滑窗、CJK 按 12 字滑窗，少于 5 个 `[A-Za-z0-9]+` 词的短句（如 3 词的章节标题）返回空集合，`verbatim_overlap` 在 `if not _grams(unit): continue`（L92–93）直接跳过且不计入 `worst`；单条阈值 `_OVERLAP_LIMIT = 0.6` 也要求单条过半重合才报。于是“多来源短摘录 + 章节标题 + 截断句”的拼装页面可以远低于照抄阈值。
  - 注意：2026-12-04 快照运行时的 `evaluate_case` 尚未把 `verbatim_overlap` 纳入 `failures`（本地留存 `report.json` 无该字段），现在 `evals/run.py` L236–268 虽已纳入，但按上述窗口与基准规则仍可能漏掉这类拼接摘录。
- **待复核项**：对历史缓存抽样用当前代码离线重算 `verbatim_overlap`（结果仅写入临时验证目录，不回改本报告历史数字），人工核对被漏检页面的摘录占比；评估把 `summary` 一并纳入照抄基准、对句首/句尾截断比例做统计，以及在抽取层过滤脚注符号行与公式碎片。

#### 根因四：修订回路在评测与默认配置中根本未启用；即便启用，触发短路、验收指标与修订器动作也不针对人工痛点

- **未启用**：`evals/run.py` `evaluate_case` 没有 `RevisionLoop` 步骤；Web 端建项 `revision_rounds` 默认 `0`（`web_routes.py` `Form(0)`），`_generate_job` 在 `revision_rounds == 0` 时不进入 `RevisionLoop`（`web_jobs.py` L269）；即使进入，`SlideJudge` 也需 `PAPERSTAGE_SLIDE_JUDGE=1` 才非空（`quality.py` `judge_enabled` / `build_slide_judge`）。
- **触发与早停逻辑错位**（`features/slide_review/revision.py`）：
  - `_requests`（L416–437）用 `if not grouped:` 串联 `QA blocking -> Judge -> Examiner`：只要前一类非空，后一类的修改诉求整轮不进入候选；`_examiner_requests`（L439–450）只收 `difficulty.value == "hard"` 的问题，普通追问不改页面。
  - `_judge_requests` 只在循环开始前计算一次（L314），后续轮次不重算 Judge 分；循环末尾 `if qa.passed and not self._examiner_requests(...): break`（L384）在 QA 通过且无 hard 问题时立即退出，无视 `judge_scores` 是否低于阈值。
  - `_generate_job` 实例化 `RevisionLoop` 时写死 `max_slides=2`（`web_jobs.py` L278）：8 页普遍低质时每轮最多改 2 页；且 `revision.py` L346 对 `rewrite_number_issues` 非空的候选直接 `continue` 静默丢弃，改写含数字结论时容易整批放弃。
- **验收指标不含内容质量**：`_better`（`revision.py` L453–460）比较键仅为 `(len(qa.blocking), overflow_slides 数, len(qa.issues))`。非 QA 触发虽然 `allow_tie=True` 允许平局接受（L373–374），但“乱码有没有去掉、原文摘录有没有改成结论句”完全不参与判定，且只凭 `qa.issues` 条数减少还可能把问题“改少”而非“改好”。
- **修订器动作本身改不到正文**：`HeuristicSlideReviser.revise`（`revision.py` L105–151）只有在消息含“溢出/文字/槽位/过长”关键词时才收缩 `bullets`（截到 28 字符加 `…`），且 `has_result_facts` 时只删最后一条 bullet；对 `Examiner` 触发只在 `speaker_notes` 追加“预答辩准备：…”——**页面上的 `key_message` 和正文摘录几乎不动**。`LLMSlideReviser.revise`（L181–246）遇到 `visual.result_table` 直接回退离线修订（L182–183），其 system prompt（L187–195）也只要求“删减重复、压缩过长文案”并强调含数值陈述完整照抄，没有“把论文摘录改写成评委能听懂的结论句”“补视觉锚点”“重建论证顺序”的目标。这解释了人工评分里“预答辩质量”高达 3.63、而“可直接使用度”只有 1.88 的反差：现有修订回路主要在生产备注和压字数，不是在重做内容。
- **待复核项**：用真实 LLM 在 `mode="model"` 与非零 `revision_rounds` 下重跑小样本对照，逐页 diff 检查正文改动率与五维人工/AI 评委复评分（由真实评测产出新数字，不预估提升幅度）。

#### 根因五：`SlideJudge` 三维量表与人工五维量表权重/否决规则不一致，且离线 `HeuristicSlideJudge` 对本链路产物近乎恒打 5 分

- 维度与规则不同构：`quality.py` `JudgeVerdict`（L102–111）只有 `faithfulness / narrative / readability` 三维等权平均，不含人工表的 `examiner`（预答辩质量）与 `usability`（可直接使用度），也没有 `>= 3.5` 且 `min > 2` 的通过判定；阈值 `DEFAULT_JUDGE_THRESHOLD = 3.5`（L22）比的是三维均值。
- `HeuristicSlideJudge.review_slide`（L127–166）的信号映射过宽：
  - `faithfulness` 完全由 `verbatim_overlap` 一个数映射（`< 0.3` 给 5.0、`0.3–0.6` 给 3.0、`>= 0.6` 给 2.0），既不验证结论是否被证据支撑，也不查乱码与脚注残留；
  - `readability` 只扣 `len(bullets)` 不在 2–5（Heuristic Writer 输出 1–4 条，几乎必在 2–4 区间）与 `len(bullet) > bullet_limit`（Heuristic Writer 已用同一个 `bullet_limit` 截断，**永不超长**）→ 对 Heuristic Writer 产物 `readability` 恒为 `5.0`；
  - `narrative` 只扣备注长度 `< 40`（中文）/`< 80`（英文）与 `key_message == title`（Heuristic Writer 备注模板为 `f"{objective}。讲解重点：{key_message}"`，稍正常的大纲就能轻松超过 40 字符且不等于标题）→ `narrative` 也常为 `5.0`。
  - 三项叠加，离线 Judge 对产生低人工分的同一批 Heuristic 页面会打出接近满分（均分 `>= 3.5` 直接 `continue` 不进 `_judge_requests`）。此外 `LLMSlideJudge` 两次解析失败（L196–197）或返回缺页（`_parse` L241–243）时会用该离线评分补齐，进一步拉高均分、掩盖低分页面。
- **待复核项**：若要启用 Judge 驱动修订，先在同一批 deck 上把 Judge 输出与独立人工五维评分做相关性核对；离线规则若要保留，需改用与低分原因真正相关的可测信号（控制字符/乱码占比、占位框占比、脚注/章节标题残留、公式碎片密度、首句是否为完整判断句），而不是只看 `bullet_limit` 和备注长度。

### 2. 后续 `renderer.py` 与 `app.js` 增量拆分蓝图（仅规划，本次未改动这两个文件）

原则：不一次性重写、不改对外行为；每一步都是独立小步提交，拆完一步立刻跑对应门禁与真实渲染/浏览器验证；保留 `FixedTemplateRenderer` 的公共入口签名（`render` / `layout_for` / `table_pages`）与 `web_routes` 静态文件挂载（`app.mount("/static", StaticFiles(directory=WEB_DIR))` 已能直接提供子目录 JS）。

#### `renderer.py`（1408 行；`FixedTemplateRenderer` 位于 L273–1294，模块级函数 L47–271 与 L1296–1408）

1. **第 1 步：纯函数下沉到 `rendering/text_metrics.py`（零 python-pptx 状态依赖，最安全）**
   - 移入 `_fit_font`（L80）、`_split_lead_in`（L87）、`_format_footer_citations`（L107）、`_measure_lines`（L136）、`_block_height_for_lines`（L146）、`_fit_caption_lines`（L163）、`_short_overlay_label`（L207）、`_caption_text`（L224）；`is_generated_diagram` / `_short_overlay_label` 配套的 `overlay_bullets`（L1306 起）可随后一并归入。
   - 门禁：`tests/test_render_qa.py`、`tests/test_renderer.py`（表格分页与槽位高度断言依赖 `_measure_lines`/`_block_height_for_lines` 结果不变）。
2. **第 2 步：基础 shape 绘制原语到 `rendering/shape_primitives.py`**
   - 移入 `_rgb` / `_tint`（L68/L72）、`_no_theme_shadow`（L126）、`_decor_rect`（L231）、`_rule`（L251）、`_badge`（L255）、`_set_cell_borders`（L1079）。
   - 门禁：`tests/test_renderer.py`、`tests/test_pptx_polish_regression.py`（圆角、边框、阴影回归断言）。
3. **第 3 步：视觉块（图表/表格/图片/时间线/叠字）到 `rendering/visual_blocks.py`**
   - 移入 `_add_native_chart`（L986–1078）、`_add_native_table`（L1100–1168）、`_add_asset`（L1169–1187）、`_add_timeline`（L1188–1240）以及 `overlay_bullets`（L1306 起），做成接收 `(slide, spec/slot, layout_slot, design, ...)` 的纯函数或小工具类；`FixedTemplateRenderer` 用薄实例方法委托保持原有调用点不变。
   - 门禁：`tests/test_charts.py`、`tests/test_table_benchmark.py`、`tests/test_visual_provenance.py`、`tests/test_pptx_polish_regression.py`。
4. **第 4 步：版式块与页眉页脚到 `rendering/layout_blocks.py`，`FixedTemplateRenderer` 收敛为编排层**
   - 先抽页眉/副标题/页脚/背景（`_paint_background` L451、`_make_frame` L456、`_header_geometry` L516、`_header_receipts` L554、`_subtitle_callout` L568、`_footer_receipts` L585），再抽 `_render_cover`（L621）、`_render_bullets_cards`（L659）、`_render_summary_cards`（L696）、`_render_two_column`（L749）、`_render_figure_or_table`（L786）、`_table_takeaways`（L857）、`_caption_card`（L880）。
   - 共享上下文用一个小型不可变 `LayoutRenderContext`（`design`、`layout`、`english`、`receipts` 收集器等）传递，避免每个函数 10+ 个位置参数；`FixedTemplateRenderer` 只保留 `render` 主流程（分页与封面）、`layout_for` / `table_pages`（L431/L442 静态方法，外部已有直接调用如 `web.py` `_table_edit_cells`）与 `_render_slide` 分发、`_receipt`/`_receipt_at`（L1241/L1261）。
   - 门禁：每抽完一块跑 `tests/test_renderer.py` `tests/test_template_renderer.py` `tests/test_render_qa.py` `tests/test_render_versions.py` 及本机 PowerPoint COM 实拍截图比对（确认拆前拆后同 deck 像素/文本回执一致）。

#### `app.js`（4445 行；当前在 `index.html` L527 以 `<script src="/static/app.js" defer></script>` 经典脚本加载，非 module）

前置约束（先查清再动手）：
- `tests/test_frontend_wave2.py`、`tests/test_i18n.py`（L95–111）、`tests/test_abcd_reliability.py`（L264）、`tests/test_style_theme_wiring.py`（L187）都直接读取单个 `web/app.js` 文本做字符串/正则断言，`tests/test_web_api.py` L1031 断言 `"/static/app.js"` 响应里含 `"loadSlideReview"`。**拆文件时必须同步把这些测试的读取目标改为模块清单拼接或对应子模块**，否则测试会在代码正确时报红。
- 若改为原生 ES Module：把 `index.html` 改成 `<script type="module" src="/static/app.js"></script>`（module 默认 defer），子模块放 `src/paperstage/app/web/js/`（`StaticFiles` 自动可访问 `/static/js/...`；`pyproject.toml` 的 `package-data` 目前只含 `"app/web/*"` 与 `"app/web/locales/*"`，**必须给 `package-data` 补 `"app/web/js/*"`**，否则 `pip install` 打包后子模块丢失）。若不引入 module 也可按顺序多 `<script defer>` 共享单一命名空间对象，但推荐原生 ESM、无构建链。

增量顺序（每步可独立回滚）：
1. **第 1 步：纯工具与 i18n/HTTP 层 → `js/format.js`、`js/api.js`、`js/i18n.js`**
   - `js/format.js`：`pad2`/`formatDuration`（L472/L476）、`relativeTime`（L678）、`escapeHtml`/`raw`/`join`/`interpolate`/`html`（L425–465）——纯函数、零状态，先移出验证 module 加载链路。
   - `js/i18n.js`：`t`/`fetchLocale`/`savedLang`/`applyStaticText`/`applyLocaleLabels`/`setLang`/`preferredLang`（L137–418）与 `state.lang` 的读写接口；`js/api.js`：`readError`（L486）及集中封装的 `apiFetch`。
   - 门禁：更新 `test_i18n.py` 读取范围后跑 `tests/test_i18n.py` `tests/test_frontend_wave2.py`，浏览器确认中英切换不丢状态。
2. **第 2 步：共享状态与 DOM 引用 → `js/state.js`、`js/dom.js`**
   - 把 `state`（L33 起）和元素引用表（L501–666）拆成单例导出对象；DOM 元素引用改为 `export const els = {...}`，避免各模块各自重复 `getElementById`。
   - 状态变更通知用显式回调注入（如各视图导出 `renderXxx(data, deps)`，由入口注入 `refreshProject`、`showNotice`、`openLightbox`），**禁止模块间循环 import 形成初始化顺序陷阱**（先用 `eslint`/浏览器加载实测无 TDZ 报错）。
3. **第 3 步：按标签页/面板抽视图模块 → `js/views/*.js`**
   - `recent-templates.js`：最近项目（L678–762）与模板库（L765–992）。
   - `outline.js`：大纲与语言切换（L1375–1501）及阶段导轨/顶栏/任务卡可同放 `js/chrome.js`（L1097–1275）。
   - `deck.js`：概览/QA（L1279–1372）、成稿总览/节奏/预答辩汇总（L1504–1710）。
   - `review.js`：单页选择/审阅表单/评论/编辑/重写/恢复/视觉 QA（L1713–2301，含 `"loadSlideReview"`）。
   - `audit-compare.js`：PDF 导出按钮逻辑（L2304–2321）、并排对比（L2325–2421）、审计/时间线/语义 diff（L2424–2760）。
   - `inspector-rehearsal.js`：结果证据与来源卡（L2764–2897）、语音播报/听写/模拟答辩/右侧检查器（L2898–3464）。
   - `presenter.js`：标签页切换（L3467–3525）、灯箱（L3528–3553）、演讲模式提词器（L3556–3701）。
4. **第 4 步：入口收口**
   - `app.js` 最终只保留 `render(data)`（L3704–3756）、SSE 与轮询降级（L3759–3840）、`activateProject`/`resetProject`（L3841–3940）、事件绑定与登录（L3895 起、L4334 起）以及 `init()`。
   - 每步门禁：更新上述静态断言测试 + `tests/test_web_api.py` + 本机 `TestClient` 冒烟，并用真实浏览器（非无头 DOM 猜测）走“上传 → 大纲审批 → 成稿渲染 → 单页编辑/评论 → 模拟答辩 → 审计对比 → 导出 PDF”全链路确认 SSE 状态刷新与按钮事件无遗漏。
