# 聚水潭采集来源店铺名称

`GET /api/v1/capabilities` 返回 `jushuitanSupplierName: true` 时，新建聚水潭商品可以在 `POST /api/v1/products` 中传 `sourceShopName`。该字段是聚水潭返回的真实供应商名称，必须是字符串，去除首尾空格后最多 200 个字符；空字符串或 `null` 表示未知。不能用商品标题、账号名或供应商 ID 填充。

服务使用现有 `products.shop_name` 保存名称，列表和详情的现有店铺列会显示它。不添加表或迁移，不更改历史商品；其他来源不接受该字段。已有 Token 权限、分组限制、去重及写入开关继续生效。采集程序应先检查能力标志，创建后读回并核对 `product.shop_name`，避免旧服务忽略未知字段而报告成功。
