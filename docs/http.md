# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| POST | /v1/feedback | impression_id、item_id、event |
| GET | /v1/deltas | after、ceiling、limit，游标页只含变更元数据 |
| GET | /v1/releases | 版本、策略摘要和草稿状态 |
| POST | /v1/preview | revision、可选 examples 数组 |
| POST | /v1/ingest | 一个或多个具备 id 和单调 sequence 的 events |
| POST | /v1/stage | policy 对象 |
| POST | /v1/publish | revision、expected_generation、可选校验字段 |
| POST | /v1/rollback | expected_generation、target_generation |
| POST | /v1/operate | command、payload、expected_generation |
| GET | /v1/audit | after |
| GET | /v1/measurements | generation |
| GET | /v1/weekly | 本周节目连续统计；可选 `week=2026-W50`、`week_start=YYYY-MM-DD`（周内任意日期，归一到周一）、`date=YYYY-MM-DD` |

变更请求需指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。

## 本周统计（`GET /v1/weekly`，需 publisher 的 audit 权限）

统计轴是节目 id，而不是发布代次：

- 曝光来自可观察检索写入的 `impressions`（其 `ids` 为命中节目列表），反馈来自主键
  `(impression,item,event)` 去重后的 `responses`；同一反馈重复提交只计一次。
- 周窗口按曝光时间（`impressions.created`，UTC）取周一至周日；反馈经 impression 归属到
  曝光所在周，所以旧代次曝光和迟到反馈都计入本周，改简介等中性重发布只新增 generation，
  节目 id 不变，周数字不变化。
- 在播范围是当前 `live` 发布快照（值班台播单）。撤回并发布的节目离开播单，从 `totals`
  与 `items` 中退出，其事实保留在 `exited`（带 `reason=withdrawn`）；播单内其他节目照常累计。
- 响应顶层与 `totals` 均含 `impressions`（命中在播节目的去重曝光记录数）、`exposures`
  （节目条目命中次数）、`feedback` 与四种 `events`；`items` 为播单全部节目（零活动补零），
  `by_item`/`programs` 是以节目 id 为键的同内容映射；`totals_including_exited` 含已退出节目。
- 读取全部为 SQLite 聚合，两万曝光、五千反馈下耗时约数十毫秒，进程峰值内存远低于 128MB。
