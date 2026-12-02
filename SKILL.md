---
name: literature-evidence-graph
description: "Build and query an evidence-linked graph from research papers. Use for entity and relationship extraction, paper-specific findings, cross-paper alias resolution, or queries with original quotations."
---

# 文献证据图谱

1. 读 `/input/case.json`、`task.md` 和材料清单，确定必答问题和输出契约。区分独立论文与同一论文的不同格式。实际源文决定事实和领域。
2. 建索引。先看来源摘要，再按问题检索段落。论文缺页、扫描无文字层或归属不明时，在 `uncertainty` 记录缺口。引用 JATS 段号或真实 PDF 页码。

```sh
S=/skills/weekly-skill
python -B "$S/scripts/litgraph.py" prepare --input /input --index /app/work/index.json
python -B "$S/scripts/litgraph.py" inspect --index /app/work/index.json
```

3. 一次处理一道问题。用 `inspect --source ID --contains TERM --max-chars 420` 查看相关原文。先选能回答各子问的短证据，填入 `evidence_by_question`，每题对应一个数组。每项复制 `source_id`、`paragraph_id` 和原窗口的 `start`、`end`，也可直接给精确 `quote`。脚本会生成论文到原文陈述的边和对应查询。每篇先留一条核心证据，再运行 `build` 保存初版。

```sh
python -B "$S/scripts/litgraph.py" build --index /app/work/index.json --draft /app/work/draft.json --case /input/case.json --output /app/output
```

4. 逐题增量补齐。能从选段明确抽取实体关系时，再写 `findings_by_question`。比较边的方向、对照、指标、口径、数值和条件都核对同一项实验。把条件短引写进 `condition_evidence`。区分实测、转述、假说与否定。独立论文的样品、批次、模型实例及结果分开。合并概念时引用同名关系的明确定义或共享标识符，证据不足记录为 `unresolved`。
5. 用题面的问题 ID 绑定断言。同一问题需要多个结果或口径时各写一项。若问题只写在 task.md，把题目原话按 ID 放入草稿的 `question_texts`。跨篇实体合并使用显式对齐。核对 `graph.json`、`queries.json` 和 `result.json`，记录未命中、冲突和未报告项。额外契约字段由 `contract_values` 提供，主图和查询由脚本生成。需要预览的可编辑 Office 或图形文件应一并导出真实 PDF 或 PNG。

工作文件放 `/app/work`。最终文件放 `/app/output`。总预算 64 次请求、900 秒、每次响应 16,384 tokens。优先保留原 `case_id` 和含 `status`、`sources`、`uncertainty`、`change_records` 的真实部分结果。未识别的复杂比较需人工或模型核读原文。
