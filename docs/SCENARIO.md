# 小型家具展品目录的分面集合的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`search-furniture-facets` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-furniture-facet-edition` | `edition`、`accepted` |
| 2 | `publish-facet-edition` | `edition`、`epoch` |
| 3 | `bind-facet-counter` | `generation` |
| 4 | `ingest-facet-histogram` | `recorded` |
| 5 | `bind-facet-counter` | `generation` |
| 6 | `ingest-facet-histogram` | `recorded` |
| 7 | `search-furniture-facets` | `selected`、`epoch` |
| 8 | `record-facet-visit` | `recorded`、`item` |
| 9 | `ingest-facet-histogram` | `recorded` |
| 10 | `diagnose-current-inputs` | `violations`、`findings` |
| 11 | `search-furniture-facets` | `selected` |
| 12 | `compare-receipt-inputs` | `repeatable_inputs` |
| 13 | `ingest-facet-histogram` | `recorded` |
| 14 | `diagnose-current-inputs` | `violations`、`findings` |
| 15 | `search-furniture-facets` | `selected` |
| 16 | `stage-furniture-facet-edition` | `edition` |
| 17 | `publish-facet-edition` | HTTP 409 |
| 18 | `mirror-search-query` | `unsafe`、`lost` |
| 19 | `publish-facet-edition` | `edition`、`epoch` |
| 20 | `ingest-facet-histogram` | HTTP 409 |
| 21 | `sample-outcomes` | 业务成功 |
