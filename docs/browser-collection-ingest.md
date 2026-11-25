# 浏览器商品采集入库候选

此候选为抖音 SKU 浏览器插件提供基于商品库已有 Bearer Token 的入库接口。它只接收插件已经采集到的商品资料，由商品库服务在同一事务中生成当前 UU 结构、商品记录、SKU 和图片记录；不新增数据库、迁移、后台采集循环或图片下载。**本地代码与测试不代表生产接口已经部署。**

## 接口

`GET /api/v1/capabilities` 新增 `browserCapture`，仅在商品写入已开启、Token 有 `product.read`、`product.create`、`group.read` 和 `group.assign` 时为真。插件会先查此能力并通过 `GET /api/v1/product-groups` 精确查找“大类【阶段】”；旧服务或权限不足不会发起商品采集。

`POST /api/v1/products/browser-captures` 请求为 JSON：

```json
{
  "productId": "9876543210987654321",
  "groupId": "856d9127-c965-4ed2-bab0-187dc2de3c21",
  "title": "示例商品",
  "mainImages": ["https://fixture.invalid/main.jpg"],
  "detailImages": ["https://fixture.invalid/detail.jpg"],
  "skus": [{
    "skuId": "9876543210987654322",
    "image": "https://fixture.invalid/sku.jpg",
    "specs": [{"valueId": "11", "name": "颜色", "value": "红色", "image": "https://fixture.invalid/sku.jpg"}]
  }]
}
```

所有商品和 SKU ID 是字符串。插件未取得 SKU 或任一 SKU 规格值时跳过该商品；接口也会拒绝空的规格值。SKU 图缺失为 `null`；不是规格维度上的真实图片不会被挂到规格值。尺寸或规格不一致、重复组合、无效图片地址和额外字段会被拒绝。没有核对单位的价格与库存不导入；没有采集到的类目和属性保持空值，结果标明待完善。响应只有 `created` 或 `exists`：前者含真实商品 ID 与分组 ID；后者不覆盖、更新或移动现有商品。按来源平台与商品 ID 去重，结果不明确时重复提交不会覆盖既有记录。

插件仅在一次浏览器会话内保留 Token，不向商品库传抖音 Cookie 或诊断。每个浏览器配置本地独立记录启动时间，间隔至少五秒，滚动一分钟不超过 12 次；多台电脑及不同浏览器配置不是全局合计限速。暂停、超时、平台验证或会话失效会显示状态并等待继续；单次查看共用同一份限速记录。

商品详情的 SKU 明细新增可选 `source_image_url`，只通过原始 SKU ID 读取浏览器采集包中明确记录的来源图片；重复或不可靠的关联不显示。商品库在 SKU 行展示“来源 SKU 图”，缺失时显示“未取得”，不使用主图、其他 SKU 的图片或图片顺序推断。它表示采集时的来源图片，商品编辑中的当前规格图仍按原逻辑处理。

## 发布与验收边界

按仓库约定，生产发布必须单独进行：先备份现有数据库，在恢复的隔离库对候选版本验证来源 ID、重复提交不覆盖、分组权限、SKU 与三类图片、未知价格库存、导出和 RPA，再部署商品库 API，并核对线上版本、写入开关、受限 Token 和真实商品读回。当前只有本地合成数据和隔离 PostgreSQL 验证，未部署、未写生产商品，也未以用户的 Token 验收正式链路。

只读核对显示正式 API 和 Web 当前运行 `af2a06841631d97ce18ee2f4b05d08a619b4548c-reuse-runtime` 镜像；`deploy/api.browser-capture.Dockerfile` 只覆盖五个候选代码文件，`deploy/web.browser-capture.Dockerfile` 覆盖本地测试过的 Web 静态资源，两者不变更依赖。运行中的服务如已更新，必须重新核对基底，不能覆盖后续版本。这些文件只是候选镜像定义，不表示已构建、部署或完成恢复副本验收。
