# 商品库 AI 接口说明

## 已核实的发布和验证状态

- 2026-12-03 商品库正式 API 运行镜像 `product-data-center-api:c47f68ab48636bd22e594595e31e869d92a1e424-sku-identities`。自动预检采用 RPA 工作站，商品库两项旧 Worker 预检开关关闭；商品库到中控的汇总发送和分组快照已正式启用，首份完整快照收到 13 个分组、934 件商品。
- 商品库使用独立的服务凭据向中控发送汇总，AI 读取汇总应使用自己的中控只读 Token；两者不能混用。仅发送启用后的真实工作流事件，不补造历史。首份分组快照已实测；真实商品处理结果、转组和分组状态事件仍需随实际工作继续核验。
- 运营中心只传保留 SKU 的情况已在恢复的隔离商品库中验证：仅保存请求中的规格组合，价格和商家编码可读回；运营中心到商品库的生产转入仍需真实联调。
- 2026-12-02 自动化 2 号运行店群 RPA `0.6.0-dev.110`。正式环境对 `893538702761-2`、`1090394860907`、`711306783047` 完成 RPA 工作站预检，SKU 状态均为 `verified`；关闭商品库旧 Worker 预检后又复测 `1090394860907` 成功。商品包和分组未变。结果不代表其他店铺、全部类目及动态条件均已验证。
- 两家店 52 个已有类目完成实时规格规则核对，其中一次 502 单独重试成功；40 件历史误报已重检，商品、SKU、RPA 包和分组未改。此结果不能代表所有店铺和类目。
- 已发现部分平台 SKU 表单声明依赖品牌等条件；当前规则缓存只按店铺和类目区分，尚不能证明其他品牌或销售条件下使用同一规则是正确的。遇到此类条件需核对实际平台结果，不能把当前 `verified` 当成所有条件均已校验。
- `POST /api/v1/listing-readiness/query` 需要 `product.read`，反馈写入 `/reports` 需要 `product.update`；均受商品分组范围限制。凭据只能通过安全方式提供，不写入手册或日志。

本文给处理商品的 AI 使用，覆盖读取、编辑、预检、图片、分组和处理状态。上架软件的多店随机上架不属于这条处理流程。示例中的 ID 和版本均为演示值，实际调用时必须换成接口读到的值。

## 连接与权限

- 基础地址：`https://pdc.mysiyuai.top`。
- 商品管理接口使用 `Authorization: Bearer <自己的商品库 Token>`；JSON 请求使用 `Content-Type: application/json`。不要把 Token 写到 URL、代码仓库或日志中。
- `GET /api/v1/capabilities` 可查看当前 Token 的 `permissions`、`groupIds` 和功能开关。`productEdit` 是多个商品权限的综合结果，不能单凭它判断单个权限是否存在。
- 读取商品需要 `product.read`，读取分组需要 `group.read`；编辑商品需要 `product.update`；调整商品分组需要 `group.assign`；上传需要 `image.upload`；读取和发起预检分别需要 `precheck.read`、`precheck.run`；查类目和属性表需要 `category.read`。写入还受服务器开关及 Token 分组范围限制。
- 旧版按组领取、结果上报和人工恢复需要 `product.update`、`group.assign`，以及商品和分组写入开关。若 Token 限定分组，启用自动转人工时需覆盖**当前组和人工目标组**；完成时指定下一组还需覆盖下一组。
- 按组上报 AI 自身状态的接口需要 `group.read` 和 `ai.group_status.write`，并受 Token 的分组范围限制；不要求商品编辑、调整分组或商品／分组写入开关。已有 Token 需显式授予新增权限。
- 列表的 `product_id` 是商品库内部 ID，后续路径和请求中的 `productId` 必须用它。`source_product_id` 是来源商品 ID，两者可能不同；都按字符串处理，不要转为数字。

## 商品库 AI 共用任务账本（候选功能，尚未上线）

统一账本下，AI 创建类型、领取和上报需要 `product.read`、`product.update` 及商品写入权限。分组仍决定可访问范围。主动改变分类还需 `group.assign` 和分组写入权限。进度变化不会自动移动商品。使用前确认本次服务已接通。未接通时照原流程工作。下面的商品、版本和编号都是示例。不会根据组名自动开账，也不会给旧商品补账。

|谁处理|MUSE 需要做什么|
|---|---|
|AI 在商品库改图、修标题、补资料、复核价格|查同名类型，首次缺少时创建。按商品编号领取，用当次领取编号报进度、报结果，最后按任务号回读。|
|采集、找货源的请求、转入商品库|沿用运营中心已有账。找货源的最终判断仍在原任务上报。|
|软件上架、做优惠|保留逐店自动回执。AI 查已有结果，不创建同名或换名的第二笔任务。|
|移动分组、建组、查看、报岗位在线|均不会自动创建商品任务。分组状态和逐件结果各有用途。|

所有新请求继续用商品库原地址、原身份。只处理自己获准访问的商品。以下路径以 `/api/v1/ai-workflow` 开头。

1. 先查 `GET /types`。`automatic` 中的上架、优惠由对应软件自动记账。AI 只在 `items` 中选自己处理的工作。首次缺少时用 `POST /types`。返回的 `kind` 在这个商品库共用，不用为每个组各建一次。同名同标准复用，同名异标准请先核对，重试用原 `eventId` 和原文。创建者可以 `PUT /types/{kind}`，带新事件号及 `expectedVersion`。修改只对新开的一轮生效。

```json
{"eventId":"42a987a0-1d42-40c0-bc4b-61e2098c9e35","label":"主图核对","completion":"商品库主图已保存，回读图序正确","steps":["work","verify"],"outcomes":["verified"]}
```

2. 用 `POST /query` 提交 `{"productIds":["manual:12345678"]}`，查看 `ledgerTasks` 最近各类型的任务和 `ledgerParticipation`。已做完的不再领。挑选商品仍可按组，组名无须登记。每件每次领取新生成一个 UUID 作为 `attemptId`，先保存后请求 `POST /claim`。不填分组，后端按商品当前所在组验权。下例用实际返回的 `kind` 替换示例值。

```json
{"productId":"manual:12345678","kind":"pl_0123456789abcdef0123456789abcdef","attemptId":"1d360231-d3f7-4322-ad7e-99d7c29b60dd"}
```

3. 保存返回的 `taskId`（同一轮始终不变）、`leaseUntil` 和 `version`。沿用原商品编辑接口，处理较久时在到期前用原领取号续领。上报进度用 `POST /heartbeat`，可附当前步骤，不得倒退。已有他人领取时先查状态，不抢占。

```json
{"productId":"manual:12345678","attemptId":"1d360231-d3f7-4322-ad7e-99d7c29b60dd","step":"verify"}
```

4. 保存并回读商品后，用 `POST /result`。用回读得到的最新版本替换示例摘要，改过商品后不能直接用领取时的旧版本。平时不传 `nextGroupId`。只有确实要改分类且有权限时才传。程序只核对商品版本、步骤与结果选项，实际内容由 AI 判断。

```json
{"productId":"manual:12345678","attemptId":"1d360231-d3f7-4322-ad7e-99d7c29b60dd","outcome":"completed","decision":"verified","expectedVersion":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
```

- 暂时中断报 `paused`，附脱敏 `reason` 及可选 `reasonCode`。例如网络中断用 `network`，保存结果未知用 `unconfirmed`，先核实原结果。确认失败才报 `failed`。不可把账号、密钥、原响应或登录信息写到类型、原因里。
- 同一次领取或结果响应丢失，先查原商品。重发同一请求用原编号、原内容。不要重新编辑、移组或换一个任务号再做。待核实报 `review`，附原因，先核实原结果。暂停、待核实或租约过期后，新领取号续原任务。不同类型可同时领取同一商品，同一类型只有一个有效领取人。已完成或确认失败后，确需返工才在新领取中附上 `previousTaskId`，值为该类型最近一次任务号。
- 最后查 `GET /ledger?productId=manual:12345678`，可附 `kind`，用 `offset` 和 `limit` 翻页。按 `taskId`、`sequence`、`state`、`outcome` 核对。商品库先保存领取及结果，再自动投递。中心未收到时先读本地 `/query`，不重做。当前分组看 `currentGroupId`，历史分组看每笔账最后一次上报的 `groupId`。
- 老调用仍可按 `groupId` 对接旧任务。新流程都传 `kind`，不能把老岗位进度或历史未上报的工作算成新账。领取时使用新入口后，后续原有心跳和结果接口即可关联，不要再去运营中心建第二笔。

### 逐店查重（候选版本）

按当前授权查询窗口，使用窗口接口返回的 `windowId` 和该窗口实际的聚水潭 `shopId`。以商品库内部编号为准，不用显示窗口号、供方编号或来源商品号替代。

向商品库 `POST /api/v1/listing-closure/shop-history?windowId=<窗口ID>&shopId=<店铺ID>` 发送 `{"productIds":["manual:12345678"]}`。沿用商品库 `product.read`、`listing.read` 和上架窗口 `task.read`。商品库按当前可见分组过滤。被过滤、请求异常或响应缺项时，不能推断该商品从未上架。授权窗口也可以调用中转 `POST /listing-api/v1/windows/{windowId}/listing-history`，请求体同时传字符串 `shopId` 和 `productIds` 数组。

|返回状态|做法|
|---|---|
|`published`、`warehouse_saved`、`draft_saved`、`success`|分别代表已核实发布、入仓、存草稿、已成功提交。默认跳过该店该商品。|
|`uncertain`|正在提交或结果不明。先核实原任务，不重新提交。|
|`failed`|已有明确失败记录。按原因决定是否重试。|
|`no_record`|现有记录中没有证据。不能据此保证平台上从未上过。|

查询只读，不建账、不改组、不补写历史。原 `/api/v1/listing-closure/query` 可用 `shopId` 查该店最近批次，旧商品防重请用 `shop-history`。

## 旧版按组流程的状态怎么修改

AI 处理状态不是随意 PATCH 一个 `status` 字段，而是通过领取和上报结果改变。预检状态、商品分组和 AI 处理状态是三件事：保存商品或移动分组不会代替 AI 上报；普通预检失败也不会自动记为一次 AI 处理失败。

| 需要的效果 | 调用 | 结果 |
| --- | --- | --- |
| 查看当前状态和原因 | `POST /api/v1/ai-workflow/query` | 返回状态、次数、当前环节和最近记录；只读，不创建任务 |
| 开始处理 | `POST /api/v1/ai-workflow/claim` | 领取成功后变为 `running`（处理中） |
| 处理较久 | `POST /api/v1/ai-workflow/heartbeat` | 延长本次领取时间 |
| 本次处理失败 | `POST /api/v1/ai-workflow/result`，`outcome: "failed"` | 当前环节失败次数加 1；达到规则阈值时自动转人工 |
| 网络、设备或服务故障 | 同一结果接口，`outcome: "paused"` | 记为暂停并保留原因，不增加商品失败次数 |
| 本环节完成 | 同一结果接口，`outcome: "completed"` | 验证商品版本；可同时移动到下一分组 |
| 人工处理后恢复 | `POST /api/v1/ai-workflow/resume` | 从待人工恢复至原组或指定组，重置该环节次数 |

当前规则由商品库网页设置；达到阈值时由商品库自动转入规则中的人工组，AI 不需要另行移动。只有真正调用上述接口，系统才知道 AI 在处理什么，也才能计次。

## 按组上报 AI 状态（已部署，汇总回传已启用）

一个 AI 开始、续期、暂停或结束某个组的工作时，向 `POST /api/v1/ai-workflow/group-status` 显式上报。`actorId` 是该 AI 稳定、非机密的实例标识；它是调用方自报，不代表系统已验证实际身份。`actorName` 可省略。不能把 Token、Cookie、Session 或其他凭据放入这些字段。

```json
{"eventId":"00000000-0000-4000-8000-000000000099","groupId":"00000000-0000-4000-8000-000000000011","actorId":"muse-instance-1","status":"working","ttlSeconds":120}
```

`status` 可为 `working`、`waiting`、`paused`、`idle`、`offline`、`unknown`、`completed`、`failed`。`ttlSeconds` 可省略，默认 120 秒，允许 30–3600 秒。服务器分配 `stateSequence` 并返回 `occurredAt` 和 `leaseUntil`；状态变化或续期使用新 UUID `eventId`。请求超时后，必须用同一个 `eventId` 和完全相同的业务字段重试；同编号不同内容返回 409。

`GET /api/v1/ai-workflow/group-status?groupId=<分组UUID>&actorId=<实例ID>` 返回该组该 AI 的本地最新状态、`stateSequence`、`deliveredSequence`、`delivery` 和 `leaseState`。`delivery=pending` 是已在商品库保存、尚未确认送达汇总端；`delivered` 表示汇总端已确认，`conflict` 表示需要对账。`leaseState=unconfirmed` 表示租期已过，不能当成已完成或失败；未上报返回 404。读取不创建状态记录。

同一组多个 AI 分别上报；单个 AI 的 `completed` 只表示该 AI 的本次组工作结束，不代表整组处理完。该接口不领取或修改商品、不自动转组，也不触发预检。服务器可暂存并补发上报，汇总是否收到应看 `delivery` 或汇总端查询；遇到 409 不要通过更换实例 ID 绕过，应保留事件并对账。

按中控当前代码和只读 Token 权限配置，`GET /api/v1/reporting/group-actors` 还要求来源绑定，而绑定要求事件写入权限，预计只读 Token 无法调用；该 Token 的生产 HTTP 查询尚未实测。此限制已交中控处理，不要为此给只读 Token 添加写权限。中控代码支持使用获准的 `GET /api/v1/reporting/events` 查询 `group.status` 事件，并按组、AI 实例和 `stateSequence` 判断先后；该只读查询和真实状态事件仍需实测。

## 一次处理的完整顺序

### 1. 找到商品与分组

`GET /api/v1/product-groups` 返回分组及其 `groupId`。例如用 `GET /api/v1/products?groupId=<分组UUID>&limit=50&offset=0` 查询商品；每页最多 200 件。无分组用 `groupId=ungrouped`。列表中每项的 `product_id` 和 `group_id` 分别作为后续 `productId` 和 `groupId`；无分组时请求体中的 `groupId` 为 JSON `null`。

列表和详情的 `current_price_min`／`current_price_max` 优先读取商品已有的价格汇总；两者均为空时，按该商品已有 SKU 的有效价格计算范围，仅用于读取，不写回数据库。没有有效价格时仍为空。

可以用 `sourceProductId` 精确查来源 ID，并结合 `platform=douyin`、`pinduoduo` 或 `jushuitan`；取到结果后依然使用内部 `product_id` 调用后续接口。

### 2. 查看处理状态

`POST /api/v1/ai-workflow/query`：

```json
{"productIds":["manual:12345678901234567890"]}
```

返回 `items`。每项包含 `productId`、`stageGroupId`、`stageGroupName`、`status`、`failureCount`、`failureReason`、`lastFailureAt`、`history`、`participation`、`hasStageRecord`、`maxFailures` 和 `autoRoutingEnabled`。`hasStageRecord=false` 表示当前环节没有本工作流的持久记录，并不代表商品以前未由人工或其他系统处理；网页对此显示“暂无记录”。单次最多查询 200 个 ID；无权访问或不存在的商品不会出现在结果里。

| `status` | 含义 |
| --- | --- |
| `pending` | 待处理；没有已有记录时可能只是只读投影，不代表 AI 已经工作 |
| `running` | 已领取，处理中 |
| `paused` | 处理暂停，可查看原因；不增加失败次数 |
| `routing` | 正在转组；`routingError` 可说明转组障碍 |
| `manual` | 达到规则条件，待人工处理；原组与原因保留 |
| `completed` | 当前环节已完成、尚未转到下一组 |
| `conflict` | 处理期间发生分组冲突，需核对 |
| `excluded` | 当前环节没有处理记录，且所在组不参与此流程 |
| `untracked` | 商品在人工组，但没有可关联的本流程处理记录 |

`participation: "excluded"` 表示不能领取新任务；已有记录可能仍显示其真实状态及历史。名称包含“待上架”或“已上架”的分组不接受前置 AI 领取。被排除不等于撤销普通商品接口的修改权限。

### 3. 领取并处理

每次真实尝试生成一个新的 UUID `attemptId`。`POST /api/v1/ai-workflow/claim`：

```json
{"productId":"manual:12345678901234567890","groupId":"00000000-0000-4000-8000-000000000011","attemptId":"00000000-0000-4000-8000-000000000099"}
```

领取返回 `version`（当前商品包的 64 位版本）。同一任务的领取、心跳和结果上报使用相同的 `productId`、原 `groupId`、`attemptId`；只能由领取它的 Token 上报，管理身份除外。默认领取有效期 30 分钟；较长任务在到期前对 `POST /api/v1/ai-workflow/heartbeat` 发送同样的三个字段。过期后须使用新的 `attemptId` 重新领取。

读取商品使用 `GET /api/v1/products/{productId}` 和 `GET /api/v1/products/{productId}/edit`；后者返回 `version`、已保存 `category`、`attributes`、规格及 SKU，并要求 `product.update` 和商品写入开关。编辑通过 `PATCH /api/v1/products/{productId}`，必须提交最新的 `expectedVersion`。保存返回新的 `version`；不要使用领取时的旧版本确认已修改的商品。

### 4. 上报失败或暂停

`POST /api/v1/ai-workflow/result`，实际处理失败示例：

```json
{"productId":"manual:12345678901234567890","groupId":"00000000-0000-4000-8000-000000000011","attemptId":"00000000-0000-4000-8000-000000000099","outcome":"failed","reason":"图片修改后仍无法满足要求"}
```

服务会记录原因并加一次失败。达到阈值且规则启用时自动转人工；转组失败会保留记录并显示转组问题。若是服务不可用、设备离线等问题，使用 `outcome: "paused"` 并填写原因，不应伪装成商品本身失败。暂停或失败后再次真实尝试，要先用新的 `attemptId` 领取。

网络超时不代表服务器没有收到请求：重发**相同 attemptId 和相同 outcome**，不要为重发创建新编号；系统按本次任务去重，不会重复计次。已领取后该组被排除时，本次结果仍可上报，但不再因其自动转人工。

### 5. 上报完成并流转

商品有修改时，先完成 `PATCH` 并获取返回的最新 `version`。然后 `POST /api/v1/ai-workflow/result`：

```json
{"productId":"manual:12345678901234567890","groupId":"00000000-0000-4000-8000-000000000011","attemptId":"00000000-0000-4000-8000-000000000099","outcome":"completed","expectedVersion":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","nextGroupId":"00000000-0000-4000-8000-000000000012"}
```

示例版本和下一分组 UUID 必须换成真实返回值。没有修改时，若商品和分组仍未变化，可用领取返回的版本。`nextGroupId` 可省略，商品留在本组并显示完成；指定有效下一组后，系统负责移动，下一环节重新计次。**不要先手动移动分组再上报**，否则原任务会因分组变化冲突。流转到待上架组不表示已经上架到任何店铺。

### 6. 人工恢复

`POST /api/v1/ai-workflow/resume`：

```json
{"productId":"manual:12345678901234567890","destination":"origin"}
```

`origin` 返回原组；也可传其他分组 UUID，或传 `ungrouped`。仅已由本流程转为 `manual` 的商品可恢复；人工直接移动到人工组但没有记录的商品不能假装有原组。

## 常用商品、预检和图片接口

| 操作 | 接口 | 要点 |
| --- | --- | --- |
| 已保存商品详情 | `GET /api/v1/products/{productId}` | 返回商品、图片、SKU 和来源／目标属性投影 |
| 编辑快照 | `GET /api/v1/products/{productId}/edit` | 返回 `version`、`category`、`attributes`、规格、SKU |
| 保存商品 | `PATCH /api/v1/products/{productId}` | 使用 `expectedVersion`；只提交要改的字段；参见[商品编辑说明](ai-product-edit-api.md) |
| 查看预检 | `POST /api/v1/prechecks/query` | 请求 `{"productIds":["内部商品ID"]}`，读 `items[].state` 及 `items[].result`；问题看 `issues`、`issueDetails` |
| 手动重新预检 | `POST /api/v1/prechecks/run` | 同上请求体，进入现有队列；只是排队，不代表检查已通过 |
| 类目属性规则 | `POST /api/v1/category-lookup/schema/auto` | 传 `categoryId`、`title`；按返回的真实 ID、选项和规则填写 |
| 查类目 | `POST /api/v1/category-lookup/search` | 传 `{"keyword":"关键词"}`；候选不是商品已确认类目 |
| 移动商品 | `PATCH /api/v1/products/group` | 传 `{"productIds":["内部商品ID"],"groupId":"目标分组UUID"}`；未分组为 `null` |
| 新建商品 | `POST /api/v1/products` | 传 `title`、可选 `groupId`、`sourcePlatform` 和字符串 `sourceProductId`；需要 `product.create` |
| 创建／重命名分组 | `POST /api/v1/product-groups`／`PATCH /api/v1/product-groups/{groupId}` | 请求体 `{"name":"分组名"}`；分别需要 `group.create`／`group.update` |
| 删除分组 | `DELETE /api/v1/product-groups/{groupId}` | 需要 `group.delete`；商品保留并变为未分组。人工目标组需先更换规则 |
| 导出商品 | `POST /api/v1/products/export-uu` | 传 `productIds`，返回 ZIP；需要 `product.export` |
| 删除商品 | `POST /api/v1/products/delete` | 传 `productIds`；需要 `product.delete`，仅按明确指令执行 |
| 上架软件反馈 | `POST /api/v1/listing-readiness/query` | 同样传 `productIds`；返回 `reports`，与本工作流状态分开 |

预检队列的 `state` 与 `result.status` 是两层：`pending`／`running` 是等待或执行中，`done` 后再看 `result.status`（如 `ready`、`needs_completion`、`needs_category`、`failed`）及具体问题。旧结果或等待设备时不要当成通过。编辑保存后的预检以实际队列结果为准。

上架软件进行的店铺 SKU 检查与上述商品库预检是两套结果。对 `POST /api/v1/listing-readiness/query` 提交 `{"productIds":["内部商品ID"]}`，从对应店铺、当前商品版本的 `reports[]` 中读取 `stage: "check"`、`shopId`、`stale`、`issues` 和 `skuCheck`。上架软件 0.3.23 将目标店规则交由商品库计算；旧版本仍可能在上架软件本地计算。检查不代表已上架，也不改变商品类目、AI 工作流状态或分组。历史结果可能没有 `skuCheck`；对这类结果应重新在目标店检查，不能推断 SKU 已通过。

`skuCheck.categoryId` 是字符串类目 ID；`status` 为 `verified`、`invalid` 或 `unknown`。`dimensions[]` 包含来源规格名 `sourceName`、平台规格名和 ID、`required`、`allowCustom`，以及该商品已有的 `values[]`。每个值的 `status` 为标准选项 `standard`、自定义 `custom`、可核对的度量值 `measure`、不符合 `invalid` 或未核实 `unknown`；标准值的 `optionId` 为真实平台选项 ID 字符串。`allowCustom: null` 表示未取得规则，不代表禁止自定义。`issues[].code` 中的 `sku_platform_rule` 是明确不符合，`sku_rule_unknown` 是规则或完整选项未取得。它们均需要处理或重新检查，不要当作通过。

该结果只记录商品当前使用的规格值及其匹配结果，不是全部可选规格清单；平台返回分页、缺少选项或规则时不会编造候选。始终按目标 `shopId`、商品版本和 `stale` 判断，不能将其他店铺的检查结果当成当前店铺的通过结果。

商品库读取抖店 SKU 定义的接口、缓存与启用条件见 [抖店 SKU 预检](douyin-sku-precheck-20261130.md)；原上架转换计划的历史接口见 [商品库集中检查 SKU 规格](sku-rules-centralized-20261129.md)。SKU 自动预检的实际开关以 `GET /api/v1/capabilities` 的 `skuRulePrecheck` 为准；历史 `ready` 结果缺少 `skuCheck` 时不代表 SKU 规则已检查。规则未取得不能判为通过；检查不会改写商品类目或 SKU。

`POST /api/v1/sku-rules/douyin/category` 需要 `category.read`，传真实字符串 `categoryId`，推荐同时传已授权的店铺 UUID `shopId`。成功响应的 `rule` 保留收到的规格定义，`guidance` 将自定义规格类型、各已列出类型的真实选项、是否允许自定义值和平台限制分别列出。特别注意：`customTypeAllowed: true` 表示允许按商品实际情况使用自定义类型，不意味着平台会给每一种颜色或款式提供固定列表；已经列出的类型仍以其自身规则为准。`optionsComplete` 为 `null` 或 `false` 时不能断定未列出的选项一定无效；`customTypeCheckable: false` 或规则缺失时不能断言通过。显式 `refresh: true` 没有取得新的 SKU 规则时返回 `rule_missing`，不会把旧缓存冒充最新。修改需要先读当前编辑快照、保留 SKU 与图片价格的对应关系，并在保存后重新预检。

先用商品编辑快照读取已保存类目的最后一级 ID、版本、`specGroups` 和 `skus`；通过 `POST /api/v1/category-lookup/tree`、请求 `{"parentId":"0"}`，可从 `shops[].id` 选择授权店铺；属性表自动查询返回的 `shopId` 也标明实际店铺。查询 SKU 规则时将实际字符串类目 ID、授权店铺 UUID 和可选的 `refresh: true` 传给上述接口。返回 `available` 时，`guidance.dimensions[].options` 中每项 `{id,name}` 是平台返回的选项，`allowCustomValues` 表示该类型的自定义能力；不要将候选规格、其他店铺规则或原商品包中的值冒充当前店铺的平台选项。

示例：`POST /api/v1/sku-rules/douyin/category`，JSON 请求体 `{"categoryId":"1000003461","refresh":false}`。2026-12-02 实测此类目从缓存读出 6 个规格类型、12 个带 ID 和名称的选项。实际处理时请使用商品已保存类目与目标店返回的规则，并以当次接口响应为准。

对平台明确返回且受支持的数值单位控件，`guidance.dimensions[].measureTemplates[].modules[]` 包含模板与模块 ID、`dataType`、`minimum`、`maximum`、`precision` 和 `units`（每项有平台单位 `label`、`value`）。`dataType` 为空时按平台原值保留，不能自行改成整数或小数。字段缺失、模板不受支持、设备尚未回传或规则不完整时必须保持未确认，不能编造范围或单位。商品已有 `skuCheck.dimensions[].values[].status: "measure"` 只表示该商品的值已按当前明确模板核对，并不是可选值全集。

已确认部分抖店响应在规格规则上声明品牌、预售类型等动态依赖。目前商品库按店铺和类目缓存 SKU 规则，查询时未带入商品保存的品牌，也未按这些依赖划分缓存；不同依赖条件是否改变规则尚未全面验证。对于依赖品牌或销售条件的类目，请核对实际平台响应与商品当前条件，不能从一个品牌、类目或店铺的验证结果推断其他情况。

旧上架软件流程的 `POST /api/v1/sku-rules/category` 是共享缓存查询，`available`、`rule_missing`、`inconsistent` 分别表示已有一致缓存、缓存缺失或缓存不一致；规则按店铺和类目隔离，缓存保留 24 小时。`/api/v1/sku-rules/plan` 是目标店的临时匹配计划，校验商品版本和类目但不写商品；回传共享规则需 `category.rules_write`。它们不是商品库自身抖店预检的必要步骤。

确认类目需在商品编辑 PATCH 中提交完整的 `category` 路径数组，元素为平台真实返回的 `{ "id": "字符串ID", "name": "中文名" }`；不是提交 `categoryId` 或 `categoryConfirmed`。属性按真实 ID 提交 `attributes`，多选属性的 `values` 必须包含该属性要保留的全部值；规则、格式和示例见[商品编辑说明](ai-product-edit-api.md)。

上传图片使用 `POST /api/v1/product-images`，请求体为**图片二进制本身**，`Content-Type` 根据文件设置为 `image/jpeg`、`image/png`、`image/gif` 或 `image/webp`。返回的 `url` 可再写入商品。上传本身不会修改商品。主图／详情图提交 `mainImages`／`detailImages` 时传要保留的完整有序 URL 数组。规格图使用 `specImages` 及其 `specId`。只改目标商品，不要覆盖其他图片或 SKU。

新建和编辑时，商品库从主图中排除明确声明视频类型（如 `mime_type=video_mp4`）或带常见视频扩展名的链接，保留图片原始地址和顺序。新建时全部是视频会留下空主图，待补图。编辑时仅提交视频会报错，原主图保留。显式传空数组仍表示清空主图。商品库不会通过下载任意外部地址来判别媒体类型。

生成思余上架临时包前，重新读取 `GET /api/v1/products/{id}` 的 `images`，只取 `image_type=main`、按 `sort_order` 排序的图片，并从 `/edit` 获取当前版本。使用 3 至 5 张不同的有效主图，不足时先补图。临时包的 `mainImageUrls` 会覆盖商品库主图，旧包中含视频或版本已变更时需重新生成。

修改现有 SKU 价格或库存时，在商品 PATCH 中传 `skus`，每项使用编辑快照中的完整 `specIds` 精确定位，并提交要修改的 `price`、`stock` 等字段。新增或重排规格使用独立的 `specStructure` 格式，不可与 `skus`、`specImages` 同次提交；以现有快照及接口校验为准，不编造规格组合。

RPA 读取分组和商品包使用 `/rpa/v1/` 的独立授权方式，见 [RPA 接口说明](rpa-readonly-api-v1.md)；不要把独立 RPA 凭据当成商品管理 Token。Token 的创建、权限与撤销见 [Token 管理说明](scoped-api-tokens.md)，普通商品处理不需要 Token 管理权限。

## 规则和常见错误

`GET /api/v1/ai-workflow/config` 可查看规则；`PUT` 必须传当前 `version`、`enabled`、`maxFailures`、`manualGroupId` 和 `excludedGroupIds`。管理规则需要不限分组的 `group.read`、`group.assign`、`precheck.group_rules` 和分组写入开关；一般处理商品的 AI 不需要管理规则权限。

`401` 检查 Token；`403` 检查权限、分组范围与写入开关；`404` 检查内部 ID 和权限范围；`409` 表示分组、版本、任务占用等冲突，应重新读取后判断，不盲目覆盖；`422` 检查请求字段和值；`503` 表示对应服务或配置不可用，不能当作商品失败或操作成功。错误正文可能使用 `detail` 或 `message`。

不要把 AI 的 `failed`、预检的 `failed` 和上架反馈的 `failed` 混为一谈；也不要在失败次数达到阈值前自行转入人工组，除非另有人工指令。
