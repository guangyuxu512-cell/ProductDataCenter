# 逐店上架闭环

2026-12-04：商品库正式 API 和 Web 均运行 `e74081dea166cf680eb7bb129215992042a5db1b` 对应代码，逐店回执接收已启用、连接正常。上架自动转组规则按用户选择暂未启用；需在商品库「上架分组规则」中选择目标并开启。上架软件临时资料包已在 0.3.35 中提供。15 号窗口仍未配对，9 条历史回执保留本机；已配对窗口的真实多店上架回执和自动转组尚待业务验收。

商品库记录每批每个商品的完整目标店、每次尝试和平台回执；上架软件负责执行并提供独立的抖店在售证据。商品库的状态和转组不依赖中控汇总。商品包仍由共享 PostgreSQL 保存；新状态放在商品库现有私有持久目录的独立 SQLite 文件中，不对采集库做 DDL。

## 权限与配置

所有商品库接口使用现有 `Authorization: Bearer <Token>`。查询需要 `product.read` 和 `listing.read`；登记或准备重试需要 `product.read`、`group.assign` 和 `listing.plan`；规则管理需要 `listing.manage`，修改规则或重试转组还需要 `group.assign` 和服务端分组写开关。受分组限制的 Token 只可登记和读取其授权分组；自动转组同时受登记时的目标分组授权限制。管理规则需要全分组权限。旧 RPA 只读凭据保持独立。

独立 Token 管理页提供相应中文权限。只读预设可包含 `listing.read`；`listing.plan` 和 `listing.manage` 必须单独勾选，商品管理预设不会自动授予它们。

配置默认关闭。`BACKEND_LISTING_CLOSURE_ENABLED=true` 才启用接收；设置 `BACKEND_LISTING_CLOSURE_LIBRARY_BASE_URL` 为商品库规范 HTTPS Base、`BACKEND_LISTING_CLOSURE_RELAY_BASE_URL` 为上架中转 HTTPS Base、`BACKEND_LISTING_CLOSURE_READER_TOKEN_FILE` 为独立的限定来源/窗口/店铺的读取凭据文件。凭据不写入源码、日志或接口响应。`BACKEND_LISTING_CLOSURE_FILE` 可指定记录文件，否则使用现有类目缓存所在私有目录的 `listing-closure.sqlite3`。中转证书正常校验，不跟随重定向。仅启用接收并不自动转组，还需在商品库“上架分组规则”明确选择并启用已上架、属性待修正两个不同分组。

正式地址为 `https://pdc.mysiyuai.top`。AI 使用具备对应权限的商品库 Token 访问 `/api/v1/`；上架中转使用各配对窗口独立的上架 AI Token，不能混用。已有 AI Token 不会自动获得新增的 `listing.read`、`listing.plan` 或 `listing.manage` 权限，按实际职责在独立 Token 管理页授权。

## 登记与派发

AI 先选定本批每件商品**全部目标店铺**。用 `product.read` 调用 `GET /api/v1/products/{id}`，从返回的 `product.product_id`、`product.group_id`、`product.source_platform` 和 `product.source_product_id` 读取商品库内部 ID、当前分组与来源；再调用 `GET /api/v1/products/{id}/sku-identities` 取得 `version`，然后调用：

以上读取不需要 `product.update`。`GET /api/v1/products/{id}/edit` 属于编辑快照，需要 `product.update` 和商品写入开关，不应为取得版本而额外授予编辑权限。商品库内部 ID 可能为 `manual:...`，不要用页面显示的来源商品 ID 替代它。

```http
POST /api/v1/listing-closure/batches
Authorization: Bearer <Token>
Content-Type: application/json
```

```json
{"batchId":"11111111-1111-4111-8111-111111111111","saleType":0,"products":[{"productId":"manual:12345678","groupId":"22222222-2222-4222-8222-222222222222","productVersion":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","shopIds":["11","12","13"]}]}
```

`batchId` 由调用者生成 UUID，同编号同内容可重放；不同内容返回冲突。`saleType` 为 0（直接上架）、1（草稿）或 2（仓库）。返回的 `libraryBase`、每个商品每个店的 `current.attemptId`、`groupId` 和 `productVersion` 用于调用上架中转 `POST /listing-api/v1/tasks/batch`。不同窗口可共享商品库批次、各自使用不同请求编号。**先登记完整目标集合，再分别向各窗口派发**；商品库登记本身不触发上架。

使用临时资料包时，AI 用对应窗口的上架 Token 调用 `POST /listing-api/v1/packages`，为每店提供商品库 ID、版本、原分组和 3 至 5 张按顺序排列的公网 HTTPS 主图，取得 `packageId`。随后在该窗口的 `POST /listing-api/v1/tasks/batch` 中传入同一 `batchId`、`libraryBase`、对应店铺的 `packageId` 和商品库登记结果中的 `attemptId`。每店可使用不同图片顺序；资料包不改写原商品。详细字段和重试约束以上架软件的 AI 资料包手册为准。

上架中转保存的 `taskId` 会随回执显示。派发前和上架软件写平台前分别核对版本和分组；任何一边发现变化都应停止处理并重新读取。

## 读取与重试

- `GET /api/v1/listing-closure/batches/{batchId}`：查看批次完整目标、每店当前尝试和历史、平台证据及转组结果；调用者必须能访问批次内所有商品当前分组。
- `POST /api/v1/listing-closure/query`，请求体 `{"productIds":["manual:12345678"]}`：返回有权访问商品最近一批逐店状态。网页复用商品列表的状态区域，不新增列。
- `GET /api/v1/listing-closure/health`：全分组管理 Token 可检查读取状态、未匹配／异常回执和待处理／冲突转组数量；`invalid_receipt` 表示中转回执格式或游标异常，`receipt_conflict` 表示回执内容冲突或游标并发变化，`relay_unavailable` 表示连接或凭据不可用。接口不返回凭据或回执正文。
- `POST /api/v1/listing-closure/retries`：显式登记单店下一次尝试，请求体包含 `batchId`、`productId`、`shopId`、`previousAttemptId`、新的 `attemptId`、当前 `groupId` 和保存后的 `productVersion`。将新旧尝试编号传给上架中转；其它成功店不重派。调用前先通过中转的 `taskId` 检查原店任务已结束且无 hold，最终仍由中转独立校验；网络不明确时重用原请求编号查询，不要创造第二次派发。
- 明确失败或 `not_submitted` 且原因是 `preparation_not_started` 可按上述方式重试。`cancelled_before_claim`、`stopped_before_submit` 不允许原批次重派；如果所有历史均已明确结束且没有成功、未知、草稿或仓库记录，可由用户或 AI **显式新建批次**。未确认、执行中和已成功不得重试。

`published` 仅在直接上架、商品版本一致且中转提供独立 `online` 证据时成立。草稿、仓库、未提交和结果未知均不算在售。结果按当前 `attemptId` 和更高 `revision` 更新；重复回执不会重复处理，旧尝试不会覆盖新尝试。未登记的回执保留待匹配；身份或内容冲突不会写入商品业务状态。

聚水潭提交成功不等于抖店已在售。需要已授权的数据来源核实实际店铺和商品状态，由具备上架中转独立溯源读取和绑定权限的核验方读取回执并提交证据；普通窗口派单 Token 不具备这两项权限。相关接口为 `GET /listing-api/v1/trace/receipts`、`POST /listing-api/v1/trace/shop-bindings` 和 `POST /listing-api/v1/trace/receipts/{receiptId}/verify`，具体约束以上架软件的回执与溯源手册为准。没有证据时保持待确认，不能编造在售结果。2026-12-04 05:43（北京时间）核对时，正式中转尚无真实上架回执；真实核验和自动转组仍需首单业务验证。

## 自动转组与冲突

全目标店均独立确认在售，才可按规则转入已上架。明确的属性失败会在其他目标均已有确定终态后转待修正；仍有待确认、未提交、草稿或仓库结果时不自动转组。启用规则后，先前已登记且结果满足条件的待处理批次也可能被转组；目标分组应包含在登记用 Token 的分组权限中。移动前再次核对商品当前分组、数据包版本和规则版本；发生变化时保留商品原样并记录冲突。中断后按持久意图重试，不覆盖人工变更。

冲突由有权限的人或 AI 先核对。确需重试时调用 `POST /api/v1/listing-closure/moves/retry`，传 `batchId`、`productId`、当前 `groupId` 与已确认上架时的 `productVersion`。此操作再次校验逐店结果、现行规则、分组和权限；如果商品内容已变化，不能用旧上架结果转组，须重新核对。

## 当前验证范围

隔离环境使用真实上架中转代码、模拟窗口和独立 PostgreSQL 跑通三店成功／属性失败／待确认，修正后只重试失败店，三店确认后转组。另有合成内存 SQLite 的 10 万条回执消费与空闲轮询检查；这些不代表生产容量或真实平台上架。

2026-12-04 补充验证：使用与上架软件正式版 `0.3.35` 一致的中转代码及独立 PostgreSQL，分别运行原商品派单和 AI 临时资料包派单。临时包验证三家店各自的主图顺序、属性失败店单独重试、回执消费以及全部确认在售后的转组。店铺结果与平台在售证据为模拟，不代表真实店铺已上架。

## 共用任务账本与平台编号

这两个开关默认关闭，依赖原有逐店回执读取器。配置使用专用凭据文件，只授权相应商品库和店铺。先在隔离恢复副本对账，逐店试用后再扩大范围。不要因为需要影子登记就启用分组写入、上架重试或修改调度。

- `BACKEND_LISTING_LEDGER_ENABLED` 启用独立观察线程。设置 `BACKEND_LISTING_LEDGER_BASE_URL` 为运营中心 HTTPS 基址（保留路径前缀）、`BACKEND_LISTING_LEDGER_SOURCE` 为此商品库独占的来源代号、`BACKEND_LISTING_LEDGER_TOKEN_FILE` 为仅有 ledger.report 和 ledger.read 的专用凭据文件。组编号取商品库派单中的原组，运营中心授权清单也填这些编号。
- 默认仍只核对已匹配的逐店回执。新店启用时设置 BACKEND_LISTING_LEDGER_START_AT 为本次接入起始 Unix 秒。仅为起点后的本库计划提前登记待执行。每个商品、店铺、尝试使用原 attemptId。登记前固定原始时间，丢失响应时用同一身份重查。已确认的回执和任务结果一致才记录进度。入仓、草稿与在售分开，缺少回执不算成功。
- 绕过商品库计划、直接由中转派单的任务，还需将 BACKEND_LISTING_LEDGER_RELAY_AFTER 设成接入前在同一授权范围内核对的最后一个实际游标，不能用条数代替。两项都明确配置才观察此类新单。从原派单和执行回执交叉核对库、窗口、任务、店铺、商品、分组、版本、提交时间和结果。没有回执时不编造计划。旧单迟到、编号不符、无证据的记录保留待核查，原有待应用标记不变。
- 接入前备份并隔离恢复 SQLite，核对原游标、尝试编号及未应用数量，启动时增加未应用事件按来源和游标的索引。保持独占来源及原有店铺授权。只追加账本专用游标，绝不据此重发商品、填平台编号或移组。日志带原执行编号和回读的账本编号。原规则、商品与历史回执保持原样。关闭 BACKEND_LISTING_LEDGER_ENABLED 可单独停止记账。
- `BACKEND_LISTING_IDENTITY_SYNC_ENABLED` 开启后，沿用中转只读账号逐次核对已有平台确认的回执。商品编号来自独立的抖店证据。逐条核库、任务、窗口、店铺、商品版本、货号关联及唯一性，整套 SKU 齐全才写入原闭环记录的 evidence。保留原事件。只有供货商结果、未绑定店铺或只有部分 SKU 时，缺少的映射保持未知。无商品库 SKU 编号时按回执原规格组合展示，不生成伪编号。现有批次接口仍只返回原平台字段。
- `POST /api/v1/listing-closure/identities` 沿用 query 的 productIds、listing.read、product.read 和商品组可见范围。按原商品编号取各店的独立证据，保留批次、尝试和商品版本。消费端按版本关联，不按标题或最新一行推定所有店。
- 回退时关闭上述两个开关即可。保留闭环文件、游标和证据。无需变更商品 PostgreSQL 结构。无需启动任何新的公开服务。

### 历史核对

在同时刻取得并验证可恢复的两份 SQLite 副本上，由维护环境调用 `app.modules.listing_closure.audit.audit(商品库闭环文件, 中转文件, 中转HTTPS基址, 商品库HTTPS基址)`。两个地址与现有回执读取配置逐字相同。工具以只读方式打开副本，按派单目标全集逐项与尝试、重试链、全量回执摘要和最新修订对账。没有数据、范围不全或缺行时不能判为一致。仅返回计数，禁止向日志打印原始记录。

matched 只表明两端记录相符。unapplied 保留未与本地批次绑定的回执。不得为这些回执重新创建随机尝试编号、执行派单或按入仓数批量移组。先找齐原始批次与逐店目标，单独复核缺项和待确认。仓库、草稿和在售分开统计。只有已核实的目标店铺与现有迁组规则一致才走原业务流程。
