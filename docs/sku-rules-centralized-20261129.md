# 商品库集中检查 SKU 规格

SKU 规则和商品匹配由商品库执行；聚水潭上架软件只读取目标店铺返回的销售规格定义，传给商品库，再使用商品库返回的转换计划组装请求。原商品的已确认类目、规格、价格、库存和图片不会因为检查而被修改。

规则数据只包含 `productSpecRule` 中的规格名称、ID、必填、自定义、标准选项、分页标记和度量单位；不保存商品值、凭据或店铺会话。持久缓存复用商品库现有类目缓存，按聚水潭账号摘要、店铺 ID 和抖店叶子类目 ID 隔离；有效期 24 小时。上架软件第一次处理该店铺和类目时读取当前平台规则并刷新缓存，同批次短期复用。商品库无法自行取得尚未由已登录软件提供的规则，缺失或过期时显示“SKU规则待获取”，不假报通过、不触发自动分组。规则补齐后需重新预检相应商品，不会自动把所有商品重新入队。

商品库自动预检尚未指定目标店时，使用现有缓存中相同类目的**一致**规则；有多店规则冲突时保持未确认。页面提示规则来源店铺，上架时仍由商品库按目标店铺的规则计算，不把一个店的结果当作所有店均可上架。规则只有部分选项、平台响应缺字段或选项分页未取全时保持未确认，不把原商品值擅自改掉。

集成配置 `BACKEND_SKU_RULE_PRECHECK_ENABLED` 默认关闭；须在新版商品库和新版上架软件都完成部署、并确认上架软件凭据具有所需权限后再启用。共享规则缓存需要 `category.rules_write` 权限；普通 `product.update` Token 可对自己有权访问的商品发起计算，但不能修改共享缓存。商品的分组权限仍然生效。`category.read` 可读取指定店铺的缓存规则。旧 RPA Token 和商品数据包格式不变。

## 调用约定

- `POST /api/v1/sku-rules/plan` 需要 `product.update`。传 `productId`、`expectedVersion`、`accountKey`（上架软件使用的不可逆账号摘要）、`shopId`、`shopName` 和 `categoryId`。服务端读取原商品并核对版本及当前类目；不一致返回 409，不改商品。
- 第一次或强制更新时，先传 `refresh: true` 获取 `rule_missing` 和 `generation`；再携带同一 `generation` 及平台返回的 `{productSpecRule: ...}` 请求计算。无写权限时仍可本次计算，但 `cached: false`。带写权限时旧 generation 不能覆盖较新的缓存。
- 返回 `skuCheck` 和 `plan`；`plan.snapshot` 仅为一次上架转换用的独立副本，`standards`、`measures`、`notes` 为组装所需数据，禁止将该副本自动保存回商品。`skuCheck.status` 为 `verified`、`invalid` 或 `unknown`，不可用 `unknown` 代替通过。
- `POST /api/v1/sku-rules/read` 需要 `category.read`，传 `accountKey`、`shopId`、`categoryId`，只返回指定店铺和类目的已清洗规则、时间及缓存版本，不返回商品或会话。
- `POST /api/v1/sku-rules/category` 需要 `category.read`，传 `categoryId`；返回可供商品库或 AI 读取的类目规格选项与规则来源店铺。没有缓存时返回 `rule_missing`；多个店铺规则不一致时返回 `inconsistent`，不混成一份规则。

实际部署版本、在线设备、真实店铺验收和 CI 状态以发布记录为准；模拟样例不能代表所有类目规则。
