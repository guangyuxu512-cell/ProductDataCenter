# 商品云库

独立的商品工作台：使用中控的页面外壳、布局、主题和组件，读取服务器上的共享商品数据库；用户上传图片保存在 NAS。代码保留在 ProductDataCenter 仓库。

## V1 范围

- 商品列表与详情：主图、标题、完整 ID 复制、平台、分组、店铺、类目、价格和秒级采集时间；规格与 SKU 仍在商品详情中编辑。
- 商品价格汇总缺失时，读取已有的 SKU 有效价格计算展示范围；没有有效价格仍显示空，不批量改写商品。
- 平台 / 分组 / 未分组 / 关键词 / 精确商品 ID / 开始和结束时间筛选。
- 表格内部横纵滚动、固定表头和底部分页，翻页复用总数；网页可见时后台更新列表，勾选商品期间暂停自动更新。
- 分组新增、重命名、删除、批量移动；删除分组保留商品。服务端默认关闭写入，可通过部署配置启用。
- 单件和批量导出、删除商品；使用 PostgreSQL 当前内容，不自动下载或删除图片文件。
- 商品图片预览可手动下载原图；第三方来源可能限制跨域读取，失败时会提示。详见 [图片下载说明](docs/image-preview-download-20261109.md)。
- 商品编辑支持主图、详情图及可安全对应的规格图通过本地上传或链接更换；[图片更换说明](docs/image-replacement-20261109.md)列出来源与限制。
- 商品编辑、统一预检、抖店类目/属性表单、NAS 持久图片上传和 RPA 只读数据包接口；生产启用状态以对应发布记录为准。
- 预检可检查标题长度，并可配置通过或待完善后的自动分组；规则和权限见 [自动预检](docs/automatic-precheck.md)。
- 采集入库可保存来源平台及原商品 ID，按平台检索和去重；已有商品的来源 ID 补写方法见 [来源商品 ID 接口](docs/source-product-identity-20261116.md)。

商品复制、统一数据包格式、AI 改图、采集系统前端下线及 RPA 架构调整不在当前范围。删除、尺寸及多选完善见 [商品库操作及属性修复](docs/product-operations-20261105.md)；此前属性规则、默认品牌与公网图片访问见 [补修记录](docs/product-attribute-brand-image-public-fix-20261105.md)。

## 复用基线

| 来源 | 精确版本 | 使用内容 |
| --- | --- | --- |
| AIdashboard | `6bacc73a690c1e9c1e5735824703e41ce270abfe` | Vue/TypeScript、Naive UI、Pinia、TanStack Query、AppShell、公共组件、Token、四套主题；FastAPI 后端基础模块 |
| mobile-product-collector | `4d79329d15b3b30c6a69b4bb91801e3091b00670` | NAS 商品字段、优化 SQL、分组和时间筛选语义、UU 导出约定；历史迁移仅作测试夹具 |
| ProductDataCenter | `7a0d1deb915b245fdfd622720a470ace2e1c6a81` | 保留原仓库及安装包历史；新增前后端源码 |

原样复用文件的校验记录在 `docs/source-baseline.json`。商品页面数据绑定、详情字段和 HTTP 环境下的复制行为进行了适配，公共布局和样式没有重设计。

桌面客户端服务器直连及历史局域网部署说明见 [桌面客户端说明](docs/product-desktop-lan-v1.md)；SKU 表格及桌面输入修复见 [SKU 表格整理](docs/sku-table-order-20261108.md)；抖音商品中文类目和 RPA 读取方式见 [类目映射说明](docs/douyin-category-mapping-20261109.md)。RPA 专用只读凭据保持独立。

AI 的独立 Token 管理页面与权限接口见 [Token 管理说明](docs/scoped-api-tokens.md)，服务器域名及图片入口见 [域名访问说明](docs/product-domain-20261113.md)。

## 本地运行

需要 Python 3.12+、Node 22 和 pnpm 11.25.0。

```sh
pnpm install --frozen-lockfile
python -m pip install -e './backend[dev]'
```

复制 `backend/.env.example` 为 `backend/.env`，填写**隔离数据库**地址和随机 Token。第一次先使用现有 NAS 备份恢复的隔离库，不用生产库做开发数据。

```sh
cd backend
uvicorn app.main:app --host 127.0.0.1 --port 8180
```

复制 `frontend/.env.example` 为 `frontend/.env.local`，填写同一个 Token，仅由 Vite 服务端注入，不使用 `VITE_` 前缀暴露到浏览器。

```sh
pnpm --dir frontend dev
```

打开 `http://127.0.0.1:4180/#/products`。实际数据来自已配置的 API；服务未连接时显示错误，不生成模拟商品。浏览器测试使用的夹具只位于 `frontend/e2e`。

## Windows 项目目录

工作目标是 `D:\商品云库\ProductDataCenter`。空目录可通过以下方式接收分支（已有文件时先核对，不覆盖）：

```powershell
$env:GIT_LFS_SKIP_SMUDGE = '1'
git clone https://github.com/guangyuxu512-cell/ProductDataCenter.git "D:\商品云库\ProductDataCenter"
Remove-Item Env:GIT_LFS_SKIP_SMUDGE
```

跳过历史安装包的 LFS 下载不影响新源码运行。

## 验证与部署

AI 使用商品库的请求格式见 [AI 接口说明](docs/ai-integration-guide.md)；商品处理状态、按环节失败计数和统一转人工规则见 [AI 商品处理说明](docs/ai-product-workflow.md)。此功能不接管待上架商品池或上架软件的多店随机选择。

商品处理事件向统一汇总服务回传的配置、事务边界和隔离验证见 [商品处理汇总回传](docs/ai-workflow-reporting-20261202.md)。

```sh
python scripts/verify-source-baseline.py
# 在 backend 目录
python -m pytest
# 仅显式指定空隔离库 product_workbench_test 后执行
python -m pytest -m integration
# 在仓库根目录
pnpm --dir frontend lint
pnpm --dir frontend test
pnpm --dir frontend build
pnpm --dir frontend exec playwright install chromium
pnpm --dir frontend test:e2e
```

GitHub Actions 分开验证 PostgreSQL 16、浏览器交互和两个 Docker 镜像。详细的数据库归属、部署步骤及限制见 [V1 交付说明](docs/product-workbench-v1.md)。
常规 CI 保留完整测试和打包验证，不强制上传大制品。需要通过原制品中转发布时，可手动运行对应工作流并启用 `publish_artifacts`；本地发布仍须使用通过 CI 的准确提交，并按原流程备份和隔离验证。

# 逐店上架闭环（候选）

商品库提供候选的逐店上架批次、结果查询与受保护的分组流转。功能默认关闭，正式启用前需单独配置并完成联调；已有上架反馈、预检和 RPA 接口不变。接口、权限和验收范围见 [逐店上架闭环](docs/listing-closure-20261203.md)。
