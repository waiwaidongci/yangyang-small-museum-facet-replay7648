# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 课堂选柜

| 动作 | 用途 |
| --- | --- |
| `classroom-trial-cabinet` | 单班试排（纯计算，无副作用）：按不放回抽样算每柜凑齐指定材质的机会并推荐最优柜 |
| `classroom-trial-arrangement` | 两班连排试排（纯计算，无副作用）：给出提前领牌与等头班报回两种排法的最大联合机会 |
| `register-classroom-cabinet` | 登记柜号、柜牌、库存与目录位次；同柜号重复登记要求库存指纹一致 |
| `relabel-classroom-cabinet` | 换柜牌、改目录位次或更新库存；柜号与初始库存保持可追溯 |
| `classroom-room-trial` | 基于柜册当前库存的单班试排，不占样件 |
| `schedule-classroom-arrangement` | 落地排课单（课单号），选择 `early` 或 `deferred` 领牌口径 |
| `record-classroom-draw` | 报回头班抽走的材质并扣减库存；等报回的排课单据此发放后班柜牌 |
| `read-classroom-schedule` | 门口凭课单号回读当初答应的领牌时间、机会，以及当前可去柜与剩余样件机会 |

机会字段同时给出 `probability`（0–1 小数）、`percent`（百分点，保留两位）与
`basis_points`（基点）。内部用精确分数计算，展示误差不超过一个百分点。

### 输入口径

- 柜：`{"key": "...", "stock": {"oak": 3, "walnut": 3}}`，可选 `label`、`catalog_rank`。
- 班级：`{"draws": 1-3, "wanted": ["oak"], "mode": "all"|"any"}`。
  `all` 表示指定材质每种至少抽到一件，`any` 表示抽到其中任意一种即算上课成功。
- 试排动作不打开写事务、不写审计、不占用样件，可并发调用；
  登记、排课、报回是有状态动作，支持 Idempotency-Key 重放。
- 提前领牌（`early`）的后班柜牌认原柜，头班抽光该材质也不改指；
  等报回（`deferred`）在头班抽取记录到馆前不发后班柜牌，记录到馆后按真实剩余库存指柜。
