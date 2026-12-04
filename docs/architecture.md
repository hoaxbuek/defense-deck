# Defense Deck 架构

## 总览

```mermaid
flowchart LR
    A[论文 PDF / DOCX] --> B[EvidenceExtractor<br/>文本 · Figure/Table 资产 · caption]
    B --> C[EvidenceIndex<br/>可追溯证据与图表行]
    C --> D[Director<br/>答辩大纲]
    D --> E{Outline Gate<br/>人工批准}
    E --> F[Specialist Writer]
    F --> F1[Text Agent]
    F --> F2[Visual Agent]
    F --> F3[Table Agent]
    F1 --> G[SlideAssembler<br/>原生表格 / 图表规格]
    F2 --> G
    F3 --> G
    G --> H[FixedTemplateRenderer<br/>PPTX · 原生图表]
    H --> I[PowerPoint COM<br/>逐页 PNG]
    I --> J[RenderQA<br/>溢出 · 截图 · 重叠]
    J -->|有问题| K[RevisionLoop<br/>问题页重写]
    K --> H
    J -->|通过| L{Export Gate<br/>人工批准}
    L --> M[最终 PPTX]
    J -.-> N[Examiner<br/>预答辩问题]
    N -.-> K
```

## 关键设计

1. **证据先行**：`EvidenceExtractor` 不调用模型，先把论文拆成可引用的 `EvidenceItem`；图表页保留 caption、裁剪图片和可选的行列数据。
2. **角色分工**：Text / Visual / Table 三个专业 Agent 读取同一份叙事摘要和各自的页级证据子集，按 `slide_id` 合并；不是让多个 Agent 自由对话后再猜结果。
3. **渲染可验证**：PPTX 生成后由 PowerPoint COM 导出逐页 PNG，`RenderQA` 检查文字溢出、截图缺失、槽位重叠和画布边界。
4. **自动修订**：`RevisionLoop` 把 QA 阻塞问题或高难度预答辩问题映射到具体页面，只重写受影响的页，然后重新渲染和验收；最多 3 轮，保留最优版本。
5. **人工门禁**：大纲和导出各有一道审批门禁；项目状态、审批和修订记录都保存在带版本号的 JSON 中。
6. **评测分层**：自动结构指标、内部人工 rubric、单 Agent 基线、串并行和表格→图表基准分开报告，不把“没有溢出”当成“答辩质量高”。

## 目录边界

```text
src/defense_deck/
  extraction/   PDF/DOCX → 证据、caption、图表资产
  agents/       Director、Text/Visual/Table、Examiner、RevisionLoop
  rendering/    Layouts、原生图表、PPTX、截图、QA
  workflow/     审批、项目持久化、可注入 pipeline
  app/          CLI 和 Web 工作台
evals/          合成/真实论文、人工评分、基线、并行和图表基准
```

更细的模块职责和运行方式见 [README](../README.md)。
