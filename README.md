# 文献证据图谱

版本 1.3。Harbor 入口为 `SKILL.md`。脚本使用 Python 3 标准库，PDF 文字层回退使用容器内现有的 `pdftotext`。无需安装 Python 包、联网或启动数据库。人或 Agent 负责从原文判断语义、关系方向、合并依据和适用边界。脚本负责定位引文、检查引用和端点、重写合并后的边、运行给定查询和导出结果。

## 索引格式

`prepare` 写出 `index.json`。`sources` 含每篇的独立 `source_id` 和可获得的书目信息。`passages` 每行含 `source_id`、`paragraph_id`、`text`、`locator`、`locator_type` 和原文件的相对 `file`。运行 `inspect --index PATH` 查看每篇段落数量。添加 `--source ID` 或 `--contains TERM` 获取有限的原文片段，可用 `--limit 8 --max-chars 800` 控制返回。结构化原文优先；遇到未覆盖的输入格式，可直接按此结构补录与原文核对过的段落。对扫描版 PDF，先用任务允许的 OCR 核对真实页号和引文，在证据中保留 OCR 来源及错误风险。

## 按问题选择原文证据

```json
{"evidence_by_question":{"q1":[{"source_id":"example-paper","paragraph_id":"m1","quote":"used a median filter to remove isolated spikes"}]}}
```

可以复制 `inspect` 输出的 `source_id`、`paragraph_id`、`start` 和 `end`，由脚本从原文还原短引。偏移按 Unicode NFC 文本计数，`end` 为开区间。窗口最长 600 字符。也可给显式短引，或为不超过 340 字符的段落只给来源和段落。每个窗口生成一条论文到原文陈述的 `reports` 边，支持选择多个窗口处理多条件问题。优先选直接相关的原文。输入正文以外的判断仍需复核。证据边可与精细实体关系一起使用。

如果题目只有 `task.md` 提供问题，在同一个草稿中用 `question_texts` 映射题目 ID 到题目原文。已有结构化 `case.json` 问题时，脚本使用该清单。

## 按问题填写断言

如果 `case.json` 有结构化 `questions`，优先填写 `findings_by_question`：

```json
{"findings_by_question":{"q1":[{"subject":"median filter","predicate":"used_for","object":"remove isolated spikes","source_id":"example-paper","paragraph_id":"m1","quote":"used a median filter to remove isolated spikes"}]}}
```

按问题输入时，`object` 用引文中的原样短语或分句，`subject` 用引文或论文标题中的名称。谓词使用 `reports`、`uses`、`defines`、`measures`、`evaluates_on`、`compares`、`has_condition`、`has_result`、`has_limitation` 或已有比较谓词，其他谓词需在引文中出现。每项生成一条单论文边。可选填 `id`，否则生成如 `q1-finding-1` 的编号。同一个断言需绑定多道题时可使用顶层 `findings` 数组，并给各项填写 `id` 和 `question_ids` 字符串数组。关系 ID 可用于 `queries[].edge_ids`。短段落不超过 340 字符时可省略 `quote`，脚本引用该段原文。端点可用字符串或包含 `name`、`type`、`scope`、可选 `key` 的对象。同论文同类型的显式概念可复用；实例默认按断言独立，有证据确认同一实例时可复用同一个 `key`。跨论文继续用下面的显式对齐接口。每个问题的结果仅返回通过校验的断言，必要时报告缺失引用。同一问题可绑定多条边以保留各自来源和条件。没有结构化问题 ID 时，用下面的手工查询接口或按题面补充查询。

## 显式图谱草稿接口

| 顶层字段 | 每项字段 |
| --- | --- |
| `nodes` | `id`, `type`, `name`, `scope`（`concept` 或 `paper_instance`）, `aliases`（可选字符串数组）, `evidence` |
| `edges` | `id`, `source`、`target`（节点 ID）, `type`, `assertion`, `evidence`；视需要提供 `conditions`、`attribution`、`evidence_strength`、`condition_evidence`（与主断言同句的证据数组） |
| `alignments` | `candidate`, `target`（节点 ID）, `decision`（`merge`、`keep_separate` 或 `unresolved`）, `reason`, `evidence` |
| `queries` | `id`, `question`；边查询可用 `node`、`other_node`、`direction`（`out`、`in` 或 `either`）、`source_ids`、`relations`、`assertions`、`edge_ids`。执行对齐查询时设置 `operation` 为 `alignments`，`relations` 可筛选对齐决策 |
| `status`, `uncertainty`, `change_records` | 如实记录处理范围、缺口、冲突、修订和失败原因 |
| `contract_values` | 依实际输入契约，以原字段名补充或覆盖输出结构，生成的图谱、证据、查询和状态字段由脚本保留；`case_id` 读取自输入 |

每个 `evidence` 是对象数组，每项含 `source_id`、`paragraph_id` 和 `quote`。脚本按论文和段落匹配原文，只容许 Unicode NFC 及空白差异。输出补齐原引位置和稳定的 `evidence_id`。合并要提交覆盖双方原始论文的证据，并保留目标 ID 与候选表述。合并只适用于同类型 `concept`，需引用显式全称/简称配对，或在对齐记录的 `identity` 给出双方原文均使用的 URI、DOI、ORCID 或 RRID。实验实例和结果分别保留。声明为未知的对齐保留独立节点。边只能引用一篇论文，而且两端都要在这篇论文有证据。保留出自不同论文、条件或断言类别的边。可使用任务定义的关系名，如 `uses`、`evaluates_on`、`reports`、`outperforms`、`supports` 和 `contradicts`。

运行命令见 SKILL.md，完整的微型输入见 EXAMPLE.md。构建时出现无效引文、孤立端点或不相容合并时，脚本记录原因并保留可核验部分。对常见英文 `outperforms`、`better_than` 比较，脚本检查证据句中的比较方向和对照对象，并排除同句找不到的数量条件。其他复杂比较和自由文本条件仍由调用方核读。默认查询筛选 `direct` 边，可显式加入其他断言类型。每个边查询至少指定节点、关系或来源，相同计划只运行一次。空查询结果保留 `undetermined`。导出的 `graph.json` 与 `queries.json` 可编辑及复查，`result.json` 是平台入口。退出码 0 说明没有检测到已支持的契约冲突，1 说明产物已保存但需要修正字段，2 说明读取或构建失败。自动检查覆盖证据定位和结构，支持常用嵌套类型、必填字段、枚举、常量、联合类型及数组项。其他 JSON Schema 约束和科研语义由调用方复核。
