# PaperStage 架构

## 从上传到下载

![PaperStage 架构](images/architecture.png)

```mermaid
flowchart TD
    A["上传论文 PDF 或 DOCX"] --> B["解析正文、页码和图表资产"]
    B --> C["Director 生成大纲（按论文/所选语言）"]
    C --> D{"用户批准大纲"}
    C --> L["审批前切换 PPT 语言"]
    L --> C
    D --> E["按页调度 Text、Visual、Table 角色并支持断点续跑"]
    E --> F["组装 DeckSpec 并校验引用"]
    F --> G["Examiner 生成预答辩问题"]
    G --> H["渲染 PPTX 和截图：固定排版或 PAPERSTAGE_TEMPLATE 模板填充"]
    H --> I["RenderQA 检查版式与截图"]
    I --> J{"可选自动修订"}
    J -->|"QA / Examiner 阻塞"| F
    J -->|"完成"| K["人工单页复核：编辑 / 重新生成 / 恢复版本"]
    K --> F
    I --> M["可选视觉检查（只产出警告）"]
    M --> N{"QA 通过并批准导出"}
    N --> O["下载可编辑 PPTX / 导出 PDF"]
    I --> N
    O --> P["讲稿手册 / 演讲模式 / 模拟答辩 / 版本对比"]
    O --> Q["审计时间线 / 语义版本对比 / 单页评论"]
    H --> R["每次渲染写入紧凑快照 deck-snapshot.json"]
    I --> S["字体回退检测（不阻塞 QA 警告）"]
```

## 网页服务与任务

- FastAPI 工作台拆分为三个模块：`app/web.py` 负责应用装配、lifespan（队列独占锁与 worker 生命周期）、共享辅助函数/请求模型，并在文件末尾从 `web_jobs.py`、`web_routes.py` 重新导出处理器与路由函数，保持 `paperstage.app.web` 命名空间不变（测试 monkeypatch 与调用点无需改动）；`app/web_routes.py` 定义全部 HTTP/SSE 路由；`app/web_jobs.py` 定义后台任务执行器（由 `workflow/jobs.py` 的 `JobManager` 和 `PAPERSTAGE_WEB_WORKERS` 工作线程调用）。
- 启动时默认用 `ProjectStore` 文件锁独占 `var/web-projects/jobs.sqlite3`；设置 `PAPERSTAGE_WEB_SHARED_QUEUE=1` 时不抢独占锁，靠 SQLite 原子领取、租约/心跳与崩溃接管支持多进程共享队列。
- 每个项目同一时间只允许一个排队或执行中的任务。`web.py` 的 `_project_lock(project_id)`（进程内 `RLock`）串行化所有状态变更路由（删除、提交/取消任务、单页编辑/重写/恢复、切换语言/模板、`approve_outline`、`run_claim_audit`、`approve_export`、PDF 导出），避免检查任务状态与启动任务之间的 TOCTOU。`approve_outline`、`run_claim_audit`、`approve_export` 的 `project.json` 写入统一走 `ProjectStore.update()` 在文件锁内读-改-写，`_run_and_store_claim_audit` 的模型审计在锁外执行、结果在锁内按 `deck_sha256` 复核后合并，不覆盖并发写入的审批、QA 非审计问题或历史字段。客户端通过 `GET /api/projects/{id}/events` 的 SSE 接收状态，断开后回退轮询。
- 事件循环与写栅栏约定：纯同步且涉及文件锁/磁盘 I/O 的路由一律声明为普通 `def`（由 FastAPI 在线程池执行，避免 `ProjectStore.lock()` 的 `time.sleep` 自旋阻塞事件循环，也不在 `async def` 里跨 `await` 持有 `_project_lock`）；`run_claim_audit` 因含模型审计保留 `async def`，内部通过 `run_in_threadpool` 把整个加锁流程放进工作线程（anyio 会复制 `ContextVar`，`workflow/fencing.py` 的租约写栅栏可跨线程生效）；`upload_template` 保留 `async def` 读取上传流，把模板落盘校验 `library.add` 包进 `run_in_threadpool`；`create_project` / `create_projects_batch`（`await` 读取上传文件）与 `project_events`（SSE 流，内部 `asyncio.to_thread` 查询状态）保留 `async def`。
- 任务类型包括大纲、大纲语言切换、成稿生成、单页编辑/重新生成/恢复、重渲染和视觉检查。任务消息、阶段、错误、排队/执行统计和模型用量记录在 SQLite 和任务卡中。
- 每次成功渲染都会在同目录写入紧凑快照 `deck-snapshot.json`（`features/versioning/snapshots.py`），自动修订的中间轮次也会写快照。`GET /api/projects/{id}/timeline` 由 `features/versioning/timeline.py` 从项目字段、审批时间、渲染目录、快照 QA、自动修订记录、单页修改历史和评论汇总时间线；`GET /api/projects/{id}/diff` 由 `diff.py` 对比两个版本的标题、关键结论、要点、证据编号、布局、演讲备注以及 QA/审批状态。旧版本没有快照时回退到单页修改历史，再没有则只比较截图与分页元数据。
- 单页评论由 `features/collaboration/comments.py` 保存在项目目录 `comments.json`，复用 `ProjectStore` 的文件锁并原子写入。开启认证时评论作者/解决人取当前会话用户；项目归属和登录校验沿用同一 HTTP 中间件。
- PDF 导出与跨平台回退：`rendering/pdf_export.py` 的可注入 `PowerPointPDFExporter` 和 `rendering/screenshots.py` 的 `PowerPointScreenshotExporter` 支持 `PAPERSTAGE_PDF_BACKEND` / `PAPERSTAGE_SCREENSHOT_BACKEND`（`auto` 默认 / `powerpoint` / `libreoffice`）。`auto` 在 Windows 优先 PowerPoint COM（PDF 用 `SaveAs` ppSaveAsPDF，截图用 `Presentation.Export`），失败时若本机具备 `soffice`（截图还需 `pdftoppm`）则自动回退 LibreOffice 链路；非 Windows 直接使用 LibreOffice 链路（`soffice --headless --convert-to pdf` → PDF，`pdftoppm -png -r <dpi>` → 单页 PNG，DPI 按 PDF 页尺寸与目标宽高框计算以保持宽高比）。外部命令统一在 `rendering/office_cli.py` 封装：独立 `-env:UserInstallation` 配置目录避免附着桌面进程、ASCII 临时副本文件名、超时/退出码/输出存在且非空校验、pdftoppm 页码连续性校验；二进制探测支持 `PAPERSTAGE_SOFFICE_PATH` / `PAPERSTAGE_PDFTOPPM_PATH` 覆盖，全部不可用时抛出含 Debian/Ubuntu、macOS、Windows 安装指引的 `RuntimeError`。根目录 `Dockerfile`（含 `libreoffice-impress`、`poppler-utils`、`fonts-noto-cjk` 与中文字体族别名）提供 Linux 容器化运行环境。网页通过 `POST/GET /api/projects/{id}/export/pdf` 使用，CLI 用 `--export-pdf` / `--pdf-out`。
- PDF 导出一致性门禁：`export_pdf` 把当前 PPTX 导出到 `exports/<pptx_stem>.pdf`，并在 `exports/pdf-export.json` 记录 `file`、`source_pptx`（文件名）、`source_pptx_relpath`（相对项目目录路径，用于区分不同 `renders/<run_id>/deck.pptx`）和 `source_pptx_sha256`（内容哈希，捕获同路径覆盖写）。`download_pdf` 要求 PDF 记录与当前 `project.render.pptx_path` 的文件名、相对路径、SHA-256 全部一致且导出审批有效：从未导出返回 `404`，导出审批被重置返回 `403`，记录缺失上述字段或与最新 PPTX 不一致返回 `409`（提示“PPTX 已更新，请重新导出 PDF”）；`project_status` 的 `pdf_url` 同步隐藏过期 PDF（SSE 指纹随之推送变更），前端引导重新导出。`timeline.py` 的 `pdf_exported` 历史事件仍按导出记录原样展示，不因后续重渲染抹掉历史事件。
- 生图外链 URL 下载安全（`features/writing/image_generator.py` 的 `download_image_from_url` / `validate_image_download_url`）：上游返回 `data[].url` 时默认仅允许 `https`（`PAPERSTAGE_IMAGE_DOWNLOAD_ALLOW_HTTP=1` 仅放开本地 http 联调，不放行私网 IP），拒绝 URL 内嵌用户名/密码；用 `ipaddress` 校验 IP 字面量与 `getaddrinfo` 解析出的全部 IPv4/IPv6 地址（含 IPv4-mapped IPv6、CGNAT 100.64/10），拒绝 loopback/私网/link-local/组播/保留/非全球单播地址（任一记录为内网即整体拒绝）。下载显式关闭自动重定向、禁用环境代理（`trust_env=False`），手动跟随最多 5 跳且每跳重新做协议与 IP 校验；校验响应 `Content-Type` 必须为 `image/*`，先查 `Content-Length` 再流式读取，超过 10MB 立即中止（抛 `ValueError`，不进入网络重试循环）。`b64_json` 分支不涉及外部 URL 请求。
- `rendering/fonts.py` 把 Deck 主题字体和渲染文本帧字体与本机可用字体（Windows 注册表、常见字体目录或 `PAPERSTAGE_AVAILABLE_FONTS`）比对，`RenderQA` 对缺失字体追加不阻塞的 warning；枚举不到字体时跳过。
- 设置 `PAPERSTAGE_AUTH=1` 后，`app/auth.py` 中间件校验 HMAC 会话 cookie；项目创建时写 `owner.json`，列表/读取/删除按归属隔离，SSE 每轮推送前重新校验会话和归属。旧项目没有 `owner.json` 时视为共享项目。
- 模板配置 `PAPERSTAGE_TEMPLATE` 指向缺失文件时，服务启动和 `_build_renderer()` 直接报错，不回退到固定排版渲染器。

## 源码职责

| 需求 | 从这里读 |
| --- | --- |
| FastAPI 应用装配、lifespan、共享辅助函数与请求模型、命名空间再导出 | [`app/web.py`](../src/paperstage/app/web.py) |
| 网页 HTTP/SSE 路由、审批、单页复核、评论/审计/差异接口和 PDF 导出门禁 | [`app/web_routes.py`](../src/paperstage/app/web_routes.py) |
| 网页后台任务处理器（抽取、写作、渲染、修订、单页编辑/重写/恢复、视觉 QA） | [`app/web_jobs.py`](../src/paperstage/app/web_jobs.py) |
| 审计时间线、渲染快照和语义版本对比 | [`features/versioning/timeline.py`](../src/paperstage/features/versioning/timeline.py)、[`features/versioning/snapshots.py`](../src/paperstage/features/versioning/snapshots.py) 和 [`features/versioning/diff.py`](../src/paperstage/features/versioning/diff.py) |
| 单页评论持久化与校验 | [`features/collaboration/comments.py`](../src/paperstage/features/collaboration/comments.py) |
| 登录、口令摘要、会话签名和项目归属 | [`app/auth.py`](../src/paperstage/app/auth.py) |
| 命令行分阶段执行或恢复已有项目 | [`app/cli.py`](../src/paperstage/app/cli.py) |
| 中英文判断、页脚和写作/预答辩文案 | [`language.py`](../src/paperstage/language.py) |
| 论文原文、页码、表格原图怎样变成证据 | [`features/outline/paper.py`](../src/paperstage/features/outline/paper.py) 和 [`domain/models.py`](../src/paperstage/domain/models.py) |
| 大纲生成、证据语言筛选和审批前切换语言 | [`features/outline/director.py`](../src/paperstage/features/outline/director.py) 和 [`features/outline/language_selection.py`](../src/paperstage/features/outline/language_selection.py) |
| 角色选择、并行上限、单页组装和断点续跑 | [`features/writing/slide_agents.py`](../src/paperstage/features/writing/slide_agents.py)、[`features/writing/slide_writer.py`](../src/paperstage/features/writing/slide_writer.py) 和 [`features/writing/checkpoint.py`](../src/paperstage/features/writing/checkpoint.py) |
| 预答辩、自动修订、数字检查和单页重写 | [`features/slide_review/examiner.py`](../src/paperstage/features/slide_review/examiner.py)、[`features/slide_review/revision.py`](../src/paperstage/features/slide_review/revision.py) 和 [`features/slide_review/checks.py`](../src/paperstage/features/slide_review/checks.py) |
| Claim 级证据审计（数值核查与同表同列派生差值规则、在线语义核验、按 `deck_sha256` 判陈旧、合并非审计 QA 问题） | [`features/slide_review/claims.py`](../src/paperstage/features/slide_review/claims.py) |
| 逐页照抄率与评委三维评分（离线启发式与模型评审回退） | [`features/slide_review/quality.py`](../src/paperstage/features/slide_review/quality.py) |
| 概念插图生成、外链图片 SSRF 防护与体积/类型校验 | [`features/writing/image_generator.py`](../src/paperstage/features/writing/image_generator.py) |
| 节奏预估、模拟答辩和结果事实定位 | [`features/slide_review/pacing.py`](../src/paperstage/features/slide_review/pacing.py)、[`features/slide_review/rehearsal.py`](../src/paperstage/features/slide_review/rehearsal.py) 和 [`features/slide_review/result_evidence.py`](../src/paperstage/features/slide_review/result_evidence.py) |
| 可选视觉 QA | [`features/slide_review/vision_qa.py`](../src/paperstage/features/slide_review/vision_qa.py) |
| PPTX 渲染、原生图表/表格、模板填充、截图和 QA | [`rendering/renderer.py`](../src/paperstage/rendering/renderer.py)、[`rendering/template.py`](../src/paperstage/rendering/template.py)、[`rendering/charts.py`](../src/paperstage/rendering/charts.py)、[`rendering/screenshots.py`](../src/paperstage/rendering/screenshots.py) 和 [`rendering/qa.py`](../src/paperstage/rendering/qa.py) |
| PDF 导出、跨平台 LibreOffice/Poppler 后备命令封装与字体回退检测 | [`rendering/pdf_export.py`](../src/paperstage/rendering/pdf_export.py)、[`rendering/office_cli.py`](../src/paperstage/rendering/office_cli.py) 和 [`rendering/fonts.py`](../src/paperstage/rendering/fonts.py) |
| 讲稿手册导出 | [`rendering/handout.py`](../src/paperstage/rendering/handout.py) |
| 审批、SQLite 租约任务队列、租约写栅栏（ContextVar）、指标、文件锁原子状态保存和版本兼容 | [`workflow/approvals.py`](../src/paperstage/workflow/approvals.py)、[`workflow/jobs.py`](../src/paperstage/workflow/jobs.py)、[`workflow/fencing.py`](../src/paperstage/workflow/fencing.py)、[`workflow/metrics.py`](../src/paperstage/workflow/metrics.py) 和 [`workflow/store.py`](../src/paperstage/workflow/store.py)（`ProjectStore.update()` 锁内读-改-写） |
| 面向程序调用的可注入流程 | [`workflow/pipeline.py`](../src/paperstage/workflow/pipeline.py) 和 [`workflow/ports.py`](../src/paperstage/workflow/ports.py) |
| 前端页面与中英词条 | [`app/web/app.js`](../src/paperstage/app/web/app.js)、[`app/web/index.html`](../src/paperstage/app/web/index.html) 和 [`app/web/locales/`](../src/paperstage/app/web/locales/) |

Web 在 `app/web.py` 组织任务，由进程内的 `JobManager` 排队执行。CLI 在自己的入口按参数执行各阶段。两者直接复用抽取器、Agent、渲染器和状态存储。`workflow/pipeline.py` 提供可注入接口，程序调用时可先 `plan`，批准大纲后再 `compose`。

逐页 Writer 为各角色提供当前页的证据，按 `slide_id` 合并输出，并可按「页 ID + 角色」保存/恢复写作断点。截图导出后，`RenderQA` 检查溢出、重叠和画布边界。启用自动修订时，`RevisionLoop` 根据版式阻塞或预答辩问题选页修改，最多三轮。模板填充渲染器支持标题/正文占位符与 `{{title}}` 等 token，模板页数不足会报错，多余页会删除，模板页没有可用占位符或 token 时补一个标题文本框。

写作质量有两层保障。Writer 的提示词面向答辩委员会：核心结论先给判断、要点以结论开头并用数据支撑、除术语和数值外禁止照抄论文原文（附好/坏要点示例），证据文本按类别放宽截断（结果与表格证据 1200 字符，其余 720）。启用 `PAPERSTAGE_SLIDE_JUDGE=1` 后，成稿先经 `features/slide_review/quality.py` 评审：`verbatim_overlap` 用字符/词 n-gram 检测页面文字与论文原文（quote 与表格单元格）的重合率，`SlideJudge` 按评委视角给每页打证据忠实/叙事/可读性三维分——离线规则可独立评分，模型评审失败自动回退——均分低于 `PAPERSTAGE_JUDGE_THRESHOLD`（默认 3.5）的页面以 `Judge` 触发进入 `RevisionLoop`，优先级为 QA > Judge > 预答辩，同一批评审意见跨轮去重。

## 项目会留下什么

```text
var/web-projects/
  jobs.sqlite3                  项目任务队列（每个项目最近一次任务）
  .session-secret               可选认证的会话密钥（未设 PAPERSTAGE_SECRET 时生成）
  <project_id>/
    paper.pdf 或 paper.docx     上传原件
    options.json                受众、答辩时长、模型模式和并行设置
    owner.json                  开启认证时的项目归属
    assets/                     论文图表裁图与可选生成插图
    project.json                证据、大纲、页面、QA、审批和单页修改记录
    project.json.writing.json   逐页写作断点（存在时）
    comments.json               单页审阅评论（文件锁 + 原子写，存在时）
    rehearsal/S03.json          模拟答辩记录（英文项目用 S03.en.json）
    exports/                    PDF 导出与 pdf-export.json 元数据（含源 PPTX 相对路径与 SHA-256，存在时）
    renders/<run_id>/           对应版本的 PPTX、截图、总览图和 deck-snapshot.json
```

每次成稿、单页修改或重新生成都会把 PPTX、截图、总览图和紧凑快照写入独立的 `renders/<run_id>/`，项目状态指向当前版本；自动修订会在渲染目录下按 `round-NN` 保存中间结果。单页复核保存标题、结论、要点、备注和表格单元格修改，保留上一个版本的文字、问题与截图；`edited_at` 与审批 `decided_at`、项目 `created_at`/`outline_generated_at` 为审计时间线提供准确时间，旧项目缺失时回退到文件修改时间或“时间未知”。模拟答辩按幻灯片版本指纹保存，单页改版后旧练习自动失效。导出审批以当前版本和当前 QA 为准；视觉检查、字体回退检测只合并为不阻塞的警告。PDF 导出把当前 PPTX 经 PowerPoint COM 或 LibreOffice 后备链路写到 `exports/`，不改变项目审批状态；`pdf-export.json` 记录源 PPTX 指纹，重渲染或同路径改写 PPTX 后旧 PDF 立即失效（下载返回 409，状态接口隐藏 `pdf_url`），须重新导出后才能下载。

讲稿手册（Markdown / 可打印 HTML）和演讲模式数据按项目状态即时生成，不额外落盘；界面词条放在 `app/web/locales/`，`tests/test_i18n.py` 检查中英词条完整、占位符一致、`index.html` 静态文案覆盖和脚本词条存在。

## 评测与测试入口

- `evals/run.py` 和 `evals/real.py` 跑合成场景与真实论文，验证生成流程、引用覆盖和质检。
- `evals/compare.py`、`evals/parallel.py` 和 `evals/chart_benchmark.py` 对比角色拆分、并行耗时和表格转图表行为；`evals/table_benchmark.py` 用 28 个整理用例按字段统计表格→图表规划通过率（`--cache-dir` 可读取真实缓存表格作观察项，不代表 OCR 准确率）；`evals/load_test.py` 压测网页任务队列。
- `tests/test_web_api.py` 覆盖网页上传与审批、单页编辑、模拟答辩和再次批准导出；`tests/test_web_concurrency_and_pdf_consistency.py` 覆盖审批/审计路由 `_project_lock` 互斥、并发审计与字段更新不丢写、写栅栏 `ContextVar` 跨线程传播和 PPTX 更新后 PDF 下载 `409`；`tests/test_image_url_security.py` 离线覆盖图片 URL 的私网/协议/重定向/Content-Type/流式体积上限拦截；`tests/test_render_fallback.py` 用 Mock 外部命令覆盖 LibreOffice 与 pdftoppm 后备链路（真实 PyMuPDF 生成测试 PDF 校验页数/DPI）。`tests/test_template_renderer.py`、`tests/test_handout.py`、`tests/test_i18n.py`、`tests/test_project_list.py` 等覆盖模板配置、讲稿手册、界面词条和删除/任务启动并发保护；`tests/test_version_audit.py`、`tests/test_comments.py`、`tests/test_pdf_export.py`、`tests/test_fonts.py` 和 `tests/test_table_benchmark.py` 覆盖审计/差异、评论权限隔离、PDF 导出/字体回退和规划基准。

启动和配置见 [README](../README.md) 和 [`.env.example`](../.env.example)，评测口径及报告见 [结果索引](results/README.md)。
