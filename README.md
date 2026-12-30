# PaperStage · 论文答辩工作台

[![CI](https://github.com/hoaxbuek/defense-deck/actions/workflows/ci.yml/badge.svg)](https://github.com/hoaxbuek/defense-deck/actions/workflows/ci.yml)

输入论文（PDF/DOCX），生成带演讲备注、可追溯证据、Claim 级数值/语义审计和预答辩问题的可编辑 PPTX。

## 项目结构

**PaperStage 的主线是把论文做成可核对、可修改、可交付的答辩稿。** 从网页入口 `app/web.py` 可以追到上传、大纲审批、成稿生成和单页复核。命令行入口 `app/cli.py` 则按参数运行各阶段。核心代码在 `src/paperstage/`。

```text
论文 PDF/DOCX
  → features/outline/ 提取 EvidenceIndex 并生成 Outline（可切换 PPT 语言）
  → 用户批准大纲，workflow/approvals.py 提供审批规则
  → features/writing/ 按页调度文本、视觉和表格角色
  → 组装 DeckSpec，domain/models.py 校验证据 ID
  → features/slide_review/ 生成预答辩问题
  → rendering/ 生成 PPTX、截图和版式检查（固定模板或 TemplateFillerRenderer）
  → 用户复核、修改或重新生成单页，保留版本历史
  → 讲稿手册、节奏预估、模拟答辩和版本对比
  → 当前版本通过 QA 且获批后开放下载
```

网页工作台 `app/web.py` 用 SQLite 任务队列（`workflow/jobs.py`）串行管理每个项目的阶段任务，SSE 推送状态，前端支持中英文切换（`app/web/locales/`），并可选开启多用户登录（`app/auth.py`）。模型生成结构化页面内容，Python 渲染器负责在 PPTX 中创建文字、表格和图表。修改逐页生成看 `features/writing/`，改页上怎么排看 `rendering/`，改审批、任务队列和持久化看 `workflow/`。完整目录和产物位置见[目录索引](#目录索引)和[架构说明](docs/architecture.md)。

## 核心数据结构

- `PaperMeta`：论文题名、作者、学校、语言、页数和关键词
- `EvidenceItem`：证据 ID、类型、章节、页码、原文、摘要和引用
- `EvidenceIndex`：证据集合，带唯一 ID 和查询方法
- `OutlineSlide` / `Outline`：答辩叙事、页面目标、核心结论、证据引用和时长
- `SlideSpec`：单页标题、要点、视觉建议、备注、引用和版式
- `DeckSpec`：论文、大纲、单页、设计 token 和布局的完整组合
- `DesignTokens`：主题色、字体、字号、间距、画布尺寸
- `LayoutSpec` / `SlotSpec`：页面骨架和标题、正文、图表等槽位
- `ApprovalGate`：确认大纲和批准最终导出的人工门禁
- `RenderReceipt` / `SlideReceipt` / `TextFrameReceipt`：实际渲染结果、字体、边界、溢出和截图
- `QAIssue` / `QAReport`：引用、版式、一致性、时长和内容问题
- `DefenseQuestion` / `ExaminerReport`：预答辩问题和薄弱点
- `DeckProject`：贯穿全流程的项目状态

## Web 工作台

不用命令行，直接启动本地页面：

```powershell
.\.venv\Scripts\paperstage-web.exe
```

浏览器打开 `http://127.0.0.1:8765`。页面支持：

- 上传 PDF/DOCX，设置受众、时长、Writer 模式和并行数
- 支持一次选择多个论文文件批量建项目（`POST /api/projects/batch`，或上传框多选/拖入多个文件）：每个文件独立建项目并排入大纲任务，单个文件扩展名错误、为空或超限只记入该文件的错误列表，不影响其他文件；返回 `project_ids`、`projects` 和 `errors`。多用户模式下每个新项目都写入创建者的 `owner.json`。
- 从可提取的正文识别中英文。上传英文论文会生成英文大纲、PPT 正文、演讲备注、图表标题和预答辩问题，工作台显示本项目的 PPT 语言。原论文中的图表和证据摘录保留原样。
- 审批前可在「大纲 → PPT 语言」手动选择中文或英文并重新生成大纲。系统复用现有论文证据，成功后再更新所选语言和大纲。离线模式使用所选语言已有的证据，需要翻译时可以明确允许使用已配置的模型。
- 异步生成大纲，按阶段显示进度
- 人工批准大纲后才生成成稿
- 缺少插图时可选生成概念插图
- 可选“QA/预答辩自动修订”，问题页重写后重新渲染验收
- 查看 QA 结果、逐页截图和总览图
- 「演讲模式」把成稿变成提词器：全屏大图配本页演讲备注，带计时器、翻页键和按大纲时长算出的「本页建议／累计建议」；讲超了计时会变色提醒。快捷键 ← → 翻页、空格下一页、T 开始或暂停计时、Esc 退出。
- 「节奏预估」按演讲备注长度估算口播时长（中文 4 字/秒、英文 2.5 词/秒，句末标点算 0.4 秒停顿），逐页对照大纲计划时长，标出「合适／偏紧／讲不完／内容偏少」，并在标题栏给出预计总时长。只做提示，不阻塞导出。
- 「讲稿手册」把成稿导成逐页讲稿：每页的建议时长与预计口播、关键结论、要点、完整演讲备注、证据出处（页码＋章节＋原文摘录）和可能被问到的问题。线上直接看可打印版，浏览器「打印」即可存成 PDF；同一页面也能下载 Markdown 版本。标题、字段和下载文件名跟随 PPT 语言（中文 `答辩讲稿` / 英文 `speaker-handout`）。
- 在「单页复核」查看页码、原文或原表及相关预答辩问题。可编辑该页的标题、结论、要点和备注，查看修改前的文字与截图对照。保存后核对新增数值是否出现在本页证据里，重新生成预答辩问题和渲染检查。不满意时可一键恢复到修改前的版本，当前版本会保留，可再次切换。
- 不想手动改时点「重新生成这一页」：选重点（通篇重写／压缩篇幅／补齐证据／突出结论）并可以补一句自己的要求，系统重写后照样重跑证据核对、预答辩问题和渲染。结果算新版本，同样可以一键撤回。离线规则模式只能压缩文字，重写需要配置模型。
- 在「单页审阅」打开「模拟答辩」，回答首题和两轮追问，点击反馈里的证据编号核对论文摘录、原表和页码。提问、反馈和复练建议跟随 PPT 语言。每页按语言保留最近一次练习，关闭后可接着答。在线项目使用已配置模型，离线项目或模型不可用时显示同语言的本地核对提示。
- 模拟答辩支持可选的浏览器语音辅助：浏览器支持 `speechSynthesis` 时可点「朗读题目」听题，支持 `SpeechRecognition` / `webkitSpeechRecognition` 时可点「语音输入」把回答听写进输入框（跟随中英文语言，可随时停止）。不支持或权限被拒绝时保持原有文字输入，并用当前界面语言显示原因；听写文本仍通过原有练习接口提交，没有新增后端语音服务。语音按钮使用 `aria-pressed`、状态区使用 `aria-live`，浅色主题与减少动态效果偏好保持不变。
- 「PPTX 模板库」位于来源面板：可上传 `.pptx`、查看页数/尺寸/母版版式名称/占位符与 `{{token}}` 检查结果、删除模板，并在新建项目时选择模板；已有项目可在模板列表点「用于当前项目」或「清除当前项目模板」，会更新项目参数并按当前稿件重新渲染（重置导出审批）。模板只保存在数据根目录下的 `templates/<template_id>/`，上传文件名会清洗成显示名，不会拼进磁盘路径。
- 成稿页的「模拟答辩覆盖」是跨页成绩单：已练 / 总页数、平均轮数、还没练和没答完的页面，直接点「练习这页」跳到该页开练；单页改版后旧练习自动失效，不会被算进覆盖度。
- 渲染后可预览截图。QA 通过并批准当前版本后，可下载可编辑 PPTX。重新生成的版本需要重新审批。
- 配置模型后可点「视觉检查」：把逐页截图（缩到 1280 宽）连同一页的标题、结论和要点交给视觉模型，检查文字是否被裁切、字号是否过小、坐标轴和图例能不能读、图和文案是否矛盾。结果只作为 warning 并入质检，**不会阻塞导出**；模型不可用或某页失败会记一条提示，不影响已有结论。命令行用 `--vision-qa`（需配合 `--render`）。
- 成稿页的「版本对比」把任意两次渲染并排看：左侧选历史版本，右侧是当前版本，支持翻页和 ← → 键。每次渲染都写在独立的 `renders/<run_id>/`，所以改一版就能对比。接口是 `GET /api/projects/<id>/renders` 和 `GET /api/projects/<id>/renders/<run_id>/screenshots/<index>`（路径只能落在项目目录内）。
- 「审计/版本」标签页汇总项目时间线（创建、大纲生成/批准、成稿、每次渲染、质检、自动修订、单页修改、导出、PDF 导出和评论），并选择两个版本或单页查看语义差异：标题、关键结论、要点、证据编号、布局、演讲备注以及 QA 与审批状态。接口是 `GET /api/projects/<id>/timeline` 和 `GET /api/projects/<id>/diff?from_run=...&to_run=...&slide_id=S01`。以后每次渲染都在渲染目录写入紧凑快照 `deck-snapshot.json`；旧项目没有快照时回退到单页修改历史（`slide_review_history`），再没有就只比较截图与分页信息。
- 单页审阅页底部可以给当前页写评论：支持回复、标记已解决/重新打开和删除。评论按项目保存在 `comments.json`（文件锁 + 原子写），接口为 `GET/POST /api/projects/<id>/comments`、`POST /api/projects/<id>/comments/<comment_id>/replies`、`POST /api/projects/<id>/comments/<comment_id>/resolve` 和 `DELETE /api/projects/<id>/comments/<comment_id>`。开启认证时评论作者/解决人取当前登录用户并沿用项目归属校验；单用户模式默认作者为 `local`。
- 成稿页的「证据审计」（`POST /api/projects/<id>/claim-audit`）按 `deck_sha256` 逐条核查页面论断的数值出处（含同表同列派生差值校验）与语义支撑；存在未语义核验的论断时，导出审批返回 `HTTP 428` 需补跑模型核验或显式确认。
- 成稿页的「导出 PDF」和命令行 `--export-pdf` 支持跨平台回退（`PAPERSTAGE_PDF_BACKEND=auto|powerpoint|libreoffice`）：Windows 优先 PowerPoint COM `SaveAs`，失败或 Linux/macOS 环境自动回退 `soffice --headless --convert-to pdf`（截图同理支持 `pdftoppm` 回退），并配套根目录 `Dockerfile`（内置 LibreOffice、Poppler 与 Noto CJK 字体）。PDF 导出要求当前版本通过 QA 并已批准导出，`exports/pdf-export.json` 记录源 PPTX 相对路径与 SHA-256，重渲染后旧 PDF 自动失效（下载返回 `409`）。

  ```powershell
  .\.venv\Scripts\paperstage.exe --project .\var\web-projects\<project_id>\project.json --export-pdf --pdf-out .\deck.pdf
  ```
- 渲染与抽取安全加固：`LocalPaperExtractor` 在解析阶段统一清洗 XML 1.0 非法 C0/DEL 控制字符，防止落盘 PPTX 出现 `_x0003_` 字面乱码；上游概念插图外链下载（`features/writing/image_generator.py`）默认仅允许 `https`、阻断私网/回环 IP（防 SSRF）、逐跳校验重定向并设 `10 MB` 流式体积上限；Web 状态变更路由通过 `_project_lock`、`ProjectStore.update()` 与跨线程 `ContextVar` 写栅栏防止并发丢写。
- 渲染质检新增确定性的字体回退检测：把 Deck 主题字体和渲染文本帧用到的字体与本机可用字体（Windows 注册表、常见字体目录或 `PAPERSTAGE_AVAILABLE_FONTS` 覆盖）比对，缺失时给出**不阻塞导出**的 warning；无法枚举本机字体时跳过检查。

上传的论文和生成产物保存在本地项目目录 `var/web-projects/<project_id>/`。「来源与参数」底部的「最近项目」按修改时间列出全部项目，可以直接打开或删除；有任务在跑时删除会被拒绝，删除会连同论文、成稿和截图一起清掉。启用真实模型后，流程会把选定的论文摘录发给配置的模型服务，启用表格 OCR 时也会发送表格裁图。勾选“离线规则模式”可在本机完成规则生成。

界面语言跟着浏览器走：右上角「中文 / EN」随时切换并记住选择，第一次打开英文论文的项目也会直接进英文工作台。词条在 [`app/web/locales/zh.json`](src/paperstage/app/web/locales/zh.json) 和 [`en.json`](src/paperstage/app/web/locales/en.json)：`ui` 给脚本用，`static` 按「中文原文 → 英文」映射页面静态文案，所以 `index.html` 里不需要挂 key。**边界**：论文内容（标题、要点、证据摘录）和接口/任务返回的错误文本仍按原文显示，只翻译工作台自身的界面文案。

有一个 `pytest tests/test_i18n.py` 会在中英词条不一致、`index.html` 出现未翻译文案、占位符对不上或 `app.js` 使用了词条文件里不存在的键时直接失败。环境变量模板见 [`.env.example`](.env.example)。

## 架构与运行截图

![PaperStage 架构](docs/images/architecture.png)

完整可渲染架构源文件见 [`docs/architecture.md`](docs/architecture.md)，视觉版见 [`docs/architecture.html`](docs/architecture.html)。

- Web 工作台（11 页实拍成稿 + 审批/质检门禁）：![Web 工作台](docs/screenshots/web-workbench-full.png)
- 截图灯箱（高清单页预览）：![截图灯箱](docs/screenshots/lightbox.png)
- 移动端单页审阅：![移动端单页审阅](docs/screenshots/mobile-slide.png)
- 论文图表与结论卡片页：![图表与结论页](docs/screenshots/slide-figure-card.png)
- 11 页成稿总览：![成稿总览](docs/screenshots/deck-contact-sheet.png)

以上截图均来自当前最新版本 PaperStage 前端与真实中文论文《大型语言模型：原理、实现与发展》的全流程渲染结果。

## 快速开始

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,screenshots]"
.\.venv\Scripts\python.exe -m paperstage
.\.venv\Scripts\python.exe -m paperstage --json
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf --outline --offline
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.docx --outline --json
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf --slides --approve-outline --offline
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf --slides --approve-outline --render .\out --offline
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf --slides --approve-outline --render .\out --qa --approve-export --examiner --writer-workers 3 --table-ocr
.\.venv\Scripts\python.exe -m evals.run
.\.venv\Scripts\python.exe -m evals.compare --case-ids attention,rag,lora
.\.venv\Scripts\python.exe -m evals.parallel --case-ids attention,rag
.\.venv\Scripts\python.exe -m evals.chart_benchmark
.\.venv\Scripts\python.exe -m pytest -q
```

跨进程保存和恢复审批状态：

```powershell
# 1. 生成大纲并保存项目
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf --outline --project .\var\project.json --offline

# 2. 批准大纲（不需要重新解析论文）
.\.venv\Scripts\python.exe -m paperstage --project .\var\project.json --approve-outline

# 3. 从项目恢复并生成单页
.\.venv\Scripts\python.exe -m paperstage --project .\var\project.json --slides --offline

# 4. 渲染、QA、批准导出
.\.venv\Scripts\python.exe -m paperstage --project .\var\project.json --render .\out --qa --approve-export
```

## 论文解析

`LocalPaperExtractor` 目前支持 PDF 和 DOCX：

- PDF 使用 PyMuPDF，保留页码、章节和引用标记
- DOCX 使用 python-docx，使用段落/表格位置作为 `locator`
- 尝试识别标题、作者、学校、学位、关键词
- 按章节和关键词分类为背景、问题、方法、结果、图表、局限、贡献
- 提取图表标题、数字引用和摘要；图表 caption 完整保留（360 字内），正文摘要保持 180 字
- 从 PDF 裁剪 Figure/Table 区域并保存为 PNG 资产
- 无框线表格使用文本块间距回退裁剪
- `--table-ocr` 可用视觉模型把表格图片转成行列数据
- 扫描版 PDF 没有文本层时会给出警告

当前是规则抽取，不调用模型；它负责把论文变成可追踪的 `EvidenceIndex`，后续 Director 再决定哪些证据进入 PPT。

## Director 大纲生成

Director 有两种实现：

- `HeuristicDirector`：不调用模型，按背景、问题、贡献、方法、实验、结果、局限生成 8 页大纲，用于离线演示
- `OpenAICompatibleDirector`：调用 OpenAI 兼容接口，要求模型只引用给定 `evidence_id`，输出 6～12 页 JSON 大纲

两种实现都会经过同一套校验：

- 页面 ID 唯一
- 页面时长总和不超过目标时长
- 引用的证据必须存在于 `EvidenceIndex`
- 模型输出不合法时自动重试一次

配置真实模型：

```text
LLM_API_KEY=你的密钥
LLM_BASE_URL=https://你的兼容网关/v1
LLM_MODEL=模型名
LLM_TIMEOUT=120
```

不配置时自动使用离线大纲。`--offline` 可以强制离线。

```powershell
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf --outline
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf --outline --offline
```

## 审批门禁

当前有两个门禁：

- `GATE-OUTLINE`：确认答辩大纲，未批准不能进入 SlideWriter
- `GATE-EXPORT`：QA 通过后批准最终导出，未批准项目停留在 `RENDERED`

使用方式：

```powershell
# 未审批会被拦截
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf --slides

# 批准大纲
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf --slides --approve-outline

# QA 通过后批准导出
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf --slides --approve-outline --render .\out --qa --approve-export
```

`--approver` 可以指定审批人。审批状态通过 `--project` 持久化到 JSON，下一次命令会恢复证据、大纲、单页、渲染回执、QA 和门禁状态。

## 项目状态持久化

`ProjectStore` 使用原子写入和跨进程文件锁保存 `DeckProject`：

- 项目文件包含论文元数据、证据、大纲、单页、渲染回执、QA 和 `approvals`
- 文件格式带 `state_version` 信封，当前版本为 2
- 旧的裸 `DeckProject` JSON 会按版本 1 自动加载和迁移
- 高于当前版本的文件会拒绝加载，避免旧程序误写新结构
- 保存时使用同目录 `.lock` 文件和 `os.replace`，避免并发写和半份 JSON
- 默认锁等待 5 秒，超时抛出 `TimeoutError`
- 项目路径由 `--project` 指定，不指定时保持原来的单次运行模式
- 项目文件不包含 API Key 或访问令牌

```json
{
  "state_version": 2,
  "project": {
    "paper": {},
    "approvals": []
  }
}
```

```powershell
# 从已有项目查看状态
.\.venv\Scripts\python.exe -m paperstage --project .\var\project.json

# 单独批准大纲
.\.venv\Scripts\python.exe -m paperstage --project .\var\project.json --approve-outline

# QA 通过后单独批准导出
.\.venv\Scripts\python.exe -m paperstage --project .\var\project.json --approve-export
```

## SlideWriter 逐页内容

SlideWriter 把 `Outline` 转成逐页 `SlideSpec`：

- 保持大纲的页面顺序和 `slide_id`
- 只能引用大纲为该页分配的证据
- 生成 2～5 条要点和演讲备注
- 根据 `SlideLayout` 从 `LayoutSpec` 中选择 `layout_id`
- 视觉建议可以引用同一页的证据
- 模型输出不合法时自动重试一次

```powershell
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf --slides --approve-outline --offline
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf --slides --approve-outline
```

示例输出：

```text
论文：临时测试论文
Director：HeuristicDirector
SlideWriter：HeuristicSlideWriter
大纲：8 页
单页：8 页
S01 研究背景与问题｜1 条要点｜引用：无
S02 问题与动机｜1 条要点｜引用：无
...
```

### 并行 SlideWriter

大纲一旦确认，各页写作彼此独立，可以并行：

- `--writer-workers 3`：最多 3 个任务同时执行
- `--writer-workers 1`：保持串行
- 每页仍只拿到自己的证据子集和整份叙事摘要
- 结果按 `slide_id` 和角色合并，页面顺序不变
- 大纲审批、渲染和 QA 仍然串行

默认使用 `--writer-mode specialist`，按页面条件拆分三个专业 Agent：

```text
SlideWriterOrchestrator
  ├─ TextAgent：每页运行，负责标题、要点、备注
  ├─ VisualAgent：只有图片/示意图页面运行
  └─ TableAgent：只有表格页面运行，复用 TableReader
        ↓
SlideAssembler：确定性合并为 SlideSpec
```

- `--writer-mode unified`：保留原来的单 Writer 模式
- `--writer-mode specialist`：Text/Visual/Table 条件并行
- Visual 有现成 Figure 资产时不再调用模型
- Table 有 `table_rows` 时不再 OCR
- 所有角色共用同一个线程池和并发上限

### 逐页写作失败后继续

Web 工作台和使用 `--project` 的 specialist 命令行会按「页 ID + 角色」保存已完成的结果。某个角色失败时，其余可以独立执行的角色继续完成。结果页的文字任务会等本页表格结果可用后再执行。

失败后在网页点「继续生成」，或重跑同一条 `--project … --slides --writer-mode specialist` 命令。已完成的角色从项目旁的检查点读取，其余角色继续执行。检查点支持进程重启。大纲、证据或模型配置改变后重新生成，写作成功后清理检查点。

```powershell
.\.venv\Scripts\python.exe -m paperstage `
  --project .\var\project.json `
  --slides `
  --writer-mode specialist `
  --writer-workers 3
```

真实模型并发可能触发供应商限流；失败时会报告具体角色和 `slide_id`。离线版使用规则 TextAgent，不走模型并发。

## Examiner 预答辩

`HeuristicExaminer` 会针对方法、结果、局限、贡献和复现能力生成 5 个问题，并标出相关页面、证据和回答要点；`OpenAICompatibleExaminer` 使用兼容接口生成 5-8 个问题。两者都会校验：

- 问题引用的页面必须存在
- 证据 ID 必须存在于 `EvidenceIndex`
- 问题 ID 唯一
- 模型输出不合法时自动重试一次

```powershell
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf --slides --approve-outline --examiner --offline
```

预答辩结果会保存到项目 JSON 的 `examiner` 字段，渲染和 QA 不会覆盖它。

## 固定模板渲染器

`FixedTemplateRenderer` 使用 `python-pptx` 生成 16:9 原生 PPTX：

- 按 `LayoutSpec` 槽位绘制标题、正文、双栏、图表占位和页脚
- 使用 `DesignTokens` 的颜色、字体、字号和间距
- 写入演讲备注
- 有 `asset_path` 时把 PDF 图表资产等比放入视觉槽位
- 没有资产时回退为占位框
- 为每个文本框返回 `TextFrameReceipt`
- 估算文字所需高度并标记溢出
- 没有显式布局时自动使用默认学术布局

```powershell
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf --slides --approve-outline --render .\out --offline
.\.venv\Scripts\python.exe -m paperstage --paper .\paper.pdf --slides --approve-outline --render .\out --qa --approve-export --offline
```

输出包含 `out\<论文标题>.pptx`，终端会显示溢出页数。

### 原生可编辑表格

启用 `--table-ocr` 后：

1. `TableReader` 把裁剪出的表格 PNG 交给视觉模型
2. 模型返回 `rows` JSON，服务端校验行列数并补空单元格
3. `VisualSpec.table_rows` 写入项目状态
4. Renderer 用 `python-pptx` 创建原生表格，而不是贴图
5. 表格按内容分配列宽，再按列宽和行高拆页。续页重复表头，识别到分组表头时会连同第二行一起重复。横向拆分时重复首列，默认使用 14pt 字号。

原生表格可继续在 PowerPoint 中编辑。网页截图按实际 PPTX 页码显示，续页映射到同一张待审核的幻灯片，备注保留原表行列号。单元格文字放不下时，质检会列出对应的 PPTX 页码和原表行列号。在「单页审阅」精简单元格并保存即可重新质检，原论文证据和单元格数值会保留。只有表格图片时，沿用原始图像。

### 原生图表生成

数字型结果页不再交给图片模型，而是从表格行数据生成 PowerPoint 原生图表：

```text
TableResult.rows
  → NativeChartPlanner 识别结果页和数字列
  → ChartSpec
  → python-pptx add_chart
```

在 specialist 模式下，表格 Agent 先从结果页的原表提取一份带证据 ID、行列位置和单位的结构化数据。文字 Agent 选择事实 ID，程序据此生成含数值的结论和要点。原生图表使用同一批数据。比较两种方法需要引用同一列的两条事实。缺少可用数值列时沿用原表格路径。

生成后打开「单页审阅 → 量化结论与原表」，点击结论可打开本页证据，并高亮对应的原表单元格。比较句可在两个单元格之间跳转。旧项目中能唯一匹配到结果表的结论也可定位。DOCX 直接读取表格，PDF 可以使用提取或 OCR 识别的表格数据和原图。

触发条件：

- 页面标题包含“结果/实验/性能/对比/评估”等关键词
- 表格行数 3-13
- 至少一个数字列覆盖 60% 以上的行
- 支持双层表头，合并单元格的空顶层指标名向右补齐
- 只合并同一指标组且单位一致的数字列，最多两列。单层表头中无法确认可比的指标只取第一组。
- 缺失值在图表中留空，真实的零值保留为 `0`
- 超过 8 类时使用横向条形图，否则使用柱状图

复杂公式表、密集消融表和无法解析为数字的表格继续使用原生表格。生图只允许 `diagram` 概念示意图，`chart` 和 `table` 不再交给图片模型。

### 图片 Agent 生图

VisualAgent 默认优先使用论文已有 Figure；只有缺少 **概念示意图（diagram）** 且显式启用生图时才调用图片模型。`chart` 和 `table` 一律走原生图表/表格，不生成图片：

```text
VisualAgent 判断需要插图
  → 生成插图描述
  → ImageGenerator 调用 /images/generations
  → 保存到项目 assets/generated/
  → 写入 VisualSpec.asset_path
```

配置：

```text
IMAGE_MODEL=图片模型名
IMAGE_BASE_URL=https://你的兼容网关/v1
IMAGE_API_KEY=你的密钥
```

`IMAGE_BASE_URL` 和 `IMAGE_API_KEY` 缺省时回退到 `LLM_BASE_URL` 和 `LLM_API_KEY`。使用 `--generate-images` 或网页勾选“缺少插图时生成图片”开启；该功能仅支持 specialist Writer，离线模式不可用。

## 自动修订闭环

`RevisionLoop` 把 QA 阻塞问题或高难度预答辩问题映射到具体页面，只重写受影响的页，再重新渲染和验收；最多 3 轮，保留最优版本。

```powershell
# 离线规则修订：适合演示闭环和测试
.\.venv\Scripts\python.exe -m paperstage `
  --project .\var\project.json `
  --render .\out --qa --revision-rounds 1 --offline
```

- QA 有阻塞问题：优先按 QA 问题修订
- QA 通过但预答辩有 HARD 问题：按 Examiner 关注点修订
- 每轮输出独立的 `round-NN` 目录和截图
- 修订记录写入项目的 `revisions` 字段，Web 工作台勾选“QA/预答辩自动修订”即可启用

## 截图回流 QA

启用 `--qa` 后：

1. Windows PowerShell 子进程通过 PowerPoint COM 从临时 PPTX 副本导出每页截图为 `out\screenshots\slide-XX.png`，完成后关闭副本。截图需要在 Windows 上安装 PowerPoint。
2. `RenderQA` 结合截图和 `RenderReceipt` 检查：
   - 文字溢出
   - 文本框重叠
   - 槽位超出画布
   - 截图缺失或无法读取
   - 页面几乎空白
   - 内容贴近边缘，可能被裁切
   - 截图宽高比异常
3. QA 有阻塞问题时，项目停留在 `RENDERED`，不会标记为 `REVIEWED`

当前截图检查是确定性图像检查，不调用视觉模型；图表和图片仍使用固定占位框。

## 评测集

`python -m pytest tests/test_web_api.py -k upload_to_approved -q` 验收从上传样例论文、大纲审批、原生图表到批准导出的网页流程。在已安装 PowerPoint 的 Windows 环境，把 `PAPERSTAGE_ACCEPTANCE_POWERPOINT` 设置为 `1`，还可检查真实截图、质检和总览图。

`evals/` 包含 10 个合成论文场景，覆盖多 Agent、RAG、代码生成、时间序列、推荐、安全、数据库、机器人、边缘推理和 HCI。

```powershell
.\.venv\Scripts\python.exe -m evals.run `
  --output .\var\eval-output `
  --report .\var\eval-report.json `
  --markdown .\var\eval-report.md
```

每个用例跑完整链路：

```text
证据 → HeuristicDirector → HeuristicSlideWriter
     → FixedTemplateRenderer → RenderQA
     → HeuristicExaminer
```

报告包含：

- 通过率和平均页数
- 预答辩问题数
- 引用覆盖率
- QA 阻塞问题
- 文字溢出页数

当前 10 个合成用例全部通过；它们用于回归评测，不代表真实论文分布。

## 真实论文评测

`evals/real.py` 使用 8 篇公开 arXiv 论文，首次运行会下载 PDF 并缓存抽取后的 `EvidenceIndex`，之后离线复用：

- Attention Is All You Need
- RAG
- ReAct
- LoRA
- DPO
- FlashAttention
- Self-RAG
- Toolformer

```powershell
.\.venv\Scripts\python.exe -m evals.real `
  --output .\var\real-eval\output `
  --cache .\var\real-eval\cache `
  --papers .\var\real-eval\papers `
  --report .\var\real-eval\report.json `
  --markdown .\var\real-eval\report.md
```

实测结果：

```text
真实论文 8 篇，结构通过 8，通过率 100.0%
Average keyword coverage: 80% - 100%
引用覆盖率：100%
内部人工初评：8 篇，平均加权总分 2.55/5，通过 0/8
```

这组数字故意同时保留：**结构通过不等于答辩质量通过**。当前真实评测使用离线规则 Writer，人工初评暴露了原文摘录、图表占位和可读性问题；人工评分人是“内部初评（AI 辅助）”，不是外部评委。原始报告见 [`docs/results/real-eval.md`](docs/results/real-eval.md)，评分表见 [`docs/results/human-score.xlsx`](docs/results/human-score.xlsx)。

PDF、抽取缓存和 PPTX 都在 `var/real-eval/`，不会提交到仓库。

人工评分表位于 `var/real-eval/human-score.xlsx`，已预填 8 篇论文的自动指标和 1-5 分数据验证；填写完成后可在“汇总”页查看平均分和通过数。

把填好的人工评分接回流水线：

```powershell
.\.venv\Scripts\python.exe -m evals.real `
  --human-scores .\var\real-eval\human-score.xlsx `
  --cache .\var\real-eval\cache `
  --papers .\var\real-eval\papers `
  --report .\var\real-eval\report.json `
  --markdown .\var\real-eval\report.md
```

流水线会：

- 读取 `评分表` 的 J-N 列
- 校验分数为 1-5 且五项齐全
- 重新计算加权总分和通过/需修改结论
- 按论文 ID 合并到自动评测结果
- 在 JSON/Markdown 报告中增加人工评分汇总

人工评分不完整会直接报错并列出缺失论文 ID。

### 单 Agent 基线

`evals/compare.py` 用同一份证据、同一大纲和同一个模型对比统一 Writer 与专业 Writer。3 篇真实论文的当前结果：

| 模式 | 失败率 | 成功运行平均时延 | 成功运行质量分 | 失败计零质量分 | 平均 token |
| --- | ---: | ---: | ---: | ---: | ---: |
| 单 Agent（1 次调用） | 33% | 52.09s | 0.975 | 0.650 | 5,042 |
| 多角色并行（11 次调用） | 0% | 48.58s | 0.937 | 0.937 | 18,298 |

结论：多角色不是“免费更好”；它的价值在失败率和长 deck 稳定性，代价是约 3.6 倍 token。完整明细见 [`docs/results/writer-baseline.md`](docs/results/writer-baseline.md)。

### 串行 vs 并行 Writer

`evals/parallel.py` 对同一批页面比较 `parallel_workers=1` 和 `3`，同时记录 wall time、失败率和输出一致性。

2 篇真实论文的当前结果：串行 139.95s，3 Worker 50.41s，**2.78x 加速**；失败率均为 0；证据一致性 0.969，结构一致率 0.875。

### 表格 → 图表基准

`evals/chart_benchmark.py` 用 8 个带预期字段的表格样例检查双层表头、稀疏值、密集表、非结果页和图表类型。当前 8/8 通过；详见 [`docs/results/chart-benchmark.md`](docs/results/chart-benchmark.md)。

`evals/table_benchmark.py` 是扩展的 28 个合成/人工整理用例的规划基准，覆盖合并/多行表头、稀疏值、百分比、科学计数法、密集表、非结果页、图表类型选择和表格→图表系列选择，并按字段（`decision`、`header_depth`、`chart_type`、`series`、`categories`、`values`）输出通过率：

```powershell
.\.venv\Scripts\python.exe -m evals.table_benchmark `
  --report .\var\benchmarks\table-benchmark.json `
  --markdown .\var\benchmarks\table-benchmark.md
```

当前 28/28 通过。**这些是规划基准，不是 OCR 准确率**：它们只检验表格数字/结构到图表规格的规划。加上 `--cache-dir .\var\real-eval\cache` 可以额外在 `evals.real` 缓存的真实论文表格上运行同一规划器，统计可规划为图表的比例（观察项，无真值标注）。

## 目录索引

```text
src/paperstage/
  __init__.py              对外公共 API
  __main__.py              python -m paperstage 入口
  language.py              中英文输出判断、页脚与写作/预答辩文案
  app/
    cli.py                 命令行与阶段编排
    web.py                 FastAPI 工作台、SSE 状态流和异步任务接线
    auth.py                可选多用户认证、口令摘要、会话签名和项目归属
    web/                   前端页面：index.html、app.js、样式和 locales 词条
  domain/
    models.py              证据、大纲、单页、回执、QA、预答辩和项目模型
    results.py             结构化结果事实的展示格式化
  features/
    outline/               论文解析、证据抽取、语言切换与大纲生成
      paper.py
      director.py
      language_selection.py
    writing/               逐页 Writer、文本／视觉／表格角色、组装和并行
      slide_writer.py
      slide_agents.py
      table_reader.py
      image_generator.py
      checkpoint.py        逐页写作断点续跑
    slide_review/          预答辩、修订、单页检查、节奏、模拟答辩和视觉检查
      examiner.py
      revision.py
      checks.py
      pacing.py
      rehearsal.py
      result_evidence.py
      vision_qa.py
    versioning/            审计时间线、渲染快照与语义版本对比
      timeline.py
      snapshots.py
      diff.py
    collaboration/         单页评论（comments.json，文件锁 + 原子写）
      comments.py
  rendering/
    layouts.py             学术布局与槽位
    charts.py              表格行 → 原生图表规格
    renderer.py            PPTX、图表和原生表格渲染
    template.py            模板填充渲染器（占位符 / token）
    template_library.py    PPTX 模板库（上传校验、元数据/母版版式检查、安全落盘）
    tables.py              原生表格分页与列宽
    text.py                文本测量与换行
    screenshots.py         PowerPoint COM 截图导出
    pdf_export.py          PowerPoint COM PDF 导出（ExportAsFixedFormat）
    fonts.py               本地可用字体枚举与字体回退检测
    qa.py                  渲染回执、截图与字体 QA
    handout.py             讲稿手册 Markdown / 可打印 HTML
  workflow/
    approvals.py           大纲/导出审批门禁
    jobs.py                SQLite 任务队列与工作池
    metrics.py             任务阶段、Agent 与模型用量统计
    pipeline.py            面向程序调用的可注入流程组件
    ports.py               阶段接口协议
    store.py               原子 JSON、文件锁、state_version 迁移
  llm/
    chat.py                OpenAI 兼容文本/视觉请求
    usage.py               token/调用计量
    env.py                 模型超时配置
  fixtures/
    demo.py                离线示例项目
evals/
  cases.py                 10 个合成论文评测场景
  run.py                   合成评测执行器和报告
  real_cases.py            8 篇 arXiv 论文来源和预期关键词
  real.py                  真实论文下载、缓存和评测
  human.py                 人工评分读取、校验和合并
  compare.py               单 Agent vs 多角色 Writer
  parallel.py              串行 vs 并行 Writer
  chart_benchmark.py       表格→图表抽取基准（8 个样例）
  table_benchmark.py       表格→图表规划基准（28 个用例，按字段统计通过率，可读真实缓存表格）
  load_test.py             网页任务队列与渲染压测
  seed_demo_project.py     生成演示项目
docs/
  architecture.md          当前调用链、源码职责、运行产物和边界
  architecture.html        可视化架构图
  images/                  架构图和评分图
  screenshots/             Web / 修订 / 原生图表截图
  results/                 可提交的评测报告和评分表
tests/
  test_auth.py             多用户登录、会话和项目归属隔离
  test_charts.py           原生图表规划与结果证据
  test_comments.py         单页评论持久化、校验与多用户隔离
  test_fonts.py            字体回退检测与非阻塞 QA 警告
  test_pdf_export.py       PDF 导出服务、接口、CLI 与错误处理
  test_table_benchmark.py  表格→图表规划基准与报告输出
  test_version_audit.py    审计时间线、渲染快照与语义版本对比
  test_cli_render.py       命令行渲染与模板接线
  test_design_models.py    设计 token 与布局模型校验
  test_directors.py        大纲 Director
  test_eval_suite.py       合成评测套件
  test_examiners.py        预答辩 Examiner
  test_extractors.py       PDF/DOCX 证据抽取
  test_features_extra.py   语言切换、结果事实等补充特性
  test_handout.py          讲稿手册 Markdown / HTML / 文件名
  test_human_scores.py     人工评分汇总
  test_i18n.py             中英词条、静态文案和脚本词条检查
  test_image_generator.py  概念插图生成
  test_models.py           领域模型校验
  test_pacing.py           讲稿节奏估算
  test_pipeline.py         可注入流程组件
  test_presenter.py        演讲模式提词器
  test_project_list.py     最近项目列表与删除/任务启动串行
  test_regenerate.py       单页重新生成与历史版本
  test_rehearsal_summary.py 跨页模拟答辩成绩单
  test_render_qa.py        渲染回调与截图 QA
  test_render_versions.py  渲染版本列表与历史截图
  test_renderer.py         固定模板渲染器
  test_result_evidence.py  结果事实与原表定位
  test_revision.py         自动修订闭环
  test_slide_agents.py     专业 Writer 分工
  test_slide_restore.py    单页恢复历史版本
  test_sse.py              SSE 状态流
  test_store.py            项目状态持久化与迁移
  test_table_reader.py     表格 OCR 识别
  test_batch_projects.py   批量上传建项目、逐文件错误与归属隔离
  test_frontend_wave2.py   模板库/批量上传/语音辅助前端契约检查
  test_job_queue_leases.py 共享队列原子领取、租约心跳与过期接管
  test_template_library.py 模板库上传/校验/删除、项目选模板渲染与母版保留
  test_template_renderer.py 模板填充渲染器与网页模板配置
  test_usage.py            模型用量统计
  test_vision_qa.py        视觉 QA 结果合并
  test_vision_qa_api.py    视觉 QA 接口
  test_web_api.py          网页上传、审批、编辑、模拟答辩与导出
  test_writers.py          逐页 Writer
var/                       本地运行产物、论文缓存和 Web 项目数据
```

Web 项目默认在 `var/web-projects/<project_id>/`。源文件和选项在项目根目录，论文裁图在 `assets/`，状态与审批保存在 `project.json`，单页评论保存在 `comments.json`（文件锁 + 原子写），PDF 导出在 `exports/`。每次成稿或单页修改把 PPTX、截图、总览图和紧凑的 `deck-snapshot.json` 写入独立的 `renders/<run_id>/`，项目状态指向当前版本。

网页任务队列保存在 `var/web-projects/jobs.sqlite3`，记录每个项目最近一次任务的状态。单服务进程重启时会立刻把上次遗留的 `running` 任务改回 `queued` 继续执行；多进程共享队列时则由租约过期接管。成稿任务会沿用已保存的阶段结果，已失败的任务可在工作台手动重试。每个进程默认同时处理两个项目，可以用 `PAPERSTAGE_WEB_WORKERS` 调整。每个项目同时只执行一个任务，PowerPoint 截图导出按顺序执行。

多进程部署：设置 `PAPERSTAGE_WEB_SHARED_QUEUE=1` 后，可以启动多个 `paperstage-web` 进程（或 uvicorn 多 worker）指向同一个 `PAPERSTAGE_WEB_PROJECTS`，各进程不再抢独占锁，而是共享同一个 SQLite 队列。每次领取任务在 `BEGIN IMMEDIATE` 事务里原子完成，并写入 `worker_id`、`claim_id` 与 `lease_expires_at`；执行期间由心跳线程续租（`PAPERSTAGE_JOB_LEASE_SECONDS`，默认 30 秒，空闲轮询 `PAPERSTAGE_JOB_POLL_SECONDS`），完成/失败回写必须匹配自己的 `claim_id`，因此旧执行者的过期结果不会覆盖新接管者，也不会重复执行同一任务。崩溃进程留下的 `running` 任务在租约过期后被其他 worker 自动接管。默认（`0`）保持原来的单进程独占数据目录行为；共享模式仍要求所有进程在同一台机器的本地文件系统上访问同一数据根，项目状态 JSON/评论仍依赖文件锁，跨机器共享存储不在支持范围内。

页面状态通过 `GET /api/projects/<id>/events` 的 SSE 推送：状态指纹（阶段、闸门、任务字段、页面数、`project.json` 修改时间）变化时才发一次全量状态，空闲时每 15 个心跳周期发一个注释行保活；浏览器不支持 SSE 或连接断开时自动退回 1.3 秒轮询。`?once=N&interval=秒` 可以限制推送次数和间隔，方便脚本和测试消费。

网页任务卡的「运行统计」记录排队、执行、各阶段及各 Agent 角色的耗时，同时显示网关返回的模型用量。`PAPERSTAGE_MODEL_PRICES` 接受 JSON 对象，例如 `{"your-model":[2,8]}`，数组分别是每百万输入与输出 Token 的美元价格。费用估算会标明覆盖的调用数。恢复任务时，排队时长从最初入队计算，执行统计对应当前执行尝试。

在项目目录运行 `python -m evals.load_test --projects 8 --workers 2` 可压测网页成稿队列和原生 PPTX 渲染。脚本使用临时项目与离线 Writer，统计队列耗时、执行 P50、P95 和完成数。

## 命名

项目统一叫 **PaperStage**：Python 包 `paperstage`、命令 `paperstage` / `paperstage-web`、环境变量 `PAPERSTAGE_*`。

| 旧名 | 现名 |
| --- | --- |
| 包 `defense_deck` | `paperstage` |
| 命令 `defense-deck` / `defense-deck-web` | `paperstage` / `paperstage-web` |
| `DEFENSE_DECK_WEB_WORKERS` | `PAPERSTAGE_WEB_WORKERS` |
| `DEFENSE_DECK_MODEL_PRICES` | `PAPERSTAGE_MODEL_PRICES` |
| `DEFENSE_DECK_WEB_HOST` / `_PORT` / `_PROJECTS` | `PAPERSTAGE_WEB_HOST` / `_PORT` / `_PROJECTS` |
| `DEFENSE_DECK_ACCEPTANCE_POWERPOINT` | `PAPERSTAGE_ACCEPTANCE_POWERPOINT` |
| `DefenseDeckPipeline` | `PaperStagePipeline` |

旧的 `DEFENSE_DECK_*` 环境变量和 `defense_deck` 导入路径不再生效，需要同步修改 `.env` 和调用脚本。`var/` 下已有的项目数据不受影响。

## 模板填充渲染器

`TemplateFillerRenderer` 不再从零排版，而是把每页内容填进你自己的 PPTX 模板（学校模板、课题组模板都行）：

```powershell
.\.venv\Scripts\python.exe -m paperstage --project .\var\project.json `
  --render .\out --template .\templates\school.pptx
```

- 两种填充方式，优先用占位符：页面上有标题/正文占位符就写进占位符（正文按要点分段，`OBJECT` 和 `BODY` 都认）；否则替换文本框里的 token。
- 支持的 token：`{{title}}`、`{{key_message}}`、`{{bullets}}`、`{{footer}}`、`{{slide_id}}`、`{{notes}}`。token 被拆到多个 run 里也能替换，尽量保留模板原有字体。
- 模板页数必须 ≥ 答辩稿页数，多出来的模板页在输出里删除；页数不够会直接报错并提示。
- 演讲备注写进页面备注区。
- **边界**：只填文字和备注，不改母版配色、不替换图片；图片/图表占位符（`{{asset}}`）还没实现。回执不带逐框几何，所以版式 QA 只看截图和文件，不做字号溢出判断。
- 网页端可以设置 `PAPERSTAGE_TEMPLATE=<模板路径>`，之后每次渲染（含单页修改后的重渲染）都用这份模板填充。配置指向的文件不存在时，服务启动和渲染会直接报错，不会静默回退到固定模板。模板页既没有占位符也没有 token 时，渲染器会补一个标题文本框。

### PPTX 模板库与项目级模板

- 存储位置：`<PAPERSTAGE_WEB_PROJECTS>/templates/<template_id>/`，每个模板固定包含 `template.pptx` 与 `meta.json`；可用 `PAPERSTAGE_TEMPLATES_DIR` 单独指定模板库目录。上传文件名会去掉路径与非法字符后只作为显示名保存，磁盘路径只使用随机 12 位十六进制 ID。
- 接口：
  - `POST /api/templates`（multipart 字段 `template`）：校验 `.pptx` 扩展名、非空、大小上限（50 MB）、ZIP 结构（必须含 `ppt/presentation.xml`）、`python-pptx` 可解析且至少有 1 页；失败返回 400/413 和明确原因。返回的元数据包含 `name`、`size_bytes`、`slide_count`、`slide_width` / `slide_height`（EMU 与英寸）、`masters`（各母版的版式名称）、`layouts`、`slide_layouts`、`placeholder_count` / `placeholders`（title/body/subtitle/other 数量）、`tokens`（检测到的 `{{token}}` 名称）以及对应布尔标记。
  - `GET /api/templates`、`GET /api/templates/<template_id>`：列出/查看模板元数据。
  - `DELETE /api/templates/<template_id>`：删除模板目录。开启认证时模板记录 `owner`，列表只显示自己上传的和无归属的共享模板，访问/删除/选用他人模板返回 403。
- 项目选择：`POST /api/projects` 和 `POST /api/projects/batch` 可带 `template_id` 表单字段；已有项目使用 `PUT /api/projects/<project_id>/template`（`{"template_id": "<id>"}` 或 `null` 清除）。项目已有渲染结果时，切换模板会自动启动 `rerender` 任务按当前稿件重新渲染并重置导出审批；还没有成稿时只保存选择。项目状态接口会返回 `template: {template_id, name, missing}`。
- 渲染优先级：项目选中的模板 > `PAPERSTAGE_TEMPLATE` > 固定模板渲染器。选中的模板被删除或文件缺失时，状态里 `missing=true`，`POST /api/projects/<id>/generate` 直接返回 409，后台渲染任务会以「所选模板不存在或已被删除」失败——**不会静默回退**到全局模板或固定渲染器。渲染仍由 `TemplateFillerRenderer` 在原模板副本上填字，所以模板的母版、主题、版式与页面尺寸保持不变。
- 命令行：`paperstage --project ... --render out --template-id <template_id>` 从模板库按 ID 选模板（模板库目录同样遵循 `PAPERSTAGE_TEMPLATES_DIR`，默认 `<PAPERSTAGE_WEB_PROJECTS>/templates`）；与 `--template <path>` 二选一，模板不存在时以退出码 2 结束。

## 多用户与服务化

默认仍是单用户本机模式：没有登录、项目全可见。需要多人共用一台服务时打开认证：

```powershell
# 1) 生成口令摘要（不写明文）
.\.venv\Scripts\python.exe -m paperstage.app.auth '你的口令'

# 2) 启动带认证的服务
$env:PAPERSTAGE_AUTH='1'
$env:PAPERSTAGE_USERS='alice:pbkdf2_sha256$200000$...$...,bob:pbkdf2_sha256$...'
$env:PAPERSTAGE_SECRET='一段随机字符串'          # 可选；不设会在项目根生成 .session-secret
$env:PAPERSTAGE_COOKIE_SECURE='1'               # 走 HTTPS 时打开
.\.venv\Scripts\python.exe -m paperstage.app.web
```

| 变量 | 作用 |
| --- | --- |
| `PAPERSTAGE_AUTH` | `1` 开启登录与项目归属校验；默认关闭 |
| `PAPERSTAGE_USERS` | `用户名:口令摘要` 逗号分隔；摘要用 `python -m paperstage.app.auth` 生成（也接受 `plain:明文`，仅供本机调试） |
| `PAPERSTAGE_SECRET` | 会话 cookie 的 HMAC 密钥；缺省时生成并复用 `var/web-projects/.session-secret` |
| `PAPERSTAGE_COOKIE_SECURE` | `1` 时 cookie 只走 HTTPS |
| `PAPERSTAGE_WEB_HOST` | 默认 `127.0.0.1`；要给别人访问就设 `0.0.0.0` 并通过反向代理加 TLS |
| `PAPERSTAGE_TEMPLATES_DIR` | 模板库目录；缺省为 `<PAPERSTAGE_WEB_PROJECTS>/templates` |
| `PAPERSTAGE_WEB_WORKERS` | 每个网页进程内并发执行的任务数，默认 `2` |
| `PAPERSTAGE_WEB_SHARED_QUEUE` | `1` 时允许多个网页进程共享同一数据目录与 SQLite 队列（原子领取 + 租约心跳）；默认 `0` 为单进程独占 |
| `PAPERSTAGE_JOB_LEASE_SECONDS` | 共享队列任务租约秒数，默认 `30`；执行期间每 1/3 租约续租一次 |
| `PAPERSTAGE_JOB_POLL_SECONDS` | worker 空闲时轮询共享队列的间隔，默认 `0.25` 秒 |

行为：

- 口令只存 PBKDF2-HMAC-SHA256 摘要（20 万次迭代、随机盐），会话是 HMAC 签名的 HttpOnly cookie，12 小时过期。
- 新项目创建时把用户名写进 `owner.json`；列表只显示自己的项目，访问别人的项目返回 403，删除也拦。**没有 `owner.json` 的旧项目视为共享项目**，任何已登录用户都能打开，方便老数据继续用。
- 认证只包一层 HTTP 中间件：除 `/`、`/static/*`、`/api/health`、`/api/login`、`/api/logout`、`/api/session` 外，所有接口都要会话；SSE 推送同样受保护。模板接口同样需要登录并按模板归属过滤。
- 默认仍是「一个网页进程管理一个数据目录」；需要多进程时打开 `PAPERSTAGE_WEB_SHARED_QUEUE=1`，多个同机进程可以共享 `var/web-projects` 与 `jobs.sqlite3`：任务领取是 SQLite 原子事务，带 `worker_id` / `claim_id` / 租约心跳，崩溃任务的过期租约会被其他 worker 接管，旧执行者的过期回写会被忽略。项目 JSON、评论和渲染目录仍用文件锁/独立目录保护单项目内写入；跨机器共享存储与分布式文件锁还没有实现。

## 当前边界

- 已有 PDF/DOCX 解析、大纲与 PPT 语言切换、逐页内容、固定模板渲染、模板填充渲染（`TemplateFillerRenderer` / `PAPERSTAGE_TEMPLATE`）、截图 QA、审批门禁、持久化、文件锁、Examiner、10 个合成用例和 8 篇真实论文评测
- 已接入页级并行 SlideWriter、Text/Visual/Table 专业 Agent、写作断点续跑和 QA/Examiner 驱动的自动修订
- Web 工作台已有 SQLite 任务队列（单进程独占或 `PAPERSTAGE_WEB_SHARED_QUEUE` 多进程共享，原子领取/租约/心跳）、SSE 状态推送、单页编辑/重新生成/恢复、版本并排对比、版本语义对比与审计时间线、单页评论、PDF 导出、演讲模式、节奏预估、讲稿手册、模拟答辩（可选浏览器朗读与语音听写）、批量上传建项目、PPTX 模板库与项目级模板选择、中英文界面和可选多用户登录（`PAPERSTAGE_AUTH` / `PAPERSTAGE_USERS`）
- 已有 3 篇单 Agent 基线、2 篇串并行、8 个旧表格→图表样例和 28 个扩展规划基准用例的量化报告；样本仍偏小
- 项目状态仍是本地 JSON（没有项目数据库）；任务队列是共享 SQLite（单机多进程可用，跨机器/网络文件系统未验证）；多用户只有可选登录和项目/模板归属隔离
- 语音朗读/听写依赖浏览器 Web Speech API（Chrome/Edge 等支持情况不同，识别通常需要 HTTPS 或 localhost 与麦克风权限）；不支持时自动退回纯文字练习，不涉及后端音频存储
- 截图 QA 以确定性图像检查为主，并新增确定性的字体回退检测（本机字体缺失时给不阻塞 warning）；可选「视觉检查」把截图交给视觉模型，结果只产出不阻塞的提示
- 版本语义快照只对之后的渲染落盘；旧项目没有快照时回退到单页修改历史或截图/分页元数据。PDF 导出依赖 Windows + PowerPoint COM（可注入替身做测试），与 PPTX 下载不同不要求导出审批
- 评论保存在项目级 `comments.json`，同一项目成员共享评论与解决权限；认证只隔离项目归属，不做单条评论的细粒度权限
- PDF Figure/Table 已作为 PNG 资产入页；`--table-ocr` 可把表格升级为原生可编辑表格
- VisualAgent 支持可选生图，但需要单独配置 `IMAGE_MODEL`
- 结果型表格可生成原生柱状/条形图，密集原生表格可分页。复杂表头和公式表格仍待优化
- 人工评分表已填内部初评，但 8 篇真实评测使用离线规则 Writer，不能替代外部评委
- 模板填充已支持文字占位符/token、备注、页数裁剪、模板库上传/校验/元数据检查（母版版式、占位符与 token 清单）和项目级模板选择；仍不支持编辑任意已有 PPTX 的母版版式或 PPT Master 可选后端

## 下一步

1. 用外部评审填一轮真正的人工评分，并扩大到 10 篇以上
2. 扩展复杂表头与公式表格的排版支持
3. 补充更多图表类型、主题字体配置和更细的视觉检查提示
4. 把表格→图表基准扩展到真实 PDF 表格 OCR 的字形准确率（当前 `evals/table_benchmark.py` 是规划基准，`--cache-dir` 只是观察项）
5. 支持编辑已有 PPTX 的版式/母版，评估 PPT Master 可选后端，并探索跨机器共享存储与分布式锁
