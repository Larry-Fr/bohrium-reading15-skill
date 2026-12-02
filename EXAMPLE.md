# 最小调用示例

下列输入与输出均为合成示例。将两份输入保存到 `/tmp/graph-example/input`，草稿保存到 `/tmp/graph-example/draft.json`。

`input/case.json`

```json
{"case_id":"example","output_contract":["graph","query_results"]}
```

`input/paper.json`

```json
{"source_id":"example-paper","title":"Synthetic filter study","paragraphs":[{"paragraph_id":"m1","text":"We used a median filter to remove isolated spikes."},{"paragraph_id":"r1","text":"The median filter reduced the spike count on the simulated signal."}]}
```

`draft.json`

```json
{
  "nodes": [
    {"id":"method","type":"method","name":"median filter","scope":"concept","evidence":[{"source_id":"example-paper","paragraph_id":"m1","quote":"median filter"}]},
    {"id":"task","type":"task","name":"remove isolated spikes","scope":"concept","evidence":[{"source_id":"example-paper","paragraph_id":"m1","quote":"remove isolated spikes"}]},
    {"id":"result","type":"result","name":"reduced spike count","scope":"paper_instance","evidence":[{"source_id":"example-paper","paragraph_id":"r1","quote":"reduced the spike count on the simulated signal"}]}
  ],
  "edges": [
    {"id":"e1","source":"method","target":"task","type":"used_for","assertion":"direct","evidence":[{"source_id":"example-paper","paragraph_id":"m1","quote":"used a median filter to remove isolated spikes"}]},
    {"id":"e2","source":"method","target":"result","type":"reports","assertion":"direct","conditions":"simulated signal","evidence":[{"source_id":"example-paper","paragraph_id":"r1","quote":"The median filter reduced the spike count on the simulated signal."}]}
  ],
  "queries": [
    {"id":"q1","question":"滤波器用于什么任务？","node":"method","direction":"out","relations":["used_for"]},
    {"id":"q2","question":"滤波器在什么信号上得到什么结果？","node":"method","direction":"out","relations":["reports"]},
    {"id":"q3","question":"有优于移动平均滤波器的证据吗？","node":"method","direction":"out","relations":["outperforms"]}
  ]
}
```

从 Skill 根目录调用。

```sh
python -B scripts/litgraph.py prepare --input /tmp/graph-example/input --index /tmp/graph-example/index.json
python -B scripts/litgraph.py build --index /tmp/graph-example/index.json --draft /tmp/graph-example/draft.json --case /tmp/graph-example/input/case.json --output /tmp/graph-example/output
```

示意输出摘录如下。完整查询结构还包含筛选条件、子图和每次命中的依据。

| 查询 | 状态 | 结果与证据 |
| --- | --- | --- |
| q1 | supported | 命中 e1，去除孤立尖峰，example-paper / m1 |
| q2 | supported | 命中 e2，在模拟信号上减少尖峰数，example-paper / r1 |
| q3 | undetermined | 未找到带引文的优劣比较关系 |
