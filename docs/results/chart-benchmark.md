# 表格 → 图表抽取基准

- 用例：8
- 全字段通过：8（100%）

| 用例 | 期望图表 | 决策 | 类型 | 系列 | 类别数 | 数值 | 通过 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| attention-table2 | 是 | ✓ | ✓ | ✓ | ✓ | — | ✓ |
| accuracy-single-header | 是 | ✓ | ✓ | ✓ | ✓ | — | ✓ |
| percentage-table | 是 | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| many-categories | 是 | ✓ | ✓ | ✓ | ✓ | — | ✓ |
| dense-ablation | 否 | ✓ | ✓ | ✓ | ✓ | — | ✓ |
| non-result-title | 否 | ✓ | ✓ | ✓ | ✓ | — | ✓ |
| all-text-table | 否 | ✓ | ✓ | ✓ | ✓ | — | ✓ |
| sparse-values | 是 | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |

> 仅检验表格数字 → 图表规格的规划正确性，不包含 PDF 表格 OCR 的字形准确率。
