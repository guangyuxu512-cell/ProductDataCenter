# AI 商品处理与转人工

商品库按类型领取的共用账本见 [新版 AI 接口说明](ai-integration-guide.md)。本页以下按组规则只适用于未启用统一任务账本的旧版。新版分组只表示分类与可见范围。操作进度以商品和任务类型查询，上架还要区分店铺。

面向 AI 的完整请求格式、状态变化和商品／预检／图片接口见 [AI 接口说明](ai-integration-guide.md)。

2026-11-23 的正式版本、默认规则及验证结果见 [发布记录](ai-product-workflow-release-20261123.md)。

本功能只覆盖商品上架前的资料、属性及图片处理。商品库分组表示当前处理环节；上架软件的随机多店抽选不在本流程中。商品包、导出和 RPA 数据包不加入处理记录。

## 规则与人工处理

在商品库点击“AI 处理规则”，选择统一的“待人工处理”分组、失败次数（默认 3）以及不参与前置处理的分组，然后启用规则。规则只处理启用后由 AI 显式领取和上报的任务；新建分组自动适用，排除的分组和名称含“待上架”或“已上架”的分组不可领取。没有配置目标时不会自动转组。

一件商品在一个环节连续报告指定次数的 `failed` 后自动转入人工分组。`paused` 用于服务不可用、网络中断等系统问题，不增加商品失败次数。重复发送同一个处理编号不会重复计数。转组会保留原分组、失败原因及最近 20 条处理事件；网页的“AI处理状态”列可打开记录，人工选择返回原组或选择其他组后，当前环节次数清零。预检自动分组不会把正在处理或待人工的商品移走。将分组排除时，已领取的任务仍可上报结果并保留记录，但不会因该结果自动转人工，也不能领取新任务。

状态保存在商品库私有持久 SQLite 文件，默认与类目缓存位于同一个持久目录；也可以通过 `BACKEND_AI_WORKFLOW_FILE` 指定已有的持久路径。备份和恢复必须同时考虑该文件及商品库 PostgreSQL；切换或回滚不得删除此文件。自动恢复在商品 API 进程内运行，不新增独立 Worker。配置和处理记录不存储 Token、Cookie、原始商品包或图片文件。

## AI 接口

使用现有商品库 Base URL 和 Bearer Token。读取需要 `product.read`；领取、心跳、上报和恢复需要 `product.update`、`group.assign`，且商品写入和分组写入开关已启用。限定分组的 Token 必须同时有当前分组、人工目标分组和所选下一分组的权限。管理规则需要无限定分组的 `group.read`、`group.assign` 和 `precheck.group_rules` 权限。

按组上报“哪个 AI 正在处理哪个组”的独立接口已部署，和下面逐商品的领取、计次、转组不同；跨系统汇总回传尚未启用，协议和验证范围见 [AI 接口说明](ai-integration-guide.md)。

所有商品 ID 都是字符串。AI 每次真实尝试生成一个新的 UUID `attemptId`；请求失败或网络中断时，重发同一个编号，不得生成新编号重复计数。领取有效期 30 分钟，长任务应在到期前调用心跳；过期后需用新的编号重新领取。读取和扫描不增加次数。

1. `POST /api/v1/ai-workflow/query`，请求 `{"productIds":["商品ID"]}`，返回可访问商品的状态及最近记录。`participation` 为 `excluded` 表示当前分组不接受新的处理任务；没有当前环节记录时 `status` 为 `excluded`，已有记录仍显示其真实状态和历史。手动移入人工分组但没有处理记录时为 `untracked`。其他没有记录的商品以只读方式显示 `pending`，不会因查询写库。AI 只应领取 `participation=active` 且需要处理的商品；`maxFailures` 为当前阈值，`autoRoutingEnabled` 表示自动转人工的开关。
2. `POST /api/v1/ai-workflow/claim`，请求 `{"productId":"商品ID","groupId":"当前分组UUID","attemptId":"本次UUID"}`；未分组时 `groupId` 为 `null`。返回的 `version` 是领取时商品包版本。同一任务重复领取幂等，其他任务不能同时领取。
3. 长任务调用 `POST /api/v1/ai-workflow/heartbeat`，请求体与领取相同。
4. 完成后调用 `POST /api/v1/ai-workflow/result`，请求体包含领取字段及 `outcome`：
   - `failed`：补充 `reason`，代表一次实际处理失败；达到阈值转人工。
   - `paused`：补充 `reason`，代表网络、服务或设备问题，保留原因但不计为商品失败。
   - `completed`：提供 `expectedVersion`（保存后重新读取或保存接口返回的最新版本）；需要流转时另传 `nextGroupId`。商品内容或分组被其他人改变时，旧任务不能覆盖新结果。
5. 人工处理后调用 `POST /api/v1/ai-workflow/resume`，请求 `{"productId":"商品ID","destination":"origin"}` 返回原组；`destination` 也可为其他分组 UUID 或 `ungrouped`。网页可完成此操作。

失败原因应描述问题，不发送凭据或完整请求内容。以上接口不代替现有商品保存、图片上传和预检接口，也不会自动运行 AI；AI 客户端必须按此协议领取并报告结果。
