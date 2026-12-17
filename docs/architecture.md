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
    N --> O["下载可编辑 PPTX"]
    I --> N
    O --> P["讲稿手册 / 演讲模式 / 模拟答辩 / 版本对比"]
```

## 网页服务与任务

- `app/web.py` 是 FastAPI 工作台。启动时用 `ProjectStore` 文件锁独占 `var/web-projects/jobs.sqlite3`，由 `workflow/jobs.py` 的 `JobManager` 和 `PAPERSTAGE_WEB_WORKERS` 工作线程执行项目任务。
- 每个项目同一时间只允许一个排队或执行中的任务。`web.py` 按项目维护锁，删除项目与提交/启动任务互相串行，避免删目录时又启动新任务。客户端通过 `GET /api/projects/{id}/events` 的 SSE 接收状态，断开后回退轮询。
- 任务类型包括大纲、大纲语言切换、成稿生成、单页编辑/重新生成/恢复和视觉检查。任务消息、阶段、错误、排队/执行统计和模型用量记录在 SQLite 和任务卡中。
- 设置 `PAPERSTAGE_AUTH=1` 后，`app/auth.py` 中间件校验 HMAC 会话 cookie；项目创建时写 `owner.json`，列表/读取/删除按归属隔离，SSE 每轮推送前重新校验会话和归属。旧项目没有 `owner.json` 时视为共享项目。
- 模板配置 `PAPERSTAGE_TEMPLATE` 指向缺失文件时，服务启动和 `_build_renderer()` 直接报错，不回退到固定排版渲染器。

## 源码职责

| 需求 | 从这里读 |
| --- | --- |
| 网页接口、SSE、审批、单页复核和导出 | [`app/web.py`](../src/paperstage/app/web.py) |
| 登录、口令摘要、会话签名和项目归属 | [`app/auth.py`](../src/paperstage/app/auth.py) |
| 命令行分阶段执行或恢复已有项目 | [`app/cli.py`](../src/paperstage/app/cli.py) |
| 中英文判断、页脚和写作/预答辩文案 | [`language.py`](../src/paperstage/language.py) |
| 论文原文、页码、表格原图怎样变成证据 | [`features/outline/paper.py`](../src/paperstage/features/outline/paper.py) 和 [`domain/models.py`](../src/paperstage/domain/models.py) |
| 大纲生成、证据语言筛选和审批前切换语言 | [`features/outline/director.py`](../src/paperstage/features/outline/director.py) 和 [`features/outline/language_selection.py`](../src/paperstage/features/outline/language_selection.py) |
| 角色选择、并行上限、单页组装和断点续跑 | [`features/writing/slide_agents.py`](../src/paperstage/features/writing/slide_agents.py)、[`features/writing/slide_writer.py`](../src/paperstage/features/writing/slide_writer.py) 和 [`features/writing/checkpoint.py`](../src/paperstage/features/writing/checkpoint.py) |
| 预答辩、自动修订、数字检查和单页重写 | [`features/slide_review/examiner.py`](../src/paperstage/features/slide_review/examiner.py)、[`features/slide_review/revision.py`](../src/paperstage/features/slide_review/revision.py) 和 [`features/slide_review/checks.py`](../src/paperstage/features/slide_review/checks.py) |
| 节奏预估、模拟答辩和结果事实定位 | [`features/slide_review/pacing.py`](../src/paperstage/features/slide_review/pacing.py)、[`features/slide_review/rehearsal.py`](../src/paperstage/features/slide_review/rehearsal.py) 和 [`features/slide_review/result_evidence.py`](../src/paperstage/features/slide_review/result_evidence.py) |
| 可选视觉 QA | [`features/slide_review/vision_qa.py`](../src/paperstage/features/slide_review/vision_qa.py) |
| PPTX 渲染、原生图表/表格、模板填充、截图和 QA | [`rendering/renderer.py`](../src/paperstage/rendering/renderer.py)、[`rendering/template.py`](../src/paperstage/rendering/template.py)、[`rendering/charts.py`](../src/paperstage/rendering/charts.py)、[`rendering/screenshots.py`](../src/paperstage/rendering/screenshots.py) 和 [`rendering/qa.py`](../src/paperstage/rendering/qa.py) |
| 讲稿手册导出 | [`rendering/handout.py`](../src/paperstage/rendering/handout.py) |
| 审批、任务队列、指标、状态保存和版本兼容 | [`workflow/approvals.py`](../src/paperstage/workflow/approvals.py)、[`workflow/jobs.py`](../src/paperstage/workflow/jobs.py)、[`workflow/metrics.py`](../src/paperstage/workflow/metrics.py) 和 [`workflow/store.py`](../src/paperstage/workflow/store.py) |
| 面向程序调用的可注入流程 | [`workflow/pipeline.py`](../src/paperstage/workflow/pipeline.py) 和 [`workflow/ports.py`](../src/paperstage/workflow/ports.py) |
| 前端页面与中英词条 | [`app/web/app.js`](../src/paperstage/app/web/app.js)、[`app/web/index.html`](../src/paperstage/app/web/index.html) 和 [`app/web/locales/`](../src/paperstage/app/web/locales/) |

Web 在 `app/web.py` 组织任务，由进程内的 `JobManager` 排队执行。CLI 在自己的入口按参数执行各阶段。两者直接复用抽取器、Agent、渲染器和状态存储。`workflow/pipeline.py` 提供可注入接口，程序调用时可先 `plan`，批准大纲后再 `compose`。

逐页 Writer 为各角色提供当前页的证据，按 `slide_id` 合并输出，并可按「页 ID + 角色」保存/恢复写作断点。截图导出后，`RenderQA` 检查溢出、重叠和画布边界。启用自动修订时，`RevisionLoop` 根据版式阻塞或预答辩问题选页修改，最多三轮。模板填充渲染器支持标题/正文占位符与 `{{title}}` 等 token，模板页数不足会报错，多余页会删除，模板页没有可用占位符或 token 时补一个标题文本框。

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
    rehearsal/S03.json          模拟答辩记录（英文项目用 S03.en.json）
    renders/<run_id>/           对应版本的 PPTX、截图与总览图
```

每次成稿、单页修改或重新生成都会把 PPTX、截图和总览图写入独立的 `renders/<run_id>/`，项目状态指向当前版本；自动修订会在渲染目录下按 `round-NN` 保存中间结果。单页复核保存标题、结论、要点、备注和表格单元格修改，保留上一个版本的文字、问题与截图。模拟答辩按幻灯片版本指纹保存，单页改版后旧练习自动失效。导出审批以当前版本和当前 QA 为准；视觉检查只合并为不阻塞的警告。

讲稿手册（Markdown / 可打印 HTML）和演讲模式数据按项目状态即时生成，不额外落盘；界面词条放在 `app/web/locales/`，`tests/test_i18n.py` 检查中英词条完整、占位符一致、`index.html` 静态文案覆盖和脚本词条存在。

## 评测与测试入口

- `evals/run.py` 和 `evals/real.py` 跑合成场景与真实论文，验证生成流程、引用覆盖和质检。
- `evals/compare.py`、`evals/parallel.py` 和 `evals/chart_benchmark.py` 对比角色拆分、并行耗时和表格转图表行为；`evals/load_test.py` 压测网页任务队列。
- `tests/test_web_api.py` 覆盖网页上传与审批、单页编辑、模拟答辩和再次批准导出；`tests/test_template_renderer.py`、`tests/test_handout.py`、`tests/test_i18n.py`、`tests/test_project_list.py` 等覆盖模板配置、讲稿手册、界面词条和删除/任务启动并发保护。

启动和配置见 [README](../README.md) 和 [`.env.example`](../.env.example)，评测口径及报告见 [结果索引](results/README.md)。
