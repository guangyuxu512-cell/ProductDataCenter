import { expect, test, type Page } from '@playwright/test'
import type { ProductPatch } from '../src/features/product-library/api/products'

const firstId = '3760269504500859111'
const image = 'data:image/svg+xml,' + encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="120" height="120"><rect width="120" height="120" fill="#e2e8f0"/><rect x="30" y="25" width="60" height="75" rx="8" fill="#94a3b8"/></svg>')
const product = (id: string, platform = 'douyin') => ({
  product_id: id, source_product_id: id.split(':').at(-1), source_platform: platform,
  group_id: null, group_name: null, title: '厨房收纳盒 · 隔离测试商品', title_status: '', shop_name: '测试店铺',
  category_level_4: '', category_path: '家居/厨房/收纳', current_price_min: '19.99', current_price_max: '29.99',
  sku_count: 2, main_image_count: 1, detail_image_count: 1, sku_image_count: 1,
  main_image_url: image, captured_at: '2026-10-26T00:18:34.999999Z', updated_at: null,
  asset_rel_path: '', workbook_rel_path: '', raw_rel_path: '',
})

async function fixtures(page: Page) {
  const listRequests: URL[] = []
  const deletedGroups: string[] = []
  const groups = [{ groupId: '00000000-0000-4000-8000-000000000001', name: '正价品', productCount: 2 }]
  await page.route('**/api/v1/**', async (route) => {
    const url = new URL(route.request().url())
    const method = route.request().method()
    if (url.pathname === '/api/v1/listing-readiness/query') return route.fulfill({ json: { reports: [] } })
    if (url.pathname === '/api/v1/capabilities') return route.fulfill({ json: { groupWrites: true, export: true, productEdit: false, importProducts: false } })
    if (url.pathname === '/api/v1/product-groups' && method === 'GET') return route.fulfill({ json: { groups } })
    if (url.pathname === '/api/v1/product-groups' && method === 'POST') {
      const name = route.request().postDataJSON().name
      const group = { groupId: '00000000-0000-4000-8000-000000000002', name, productCount: 0 }
      groups.push(group); return route.fulfill({ json: { group } })
    }
    if (url.pathname.startsWith('/api/v1/product-groups/') && method === 'PATCH') {
      const group = groups.find((item) => url.pathname.endsWith(item.groupId))!
      group.name = route.request().postDataJSON().name
      return route.fulfill({ json: { group } })
    }
    if (url.pathname.startsWith('/api/v1/product-groups/') && method === 'DELETE') {
      const index = groups.findIndex((item) => url.pathname.endsWith(item.groupId))
      if (index < 0) return route.fulfill({ status: 404, json: { detail: '商品分组不存在' } })
      const [group] = groups.splice(index, 1)
      deletedGroups.push(group.groupId)
      return route.fulfill({ json: { deleted: group } })
    }
    if (url.pathname === '/api/v1/products') {
      listRequests.push(url)
      const platform = url.searchParams.get('platform')
      const total = platform === 'pinduoduo' ? 2 : 60
      const offset = Number(url.searchParams.get('offset'))
      const ids = Array.from({ length: Math.min(20, total) }, (_, i) => platform === 'pinduoduo' ? `pdd:${3837817973876326524n + BigInt(i)}` : String(BigInt(firstId) + BigInt(offset + i)))
      return route.fulfill({ json: { items: ids.map((id) => product(id, platform || 'douyin')), total: url.searchParams.get('includeTotal') === 'false' ? null : total,
        totalIncluded: url.searchParams.get('includeTotal') !== 'false', limit: 20, offset } })
    }
    if (url.pathname === '/api/v1/products/group' && method === 'PATCH') {
      const body = route.request().postDataJSON()
      return route.fulfill({ json: { updated: body.productIds, missing: [] } })
    }
    if (url.pathname.startsWith('/api/v1/products/')) {
      const id = decodeURIComponent(url.pathname.split('/').at(-1)!)
      return route.fulfill({ json: { product: product(id),
        skus: [{ sku_id: 'sku-1', sku_name: '白色', current_price: '19.99', image_rel_path: '', sort_order: 0 }],
        images: ['main', 'detail', 'sku'].map((image_type) => ({ image_type, sort_order: 0, rel_path: '', source_url: image })) } })
    }
    return route.fulfill({ status: 404, json: { message: 'fixture endpoint not defined' } })
  })
  return { listRequests, deletedGroups }
}

async function confirmImageLink(page: Page, value: string) {
  await page.getByRole('textbox', { name: '图片链接', exact: true }).fill(value)
  await page.getByRole('dialog').last().getByRole('button', { name: '确定', exact: true }).click()
}

test('转入商品在列表和详情标明运营中心，其他商品仍显示原店铺', async ({ page }) => {
  await fixtures(page)
  const id = 'manual:913579'
  const transferred = { ...product(id), shop_name: '', from_operations: true, source_product_id: firstId }
  await page.route('**/api/v1/products?*', route => route.fulfill({ json: {
    items: [transferred, product('3760269504500859112')], total: 2, totalIncluded: true, limit: 20, offset: 0,
  } }))
  await page.route('**/api/v1/products/' + encodeURIComponent(id), route => route.fulfill({ json: {
    product: transferred, skus: [], images: [],
  } }))
  await page.goto('/#/products')
  const rows = page.locator('.n-data-table-tbody tr')
  const label = rows.first().getByText('运营中心转入', { exact: true })
  await expect(label).toBeVisible()
  expect(await label.evaluate(el => el.scrollWidth <= el.clientWidth &&
    el.getBoundingClientRect().right <= el.closest('td')!.getBoundingClientRect().right)).toBe(true)
  await expect(rows.first()).not.toContainText('未采集')
  await expect(rows.nth(1).locator('.library-source')).toContainText('测试店铺')
  await rows.first().getByRole('button', { name: '编辑', exact: true }).click()
  await expect(page.getByRole('dialog').getByText('运营中心转入', { exact: true })).toBeVisible()
})

test('逐店上架只计已确认在售，不再提示旧转组冲突', async ({ page }) => {
  await fixtures(page)
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: false, importProducts: false, listingClosureRead: true,
  } }))
  await page.route('**/api/v1/listing-closure/query', (route) => route.fulfill({ json: { items: [{
    productId: firstId, batchId: '11111111-1111-4111-8111-111111111111', saleType: 0,
    shops: [
      { shopId: '11', attemptId: 'a', attempt: 1, taskId: 'task', outcome: 'published', submissionState: 'submitted', reasonCode: null },
      { shopId: '12', attemptId: 'b', attempt: 1, taskId: 'task', outcome: 'attribute_failed', submissionState: 'not_submitted', reasonCode: 'missing_attribute' },
      { shopId: '13', attemptId: 'c', attempt: 1, taskId: 'task', outcome: 'pending', submissionState: 'unknown', reasonCode: 'lease_expired' },
    ], move: { status: 'conflict', kind: 'attribute_failed', targetGroupId: 'group', error: '商品分组已变化' },
  }] } }))
  await page.goto('/#/products')
  const row = page.locator('.n-data-table-tbody tr').filter({ hasText: firstId })
  const status = row.getByRole('button', { name: `${firstId} 上架 1/3 查看逐店结果` })
  await expect(status).toBeVisible()
  await status.click()
  const dialog = page.getByRole('dialog')
  await expect(dialog).toContainText('店铺 11：已确认在售')
  await expect(dialog).toContainText('平台必填属性缺失')
  await expect(dialog).toContainText('执行超时，待核对')
  await expect(dialog).not.toContainText('商品分组已变化')
})

test('即使旧后台仍声明移组能力，也不再提供自动转组入口或读取旧规则', async ({ page }) => {
  await fixtures(page)
  const called: string[] = []
  page.on('request', request => { if (/group-rules|ai-workflow\/config|listing-closure\/rules/.test(request.url())) called.push(request.url()) })
  await page.route('**/api/v1/capabilities', route => route.fulfill({ json: {
    groupWrites: true, autoGroupRules: true, aiWorkflowManage: true, listingClosureManage: true, productEdit: true,
  } }))
  await page.goto('/#/products')
  await expect(page.getByRole('button', { name: '新建商品' })).toBeEnabled()
  for (const name of ['商品库', '自动分组', 'AI 处理规则', '上架分组规则'])
    await expect(page.getByRole('button', { name, exact: true })).toHaveCount(0)
  await page.locator('.n-data-table-tbody tr').first().locator('.n-checkbox').click()
  await expect(page.getByRole('button', { name: '移动分组', exact: true })).toBeEnabled()
  expect(called).toEqual([])
})

test('上架反馈在商品库定位真实缺项，并支持从上架工具直达商品', async ({ page }) => {
  await fixtures(page)
  await page.route('**/api/v1/listing-readiness/query', (route) => route.fulfill({ json: { reports: [{
    productId: firstId, version: 'a'.repeat(64), groupId: '00000000-0000-4000-8000-000000000001',
    shopId: '101', shopName: '测试店', stage: 'check', status: 'blocked', observedAt: '2026-11-22T00:00:00Z', stale: false,
    issues: [{ kind: 'product', code: 'missing_attribute', message: '缺少必填属性：材质', tab: 'attributes', fieldId: '20' },
      { kind: 'shop', code: 'size_template', message: '店铺没有尺码模板' }],
  }] } }))
  await page.goto('/#/products')
  const row = page.locator('.n-data-table-tbody tr').filter({ hasText: firstId })
  await expect(row.getByRole('button', { name: `${firstId} 上架反馈 2 项` })).toBeVisible()
  await row.getByRole('button', { name: `${firstId} 上架反馈 2 项` }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByText('上架反馈 2 项').click()
  await expect(dialog.getByText('测试店 · 商品资料 · 检查：缺少必填属性：材质')).toBeVisible()
  await expect(dialog.getByText('测试店 · 店铺设置 · 检查：店铺没有尺码模板')).toBeVisible()
  await dialog.getByRole('button', { name: '定位问题', exact: true }).last().click()
  await expect(dialog.getByRole('tab', { name: '商品属性' })).toHaveAttribute('aria-selected', 'true')
  await page.goto(`/#/products?productId=${firstId}`)
  await expect(page.getByRole('dialog')).toContainText(firstId)
})

test('商品列表和详情显示独立的聚水潭预检结果，移组不误判过期', async ({ page }) => {
  await fixtures(page)
  const ids = Array.from({ length: 4 }, (_, i) => String(BigInt(firstId) + BigInt(i)))
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, autoPrecheck: true, export: true, productEdit: false, importProducts: false,
  } }))
  await page.route('**/api/v1/prechecks/query', (route) => route.fulfill({ json: { items: [{
    productId: ids[0], revision: 1, state: 'done', error: null, updatedAt: '2026-11-23T01:00:00Z',
    result: { productId: ids[0], title: '测试', status: 'ready', issues: [] },
  }] } }))
  const common = { version: 'a'.repeat(64), groupId: '00000000-0000-4000-8000-000000000001',
    shopId: '101', shopName: '测试店', stage: 'check', observedAt: '2026-11-22T00:00:00Z' }
  await page.route('**/api/v1/listing-readiness/query', (route) => route.fulfill({ json: { reports: [
    { ...common, productId: ids[0], status: 'ready', stale: true, productVersionCurrent: true, issues: [],
      skuCheck: { schemaVersion: 1, categoryId: '1000008509', status: 'verified', dimensions: [
        { sourceName: '尺码', platformName: '尺码大小', platformId: '4704', required: true, allowCustom: false,
          values: [{ name: '均码', status: 'standard', optionId: '38314' }] },
      ] } },
    { ...common, productId: ids[1], status: 'blocked', stale: false, productVersionCurrent: true,
      issues: [{ kind: 'product', code: 'missing_attribute', message: '缺少材质', tab: 'attributes' }] },
    { ...common, productId: ids[2], status: 'ready', stale: true, productVersionCurrent: false, issues: [] },
  ] } }))
  await page.goto('/#/products')
  const row = (id: string) => page.locator('.n-data-table-tbody tr').filter({ hasText: id })
  await expect(row(ids[0]).getByRole('button', { name: `${ids[0]} 预检通过`, exact: true })).toBeVisible()
  await expect(row(ids[0]).getByRole('button', { name: `${ids[0]} 聚水潭预检通过` })).toBeVisible()
  await expect(row(ids[1]).getByRole('button', { name: `${ids[1]} 聚水潭预检未通过` })).toBeVisible()
  await expect(row(ids[1]).getByRole('button', { name: `${ids[1]} 上架反馈 1 项` })).toBeVisible()
  await expect(row(ids[2]).getByRole('button', { name: `${ids[2]} 聚水潭待复检` })).toBeVisible()
  await expect(row(ids[3]).getByRole('button', { name: `${ids[3]} 聚水潭未预检` })).toBeVisible()
  await row(ids[0]).getByRole('button', { name: `${ids[0]} 聚水潭预检通过` }).click()
  await expect(page.getByRole('dialog').getByText('聚水潭预检通过')).toBeVisible()
  const skuRules = page.getByTestId('listing-sku-rules')
  await skuRules.locator('summary').click()
  await expect(skuRules).toContainText('尺码大小')
  await expect(skuRules).toContainText('不可自定义')
  await expect(skuRules).toContainText('均码')
  await expect(page.getByRole('dialog')).not.toContainText('上架检查记录已过期')
})

test('另一店的 SKU 不符合规则时不被通过结果掩盖，问题可定位', async ({ page }) => {
  await fixtures(page)
  const common = { productId: firstId, version: 'a'.repeat(64), groupId: '00000000-0000-4000-8000-000000000001',
    stage: 'check', observedAt: '2026-11-22T00:00:00Z', stale: false, productVersionCurrent: true }
  const skuCheck = { schemaVersion: 1, categoryId: '1000008509', status: 'invalid', dimensions: [
    { sourceName: '尺码', platformName: '尺码大小', platformId: '4704', required: true, allowCustom: false,
      values: [{ name: '自定义尺码', status: 'invalid', optionId: null }] },
  ] }
  await page.route('**/api/v1/listing-readiness/query', (route) => route.fulfill({ json: { reports: [
    { ...common, shopId: '101', shopName: '测试店一', status: 'ready', issues: [], skuCheck: {
      ...skuCheck, status: 'verified', dimensions: [{ ...skuCheck.dimensions[0],
        values: [{ name: '均码', status: 'standard', optionId: '38314' }] }],
    } },
    { ...common, shopId: '102', shopName: '测试店二', status: 'blocked', skuCheck, issues: [
      { kind: 'compatibility', code: 'sku_platform_rule', message: '尺码值不在平台选项中', tab: 'sku' },
    ] },
  ] } }))
  await page.goto('/#/products')
  const row = page.locator('.n-data-table-tbody tr').filter({ hasText: firstId })
  await row.getByRole('button', { name: `${firstId} 聚水潭预检未通过` }).click()
  const dialog = page.getByRole('dialog')
  const skuRules = page.getByTestId('listing-sku-rules')
  await expect(skuRules.locator('summary')).toContainText('测试店二')
  await skuRules.locator('summary').click()
  await expect(skuRules).toContainText('自定义尺码')
  await expect(skuRules).toContainText('不可自定义')
  await dialog.getByText('上架反馈 1 项').click()
  await dialog.getByRole('button', { name: '定位问题', exact: true }).click()
  await expect(dialog.getByRole('tab', { name: '规格与 SKU' })).toHaveAttribute('aria-selected', 'true')
})

test('聚水潭预检记录读取失败时不显示为未预检', async ({ page }) => {
  await fixtures(page)
  await page.route('**/api/v1/listing-readiness/query', (route) => route.fulfill({ status: 503, json: { detail: '暂不可用' } }))
  await page.goto('/#/products')
  const row = page.locator('.n-data-table-tbody tr').filter({ hasText: firstId })
  await expect(row.getByRole('button', { name: `${firstId} 聚水潭状态读取失败` })).toBeVisible()
})

test('采集商品优先显示来源 ID，聚水潭来源可筛选和打开', async ({ page }) => {
  await fixtures(page)
  const internalId = 'manual:12345678901234567890', sourceId = '3811680774151864442'
  const item = { ...product(internalId, 'jushuitan'), source_product_id: sourceId,
    title: '聚水潭来源测试商品', title_status: '采集完成', category_path: '' }
  let selectedPlatform = ''
  await page.route('**/api/v1/products?*', (route) => {
    selectedPlatform = new URL(route.request().url()).searchParams.get('platform') || ''
    return route.fulfill({ json: { items: [item], total: 1, totalIncluded: true, limit: 20, offset: 0 } })
  })
  await page.route(`**/api/v1/products/${internalId}`, (route) => route.fulfill({ json: {
    product: item, skus: [], images: [], sourceCategoryId: null,
  } }))
  await page.goto('/#/products')
  const row = page.locator('.n-data-table-tr').filter({ hasText: '聚水潭来源测试商品' })
  await expect(row).toContainText(sourceId)
  await expect(row).toContainText('聚水潭')
  await expect(row).not.toContainText(internalId)
  await page.getByRole('button', { name: '筛选', exact: true }).click()
  await page.getByLabel('来源平台').click()
  await page.locator('.n-base-select-option:visible').filter({ hasText: '聚水潭' }).click()
  await expect.poll(() => selectedPlatform).toBe('jushuitan')
  await row.getByRole('button', { name: '编辑', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog).toContainText(sourceId)
  await expect(dialog).toContainText('聚水潭')
  await expect(dialog).not.toContainText('手动创建')
})

test('筛选在按钮右侧同排展开，小窗口改用右侧抽屉，列表不下移且筛选条件保留', async ({ page }) => {
  const { listRequests } = await fixtures(page)
  await page.setViewportSize({ width: 1920, height: 900 })
  await page.goto('/#/products')
  const toggle = page.getByRole('button', { name: '筛选', exact: true })
  const panel = page.getByRole('region', { name: '筛选条件' })
  const table = page.getByRole('columnheader', { name: '商品信息' })
  await expect(table).toBeVisible()
  const initialTop = await table.evaluate(node => node.getBoundingClientRect().top)
  await toggle.click()
  for (const width of [1920, 1440, 1366]) {
    await page.setViewportSize({ width, height: 900 })
    const button = (await toggle.boundingBox())!
    const fields = (await panel.boundingBox())!
    const refresh = (await page.getByRole('button', { name: '刷新', exact: true }).boundingBox())!
    expect(fields.x).toBeGreaterThanOrEqual(button.x + button.width)
    expect(fields.x + fields.width).toBeLessThanOrEqual(refresh.x)
    expect(fields.y).toBeCloseTo(button.y, 0)
    expect(fields.height).toBeLessThanOrEqual(button.height)
    expect(await table.evaluate(node => node.getBoundingClientRect().top)).toBe(initialTop)
  }
  await panel.getByLabel('来源平台').click()
  await page.locator('.n-base-select-option:visible').filter({ hasText: '拼多多' }).click()
  await expect.poll(() => listRequests.at(-1)?.searchParams.get('platform')).toBe('pinduoduo')
  const enterTime = async (placeholder: string, value: string) => {
    const input = panel.getByPlaceholder(placeholder)
    await input.click()
    await input.fill(value)
    await input.press('Enter')
    await input.press('Tab')
  }
  await enterTime('采集开始时间', '2026-12-08 10:20:30')
  await page.setViewportSize({ width: 900, height: 620 })
  const drawer = page.locator('.n-drawer')
  await expect(drawer).toBeVisible()
  await expect(drawer).toContainText('拼多多')
  await expect(drawer.getByPlaceholder('采集开始时间')).toHaveValue('2026-12-08 10:20:30')
  await enterTime('采集结束时间', '2026-12-07 12:05:30')
  await drawer.getByRole('button', { name: '应用筛选' }).click()
  await expect(page.getByText('采集开始时间不能晚于结束时间')).toBeVisible()
  await enterTime('采集结束时间', '2026-12-31 12:05:30')
  await drawer.getByRole('button', { name: '应用筛选' }).click()
  await expect(drawer).toBeHidden()
  await expect.poll(() => listRequests.at(-1)?.searchParams.get('capturedToTime')).toBe('2026-12-31T12:05:30')
  expect(listRequests.at(-1)?.searchParams.get('capturedFromTime')).toBe('2026-12-08T10:20:30')
  await expect(toggle).toHaveAttribute('aria-expanded', 'false')
  await toggle.click()
  await panel.getByRole('button', { name: '重置' }).click()
  await expect.poll(() => listRequests.at(-1)?.searchParams.get('platform') || '').toBe('')
  await page.setViewportSize({ width: 1440, height: 900 })
  await expect(page.locator('.library-toolbar')).toContainText('全部平台')
  await toggle.click()
  await expect(panel).toBeHidden()
})

test('聚水潭来源类目与抖店目标类目分开显示和保存', async ({ page }) => {
  await fixtures(page)
  const id = 'manual:12345678901234567890'
  const item = { ...product(id, 'jushuitan'), source_product_id: '3811680774151864442',
    title: '聚水潭砧板', category_path: '砧板/菜板' }
  const shop = '00000000-0000-4000-8000-000000000111'
  let target: Array<{ id: string; name: string }> = []
  let version = 'a'.repeat(64)
  const schemaIds: string[] = []
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, productEdit: true, categoryLookup: true, autoPrecheck: false,
  } }))
  await page.route('**/api/v1/products?*', (route) => route.fulfill({ json: {
    items: [{ ...item, target_category_path: target.map((part) => part.name).join(' → ') }],
    total: 1, totalIncluded: true, limit: 20, offset: 0,
  } }))
  await page.route('**/api/v1/products/**', (route) => {
    const path = decodeURIComponent(new URL(route.request().url()).pathname)
    if (path === `/api/v1/products/${id}/edit`) return route.fulfill({ json: {
      version, specImageGroup: '', specImages: [], specGroups: [], skus: [],
    } })
    if (path !== `/api/v1/products/${id}`) return route.fallback()
    if (route.request().method() === 'PATCH') {
      target = route.request().postDataJSON().category
      version = 'b'.repeat(64)
      return route.fulfill({ json: { version } })
    }
    return route.fulfill({ json: { product: item, sourceCategoryId: '50003449',
      targetCategory: target, targetAttributes: [], sourceAttributes: [], skus: [], images: [] } })
  })
  await page.route('**/api/v1/category-lookup/tree', (route) => {
    const body = route.request().postDataJSON() as { parentId: string }
    const option = body.parentId === '0' ? { id: '1000005069', name: '居家日用', isLeaf: false, enabled: true }
      : { id: '1000005072', name: '收纳整理工具', isLeaf: true, enabled: true }
    return route.fulfill({ json: { shopId: shop, parentId: body.parentId, items: [option], fromCache: true } })
  })
  await page.route('**/api/v1/category-lookup/schema**', (route) => {
    const body = route.request().postDataJSON() as { categoryId: string }
    schemaIds.push(body.categoryId)
    return route.fulfill({ json: { shopId: shop, categoryId: body.categoryId, attributes: [] } })
  })
  await page.goto('/#/products')
  const row = page.locator('.n-data-table-tbody tr').filter({ hasText: '聚水潭砧板' })
  await expect(row).toContainText('类目待确认')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  let dialog = page.getByRole('dialog')
  await expect(dialog.getByText('来源类目：砧板/菜板')).toBeVisible()
  await expect(dialog.getByRole('textbox', { name: '抖店类目' })).toHaveValue('')
  expect(schemaIds).not.toContain('50003449')
  await dialog.getByRole('textbox', { name: '抖店类目' }).click()
  await page.getByRole('button', { name: '居家日用', exact: true }).click()
  await page.getByRole('button', { name: '收纳整理工具', exact: true }).click()
  await page.getByRole('dialog', { name: '选择抖店类目' }).getByRole('button', { name: '确认' }).click()
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => target.map((part) => part.id)).toEqual(['1000005069', '1000005072'])
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()
  await expect(row).toContainText('居家日用 → 收纳整理工具')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  dialog = page.getByRole('dialog')
  await expect(dialog.getByText('来源类目：砧板/菜板')).toBeVisible()
  await expect(dialog.getByRole('textbox', { name: '抖店类目' })).toHaveValue('居家日用 → 收纳整理工具')
  expect(schemaIds).not.toContain('50003449')
})

test('已确认的聚水潭和拼多多商品在列表显示抖店目标类目', async ({ page }) => {
  await fixtures(page)
  const items = [
    { ...product('manual:10000000000000001', 'jushuitan'), title: '聚水潭弹跳芯',
      category_path: '', target_category_path: '家装建材 → 卫浴配件 → 弹跳芯' },
    { ...product('pdd:10000000000000002', 'pinduoduo'), title: '拼多多已确认',
      category_path: '来源类目', target_category_path: '居家日用 → 收纳整理工具' },
    { ...product('manual:10000000000000003', 'jushuitan'), title: '聚水潭未确认',
      category_path: '来源类目', target_category_path: '' },
  ]
  await page.route('**/api/v1/products?*', (route) => route.fulfill({ json: {
    items, total: items.length, totalIncluded: true, limit: 20, offset: 0,
  } }))
  await page.goto('/#/products')
  const row = (title: string) => page.locator('.n-data-table-tbody tr').filter({ hasText: title })
  await expect(row('聚水潭弹跳芯')).toContainText('家装建材 → 卫浴配件 → 弹跳芯')
  await expect(row('拼多多已确认')).toContainText('居家日用 → 收纳整理工具')
  await expect(row('聚水潭未确认')).toContainText('类目待确认')
  await expect(row('聚水潭未确认')).not.toContainText('来源类目')
})

test('后台刷新显示新采集商品，不遮罩表格或丢失编辑草稿', async ({ page }) => {
  await page.clock.install()
  await fixtures(page)
  let listCalls = 0
  let release!: () => void
  const gate = new Promise<void>((resolve) => { release = resolve })
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, productEdit: true, autoPrecheck: false, categoryLookup: false,
  } }))
  await page.route('**/api/v1/products?*', async (route) => {
    listCalls++
    if (listCalls > 1) await gate
    const items = listCalls > 1 ? [{ ...product('9999999999999999999'), title: '后台新采集商品' }, product(firstId)] : [product(firstId)]
    return route.fulfill({ json: { items, total: items.length, totalIncluded: true, limit: 20, offset: 0 } })
  })
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version: 'a'.repeat(64), specImageGroup: '规格', specImages: [{ id: '11', name: '默认', url: '' }],
    specGroups: [{ index: 0, name: '规格', movable: false, values: [{ id: '11', name: '默认', url: '' }] }],
    skus: [{ skuId: 'sku-1', specIds: ['11'], price: '19.99', stock: 9, enabled: true, merchantCode: '' }],
  } }))
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('textbox', { name: '商品标题' }).fill('未保存的草稿')
  await page.clock.fastForward(30_000)
  await expect.poll(() => listCalls).toBe(2)
  expect(await page.locator('.data-table').evaluate((element) => element.hasAttribute('inert'))).toBe(false)
  await expect(dialog.getByRole('textbox', { name: '商品标题' })).toHaveValue('未保存的草稿')
  release()
  await expect(page.locator('.product-info-cell__title').filter({ hasText: '后台新采集商品' })).toBeVisible()
  await expect(dialog.getByRole('textbox', { name: '商品标题' })).toHaveValue('未保存的草稿')
})

test('顶部切视图，左栏选分类，切换清除选择且待人工按分类查询', async ({ page }) => {
  const { listRequests } = await fixtures(page)
  const groupId = '00000000-0000-4000-8000-000000000001'
  await page.route('**/api/v1/capabilities', route => route.fulfill({ json: { groupWrites: true, workflowReview: true } }))
  await page.route('**/api/v1/ai-workflow/review-counts', route => route.fulfill({ json: {
    ungrouped: 58, review: 1, byGroup: { [groupId]: 1 },
  } }))
  await page.goto('/#/products')
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  await expect(button('全部商品')).toContainText('60')
  await button('未分组').click()
  await expect.poll(() => listRequests.at(-1)?.searchParams.get('groupId')).toBe('ungrouped')
  await page.locator('.n-data-table-tbody tr').first().locator('.n-checkbox').click()
  await expect(page.getByText('已选 1 项')).toBeVisible()
  await button('待人工').click()
  await expect(page.getByText('已选 1 项')).toHaveCount(0)
  await expect(button('正价品')).toContainText('1')
  await button('正价品').click()
  await expect.poll(() => listRequests.at(-1)?.searchParams.get('groupId')).toBe(groupId)
  expect(listRequests.at(-1)?.searchParams.get('workflow')).toBe('review')
  await button('全部商品').click()
  await expect.poll(() => listRequests.at(-1)?.searchParams.has('workflow')).toBe(false)
  await expect(button('全部分组')).toHaveAttribute('aria-pressed', 'true')
})

test('同一商品两项待人工只显示一行，意见仅交回所选原任务，不移动商品', async ({ page }) => {
  await fixtures(page)
  const answers: unknown[] = []
  const groupId = '00000000-0000-4000-8000-000000000001'
  const tasks = [
    { label: '补属性', taskId: 'aa000000-0000-4000-8000-000000000001', sequence: 2, state: 'review', reason: '请确认材质' },
    { label: '改图', taskId: 'bb000000-0000-4000-8000-000000000002', sequence: 5, state: 'review', reason: '请确认主图' },
  ]
  await page.route('**/api/v1/capabilities', route => route.fulfill({ json: {
    productEdit: true, aiWorkflow: true, workflowReview: true, reviewWrite: true, groupWrites: false,
  } }))
  await page.route('**/api/v1/ai-workflow/review-counts', route => route.fulfill({ json: {
    ungrouped: 0, review: 1, byGroup: { [groupId]: 1 },
  } }))
  await page.route('**/api/v1/products?*', route => route.fulfill({ json: {
    items: [{ ...product(firstId), group_name: '正价品', group_id: groupId }], total: 1, totalIncluded: true,
  } }))
  await page.route('**/api/v1/ai-workflow/query', route => route.fulfill({ json: { items: [{
    productId: firstId, stageGroupName: '正价品', ledgerTasks: tasks, status: 'review', history: [],
  }] } }))
  await page.route('**/api/v1/ai-workflow/resume', route => {
    answers.push(route.request().postDataJSON())
    tasks[1].state = 'retry'
    return route.fulfill({ json: { productId: firstId, ledgerTasks: tasks } })
  })
  page.on('request', request => { if (request.url().endsWith('/products/group')) answers.push('unexpected move') })
  await page.setViewportSize({ width: 1366, height: 768 })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '待人工', exact: true }).click()
  await expect(page.locator('.n-data-table-tbody tr')).toHaveCount(1)
  await expect(page.getByText(/请确认主图/).first()).toBeVisible()
  const reason = page.locator('.product-library-ai-status > span')
  await expect.poll(() => reason.evaluate(el => Math.round(el.clientHeight / parseFloat(getComputedStyle(el).lineHeight)))).toBe(2)
  await page.getByRole('button', { name: '处理', exact: true }).click()
  const dialog = page.getByRole('dialog')
  const confirm = dialog.getByRole('button', { name: '交回原任务' })
  await expect(confirm).toBeDisabled()
  await dialog.locator('[aria-label="要处理的任务"]').click()
  await page.locator('.n-base-select-option:visible').filter({ hasText: '改图' }).click()
  await dialog.getByRole('textbox', { name: '处理意见' }).fill('采用第二张图')
  await confirm.click()
  await expect(dialog).toHaveCount(0)
  await expect(page.getByText('补属性 · 请确认材质', { exact: true }).first()).toBeVisible()
  expect(answers).toEqual([{ productId: firstId, taskId: tasks[1].taskId, sequence: 5, answer: '采用第二张图' }])
})

test('AI 状态读取失败可重试，排除分组仍可查看历史', async ({ page }) => {
  await fixtures(page)
  let queryCount = 0
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, aiWorkflow: true, aiWorkflowManage: true, productEdit: true,
    permissions: ['product.read', 'product.update', 'group.assign'],
  } }))
  await page.route('**/api/v1/products?*', (route) => route.fulfill({ json: {
    items: [{ ...product(firstId), group_name: '待上架' }], total: 1, totalIncluded: true, limit: 20, offset: 0,
  } }))
  await page.route('**/api/v1/ai-workflow/query', (route) => {
    queryCount++
    if (queryCount === 1) return route.fulfill({ status: 503, json: { detail: '暂时无法读取' } })
    return route.fulfill({ json: { items: [{ productId: firstId, stageGroupId: null, stageGroupName: '待上架',
      status: 'excluded', participation: 'excluded', failureCount: 0, failureReason: '', lastFailureAt: null,
      manualGroupId: null, routingError: null, updatedAt: '2026-11-23T01:00:00Z', maxFailures: 3,
      history: [{ type: 'failed', groupId: null, groupName: '待改图', reason: '图片处理失败', at: '2026-11-23T01:00:00Z' }] }] } })
  })
  await page.goto('/#/products')
  const row = page.locator('.n-data-table-tbody tr').filter({ hasText: firstId })
  await row.getByRole('button', { name: `${firstId} AI 状态读取失败，重试` }).click()
  await row.getByRole('button', { name: `${firstId} AI 不参与` }).click()
  const detail = page.getByRole('dialog').filter({ hasText: 'AI 处理记录' })
  await expect(detail).toContainText('处理进度 不参与')
  await expect(detail).toContainText('待改图 · 失败：图片处理失败')
})

test('商品列表显示真实来源店铺并区分 AI 无记录，常用宽屏无需横滚', async ({ page }) => {
  await fixtures(page)
  const groupName = '摩托车/电动车/自行车用品'
  const groups = Array.from({ length: 26 }, (_, i) => ({
    groupId: String(i), name: i === 0 ? groupName : `分类 ${i}`, productCount: 123,
  }))
  await page.route('**/api/v1/product-groups', route => route.fulfill({ json: { groups } }))
  const secondId = String(BigInt(firstId) + 1n)
  const baseState = { stageGroupId: null, stageGroupName: '百货【已优化】', status: 'pending',
    participation: 'active', failureCount: 0, failureReason: '', lastFailureAt: null, manualGroupId: null,
    routingError: null, updatedAt: '2026-11-23T01:00:00Z', history: [] }
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, aiWorkflow: true, autoPrecheck: true, productEdit: true,
    permissions: ['product.read', 'product.update', 'group.assign'],
  } }))
  await page.route('**/api/v1/products?*', (route) => route.fulfill({ json: {
    items: [{ ...product(firstId, 'jushuitan'), shop_name: '', group_name: '百货【已优化】' },
      { ...product(secondId), shop_name: '测试店铺', group_name: '百货【已优化】' }],
    total: 2, totalIncluded: true, limit: 20, offset: 0,
  } }))
  await page.route('**/api/v1/ai-workflow/query', (route) => route.fulfill({ json: { items: [
    { ...baseState, productId: firstId, hasStageRecord: false },
    { ...baseState, productId: secondId, hasStageRecord: true },
  ] } }))
  await page.route('**/api/v1/prechecks/query', (route) => route.fulfill({ json: { items: [
    { productId: firstId, revision: 1, state: 'done', result: { productId: firstId, title: '测试',
      status: 'ready', issues: [] }, error: null, updatedAt: '2026-11-23T01:00:00Z' },
  ] } }))
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/#/products')
  const first = page.locator('.n-data-table-tbody tr').filter({ hasText: firstId })
  const second = page.locator('.n-data-table-tbody tr').filter({ hasText: secondId })
  await expect(page.getByRole('columnheader', { name: '来源 / 采集时间' })).toBeVisible()
  await expect(first.getByText('未采集', { exact: true })).toBeVisible()
  await expect(second.getByText('测试店铺', { exact: true })).toBeVisible()
  await expect(first.getByRole('button', { name: `${firstId} 预检通过` })).toBeVisible()
  await expect(first.getByRole('button', { name: `${firstId} AI 暂无记录` })).toBeVisible()
  await expect(second.getByRole('button', { name: `${secondId} AI 待处理` })).toBeVisible()
  const columnWidth = (name: string) => page.getByRole('columnheader', { name, exact: true })
    .evaluate(cell => cell.getBoundingClientRect().width)
  const group = page.getByRole('button', { name: groupName, exact: true })
  await expect(group.locator('small')).toHaveText('123')
  for (const width of [1366, 1440, 1600, 1920, 2560]) {
    await page.setViewportSize({ width, height: 900 })
    const scroll = page.locator('.data-table .n-scrollbar-container').first()
    await expect.poll(() => scroll.evaluate((element) => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1)
    await expect.poll(() => columnWidth('商品信息')).toBeLessThanOrEqual(400)
    expect(await first.locator('.product-info-cell__id-text').evaluate(id => id.scrollWidth - id.clientWidth)).toBeLessThanOrEqual(1)
    const railWidth = await page.locator('.library-rail').evaluate(nav => nav.clientWidth)
    expect(railWidth).toBeGreaterThanOrEqual(width >= 1920 ? 260 : 210)
    expect(await group.getByText(groupName).evaluate(label =>
      label.scrollWidth <= label.clientWidth + 1 && label.scrollHeight <= label.clientHeight + 1
      && label.getBoundingClientRect().right <= label.nextElementSibling!.getBoundingClientRect().left)).toBe(true)
    expect(await columnWidth('来源 / 采集时间')).toBeGreaterThanOrEqual(178)
    expect(await columnWidth('预检结果')).toBeLessThanOrEqual(161)
    expect(await columnWidth('AI 进度')).toBeLessThanOrEqual(153)
    if (width >= 1920) expect(await columnWidth('分组 / 类目')).toBeGreaterThan(200)
  }
  await first.getByRole('button', { name: `${firstId} AI 暂无记录` }).click()
  await expect(page.getByRole('dialog').filter({ hasText: 'AI 处理记录' })).toContainText('商品可能以前已由人工或其他系统处理')
})

for (const platform of ['douyin', 'pinduoduo']) {
  test(`${platform} 图片链接和本地替换保存后读回，规格关联保持不变`, async ({ page }) => {
    await fixtures(page)
    await page.addInitScript(() => { window.prompt = () => { throw new Error('desktop does not support prompt') } })
    const urls = {
      main: 'https://example.test/main.jpg', detail: 'https://example.test/detail.jpg',
      black: 'https://example.test/black.jpg', white: 'https://example.test/white.jpg',
      newMain: 'https://example.test/main-new.jpg', newDetail: 'https://example.test/detail-new.jpg',
      newBlack: 'https://example.test/black-new.jpg',
    }
    let main = urls.main, detail = urls.detail, black = urls.black, version = 'a'.repeat(64)
    let saved: ProductPatch | undefined
    await page.route('https://example.test/**', (route) => route.fulfill({ status: 200, contentType: 'image/svg+xml',
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>' }))
    await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
      groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: false,
    } }))
    await page.route('**/api/v1/product-images', (route) => route.fulfill({ status: 201, json: { url: urls.newDetail } }))
    await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
      version, specImageGroup: '颜色', specImagesEditable: true,
      specImages: [{ id: '11', name: '黑色', url: black }, { id: '12', name: '白色', url: urls.white }],
      specGroups: [{ index: 0, name: '颜色', movable: false, values: [
        { id: '11', name: '黑色', url: black }, { id: '12', name: '白色', url: urls.white }] }],
      skus: [{ skuId: 'sku-1', specIds: ['11'], price: '19.99', stock: 9, enabled: true, merchantCode: '' },
        { skuId: 'sku-2', specIds: ['12'], price: '20.99', stock: 8, enabled: true, merchantCode: '' }],
    } }))
    await page.route(`**/api/v1/products/${firstId}`, (route) => {
      if (route.request().method() === 'PATCH') {
        saved = route.request().postDataJSON() as ProductPatch
        main = saved.mainImages?.[0] ?? main; detail = saved.detailImages?.[0] ?? detail
        black = saved.specImages?.find((item) => item.specId === '11')?.url ?? black
        version = 'b'.repeat(64)
        return route.fulfill({ json: { version } })
      }
      return route.fulfill({ json: { product: product(firstId, platform), sourceCategoryId: null,
        skus: [{ sku_id: 'sku-1', sku_name: '颜色: 黑色', current_price: '19.99', image_rel_path: '', sort_order: 0 },
          { sku_id: 'sku-2', sku_name: '颜色: 白色', current_price: '20.99', image_rel_path: '', sort_order: 1 }],
        images: [{ image_type: 'main', sort_order: 0, rel_path: '', source_url: main },
          { image_type: 'detail', sort_order: 0, rel_path: '', source_url: detail },
          { image_type: 'sku', sort_order: 0, rel_path: '', source_url: black },
          { image_type: 'sku', sort_order: 1, rel_path: '', source_url: urls.white }] } })
    })
    await page.goto('/#/products')
    await page.getByRole('button', { name: '编辑', exact: true }).first().click()
    const editor = page.getByRole('dialog').first()
    await editor.getByRole('tab', { name: '图文信息' }).click()
    const sections = editor.locator('.product-preview__image-section')
    await sections.nth(0).getByRole('button', { name: '更换链接' }).click()
    await page.keyboard.press('Escape')
    await expect(editor).toBeVisible()
    await expect(page.getByRole('textbox', { name: '图片链接', exact: true })).toHaveCount(0)
    await sections.nth(0).getByRole('button', { name: '更换链接' }).click()
    await confirmImageLink(page, urls.newMain)
    const chooser = page.waitForEvent('filechooser')
    await sections.nth(1).getByRole('button', { name: '本地替换' }).click()
    await (await chooser).setFiles({ name: 'detail.png', mimeType: 'image/png', buffer: Buffer.from('image') })
    await expect(sections.nth(1).locator('img')).toHaveAttribute('src', urls.newDetail)
    await sections.nth(2).getByRole('button', { name: '更换链接' }).first().click()
    await confirmImageLink(page, urls.newBlack)
    await editor.getByRole('button', { name: '保存', exact: true }).click()
    await expect.poll(() => saved).toMatchObject({ mainImages: [urls.newMain], detailImages: [urls.newDetail],
      specImages: [{ specId: '11', url: urls.newBlack }] })
    await expect(page.getByText('商品已保存', { exact: true })).toBeVisible()
    await editor.getByRole('button', { name: '关闭', exact: true }).click()
    await page.getByRole('button', { name: '编辑', exact: true }).first().click()
    await editor.getByRole('tab', { name: '图文信息' }).click()
    await expect(sections.nth(0).locator('img')).toHaveAttribute('src', urls.newMain)
    await expect(sections.nth(1).locator('img')).toHaveAttribute('src', urls.newDetail)
    await expect(sections.nth(2).locator('img').nth(0)).toHaveAttribute('src', urls.newBlack)
    await expect(sections.nth(2).locator('img').nth(1)).toHaveAttribute('src', urls.white)
  })
}

test('规格和 SKU 无法可靠对应时不允许更换规格图', async ({ page }) => {
  await fixtures(page)
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: false,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version: 'a'.repeat(64), specImageGroup: '颜色', specImagesEditable: false,
    specImages: [{ id: '11', name: '黑色', url: 'https://example.test/black.jpg' }],
    specGroups: [{ index: 0, name: '颜色', movable: false,
      values: [{ id: '11', name: '黑色', url: 'https://example.test/black.jpg' }] }], skus: [],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => route.fulfill({ json: {
    product: product(firstId, 'pinduoduo'), skus: [], images: [],
  } }))
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const editor = page.getByRole('dialog').first()
  await editor.getByRole('tab', { name: '图文信息' }).click()
  const spec = editor.locator('.product-preview__image-section').nth(2)
  await expect(spec.getByText('该商品的规格图暂不支持更换')).toBeVisible()
  await expect(spec.getByRole('button', { name: '更换链接' })).toHaveCount(0)
  await editor.getByRole('tab', { name: '规格与 SKU' }).click()
  const toggle = editor.getByRole('switch', { name: '颜色规格图开关' })
  await expect(toggle).toHaveClass(/n-switch--disabled/)
  await toggle.click({ force: true })
  await expect(toggle).toHaveAttribute('aria-checked', 'true')
  await expect(editor.getByRole('button', { name: '更换黑色规格图片' })).toBeDisabled()
})

test('中控布局、内部滚动、详情、复制和分页总数复用', async ({ page }, testInfo) => {
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(error.message))
  const { listRequests } = await fixtures(page)
  await page.goto('/#/products')
  await expect(page.locator('.pagination-bar')).toContainText('共 60 条')
  await expect(page.getByRole('columnheader', { name: 'SKU', exact: true })).toHaveCount(0)
  await expect(page.locator('.n-data-table-tbody tr').first().getByText('19.99–29.99')).toBeVisible()
  const metrics = await page.evaluate(() => {
    const sidebar = document.querySelector('.library-rail')!.getBoundingClientRect()
    const brand = document.querySelector('.library-top strong')!.getBoundingClientRect()
    const topbar = document.querySelector('.library-top')!.getBoundingClientRect()
    const outer = document.querySelector('.library-content')!
    return { sidebar: sidebar.width, brand: brand.width, topbar: topbar.height, outerHeight: outer.clientHeight,
      outerScroll: outer.scrollHeight, scrollWidth: document.documentElement.scrollWidth, width: innerWidth }
  })
  expect(metrics.sidebar).toBeGreaterThanOrEqual(216)
  expect(metrics.sidebar).toBe(metrics.brand)
  expect(metrics.topbar).toBe(52)
  expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.width)
  expect(metrics.outerScroll).toBeLessThanOrEqual(metrics.outerHeight + 1)
  await page.evaluate(() => { Object.defineProperty(navigator, 'clipboard', { configurable: true,
    value: { writeText: async (text: string) => { (window as unknown as { copiedId: string }).copiedId = text } } }) })
  await page.getByRole('button', { name: '复制商品ID', exact: true }).first().click()
  await expect(page.getByText('商品ID已复制')).toBeVisible()
  expect(await page.evaluate(() => (window as unknown as { copiedId: string }).copiedId)).toBe(firstId)
  await expect(page.locator('.n-checkbox--checked')).toHaveCount(0)
  await expect(page.getByRole('button', { name: '关闭', exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  await expect(page.getByText('编辑商品', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '更多', exact: true }).click()
  await page.getByText('复制标题', { exact: true }).click()
  expect(await page.evaluate(() => (window as unknown as { copiedId: string }).copiedId)).toBe('厨房收纳盒 · 隔离测试商品')
  await page.getByRole('tab', { name: '规格与 SKU', exact: true }).click()
  await expect(page.getByText('白色', { exact: true }).first()).toBeVisible()
  await expect(page.locator('.app-dialog')).toHaveCSS('opacity', '1')
  await page.screenshot({ path: testInfo.outputPath('product-detail-1440.png'), fullPage: true, animations: 'disabled' })
  await page.getByRole('button', { name: '关闭', exact: true }).last().click()
  await page.locator('.n-pagination-item--button').last().click()
  await expect.poll(() => listRequests.some((url) => url.searchParams.get('offset') === '20' && url.searchParams.get('includeTotal') === 'false')).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('product-library-1440.png'), fullPage: true })
  expect(errors).toEqual([])
})

test('900×560 保持底部分页可见，四套主题复用原 Token', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 900, height: 560 })
  await fixtures(page); await page.goto('/#/products')
  await expect(page.locator('.pagination-bar')).toContainText('共 60 条')
  const pager = await page.locator('.pagination-bar').boundingBox()
  expect(pager!.y + pager!.height).toBeLessThanOrEqual(560)
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(900)
  for (const preset of ['graphite', 'forest', 'coral', 'midnight']) {
    await page.evaluate((preset) => localStorage.setItem('control-center.theme-mode', preset), preset)
    await page.reload(); await expect(page.locator('html')).toHaveAttribute('data-theme-preset', preset)
    await expect(page.locator('.pagination-bar')).toContainText('共 60 条')
    await page.screenshot({ path: testInfo.outputPath(`product-library-${preset}-900.png`), fullPage: true })
  }
})

test('分组新增和重命名使用真实交互，生产数据不参与测试', async ({ page }) => {
  await fixtures(page); await page.goto('/#/products')
  await page.getByRole('button', { name: '分组管理', exact: true }).click()
  await page.getByRole('textbox', { name: '分组名称', exact: true }).fill('测试分组')
  await page.getByRole('button', { name: '新增', exact: true }).click()
  await expect(page.getByText('分组已创建', { exact: true })).toBeVisible()
  const row = page.locator('tr').filter({ hasText: '测试分组' })
  await row.getByRole('button', { name: '重命名', exact: true }).click()
  await page.getByRole('textbox', { name: '分组名称', exact: true }).fill('更新分组')
  await page.getByRole('button', { name: '保存', exact: true }).click()
  await expect(page.locator('tr').filter({ hasText: '更新分组' })).toHaveCount(1)
})

test('确认删除分组会发送请求，取消不会删除', async ({ page }) => {
  const { deletedGroups } = await fixtures(page)
  await page.goto('/#/products')
  await page.getByRole('button', { name: '分组管理', exact: true }).click()
  const row = page.locator('tr').filter({ hasText: '正价品' })
  await row.getByRole('button', { name: '删除', exact: true }).click()
  const confirm = page.getByRole('dialog').filter({ hasText: '删除分组' })
  await expect(confirm).toContainText('其中商品将保留并变为未分组')
  await confirm.getByRole('button', { name: '取消', exact: true }).click()
  await expect(confirm).not.toBeVisible()
  await expect(row).toHaveCount(1)
  expect(deletedGroups).toEqual([])
  await row.getByRole('button', { name: '删除', exact: true }).click()
  await confirm.getByRole('button', { name: '删除', exact: true }).click()
  await expect(confirm).not.toBeVisible()
  await expect(row).toHaveCount(0)
  expect(deletedGroups).toEqual(['00000000-0000-4000-8000-000000000001'])
})

test('删除分组失败时保留确认框并允许重试', async ({ page }) => {
  const { deletedGroups } = await fixtures(page)
  let shouldFail = true
  await page.route('**/api/v1/product-groups/*', async (route) => {
    if (route.request().method() === 'DELETE' && shouldFail) {
      shouldFail = false
      return route.fulfill({ status: 500, json: { detail: '暂时无法删除' } })
    }
    return route.fallback()
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '分组管理', exact: true }).click()
  const row = page.locator('tr').filter({ hasText: '正价品' })
  await row.getByRole('button', { name: '删除', exact: true }).click()
  const confirm = page.getByRole('dialog').filter({ hasText: '删除分组' })
  await confirm.getByRole('button', { name: '删除', exact: true }).click()
  await expect(page.locator('.n-message')).toBeVisible()
  await expect(confirm).toBeVisible()
  await expect(row).toHaveCount(1)
  expect(deletedGroups).toEqual([])
  await confirm.getByRole('button', { name: '删除', exact: true }).click()
  await expect(confirm).not.toBeVisible()
  await expect(row).toHaveCount(0)
  expect(deletedGroups).toEqual(['00000000-0000-4000-8000-000000000001'])
})

test('慢速翻页与切换详情保持外框，旧数据加载时不可操作', async ({ page }) => {
  await fixtures(page)
  let releasePage!: () => void
  let releaseDetail!: () => void
  const pageGate = new Promise<void>((resolve) => { releasePage = resolve })
  const detailGate = new Promise<void>((resolve) => { releaseDetail = resolve })
  const secondId = String(BigInt(firstId) + 1n)
  await page.route('**/api/v1/products**', async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/v1/products' && url.searchParams.get('offset') === '20') await pageGate
    if (url.pathname === `/api/v1/products/${secondId}`) await detailGate
    await route.fallback()
  })
  await page.goto('/#/products')
  await expect(page.locator('.pagination-bar')).toContainText('共 60 条')
  const table = page.locator('.data-table .n-data-table')
  await expect(table).toBeVisible()
  await table.evaluate((el) => el.setAttribute('data-stability-check', 'table'))
  await page.locator('.n-pagination-item--button').last().click()
  await expect(page.locator('.data-table')).toHaveAttribute('inert', '')
  await expect(page.locator('[data-stability-check="table"]')).toBeVisible()
  await expect(page.locator('.pagination-bar')).toHaveAttribute('inert', '')
  releasePage()
  await expect(page.locator('.data-table')).not.toHaveAttribute('inert')
  await expect(page.locator('[data-stability-check="table"]')).toBeVisible()
  await page.locator('.n-pagination-item--button').first().click()
  await expect(page.getByText('ID：' + firstId)).toBeVisible()
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  await expect(page.getByText('商品 ID ' + firstId)).toBeVisible()
  const modal = page.locator('.app-dialog')
  await modal.evaluate((el) => el.setAttribute('data-stability-check', 'modal'))
  await expect(page.getByRole('button', { name: '下一件', exact: true })).toBeEnabled()
  await page.getByRole('button', { name: '下一件', exact: true }).click()
  await expect(page.locator('[data-stability-check="modal"]')).toBeVisible()
  await expect(page.locator('.product-preview__content')).toHaveAttribute('inert', '')
  releaseDetail()
  await expect(page.getByText('商品 ID ' + secondId)).toBeVisible()
  await expect(page.locator('[data-stability-check="modal"]')).toBeVisible()
  await expect(page.getByRole('button', { name: '上一件', exact: true })).toBeEnabled()
})

test('商品范围在左，四个页签读取当前商品并支持连续查看', async ({ page }) => {
  await fixtures(page)
  const writes: string[] = []
  page.on('request', (request) => {
    if (request.url().includes('/api/v1/') && request.method() !== 'GET' &&
        !request.url().endsWith('/listing-readiness/query')) writes.push(request.method())
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  const navigator = dialog.locator('.product-preview__navigator')
  const content = dialog.locator('.product-preview__main')
  await expect(dialog.getByRole('textbox', { name: '商品标题' })).toHaveAttribute('readonly', '')
  await expect(dialog.getByRole('textbox', { name: '抖店类目' })).toBeDisabled()
  await expect(dialog.getByText('来源类目：家居/厨房/收纳')).toBeVisible()
  expect((await navigator.boundingBox())!.x).toBeLessThan((await content.boundingBox())!.x)
  for (const name of ['基本信息', '图文信息', '商品属性', '规格与 SKU']) {
    await expect(dialog.getByRole('tab', { name, exact: true })).toBeVisible()
  }
  await expect(dialog.getByRole('button', { name: '移动分组' })).toBeEnabled()
  await expect(dialog.getByRole('button', { name: '导出商品数据包' })).toBeEnabled()
  await dialog.getByRole('tab', { name: '图文信息', exact: true }).click()
  await expect(dialog.locator('.product-preview__image-section')).toHaveCount(3)
  await dialog.getByRole('tab', { name: '规格与 SKU', exact: true }).click()
  await expect(dialog.locator('.product-preview__sku')).toContainText('白色')
  const bodyMetrics = await dialog.locator('.product-preview__content').evaluate((node) => ({
    width: node.clientWidth, scrollWidth: node.scrollWidth,
  }))
  expect(bodyMetrics.scrollWidth).toBeLessThanOrEqual(bodyMetrics.width + 1)
  const actions = await dialog.getByRole('button', { name: '复制全部信息' }).boundingBox()
  const main = await content.boundingBox()
  expect(actions!.x + actions!.width).toBeLessThanOrEqual(main!.x + main!.width + 1)
  await dialog.getByRole('button', { name: '下一件', exact: true }).click()
  await expect(dialog.getByText('商品 ID ' + String(BigInt(firstId) + 1n))).toBeVisible()
  await expect(dialog.getByRole('tab', { name: '规格与 SKU' })).toHaveAttribute('aria-selected', 'true')
  await expect(dialog.getByRole('button', { name: '保存', exact: true })).toBeDisabled()
  expect(writes).toEqual([])
})

test('按来源规格显示布局，不补造缺失 SKU 或错误关联图片', async ({ page }, testInfo) => {
  await fixtures(page)
  await page.route(`**/api/v1/products/${firstId}`, async (route) => {
    const skus = [
      { sku_id: 's1', sku_name: '颜色（2）：黑色 / 款式：长款', current_price: '19.99', image_rel_path: '', sort_order: 0 },
      { sku_id: 's2', sku_name: '颜色（2）：黑色 / 款式：短款', current_price: '20.99', image_rel_path: '', sort_order: 1 },
      { sku_id: 's3', sku_name: '颜色（2）：白色 / 款式：长款', current_price: '21.99', image_rel_path: '', sort_order: 2 },
    ]
    const images = [
      { image_type: 'main', sort_order: 0, rel_path: '', source_url: image },
      { image_type: 'sku', sort_order: 0, rel_path: '', source_url: image },
      { image_type: 'sku', sort_order: 1, rel_path: '', source_url: image },
    ]
    await route.fulfill({ json: { product: product(firstId), skus, images } })
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await page.screenshot({ path: testInfo.outputPath('approved-layout-basic.png'), animations: 'disabled' })
  await dialog.getByRole('tab', { name: '图文信息' }).click()
  await expect(dialog.locator('.product-preview__image-section').nth(2).locator('img')).toHaveCount(2)
  await expect(dialog.getByRole('button', { name: '添加图片' }).first()).toBeDisabled()
  await page.screenshot({ path: testInfo.outputPath('approved-layout-images.png'), animations: 'disabled' })
  await dialog.getByRole('tab', { name: '规格与 SKU' }).click()
  await expect(dialog.getByText('销售规格', { exact: true })).toBeVisible()
  await expect(dialog.locator('.product-preview__axis')).toHaveCount(2)
  await expect(dialog.getByLabel('颜色规格值')).toHaveCount(2)
  await expect(dialog.getByLabel('款式规格值')).toHaveCount(2)
  await expect(dialog.locator('.n-data-table-tbody .n-data-table-tr')).toHaveCount(3)
  await expect(dialog.getByLabel('SKU 商家编码')).toHaveCount(3)
  await expect(dialog.getByLabel('SKU 商家编码').first()).toBeDisabled()
  await expect(dialog.getByRole('button', { name: '保存', exact: true })).toBeDisabled()
  await page.screenshot({ path: testInfo.outputPath('approved-layout-sku.png'), animations: 'disabled' })
})

test('窄窗口内商品范围、四个页签和底部关闭按钮可用', async ({ page }) => {
  await fixtures(page)
  await page.setViewportSize({ width: 900, height: 560 })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  for (const width of [900, 640]) {
    await page.setViewportSize({ width, height: 560 })
    await expect(dialog.getByRole('tab', { name: '图文信息' })).toBeVisible()
    await dialog.getByRole('tab', { name: '规格与 SKU' }).click()
    const close = await dialog.getByRole('button', { name: '关闭', exact: true }).boundingBox()
    expect(close!.y + close!.height).toBeLessThanOrEqual(560)
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
    const body = await dialog.locator('.product-preview__content').evaluate((node) => ({
      width: node.clientWidth, scrollWidth: node.scrollWidth,
    }))
    expect(body.scrollWidth).toBeLessThanOrEqual(body.width + 1)
  }
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()
})

test('详情内移动分组沿用原有写接口', async ({ page }) => {
  await fixtures(page)
  let body: { productIds: string[]; groupId: string | null } | undefined
  page.on('request', (request) => {
    if (new URL(request.url()).pathname === '/api/v1/products/group' && request.method() === 'PATCH') {
      body = request.postDataJSON()
    }
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  await page.getByRole('dialog').getByRole('button', { name: '移动分组' }).click()
  const form = page.getByRole('dialog').last()
  await expect(form.getByText('目标分组')).toBeVisible()
  await form.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => body).toEqual({ productIds: [firstId], groupId: null })
})

test('切换详情失败时保留弹窗并显示错误，不能操作旧商品', async ({ page }) => {
  await fixtures(page)
  const secondId = String(BigInt(firstId) + 1n)
  await page.route(`**/api/v1/products/${secondId}`, async (route) => {
    await route.fulfill({ status: 500, json: { message: '详情暂不可用' } })
  })
  await page.goto('/#/products')
  await expect(page.locator('.pagination-bar')).toContainText('共 60 条')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  await expect(page.getByText('商品 ID ' + firstId)).toBeVisible()
  const modal = page.locator('.app-dialog')
  await modal.evaluate((el) => el.setAttribute('data-stability-check', 'modal-error'))
  await page.getByRole('button', { name: '下一件', exact: true }).click()
  await expect(page.locator('[data-stability-check="modal-error"]')).toBeVisible()
  await expect(page.getByRole('dialog').getByRole('button', { name: '重新加载' })).toBeVisible()
  await expect(page.getByText('商品 ID ' + firstId)).toHaveCount(0)
})

test('40 张详情图片按需加载，失败可单图重试，商品范围缩略图随滚动加载', async ({ page }) => {
  await fixtures(page)
  const requested: string[] = []
  let firstImageAttempts = 0
  await page.route('https://product-image.invalid/**', async (route) => {
    const name = new URL(route.request().url()).pathname
    requested.push(name)
    if (name === '/main-0.svg' && firstImageAttempts++ === 0) return route.abort('failed')
    return route.fulfill({ status: 200, contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160"><rect width="160" height="160" fill="gray"/></svg>' })
  })
  await page.route(`**/api/v1/products/${firstId}`, async (route) => {
    const images = ([['main', 12], ['sku', 7], ['detail', 21]] as const).flatMap(([image_type, count]) =>
      Array.from({ length: count }, (_, sort_order) => ({ image_type, sort_order, rel_path: '', source_url: `https://product-image.invalid/${image_type}-${sort_order}.svg` })))
    const skus = Array.from({ length: 7 }, (_, sort_order) => ({ sku_id: `sku-${sort_order}`, sku_name: `测试SKU-${sort_order}`, current_price: '19.99', image_rel_path: '', sort_order }))
    return route.fulfill({ json: { product: product(firstId), skus, images } })
  })
  await page.goto('/#/products')
  await expect(page.locator('.pagination-bar')).toContainText('共 60 条')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  await page.getByRole('tab', { name: '图文信息', exact: true }).click()
  const gallery = page.locator('.product-preview__image-section')
  await expect(gallery.first().getByRole('button', { name: '重试', exact: true })).toBeVisible()
  await gallery.first().getByRole('button', { name: '重试', exact: true }).click()
  await expect.poll(() => firstImageAttempts).toBe(2)
  await expect(gallery.locator('img')).toHaveCount(40)
  expect(await gallery.locator('img').evaluateAll((imgs) => imgs.every((img) => img.getAttribute('loading') === 'lazy'))).toBe(true)
  await page.waitForTimeout(500)
  expect(requested.length).toBeLessThan(41)
  const sidebar = page.locator('.product-preview__navigator-list')
  await expect(sidebar.locator('.deferred-preview-thumbnail')).toHaveCount(20)
  await expect(sidebar.locator('.deferred-preview-thumbnail').first().locator('.product-image')).toHaveCount(1)
  await expect.poll(() => sidebar.locator('.deferred-preview-thumbnail .product-image').count()).toBeLessThan(20)
  const last = sidebar.locator('.deferred-preview-thumbnail').last()
  await last.scrollIntoViewIfNeeded()
  await expect(last.locator('.product-image')).toHaveCount(1)
  await gallery.nth(1).locator('img').last().scrollIntoViewIfNeeded()
  await expect.poll(() => requested.includes('/detail-20.svg')).toBe(true)
})

test('详情图片还在请求时有固定显示区域，滚动后可加载后续图片', async ({ page }) => {
  await fixtures(page)
  let releaseImages!: () => void
  const gate = new Promise<void>((resolve) => { releaseImages = resolve })
  const requested: string[] = []
  await page.route('https://slow-image.invalid/**', async (route) => {
    requested.push(new URL(route.request().url()).pathname)
    await gate
    await route.fulfill({ status: 200, contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="800"><rect width="800" height="800" fill="gray"/></svg>' })
  })
  await page.route(`**/api/v1/products/${firstId}`, async (route) => {
    const images = Array.from({ length: 20 }, (_, sort_order) => ({ image_type: 'main', sort_order, rel_path: '', source_url: `https://slow-image.invalid/main-${sort_order}.svg` }))
    await route.fulfill({ json: { product: product(firstId), skus: [], images } })
  })
  try {
    await page.goto('/#/products')
    await page.getByRole('button', { name: '编辑', exact: true }).first().click()
    await page.getByRole('tab', { name: '图文信息', exact: true }).click()
    const gallery = page.locator('.product-preview__image-section').first()
    const first = gallery.locator('img').first()
    await expect(first).toBeAttached()
    await expect.poll(() => requested.includes('/main-0.svg')).toBe(true)
    await expect.poll(async () => Math.round((await first.boundingBox())?.width ?? 0)).toBe(112)
    expect(Math.round((await first.boundingBox())?.height ?? 0)).toBe(112)
    expect(requested.length).toBeLessThan(20)
    releaseImages()
    await expect.poll(() => first.evaluate((img: HTMLImageElement) => img.naturalWidth)).toBe(800)
    await gallery.locator('img').last().scrollIntoViewIfNeeded()
    await expect.poll(() => requested.includes('/main-19.svg')).toBe(true)
  } finally {
    releaseImages()
  }
})

test('抖音详情优先请求平台小图，失败回退原图，放大使用原图', async ({ page }) => {
  await fixtures(page)
  const requested: string[] = []
  const original = (index: number) => `https://p3-item.ecombdimg.com/img/ecom-shop-material/test-${index}~tplv-5mmsx3fupr-resize_q:1080:1080:q90.webp`
  await page.route('https://p3-item.ecombdimg.com/**', async (route) => {
    const url = route.request().url()
    requested.push(url)
    if (url.includes('test-1~') && url.includes('resize:384:0')) return route.abort('failed')
    await route.fulfill({ status: 200, contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="384" height="384"><rect width="384" height="384" fill="gray"/></svg>' })
  })
  await page.route(`**/api/v1/products/${firstId}`, async (route) => {
    const images = [0, 1].map((sort_order) => ({ image_type: 'main', sort_order, rel_path: '', source_url: original(sort_order) }))
    await route.fulfill({ json: { product: product(firstId), skus: [], images } })
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  await page.getByRole('tab', { name: '图文信息', exact: true }).click()
  const images = page.locator('.product-preview__image-section').first().locator('img')
  await expect(images).toHaveCount(2)
  await expect.poll(() => requested.some((url) => url.includes('test-0~') && url.includes('resize:384:0'))).toBe(true)
  await expect.poll(() => requested.includes(original(1))).toBe(true)
  await images.first().click()
  await expect(page.locator('.n-image-preview-container').locator('img.n-image-preview')).toHaveAttribute('src', original(0))
  await expect.poll(() => requested.includes(original(0))).toBe(true)
})

test('未显示的 SKU 明细不会提前请求原尺寸图片，滚动后仍能展示', async ({ page }) => {
  await fixtures(page)
  const requested: string[] = []
  const original = (type: string, index: number) => `https://p3-item.ecombdimg.com/img/ecom-shop-material/${type}-${index}~tplv-5mmsx3fupr-resize:1200:0.webp`
  await page.route('https://p3-item.ecombdimg.com/**', async (route) => {
    requested.push(route.request().url())
    await route.fulfill({ status: 200, contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="384" height="384"><rect width="384" height="384" fill="gray"/></svg>' })
  })
  await page.route(`**/api/v1/products/${firstId}`, async (route) => {
    const images = ([['main', 12], ['sku', 9], ['detail', 15]] as const).flatMap(([image_type, count]) =>
      Array.from({ length: count }, (_, sort_order) => ({ image_type, sort_order, rel_path: image_type === 'sku' ? `sku-${sort_order}.jpg` : '', source_url: original(image_type, sort_order) })))
    const skus = Array.from({ length: 9 }, (_, sort_order) => ({ sku_id: `sku-${sort_order}`, sku_name: `SKU ${sort_order}`, current_price: '19.99', image_rel_path: `sku-${sort_order}.jpg`, sort_order }))
    await route.fulfill({ json: { product: product(firstId), skus, images } })
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  await page.getByRole('tab', { name: '图文信息', exact: true }).click()
  await expect(page.locator('.product-preview__image-section').first().locator('img').first()).toBeVisible()
  await expect.poll(() => requested.some((url) => url.includes('sku-0~') && url.includes('resize:384:0'))).toBe(true)
  expect(requested.filter((url) => url.includes('/sku-') && url.includes('resize:1200:0'))).toHaveLength(0)
  await page.getByRole('tab', { name: '规格与 SKU', exact: true }).click()
  const row = page.locator('.product-preview__sku').first()
  await row.scrollIntoViewIfNeeded()
  await expect.poll(() => requested.some((url) => url.includes('sku-0~') && url.includes('resize_q:144:144:q80'))).toBe(true)
  expect(requested.includes(original('sku', 0))).toBe(false)
  await expect(row.locator('img')).toBeVisible()
  await row.locator('img').click()
  await expect.poll(() => requested.includes(original('sku', 0))).toBe(true)
})

test('商品列表按可见区域加载小图，失败回退原图，原图失败可重试', async ({ page }) => {
  await fixtures(page)
  const requested: string[] = []
  let retryAllowed = false
  const original = (index: number) => `https://p3-item.ecombdimg.com/img/ecom-shop-material/list-${index}~tplv-5mmsx3fupr-resize_q:1080:1080:q90.webp`
  await page.route('https://p3-item.ecombdimg.com/**', async (route) => {
    const url = route.request().url()
    requested.push(url)
    if (url.includes('list-1~') && url.includes('resize_q:144:144:q80')) return route.abort('failed')
    if (url.includes('list-2~') && !retryAllowed) return route.abort('failed')
    await route.fulfill({ status: 200, contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="144" height="144"><rect width="144" height="144" fill="gray"/></svg>' })
  })
  await page.route('**/api/v1/products**', async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname !== '/api/v1/products') return route.fallback()
    const items = Array.from({ length: 20 }, (_, i) => ({ ...product(String(BigInt(firstId) + BigInt(i))), main_image_url: original(i) }))
    return route.fulfill({ json: { items, total: 20, totalIncluded: true, limit: 20, offset: 0 } })
  })
  await page.goto('/#/products')
  const images = page.locator('.data-table .product-image img')
  await expect(page.locator('.data-table .product-image')).toHaveCount(20)
  await expect.poll(() => requested.some((url) => url.includes('list-0~') && url.includes('resize_q:144:144:q80'))).toBe(true)
  await expect.poll(() => requested.includes(original(1))).toBe(true)
  await expect(page.getByRole('button', { name: '重试商品图片' })).toBeVisible()
  expect(requested.some((url) => url.includes('list-19~'))).toBe(false)
  const nearNextRow = await images.evaluateAll((elements) => {
    const scrollArea = elements[0]?.closest('.n-scrollbar-container')
    if (!scrollArea) return null
    const bottom = scrollArea.getBoundingClientRect().bottom
    return elements.find((element) => {
      const top = element.getBoundingClientRect().top
      return top > bottom && top < bottom + 100
    })?.getAttribute('data-preview-src') ?? null
  })
  expect(nearNextRow).not.toBeNull()
  const nearThumbnail = nearNextRow!.replace('resize_q:1080:1080:q90', 'resize_q:144:144:q80')
  await expect.poll(() => requested.includes(nearThumbnail)).toBe(true)
  expect(await images.first().getAttribute('data-preview-src')).toBe(original(0))
  retryAllowed = true
  await page.getByRole('button', { name: '重试商品图片' }).click()
  await expect(page.getByRole('button', { name: '重试商品图片' })).toHaveCount(0)
  await expect.poll(() => requested.filter((url) => url.includes('list-2~') && url.includes('resize_q:144:144:q80')).length).toBe(2)
  await images.last().scrollIntoViewIfNeeded()
  await expect.poll(() => requested.some((url) => url.includes('list-19~') && url.includes('resize_q:144:144:q80'))).toBe(true)
  await images.first().scrollIntoViewIfNeeded()
  await images.first().click()
  await expect.poll(() => requested.includes(original(0))).toBe(true)
})

test('拼多多带参数的图片保留原地址，不尝试推测缩略图格式', async ({ page }) => {
  await fixtures(page)
  const original = 'https://img.pddpic.com/fixture/list.webp?signature=example'
  const requested: string[] = []
  await page.route('https://img.pddpic.com/**', async (route) => {
    requested.push(route.request().url())
    await route.fulfill({ status: 200, contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="144" height="144"><rect width="144" height="144" fill="gray"/></svg>' })
  })
  await page.route('**/api/v1/products**', async (route) => {
    if (new URL(route.request().url()).pathname !== '/api/v1/products') return route.fallback()
    return route.fulfill({ json: { items: [{ ...product('pdd:3800000000000000001', 'pinduoduo'), main_image_url: original }], total: 1, totalIncluded: true, limit: 20, offset: 0 } })
  })
  await page.goto('/#/products')
  const image = page.locator('.data-table .product-image img')
  await expect.poll(() => requested.length).toBeGreaterThan(0)
  await expect(image).toHaveAttribute('data-preview-src', original)
  expect(requested.every((url) => url === original)).toBe(true)
})

test('拼多多无参数图片使用小图，失败回退原图，放大仍是原图', async ({ page }) => {
  await fixtures(page)
  const requested: string[] = []
  const original = (index: number) => `https://img.pddpic.com/mms-material-img/list-${index}.jpeg.a.jpeg`
  await page.route('https://img.pddpic.com/**', async (route) => {
    const url = route.request().url()
    requested.push(url)
    if (url.includes('list-1.') && url.includes('?imageView2')) return route.abort('failed')
    await route.fulfill({ status: 200, contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="144" height="144"><rect width="144" height="144" fill="gray"/></svg>' })
  })
  await page.route('**/api/v1/products**', async (route) => {
    if (new URL(route.request().url()).pathname !== '/api/v1/products') return route.fallback()
    const items = [0, 1].map((i) => ({ ...product(`pdd:${3800000000000000001n + BigInt(i)}`, 'pinduoduo'), main_image_url: original(i) }))
    return route.fulfill({ json: { items, total: 2, totalIncluded: true, limit: 20, offset: 0 } })
  })
  await page.goto('/#/products')
  const images = page.locator('.data-table .product-image img')
  await expect.poll(() => requested.includes(original(0) + '?imageView2/2/w/144/q/80/format/webp')).toBe(true)
  await expect.poll(() => requested.includes(original(1))).toBe(true)
  await expect(images.first()).toHaveAttribute('data-preview-src', original(0))
  await images.first().click()
  await expect.poll(() => requested.includes(original(0))).toBe(true)
})

test('直接展开完整类目并手动更新缓存，切换商品后不沿用上一件的结果', async ({ page }, testInfo) => {
  await fixtures(page)
  const shop = '00000000-0000-4000-8000-000000000111'
  const treeCalls: Array<{ parentId: string; refresh: boolean }> = []
  const schemaCalls: Array<{ categoryId: string; refresh: boolean }> = []
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: false, importProducts: false, categoryLookup: true,
  } }))
  await page.route('**/api/v1/category-lookup/tree', (route) => {
    const body = route.request().postDataJSON() as { parentId: string; refresh: boolean }
    treeCalls.push(body)
    const item = body.parentId === '0' ? { id: '100', name: '餐饮厨具', isLeaf: false, enabled: true }
      : body.parentId === '100' ? { id: '200', name: '餐具', isLeaf: false, enabled: true }
        : { id: '1000010075', name: '汤勺', isLeaf: true, enabled: true }
    return route.fulfill({ json: { shopId: shop, parentId: body.parentId, items: [item], fromCache: !body.refresh } })
  })
  await page.route('**/api/v1/category-lookup/schema', (route) => {
    schemaCalls.push(route.request().postDataJSON())
    return route.fulfill({ json: { categoryId: '1000010075', attributes: [{ id: '12', label: '材质', required: true, options: [] }] } })
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('button', { name: '查找类目' })).toHaveCount(0)
  await dialog.getByRole('textbox', { name: '抖店类目' }).click()
  const categoryDialog = page.getByRole('dialog', { name: '选择抖店类目' })
  await expect(categoryDialog.locator('.category-picker__column')).toHaveCount(4)
  await expect.poll(async () => (await categoryDialog.boundingBox())!.width).toBeLessThanOrEqual(960)
  await expect(categoryDialog.getByRole('button', { name: '确认' })).toBeDisabled()
  await page.getByRole('button', { name: '餐饮厨具', exact: true }).click()
  await page.getByRole('button', { name: '餐具', exact: true }).click()
  await page.screenshot({ path: testInfo.outputPath('category-tree.png'), animations: 'disabled' })
  await page.getByRole('button', { name: '汤勺', exact: true }).click()
  await expect(categoryDialog.getByText('已选：餐饮厨具 → 餐具 → 汤勺')).toBeVisible()
  await categoryDialog.getByRole('button', { name: '确认' }).click()
  await expect(dialog.getByRole('textbox', { name: '抖店类目' })).toHaveValue('餐饮厨具 → 餐具 → 汤勺')
  await expect(dialog.getByText('当前类目和属性仅供查看，尚未保存')).toBeVisible()
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  await expect(dialog.getByText('材质', { exact: true })).toBeVisible()
  await dialog.getByRole('button', { name: '更新属性' }).click()
  await expect.poll(() => schemaCalls.length).toBe(2)
  expect(schemaCalls.map((call) => call.refresh)).toEqual([false, true])
  await expect(dialog.getByRole('button', { name: '保存', exact: true })).toBeDisabled()
  await dialog.getByRole('tab', { name: '基本信息' }).click()
  await dialog.getByRole('textbox', { name: '抖店类目' }).click()
  await page.getByRole('button', { name: '更新类目' }).click()
  await expect.poll(() => treeCalls.some((call) => call.parentId === '0' && call.refresh)).toBe(true)
  await categoryDialog.getByRole('button', { name: '取消' }).click()
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  await dialog.getByRole('button', { name: '下一件' }).click()
  await expect(dialog.getByText('商品 ID ' + String(BigInt(firstId) + 1n))).toBeVisible()
  await expect(dialog.getByText('材质', { exact: true })).toHaveCount(0)
})

test('完整类目树显示热水袋及当前店铺状态', async ({ page }) => {
  await fixtures(page)
  const shop = '00000000-0000-4000-8000-000000000111'
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: false, importProducts: false, categoryLookup: true,
  } }))
  await page.route('**/api/v1/category-lookup/tree', (route) => {
    const body = route.request().postDataJSON() as { parentId: string }
    const item = body.parentId === '0' ? { id: '1000005069', name: '居家日用', isLeaf: false, enabled: true }
      : body.parentId === '1000005069' ? { id: '1000005081', name: '其他家居日用', isLeaf: false, enabled: true }
        : { id: '1000011128', name: '热水袋', isLeaf: true, enabled: true, industryStatus: 2 }
    return route.fulfill({ json: { shopId: shop, parentId: body.parentId, items: [item], fromCache: false } })
  })
  await page.route('**/api/v1/category-lookup/schema', (route) => route.fulfill({ json: {
    categoryId: '1000011128', attributes: [],
  } }))
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  await page.getByRole('dialog').getByRole('textbox', { name: '抖店类目' }).click()
  const picker = page.getByRole('dialog', { name: '选择抖店类目' })
  await picker.getByRole('button', { name: '居家日用', exact: true }).click()
  await picker.getByRole('button', { name: '其他家居日用', exact: true }).click()
  await expect(picker.getByText('当前店铺未开通')).toBeVisible()
  await picker.getByRole('button', { name: /热水袋/ }).click()
  await expect(picker.getByText('已选：居家日用 → 其他家居日用 → 热水袋')).toBeVisible()
})

test('逐级列表漏项时可按平台搜索结果选择同一路径', async ({ page }) => {
  await fixtures(page)
  const first = '00000000-0000-4000-8000-000000000111'
  const second = '00000000-0000-4000-8000-000000000222'
  const shops = [{ id: first, name: '甲店' }, { id: second, name: '乙店' }]
  const treeCalls: Array<{ parentId: string; shopId: string | null }> = []
  const schemaCalls: Array<{ shopId: string; categoryId: string }> = []
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: false, importProducts: false, categoryLookup: true,
  } }))
  await page.route('**/api/v1/category-lookup/tree', (route) => {
    const body = route.request().postDataJSON() as { parentId: string; shopId: string | null }
    treeCalls.push(body)
    const shopId = body.shopId || first
    const items = body.parentId === '0' ? [{ id: '1000005069', name: '居家日用', isLeaf: false, enabled: true }]
      : body.parentId === '1000005069' ? [{ id: '1000005081', name: '其他家居日用', isLeaf: false, enabled: true }]
        : shopId === second ? [{ id: '1000011128', name: '热水袋', isLeaf: true, enabled: true }] : []
    return route.fulfill({ json: { shopId, parentId: body.parentId, items, fromCache: true, shops } })
  })
  const searchCalls: Array<{ shopId: string; keyword: string }> = []
  await page.route('**/api/v1/category-lookup/search', (route) => {
    searchCalls.push(route.request().postDataJSON())
    return route.fulfill({ json: { shopId: first, candidates: [
      { id: '1000011128', name: '热水袋', path: '居家日用 > 其他家居日用 > 热水袋' },
      { id: '999', name: '热水袋', path: '其他一级 > 其他二级 > 热水袋' },
    ] } })
  })
  let schemaFailures = 1
  await page.route('**/api/v1/category-lookup/schema', (route) => {
    schemaCalls.push(route.request().postDataJSON())
    if (schemaFailures-- > 0) return route.fulfill({ status: 502, json: { detail: '临时失败' } })
    return route.fulfill({ json: { categoryId: '1000011128', attributes: [] } })
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('textbox', { name: '抖店类目' }).click()
  const picker = page.getByRole('dialog', { name: '选择抖店类目' })
  await picker.getByRole('button', { name: '居家日用', exact: true }).click()
  await picker.getByRole('button', { name: '其他家居日用', exact: true }).click()
  await expect(picker.getByRole('button', { name: '热水袋' })).toHaveCount(0)
  await picker.getByPlaceholder('搜索第 3 级类目').fill('热水袋')
  await picker.getByRole('button', { name: '搜索平台类目' }).click()
  await expect(picker.getByRole('button', { name: '热水袋', exact: true })).toHaveCount(1)
  await picker.getByRole('button', { name: '热水袋', exact: true }).click()
  await expect(page.getByText('读取类目属性失败，请重试')).toBeVisible()
  await expect(picker.getByRole('button', { name: '确认' })).toBeDisabled()
  await picker.getByRole('button', { name: '热水袋', exact: true }).click()
  await picker.getByRole('button', { name: '确认' }).click()
  await expect(dialog.getByRole('textbox', { name: '抖店类目' })).toHaveValue('居家日用 → 其他家居日用 → 热水袋')
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  await expect.poll(() => schemaCalls.length).toBeGreaterThanOrEqual(1)
  expect(schemaCalls.every((call) => call.shopId === first && call.categoryId === '1000011128')).toBe(true)
  expect(searchCalls).toEqual([{ shopId: first, keyword: '热水袋' }])
  expect(treeCalls.every((call) => call.shopId === first || call.shopId === null)).toBe(true)
})

test('抖音原类目直接取属性，切换商品时不使用旧响应', async ({ page }) => {
  await fixtures(page)
  const secondId = String(BigInt(firstId) + 1n)
  const title = '完整商品标题'.repeat(30)
  const calls: Array<{ path: string; body: Record<string, string> }> = []
  let releaseFirst!: () => void
  const firstGate = new Promise<void>((resolve) => { releaseFirst = resolve })
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: false, importProducts: false, categoryLookup: true,
  } }))
  await page.route('**/api/v1/products/*', (route) => {
    const id = decodeURIComponent(new URL(route.request().url()).pathname.split('/').at(-1)!)
    return route.fulfill({ json: { product: { ...product(id), title },
      sourceCategoryId: id === firstId ? '1000010075' : '1000010078', skus: [], images: [] } })
  })
  await page.route('**/api/v1/category-lookup/**', async (route) => {
    const path = new URL(route.request().url()).pathname
    const body = route.request().postDataJSON() as Record<string, string>
    calls.push({ path, body })
    if (body.categoryId === '1000010075') await firstGate
    await route.fulfill({ json: { shopId: '00000000-0000-4000-8000-000000000111', categoryId: body.categoryId,
      attributes: [{ id: '12', label: body.categoryId === '1000010075' ? '材质' : '品牌', required: true,
        options: [], control: 'text', allowCustom: false, ruleStatus: 'confirmed' }] } })
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await expect.poll(() => calls.length).toBe(1)
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  await dialog.getByRole('button', { name: '下一件' }).click()
  await expect(dialog.getByText('商品 ID ' + secondId)).toBeVisible()
  await expect(dialog.getByText('品牌', { exact: true })).toBeVisible()
  releaseFirst()
  await expect(dialog.getByText('材质', { exact: true })).toHaveCount(0)
  expect(calls.map((item) => item.path)).toEqual([
    '/api/v1/category-lookup/schema/auto', '/api/v1/category-lookup/schema/auto',
  ])
  expect(calls.map((item) => item.body.categoryId)).toEqual(['1000010075', '1000010078'])
  expect(calls.every((item) => item.body.title === title)).toBe(true)
})

test('抖音类目自动解析后更新列表与编辑窗口，草稿不丢失', async ({ page }) => {
  await fixtures(page)
  const secondId = String(BigInt(firstId) + 1n)
  const path = '居家日用 → 居家布艺 → 靠垫/抱枕/午睡枕'
  let release!: () => void
  const gate = new Promise<void>((resolve) => { release = resolve })
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: true,
  } }))
  await page.route('**/api/v1/products?**', (route) => route.fulfill({ json: {
    items: [firstId, secondId].map((id) => ({ ...product(id), category_path: '' })),
    total: 2, totalIncluded: true, limit: 20, offset: 0,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version: 'a'.repeat(64), specImageGroup: '', specImages: [], skus: [],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => route.fulfill({ json: {
    product: { ...product(firstId), category_path: '' }, sourceCategoryId: '1000005114', skus: [], images: [],
  } }))
  await page.route('**/api/v1/category-lookup/schema/auto', (route) => route.fulfill({ json: {
    shopId: '00000000-0000-4000-8000-000000000111', categoryId: '1000005114', attributes: [],
  } }))
  await page.route('**/api/v1/category-lookup/resolve-products', async (route) => {
    await gate
    await route.fulfill({ json: { items: [
      { productId: firstId, status: 'resolved', path, levels: [] },
      { productId: secondId, status: 'unavailable', path: '', levels: [] },
    ] } })
  })
  await page.goto('/#/products')
  const first = page.locator('tr').filter({ hasText: firstId })
  await expect(first).toContainText('类目解析中')
  await first.getByRole('button', { name: '编辑', exact: true }).click()
  const dialog = page.getByRole('dialog')
  const title = dialog.getByRole('textbox', { name: '商品标题' })
  await title.fill('未保存的草稿标题')
  release()
  await expect(first).toContainText(path)
  await expect(page.locator('tr').filter({ hasText: secondId })).toContainText('类目待确认')
  await expect(dialog.getByRole('textbox', { name: '抖店类目' })).toHaveValue(path)
  await expect(title).toHaveValue('未保存的草稿标题')
})

test('抖音商品打开后提示具体缺失属性，填写后更新提示', async ({ page }) => {
  await fixtures(page)
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: true,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version: 'a'.repeat(64), specImageGroup: '', specImages: [], skus: [],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => route.fulfill({ json: {
    product: product(firstId), sourceCategoryId: '100', skus: [], images: [],
    sourceAttributes: [{ id: '501', name: '材质', values: ['棉'] }],
  } }))
  await page.route('**/api/v1/category-lookup/schema/auto', (route) => route.fulfill({ json: {
    shopId: '00000000-0000-4000-8000-000000000111', categoryId: '100', attributes: [
      { id: '501', label: '材质', required: true, options: [], control: 'text', allowCustom: false, ruleStatus: 'confirmed' },
      { id: '502', label: '品牌', required: true, options: [], control: 'text', allowCustom: false, ruleStatus: 'confirmed' },
      { id: '503', label: '产地', required: true, options: [], control: 'text', allowCustom: false, ruleStatus: 'confirmed' },
    ],
  } }))
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('status')).toContainText('品牌未填写')
  await expect(dialog.getByRole('status')).toContainText('产地未填写')
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  await dialog.locator('.n-form-item').filter({ hasText: '品牌' }).locator('input').fill('示例品牌')
  await expect(dialog.getByRole('status')).not.toContainText('品牌未填写')
  await expect(dialog.getByRole('status')).toContainText('产地未填写')
})

test('抖音原类目回显原包属性，切换类目后不错误沿用', async ({ page }) => {
  await fixtures(page)
  const shop = '00000000-0000-4000-8000-000000000111'
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: false, importProducts: false, categoryLookup: true,
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => route.fulfill({ json: {
    product: product(firstId), sourceCategoryId: '100', skus: [], images: [],
    sourceAttributes: [{ id: '501', name: '材质', values: ['棉', '麻'] }],
  } }))
  await page.route('**/api/v1/category-lookup/tree', (route) => route.fulfill({ json: {
    shopId: shop, parentId: '0', items: [{ id: '200', name: '新类目', isLeaf: true, enabled: true }], fromCache: true,
  } }))
  await page.route('**/api/v1/category-lookup/schema**', (route) => route.fulfill({ json: {
    shopId: shop, categoryId: route.request().postDataJSON().categoryId,
    attributes: [{ id: '501', label: '材质', required: true, options: [], control: 'multi',
      allowCustom: true, ruleStatus: 'confirmed' }],
  } }))
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  const material = dialog.locator('.n-form-item').filter({ hasText: '材质' }).locator('input')
  await expect(material).toHaveValue('棉、麻')
  await dialog.getByRole('tab', { name: '基本信息' }).click()
  await dialog.getByRole('textbox', { name: '抖店类目' }).click()
  await page.getByRole('button', { name: '新类目', exact: true }).click()
  await page.getByRole('dialog', { name: '选择抖店类目' }).getByRole('button', { name: '确认' }).click()
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  await expect(material).toHaveValue('')
  await expect(dialog.getByRole('button', { name: '保存', exact: true })).toBeDisabled()
})

test('非抖音来源不会把原平台类目当作抖店类目', async ({ page }) => {
  await fixtures(page)
  const calls: string[] = []
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: false, importProducts: false, categoryLookup: true,
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => route.fulfill({ json: {
    product: product(firstId, 'pinduoduo'), sourceCategoryId: '999999', skus: [], images: [],
  } }))
  await page.route('**/api/v1/category-lookup/**', (route) => {
    calls.push(new URL(route.request().url()).pathname)
    return route.fulfill({ status: 500 })
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('textbox', { name: '抖店类目' })).toHaveValue('')
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  await expect(dialog.getByText('请先选择抖店类目')).toBeVisible()
  expect(calls).toEqual([])
})

test('拼多多预检展示候选，确认类目和属性后保存到当前商品', async ({ page }) => {
  await fixtures(page)
  const shop = '00000000-0000-4000-8000-000000000111'
  let version = 'a'.repeat(64)
  let targetCategory: Array<{ id: string; name: string }> = []
  let targetAttributes: Array<{ id: string; name: string; values: string[] }> = []
  let payload: Record<string, unknown> | null = null
  let predictionCount = 0
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: true,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version, specImageGroup: '', specImages: [], skus: [],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => {
    if (route.request().method() === 'PATCH') {
      payload = route.request().postDataJSON() as Record<string, unknown>
      const update = payload as unknown as ProductPatch
      targetCategory = update.category ?? targetCategory
      for (const item of update.attributes ?? []) {
        targetAttributes = targetAttributes.filter((attribute) => attribute.id !== item.id)
        targetAttributes.push({ id: item.id, name: item.name, values: item.values.map((value) => value.name) })
      }
      version = 'b'.repeat(64)
      return route.fulfill({ json: { version } })
    }
    return route.fulfill({ json: { product: product(firstId, 'pinduoduo'), sourceCategoryId: null,
      sourceAttributes: [{ id: '482', name: '产地', values: ['中国大陆'] }],
      targetCategory, targetAttributes, skus: [], images: [] } })
  })
  await page.route('**/api/v1/category-lookup/predict', (route) => {
    predictionCount++
    return route.fulfill({ json: {
      status: predictionCount === 1 ? 'no_recommendation' : 'needs_category_confirmation',
      sourceVersion: version, missing: [], shopId: shop, recommendedId: null,
      candidates: predictionCount === 1 ? [] : [{ id: '102', name: '收纳架', path: '居家日用 > 收纳工具 > 收纳架', selectable: true,
        levels: [{ id: '100', name: '居家日用' }, { id: '101', name: '收纳工具' }, { id: '102', name: '收纳架' }] }],
    } })
  })
  await page.route('**/api/v1/category-lookup/schema**', (route) => route.fulfill({ json: {
    shopId: shop, categoryId: '102', attributes: [
      { id: '501', label: '材质', required: true, options: [], control: 'text', allowCustom: false, ruleStatus: 'confirmed' },
      { id: '502', label: '产地', required: false, options: [{ label: '中国大陆', value: '99' }],
        control: 'single', allowCustom: false, ruleStatus: 'confirmed' },
      { id: '1687', label: '品牌', required: true, options: [{ label: '无品牌', value: '596120136' }],
        control: 'single', allowCustom: false, ruleStatus: 'confirmed' },
    ],
  } }))
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('button', { name: '预检类目' }).click()
  await expect(dialog.getByText('未找到推荐类目，请手动选择')).toBeVisible()
  await dialog.getByRole('button', { name: '预检类目' }).click()
  await expect(dialog.getByText('请选择合适的推荐类目')).toBeVisible()
  await expect(dialog.getByRole('button', { name: '保存', exact: true })).toBeDisabled()
  await dialog.getByRole('button', { name: '居家日用 > 收纳工具 > 收纳架' }).click()
  const material = dialog.locator('.n-form-item').filter({ hasText: '材质' }).locator('input')
  const originForm = dialog.locator('.n-form-item').filter({ hasText: '产地' })
  await expect(material).toBeEditable()
  await expect(originForm).toContainText('中国大陆')
  await expect(dialog.getByText('还有 1 项必填属性未填写')).toBeVisible()
  await material.fill('塑料')
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => payload).not.toBeNull()
  expect(payload).toMatchObject({ expectedVersion: 'a'.repeat(64),
    category: [{ id: '100', name: '居家日用' }, { id: '101', name: '收纳工具' }, { id: '102', name: '收纳架' }],
    attributes: [{ id: '502', name: '产地', values: [{ name: '中国大陆', valueId: '99' }] },
      { id: '1687', name: '品牌', values: [{ name: '无品牌', valueId: '596120136' }] },
      { id: '501', name: '材质', values: [{ name: '塑料', valueId: '0' }] }] })
  await expect(material).toHaveValue('塑料')
  await originForm.locator('.n-base-clear').click()
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => payload).toMatchObject({ attributes: [{ id: '502', name: '产地', values: [] }] })
  await expect(originForm).not.toContainText('中国大陆')
  await dialog.getByRole('button', { name: '关闭', exact: true }).last().click()
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  await expect(originForm).not.toContainText('中国大陆')
  await expect(dialog.getByRole('button', { name: '保存', exact: true })).toBeDisabled()
})

test('批量预检保留拼多多推荐，打开商品后由用户选择', async ({ page }) => {
  await fixtures(page)
  const version = 'a'.repeat(64)
  let queued = false
  let releaseResult!: () => void
  const resultGate = new Promise<void>((resolve) => { releaseResult = resolve })
  const prediction = { status: 'needs_category_confirmation', sourceVersion: version, missing: [],
    shopId: '00000000-0000-4000-8000-000000000111', recommendedId: '102',
    candidates: [{ id: '102', name: '收纳架', path: '居家日用 > 收纳架', selectable: true,
      levels: [{ id: '100', name: '居家日用' }, { id: '102', name: '收纳架' }] }] }
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: true, autoPrecheck: true,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version, specImageGroup: '', specImages: [], skus: [],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => route.fulfill({ json: {
    product: product(firstId, 'pinduoduo'), sourceCategoryId: null, targetCategory: [], targetAttributes: [],
    skus: [{ sku_id: 's1', sku_name: '默认', current_price: '19.99', image_rel_path: '', sort_order: 0 }], images: [],
  } }))
  await page.route('**/api/v1/prechecks/run', (route) => {
    queued = true
    return route.fulfill({ json: { missing: [], items: [{ productId: firstId, revision: 2, state: 'running',
      result: null, error: null, updatedAt: '2026-11-04T01:00:00Z' }] } })
  })
  await page.route('**/api/v1/prechecks/query', async (route) => {
    if (!queued) return route.fulfill({ json: { items: [] } })
    await resultGate
    return route.fulfill({ json: { items: [{ productId: firstId, revision: 2, state: 'done', error: null,
      updatedAt: '2026-11-04T01:00:01Z', result: { productId: firstId, title: '拼多多商品',
        status: 'needs_category', issues: ['待选择类目'],
        issueDetails: [{ code: 'category_confirmation_required', message: '待选择类目', tab: 'base', fieldId: 'category' }],
        prediction } }] } })
  })
  await page.goto('/#/products')
  const copyButton = page.locator('.n-data-table-tbody tr').first().getByRole('button', { name: '复制商品ID' })
  const initialCopyX = (await copyButton.boundingBox())!.x
  await page.locator('.n-data-table-tbody tr').first().locator('.n-checkbox').click()
  await page.getByRole('button', { name: '批量预检' }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.getByRole('button', { name: `${firstId} 预检中` })).toBeVisible()
  await expect.poll(async () => (await copyButton.boundingBox())!.x).toBe(initialCopyX)
  await expect(page.getByText('0/1', { exact: true })).toBeVisible()
  releaseResult()
  await expect(page.getByRole('button', { name: `${firstId} 待选择类目` })).toBeVisible()
  await expect.poll(async () => (await copyButton.boundingBox())!.x).toBe(initialCopyX)
  await expect(page.getByText('1/1', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: `${firstId} 待选择类目` }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByText('请选择合适的推荐类目')).toBeVisible()
  await expect(dialog.getByRole('button', { name: '居家日用 > 收纳架' })).toBeVisible()
  await expect(dialog.getByRole('textbox', { name: '抖店类目' })).toHaveValue('')
})

test('手动新建打开完整弹窗，仅保存时创建商品', async ({ page }) => {
  await fixtures(page)
  const id = 'manual:12345678'
  let created: { title: string; draftSeed: string; edit: ProductPatch } | null = null
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: true,
  } }))
  await page.route('**/api/v1/products', (route) => {
    if (route.request().method() !== 'POST') return route.fallback()
    created = route.request().postDataJSON()
    return route.fulfill({ json: { productId: id } })
  })
  await page.route(`**/api/v1/products/${encodeURIComponent(id)}/edit`, (route) => route.fulfill({ json: {
    version: 'a'.repeat(64), specImageGroup: '', specImages: [], skus: [],
  } }))
  await page.route(`**/api/v1/products/${encodeURIComponent(id)}`, (route) => route.fulfill({ json: {
    product: { ...product(id), title: '我的手动商品', source_product_id: null, title_status: '手动创建' },
    sourceCategoryId: null, sourceAttributes: [], targetCategory: [], targetAttributes: [], skus: [], images: [],
  } }))
  await page.route('**/api/v1/category-lookup/tree', (route) => route.fulfill({ json: {
    shopId: '00000000-0000-4000-8000-000000000111', parentId: '0',
    items: [{ id: '100', name: '家居', isLeaf: true, enabled: true }], fromCache: true,
  } }))
  await page.route('**/api/v1/category-lookup/schema**', (route) => route.fulfill({ json: {
    shopId: '00000000-0000-4000-8000-000000000111', categoryId: '100', attributes: [
      { id: '1687', label: '品牌', required: true, options: [{ label: '无品牌', value: '596120136' }],
        control: 'single', allowCustom: false, ruleStatus: 'confirmed' },
    ],
  } }))
  await page.goto('/#/products')
  await page.getByRole('button', { name: '新建商品' }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('tab', { name: '图文信息' })).toBeVisible()
  await expect(dialog.getByRole('tab', { name: '商品属性' })).toBeVisible()
  await expect(dialog.getByRole('tab', { name: '规格与 SKU' })).toBeVisible()
  await dialog.getByRole('textbox', { name: '商品标题', exact: true }).fill('我的手动商品')
  await dialog.getByRole('textbox', { name: '请选择抖店类目' }).click()
  const category = page.getByRole('dialog', { name: '选择抖店类目' })
  await category.getByRole('button', { name: '家居', exact: true }).click()
  await category.getByRole('button', { name: '确认' }).click()
  await dialog.getByRole('tab', { name: '图文信息' }).click()
  await dialog.getByRole('button', { name: '添加图片链接' }).first().click()
  await confirmImageLink(page, 'https://example.test/main.jpg')
  await dialog.getByRole('tab', { name: '规格与 SKU' }).click()
  await dialog.getByRole('textbox', { name: 'SKU 价格' }).fill('9.90')
  await dialog.getByRole('textbox', { name: 'SKU 库存' }).fill('5')
  expect(created).toBeNull()
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => created).toMatchObject({ title: '我的手动商品',
    edit: { title: '我的手动商品', category: [{ id: '100', name: '家居' }],
      attributes: [{ id: '1687', name: '品牌', values: [{ valueId: '596120136', name: '无品牌' }] }],
      mainImages: ['https://example.test/main.jpg'], skus: [{ price: '9.90', stock: 5 }] } })
  expect(created?.draftSeed).toMatch(/^[a-f0-9]{32}$/)
})

test('手动草稿可上传主图并预检类目，选择后才保存商品', async ({ page }) => {
  await fixtures(page)
  const shop = '00000000-0000-4000-8000-000000000111'
  const imageUrl = 'https://example.test/rpa/v1/product-images/0123456789abcdef0123456789abcdef.png'
  let created: { edit: ProductPatch } | null = null
  let prediction: { title: string; imageUrl: string } | null = null
  await page.route('https://example.test/**', (route) => route.fulfill({ status: 200, contentType: 'image/png',
    body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/CZYAAAAASUVORK5CYII=', 'base64') }))
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: true,
  } }))
  await page.route('**/api/v1/product-images', (route) => route.fulfill({ status: 201, json: { url: imageUrl } }))
  await page.route('**/api/v1/products', (route) => {
    if (route.request().method() !== 'POST') return route.fallback()
    created = route.request().postDataJSON()
    return route.fulfill({ json: { productId: 'manual:12345678' } })
  })
  await page.route('**/api/v1/category-lookup/predict/manual', (route) => {
    prediction = route.request().postDataJSON()
    return route.fulfill({ json: { status: 'recommended', sourceVersion: 'a'.repeat(64), missing: [], shopId: shop,
      recommendedId: '100', candidates: [{ id: '100', name: '家居', path: '家居', selectable: true,
        levels: [{ id: '100', name: '家居' }] }] } })
  })
  await page.route('**/api/v1/category-lookup/schema', (route) => route.fulfill({ json: {
    categoryId: '100', attributes: [{ id: '1', label: '材质', required: true, options: [],
      control: 'text', allowCustom: false, ruleStatus: 'confirmed' }],
  } }))
  await page.goto('/#/products')
  await page.getByRole('button', { name: '新建商品' }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('textbox', { name: '商品标题', exact: true }).fill('我的手动商品')
  await dialog.getByRole('tab', { name: '图文信息' }).click()
  const chooser = page.waitForEvent('filechooser')
  await dialog.getByRole('button', { name: '上传本地图片' }).first().click()
  await (await chooser).setFiles({ name: 'main.png', mimeType: 'image/png', buffer: Buffer.from('test image') })
  await expect(dialog.locator('.product-image-list__card').first().locator('img')).toHaveAttribute('src', imageUrl)
  await dialog.getByRole('tab', { name: '基本信息' }).click()
  await dialog.getByRole('button', { name: '预检类目' }).click()
  await expect.poll(() => prediction).toEqual({ title: '我的手动商品', imageUrl })
  expect(created).toBeNull()
  await dialog.getByRole('button', { name: '家居', exact: true }).click()
  await expect(dialog.getByRole('status')).toContainText('材质未填写')
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => created).toMatchObject({ edit: { mainImages: [imageUrl], category: [{ id: '100', name: '家居' }] } })
})

test('编辑现有商品可上传主图和规格图并把地址写入保存请求', async ({ page }) => {
  await fixtures(page)
  const mainUrl = 'https://example.test/rpa/v1/product-images/11111111111111111111111111111111.png'
  const skuUrl = 'https://example.test/rpa/v1/product-images/22222222222222222222222222222222.png'
  let uploads = 0
  let payload: ProductPatch | null = null
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: false,
  } }))
  await page.route('**/api/v1/product-images', (route) => route.fulfill({ status: 201, json: { url: uploads++ ? skuUrl : mainUrl } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version: 'a'.repeat(64), specImageGroup: '颜色', specImages: [{ id: '11', name: '白色', url: '' }],
    skus: [{ skuId: 'sku-1', specIds: ['11'], price: '19.99', stock: 9, enabled: true, merchantCode: '' }],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => {
    if (route.request().method() === 'PATCH') {
      payload = route.request().postDataJSON()
      return route.fulfill({ json: { version: 'b'.repeat(64) } })
    }
    return route.fulfill({ json: { product: product(firstId), sourceCategoryId: null, sourceAttributes: [],
      skus: [{ sku_id: 'sku-1', sku_name: '颜色: 白色', current_price: '19.99', image_rel_path: '', sort_order: 0 }], images: [] } })
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '图文信息' }).click()
  let chooser = page.waitForEvent('filechooser')
  await dialog.getByRole('button', { name: '上传本地图片' }).first().click()
  await (await chooser).setFiles({ name: 'main.png', mimeType: 'image/png', buffer: Buffer.from('main') })
  await expect.poll(() => uploads).toBe(1)
  await dialog.getByRole('tab', { name: '规格与 SKU' }).click()
  await dialog.getByRole('switch', { name: '颜色规格图开关' }).click()
  chooser = page.waitForEvent('filechooser')
  await dialog.getByRole('button', { name: '上传白色规格图片', exact: true }).first().click()
  await (await chooser).setFiles({ name: 'sku.png', mimeType: 'image/png', buffer: Buffer.from('sku') })
  await expect.poll(() => uploads).toBe(2)
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => payload).toMatchObject({ mainImages: [mainUrl], specImages: [{ specId: '11', url: skuUrl }] })
})

test('属性下拉空输入可展开，自定义规则能保存并读回', async ({ page }) => {
  await fixtures(page)
  let version = 'a'.repeat(64)
  let sourceAttributes: Array<{ id: string; name: string; values: string[];
    valueItems: Array<{ valueId: string; name: string }> }> = [{ id: '989', name: '尺寸', values: ['旧尺寸'],
      valueItems: [{ valueId: '50', name: '旧尺寸' }] }]
  let payload: ProductPatch | null = null
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: true,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version, specImageGroup: '规格', specImages: [{ id: '11', name: '默认', url: '' }],
    specGroups: [{ index: 0, name: '规格', movable: false, values: [{ id: '11', name: '默认', url: '' }] }],
    skus: [{ skuId: 'sku-1', specIds: ['11'], price: '19.99', stock: 9, enabled: true, merchantCode: '' }],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => {
    if (route.request().method() === 'PATCH') {
      payload = route.request().postDataJSON() as ProductPatch
      for (const item of payload.attributes ?? []) {
        sourceAttributes = sourceAttributes.filter((attribute) => attribute.id !== item.id)
        if (item.values.length) sourceAttributes.push({ id: item.id, name: item.name,
          values: item.values.map((value) => value.name), valueItems: item.values.map((value) => ({ ...value })) })
      }
      version = 'b'.repeat(64)
      return route.fulfill({ json: { version } })
    }
    return route.fulfill({ json: { product: product(firstId), sourceCategoryId: '100', sourceAttributes,
      targetCategory: [], targetAttributes: [],
      skus: [{ sku_id: 'sku-1', sku_name: '规格: 默认', current_price: '19.99', image_rel_path: '', sort_order: 0 }],
      images: [{ image_type: 'main', sort_order: 0, rel_path: '', source_url: image }] } })
  })
  await page.route('**/api/v1/category-lookup/schema/auto', (route) => route.fulfill({ json: {
    shopId: '00000000-0000-4000-8000-000000000111', categoryId: '100', attributes: [
      { id: '1', label: '面料', required: true, options: [{ label: '棉', value: '10' }],
        control: 'multi', allowCustom: true, ruleStatus: 'confirmed' },
      { id: '2', label: '型号', required: false, options: [{ label: '标准', value: '20' }],
        control: 'single', allowCustom: false, ruleStatus: 'confirmed' },
      { id: '3', label: '容量', required: false, options: [], control: 'number', allowCustom: false,
        ruleStatus: 'confirmed' },
      { id: '4', label: '自定义多选', required: false, options: [], control: 'multi', allowCustom: true,
        ruleStatus: 'confirmed' },
      { id: '989', label: '尺寸', required: false, options: [{ label: '旧尺寸', value: '50' }],
        control: 'single', allowCustom: true, ruleStatus: 'confirmed', maxValues: null },
    ],
  } }))
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  let dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('textbox', { name: '商品标题' })).toBeEditable()
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  const fabric = dialog.locator('.n-form-item').filter({ hasText: '面料' })
  await fabric.locator('.n-base-selection').click()
  await expect(page.getByText('棉', { exact: true })).toBeVisible()
  await page.getByText('棉', { exact: true }).click()
  await fabric.locator('input').fill('亚麻')
  await expect(page.getByText('添加『亚麻』', { exact: true })).toBeVisible()
  await page.getByText('添加『亚麻』', { exact: true }).click()
  await expect(fabric).toContainText('亚麻')

  const model = dialog.locator('.n-form-item').filter({ hasText: '型号' })
  await model.locator('.n-base-selection').click()
  await model.locator('input').fill('伪造型号')
  await expect(page.getByText('添加『伪造型号』', { exact: true })).toHaveCount(0)
  await page.keyboard.press('Escape')
  await dialog.getByRole('textbox', { name: '容量' }).fill('12.5')
  const customOnly = dialog.locator('.n-form-item').filter({ hasText: '自定义多选' })
  await customOnly.locator('.n-base-selection').click()
  await customOnly.locator('input').fill('定制甲')
  await page.getByText('添加『定制甲』', { exact: true }).click()
  await customOnly.locator('input').fill('定制乙')
  await page.getByText('添加『定制乙』', { exact: true }).click()
  const size = dialog.locator('.n-form-item').filter({ hasText: '尺寸' })
  await size.locator('.n-base-selection').click()
  await size.locator('input').fill('22*14.7*9.3cm')
  await page.getByText('添加『22*14.7*9.3cm』', { exact: true }).click()
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => payload).not.toBeNull()
  expect(payload?.attributes).toEqual([
    { id: '1', name: '面料', values: [{ name: '棉', valueId: '10' }, { name: '亚麻', valueId: '0' }] },
    { id: '3', name: '容量', values: [{ name: '12.5', valueId: '0' }] },
    { id: '4', name: '自定义多选', values: [{ name: '定制甲', valueId: '0' }, { name: '定制乙', valueId: '0' }] },
    { id: '989', name: '尺寸', values: [{ name: '22*14.7*9.3cm', valueId: '0' }] },
  ])

  await dialog.getByRole('button', { name: '关闭', exact: true }).click()
  await page.reload()
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  await expect(dialog.locator('.n-form-item').filter({ hasText: '面料' })).toContainText('棉')
  await expect(dialog.locator('.n-form-item').filter({ hasText: '面料' })).toContainText('亚麻')
  await expect(dialog.locator('.n-form-item').filter({ hasText: '型号' })).not.toContainText('伪造型号')
  await expect(dialog.getByRole('textbox', { name: '容量' })).toHaveValue('12.5')
  await expect(dialog.locator('.n-form-item').filter({ hasText: '自定义多选' })).toContainText('定制甲')
  await expect(dialog.locator('.n-form-item').filter({ hasText: '自定义多选' })).toContainText('定制乙')
  await expect(dialog.locator('.n-form-item').filter({ hasText: '尺寸' })).toContainText('22*14.7*9.3cm')
})

for (const scenario of [
  { name: '平台返回选项', categoryId: '1000003443', options: [{ label: '聚酯纤维', value: '5673' }], selectExisting: false },
  { name: '平台未返回选项', categoryId: '1000003461', options: [], selectExisting: false },
  { name: '平台材质模板选项', categoryId: '1000010274', options: [
    { label: '棉', value: '棉' }, { label: '牛角瓜纤维', value: '牛角瓜纤维' },
  ], selectExisting: true },
]) test(`真实复合材质规则的原值与自定义值保存并重新打开：${scenario.name}`, async ({ page }) => {
  await fixtures(page)
  let version = 'a'.repeat(64)
  let values = [{ valueId: '0', name: '聚酯纤维100%' }, { valueId: '77', name: '原始未识别' }]
  let pictureUrl = ''
  let saved: ProductPatch | undefined
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, categoryLookup: true,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version, specImageGroup: '规格', specImages: [{ id: '11', name: '默认', url: '' }],
    sourceCategoryId: scenario.categoryId, attributePictures: pictureUrl ? [{ id: '785', url: pictureUrl, label: '水洗标/吊牌图' }] : [],
    specGroups: [{ index: 0, name: '规格', movable: false, values: [{ id: '11', name: '默认', url: '' }] }],
    skus: [{ skuId: 'sku-1', specIds: ['11'], price: '19.99', stock: 9, enabled: true, merchantCode: '' }],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => {
    if (route.request().method() === 'PATCH') {
      saved = route.request().postDataJSON() as ProductPatch
      values = saved.attributes?.[0]?.values ?? values
      pictureUrl = saved.attributePictures?.[0]?.url ?? pictureUrl
      version = 'b'.repeat(64)
      return route.fulfill({ json: { version } })
    }
    return route.fulfill({ json: { product: product(firstId), sourceCategoryId: scenario.categoryId,
      sourceAttributes: [{ id: '785', name: '面料材质', values: values.map((item) => item.name), valueItems: values }],
      targetCategory: [], targetAttributes: [],
      skus: [{ sku_id: 'sku-1', sku_name: '规格: 默认', current_price: '19.99', image_rel_path: '', sort_order: 0 }],
      images: [{ image_type: 'main', sort_order: 0, rel_path: '', source_url: image }] } })
  })
  await page.route('**/api/v1/category-lookup/schema/auto', (route) => route.fulfill({ json: {
    shopId: '00000000-0000-4000-8000-000000000111', categoryId: scenario.categoryId, attributes: [{
      id: '785', label: '面料材质', required: false, options: scenario.options,
      pictureRule: scenario.selectExisting ? { id: '785', label: '水洗标/吊牌图', required: false, labelTips: '' } : null,
      control: 'multi_measure', allowCustom: true, ruleStatus: 'confirmed', maxValues: 10,
      multiMeasureRule: { units: [{ label: '%', value: '15' }], minimum: 0.01, maximum: 100, precision: 2, dataType: 'float' },
    }],
  } }))
  await page.route('**/api/v1/product-images', (route) => route.fulfill({ status: 201,
    json: { url: 'https://example.test/wash.png' } }))
  await page.route('https://example.test/wash.png', (route) => route.fulfill({ contentType: 'image/png',
    body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/aZkAAAAASUVORK5CYII=', 'base64') }))
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  let dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('textbox', { name: '商品标题' })).toBeEditable()
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  const material = dialog.locator('[data-precheck-field="785"]')
  await expect(material).toContainText('聚酯纤维')
  await expect(material.getByRole('textbox', { name: '面料材质 数值 1' })).toHaveValue('100')
  await expect(material.getByRole('textbox', { name: '面料材质 原值 2' })).toHaveValue('原始未识别')
  if (scenario.selectExisting) {
    const picture = dialog.locator('.n-form-item').filter({ hasText: '水洗标/吊牌图' })
    const [chooser] = await Promise.all([page.waitForEvent('filechooser'), picture.getByRole('button', { name: '本地替换' }).click()])
    await chooser.setFiles({ name: 'wash.png', mimeType: 'image/png', buffer: Buffer.from('synthetic image') })
    await expect(picture.getByRole('img', { name: '水洗标/吊牌图' })).toBeVisible()
  }
  await material.getByRole('button', { name: '添加', exact: true }).click()
  const third = material.locator('.product-multi-measure__row').nth(2)
  await third.locator('.n-base-selection').click()
  await third.locator('input').first().fill('棉')
  if (scenario.selectExisting) {
    await page.locator('.n-base-select-option:visible').filter({ hasText: /^棉$/ }).click()
  } else {
    await page.getByText('添加『棉』', { exact: true }).click()
  }
  await third.getByRole('textbox', { name: '面料材质 数值 3' }).fill('20')
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => saved?.attributes?.[0]?.values).toEqual([
    { valueId: '0', name: '聚酯纤维100%' }, { valueId: '77', name: '原始未识别' }, { valueId: '0', name: '棉20%' },
  ])
  if (scenario.selectExisting) expect(saved?.attributePictures).toEqual([{ id: '785', url: 'https://example.test/wash.png', label: '水洗标/吊牌图' }])
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()
  await page.reload()
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  const reopened = dialog.locator('[data-precheck-field="785"]')
  await expect(reopened).toContainText('聚酯纤维')
  await expect(reopened.getByRole('textbox', { name: '面料材质 数值 1' })).toHaveValue('100')
  await expect(reopened.getByRole('textbox', { name: '面料材质 原值 2' })).toHaveValue('原始未识别')
  await expect(reopened).toContainText('棉')
  await expect(reopened.getByRole('textbox', { name: '面料材质 数值 3' })).toHaveValue('20')
  if (scenario.selectExisting) await expect(dialog.getByRole('img', { name: '水洗标/吊牌图' })).toBeVisible()
  await reopened.getByRole('button', { name: '删除面料材质第 3 项' }).click()
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => saved?.attributes?.[0]?.values).toEqual([
    { valueId: '0', name: '聚酯纤维100%' }, { valueId: '77', name: '原始未识别' },
  ])
})

test('列表单删和批删确认后刷新数量及选择', async ({ page }) => {
  await fixtures(page)
  const ids = [firstId, '3760269504500859112', '3760269504500859113']
  let remaining = [...ids]
  const requests: string[][] = []
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false,
  } }))
  await page.route(/\/api\/v1\/products(?:\?.*)?$/, (route) => {
    const url = new URL(route.request().url())
    const includeTotal = url.searchParams.get('includeTotal') !== 'false'
    return route.fulfill({ json: { items: remaining.map((id) => product(id)), total: includeTotal ? remaining.length : null,
      totalIncluded: includeTotal, limit: 20, offset: 0 } })
  })
  await page.route('**/api/v1/products/delete', (route) => {
    const selected = route.request().postDataJSON().productIds as string[]
    requests.push(selected); remaining = remaining.filter((id) => !selected.includes(id))
    return route.fulfill({ json: { deleted: selected, missing: [] } })
  })
  await page.goto('/#/products')
  await expect(page.locator('.pagination-bar')).toContainText('共 3 条')
  const row = page.locator('.n-data-table-tbody tr').filter({ hasText: ids[0] })
  await expect(row.getByRole('button', { name: '编辑', exact: true })).toBeVisible()
  await expect(row.getByRole('button', { name: '导出', exact: true })).toBeVisible()
  page.once('dialog', (confirmation) => confirmation.accept())
  await row.getByRole('button', { name: '删除', exact: true }).click()
  await expect(page.locator('.pagination-bar')).toContainText('共 2 条')
  await expect(row).toHaveCount(0)
  for (const id of ids.slice(1)) await page.locator('.n-data-table-tbody tr').filter({ hasText: id }).locator('.n-checkbox').click()
  await expect(page.getByText('已选 2 项')).toBeVisible()
  page.once('dialog', (confirmation) => confirmation.accept())
  await page.getByRole('button', { name: '批量删除', exact: true }).click()
  await expect(page.locator('.pagination-bar')).toContainText('共 0 条')
  await expect(page.getByText('已选 2 项')).toHaveCount(0)
  expect(requests).toEqual([[ids[0]], ids.slice(1)])
})

test('真实玩具类目的尺寸和年龄旧编码保存重开', async ({ page }) => {
  await fixtures(page)
  let version = 'a'.repeat(64)
  let payload: ProductPatch | null = null
  let sourceAttributes = [
    { id: '2595', name: '适用年龄', values: ['3周岁-6周岁|6周岁-8周岁'],
      valueItems: [{ valueId: '0', name: '3周岁-6周岁|6周岁-8周岁' }] },
    { id: '4738', name: '规格尺寸', values: ['135*205*1m'], valueItems: [{ valueId: '0', name: '135*205*1m' }] },
  ]
  const modules = [48, 49, 50].map((id, index) => ({ id: String(id), prefix: '', suffix: index < 2 ? '*' : '',
    required: true, requiredTips: '该项为必填，请输入', placeholder: '请输入', dataType: 'float', minimum: 1,
    maximum: 10000, precision: 1, units: index === 2 ? [{ label: 'cm', value: '39' },
      { label: 'm', value: '41' }, { label: 'mm', value: '90' }] : [] }))
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: true,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version, specImageGroup: '规格', specImages: [{ id: '11', name: '默认', url: '' }],
    specGroups: [{ index: 0, name: '规格', movable: false, values: [{ id: '11', name: '默认', url: '' }] }],
    skus: [{ skuId: 'sku-1', specIds: ['11'], price: '19.99', stock: 9, enabled: true, merchantCode: '' }],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => {
    if (route.request().method() === 'PATCH') {
      payload = route.request().postDataJSON() as ProductPatch
      for (const item of payload.attributes ?? []) {
        sourceAttributes = sourceAttributes.filter((attribute) => attribute.id !== item.id)
        if (item.values.length) sourceAttributes.push({ id: item.id, name: item.name,
          values: item.values.map((value) => value.name), valueItems: item.values.map((value) => ({ ...value })) })
      }
      version = 'b'.repeat(64)
      return route.fulfill({ json: { version } })
    }
    return route.fulfill({ json: { product: product(firstId), sourceCategoryId: '1000001535', sourceAttributes,
      targetCategory: [], targetAttributes: [],
      skus: [{ sku_id: 'sku-1', sku_name: '规格: 默认', current_price: '19.99', image_rel_path: '', sort_order: 0 }],
      images: [{ image_type: 'main', sort_order: 0, rel_path: '', source_url: image }] } })
  })
  await page.route('**/api/v1/category-lookup/schema/auto', (route) => route.fulfill({ json: {
    shopId: '00000000-0000-4000-8000-000000000111', categoryId: '1000001535', attributes: [
      { id: '2595', label: '适用年龄', required: true, control: 'multi', allowCustom: false, ruleStatus: 'confirmed',
        maxValues: 5, options: [{ label: '3周岁-6周岁', value: '64357' }, { label: '6周岁-8周岁', value: '64359' },
          { label: '8周岁-14周岁', value: '64358' }] },
      { id: '4738', label: '规格尺寸', required: true, control: 'measure', allowCustom: false,
        ruleStatus: 'confirmed', options: [], measureTemplates: [{ id: '53', name: '三脚架长宽高度量衡模板', modules }] },
      { id: '989', label: '尺寸', required: false, control: 'text', allowCustom: false, ruleStatus: 'confirmed', options: [],
        placeholder: '请输入' },
      { id: '810', label: '功能', required: false, control: 'multi', allowCustom: true, ruleStatus: 'confirmed',
        maxValues: 5, options: [{ label: '可拆卸', value: '10445' }, { label: '防误吞', value: '619206' }] },
    ],
  } }))
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  let dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  const ages = dialog.locator('[data-precheck-field="2595"]')
  await expect(ages).toContainText('3周岁-6周岁')
  await expect(ages).toContainText('6周岁-8周岁')
  await expect(dialog.getByRole('textbox', { name: '规格尺寸 1' })).toHaveValue('135')
  await expect(dialog.getByRole('textbox', { name: '规格尺寸 2' })).toHaveValue('205')
  await expect(dialog.getByRole('textbox', { name: '规格尺寸 3' })).toHaveValue('1')
  await expect(dialog.getByRole('textbox', { name: '尺寸', exact: true })).toHaveAttribute('placeholder', '请输入')
  await dialog.getByRole('textbox', { name: '规格尺寸 1' }).fill('11')
  await dialog.getByRole('textbox', { name: '规格尺寸 2' }).fill('22')
  await dialog.getByRole('textbox', { name: '规格尺寸 3' }).fill('22')
  await dialog.locator('[data-precheck-field="4738"] .n-base-selection').click()
  await page.getByText('cm', { exact: true }).last().click()
  await dialog.getByRole('textbox', { name: '尺寸', exact: true }).fill('普通文本尺寸')
  const functions = dialog.locator('[data-precheck-field="810"]')
  await functions.locator('.n-base-selection').click()
  await page.getByText('可拆卸', { exact: true }).click()
  await functions.locator('input').fill('测试定制功能')
  await page.getByText('添加『测试定制功能』', { exact: true }).click()
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => payload?.attributes?.find((item) => item.id === '4738')?.values[0]?.name).toBe('11*22*22cm')
  expect(payload?.attributes?.find((item) => item.id === '2595')?.values).toEqual([
    { valueId: '64357', name: '3周岁-6周岁' }, { valueId: '64359', name: '6周岁-8周岁' },
  ])
  expect(payload?.attributes?.find((item) => item.id === '810')?.values).toEqual([
    { valueId: '10445', name: '可拆卸' }, { valueId: '0', name: '测试定制功能' },
  ])
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()
  await page.reload()
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  await expect(dialog.getByRole('textbox', { name: '规格尺寸 1' })).toHaveValue('11')
  await expect(dialog.getByRole('textbox', { name: '规格尺寸 2' })).toHaveValue('22')
  await expect(dialog.getByRole('textbox', { name: '规格尺寸 3' })).toHaveValue('22')
  await expect(dialog.locator('[data-precheck-field="2595"]')).toContainText('3周岁-6周岁')
  await expect(dialog.locator('[data-precheck-field="2595"]')).toContainText('6周岁-8周岁')
  await expect(dialog.getByRole('textbox', { name: '尺寸', exact: true })).toHaveValue('普通文本尺寸')
  await expect(dialog.getByText('平台规则待核对，原值已保留')).toHaveCount(0)
})

test('真实保暖贴保质期非必填，可选择单位并保存重开', async ({ page }) => {
  await fixtures(page)
  let version = 'a'.repeat(64)
  let payload: ProductPatch | null = null
  let sourceAttributes: Array<{ id: string; name: string; values: string[];
    valueItems: Array<{ valueId: string; name: string }> }> = []
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: true,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version, specImageGroup: '规格', specImages: [{ id: '11', name: '默认', url: '' }],
    specGroups: [{ index: 0, name: '规格', movable: false, values: [{ id: '11', name: '默认', url: '' }] }],
    skus: [{ skuId: 'sku-1', specIds: ['11'], price: '19.99', stock: 9, enabled: true, merchantCode: '' }],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => {
    if (route.request().method() === 'PATCH') {
      payload = route.request().postDataJSON() as ProductPatch
      for (const item of payload.attributes ?? []) {
        sourceAttributes = sourceAttributes.filter((attribute) => attribute.id !== item.id)
        if (item.values.length) sourceAttributes.push({ id: item.id, name: item.name,
          values: item.values.map((value) => value.name), valueItems: item.values.map((value) => ({ ...value })) })
      }
      version = 'b'.repeat(64)
      return route.fulfill({ json: { version } })
    }
    return route.fulfill({ json: { product: product(firstId), sourceCategoryId: '1000009182', sourceAttributes,
      targetCategory: [], targetAttributes: [],
      skus: [{ sku_id: 'sku-1', sku_name: '规格: 默认', current_price: '19.99', image_rel_path: '', sort_order: 0 }],
      images: [{ image_type: 'main', sort_order: 0, rel_path: '', source_url: image }] } })
  })
  await page.route('**/api/v1/category-lookup/schema/auto', (route) => route.fulfill({ json: {
    shopId: '00000000-0000-4000-8000-000000000111', categoryId: '1000009182', attributes: [{
      id: '2988', label: '保质期', required: false, control: 'measure', allowCustom: false,
      ruleStatus: 'confirmed', options: [], measureTemplates: [{ id: '182', name: '天-月-年', modules: [{
        id: '432', prefix: '', suffix: '', required: true, requiredTips: '该项为必填，请输入', placeholder: '请输入',
        dataType: 'float', minimum: null, maximum: null, precision: 3,
        units: [{ label: '天', value: '6' }, { label: '月', value: '7' },
          { label: '年', value: '10' }, { label: '个月', value: '242' }],
        unitRules: [{ unitId: '6', minimum: 1, maximum: 1825 },
          { unitId: '7', minimum: 0.033, maximum: 60.833 }, { unitId: '10', minimum: 0.003, maximum: 5.069 }],
      }] }],
    }],
  } }))
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  let dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  let field = dialog.locator('[data-precheck-field="2988"]')
  await expect(field).toContainText('保质期')
  await expect(field.locator('.n-form-item-label__asterisk')).toHaveCount(0)
  await expect(dialog.getByText('保质期未填写')).toHaveCount(0)
  await field.locator('.n-base-selection').click()
  for (const label of ['天', '月', '年', '个月']) await expect(page.getByText(label, { exact: true }).last()).toBeVisible()
  await page.getByText('天', { exact: true }).last().click()
  await dialog.getByRole('textbox', { name: '保质期 1' }).fill('0')
  await expect(dialog.getByText(/保质期格式无效/u)).toBeVisible()
  await dialog.getByRole('textbox', { name: '保质期 1' }).fill('30')
  await expect(dialog.getByText(/保质期格式无效/u)).toHaveCount(0)
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => payload?.attributes?.find((item) => item.id === '2988')?.values[0]?.name).toBe('30天')
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()
  await page.reload()
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  field = dialog.locator('[data-precheck-field="2988"]')
  await expect(dialog.getByRole('textbox', { name: '保质期 1' })).toHaveValue('30')
  await expect(field.locator('.n-base-selection')).toContainText('天')
})

test('主图拖拽只改草稿，保存读回一致且图片预览 ESC 只关最上层', async ({ page }) => {
  await fixtures(page)
  const urls = ['https://example.test/a.svg', 'https://example.test/b.svg', 'https://example.test/c.svg']
  const detailUrls = ['https://example.test/d1.svg', 'https://example.test/d2.svg', 'https://example.test/d3.svg']
  let savedOrder = [...urls]
  let savedDetailOrder = [...detailUrls]
  let version = 'a'.repeat(64)
  let payload: ProductPatch | null = null
  await page.route('https://example.test/**', (route) => route.fulfill({ status: 200, contentType: 'image/svg+xml',
    body: '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="120"><rect width="120" height="120" fill="gray"/></svg>' }))
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: false,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version, specImageGroup: '规格', specImages: [{ id: '11', name: '默认', url: '' }],
    specGroups: [{ index: 0, name: '规格', movable: false, values: [{ id: '11', name: '默认', url: '' }] }],
    skus: [{ skuId: 'sku-1', specIds: ['11'], price: '19.99', stock: 9, enabled: true, merchantCode: '' }],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => {
    if (route.request().method() === 'PATCH') {
      payload = route.request().postDataJSON() as ProductPatch
      savedOrder = payload.mainImages ?? savedOrder
      savedDetailOrder = payload.detailImages ?? savedDetailOrder
      version = 'b'.repeat(64)
      return route.fulfill({ json: { version } })
    }
    return route.fulfill({ json: { product: product(firstId), sourceCategoryId: null, sourceAttributes: [],
      skus: [{ sku_id: 'sku-1', sku_name: '规格: 默认', current_price: '19.99', image_rel_path: '', sort_order: 0 }],
      images: [
        ...savedOrder.map((source_url, sort_order) => ({ image_type: 'main', sort_order, rel_path: '', source_url })),
        ...savedDetailOrder.map((source_url, sort_order) => ({ image_type: 'detail', sort_order, rel_path: '', source_url })),
      ] } })
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  let dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '图文信息' }).click()
  let cards = dialog.locator('.product-preview__image-section').first().locator('.product-image-list__card')
  await cards.first().dragTo(cards.nth(2))
  await expect(cards.first().locator('img')).toHaveAttribute('src', /b\.svg/)
  let detailCards = dialog.locator('.product-preview__image-section').nth(1).locator('.product-image-list__card')
  await detailCards.first().dragTo(detailCards.nth(2))
  await expect(detailCards.first().locator('img')).toHaveAttribute('src', /d2\.svg/)
  await expect(page.locator('.n-image-preview-container')).toHaveCount(0)
  page.once('dialog', (confirmation) => confirmation.accept())
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '图文信息' }).click()
  cards = dialog.locator('.product-preview__image-section').first().locator('.product-image-list__card')
  await expect(cards.first().locator('img')).toHaveAttribute('src', /a\.svg/)
  detailCards = dialog.locator('.product-preview__image-section').nth(1).locator('.product-image-list__card')
  await expect(detailCards.first().locator('img')).toHaveAttribute('src', /d1\.svg/)

  await dialog.getByRole('tab', { name: '基本信息' }).click()
  await dialog.getByRole('textbox', { name: '商品标题' }).fill('未保存标题')
  await dialog.getByRole('tab', { name: '图文信息' }).click()
  await cards.first().locator('img').click()
  await expect(page.locator('.n-image-preview-container')).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(page.locator('.n-image-preview-container')).not.toBeVisible()
  await expect(dialog).toBeVisible()
  await dialog.getByRole('tab', { name: '基本信息' }).click()
  await expect(dialog.getByRole('textbox', { name: '商品标题' })).toHaveValue('未保存标题')
  page.once('dialog', (confirmation) => confirmation.dismiss())
  await page.keyboard.press('Escape')
  await expect(dialog).toBeVisible()

  await dialog.getByRole('tab', { name: '图文信息' }).click()
  await cards.first().dragTo(cards.nth(2))
  await detailCards.first().dragTo(detailCards.nth(2))
  const actionLayout = await cards.evaluateAll((items) => items.map((card) => {
    const bounds = card.getBoundingClientRect()
    const buttons = [...card.querySelectorAll('button')].map((button) => button.getBoundingClientRect())
    return { contained: buttons.every((button) => button.left >= bounds.left - 1 && button.right <= bounds.right + 1),
      overlap: buttons.some((button, index) => buttons.slice(index + 1).some((other) =>
        button.left < other.right && button.right > other.left && button.top < other.bottom && button.bottom > other.top)) }
  }))
  expect(actionLayout.every((item) => item.contained && !item.overlap)).toBe(true)
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => payload?.mainImages).toEqual([urls[1], urls[2], urls[0]])
  await expect.poll(() => payload?.detailImages).toEqual([detailUrls[1], detailUrls[2], detailUrls[0]])
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()
  await page.reload()
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '图文信息' }).click()
  await expect(dialog.locator('.product-preview__image-section').first().locator('img').first()).toHaveAttribute('src', /b\.svg/)
  await expect(dialog.locator('.product-preview__image-section').nth(1).locator('img').first()).toHaveAttribute('src', /d2\.svg/)
})

test('连续保存后旧 revision 晚返回不会恢复旧缺项，刷新仍读取新结果', async ({ page }) => {
  await fixtures(page)
  let version = 'a'.repeat(64)
  let title = '厨房收纳盒 · 隔离测试商品'
  let runCount = 0
  let saveCount = 0
  let lateRevisionSent = false
  const issue = { productId: firstId, title, status: 'needs_completion', issues: ['品牌未填写'],
    issueDetails: [{ code: 'attribute_missing', message: '品牌未填写', tab: 'attributes', fieldId: '502' }] }
  const ready = { productId: firstId, title: '第二次保存标题', status: 'ready', issues: [], issueDetails: [] }
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: true, autoPrecheck: true,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version, specImageGroup: '规格', specImages: [{ id: '11', name: '默认', url: '' }],
    specGroups: [{ index: 0, name: '规格', movable: false, values: [{ id: '11', name: '默认', url: '' }] }],
    skus: [{ skuId: 'sku-1', specIds: ['11'], price: '19.99', stock: 9, enabled: true, merchantCode: '' }],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => {
    if (route.request().method() === 'PATCH') {
      const body = route.request().postDataJSON() as ProductPatch
      title = body.title ?? title
      saveCount++
      version = saveCount > 1 ? 'c'.repeat(64) : 'b'.repeat(64)
      return route.fulfill({ json: { version, precheckRevision: saveCount + 1 } })
    }
    return route.fulfill({ json: { product: { ...product(firstId), title }, sourceCategoryId: '100', sourceAttributes: [],
      skus: [{ sku_id: 'sku-1', sku_name: '规格: 默认', current_price: '19.99', image_rel_path: '', sort_order: 0 }],
      images: [{ image_type: 'main', sort_order: 0, rel_path: '', source_url: image }] } })
  })
  await page.route('**/api/v1/category-lookup/schema/auto', (route) => route.fulfill({ json: {
    shopId: '00000000-0000-4000-8000-000000000111', categoryId: '100',
    attributes: [{ id: '502', label: '品牌', required: true, options: [], control: 'text',
      allowCustom: false, ruleStatus: 'confirmed' }],
  } }))
  await page.route('**/api/v1/prechecks/run', (route) => {
    runCount++
    return route.fulfill({ json: { missing: [], items: [{ productId: firstId, revision: runCount + 1, state: 'pending',
      result: null, error: null, updatedAt: `2026-11-05T00:00:0${runCount}Z` }] } })
  })
  await page.route('**/api/v1/prechecks/query', (route) => {
    if (!saveCount) return route.fulfill({ json: { items: [{ productId: firstId, revision: 1, state: 'done', result: issue,
      error: null, updatedAt: '2026-11-05T00:00:00Z' }] } })
    if (saveCount === 1) return route.fulfill({ json: { items: [{ productId: firstId, revision: 2, state: 'running', result: null,
      error: null, updatedAt: '2026-11-05T00:00:02Z' }] } })
    if (!lateRevisionSent) {
      lateRevisionSent = true
      return route.fulfill({ json: { items: [{ productId: firstId, revision: 2, state: 'done', result: issue,
        error: null, updatedAt: '2026-11-05T00:00:04Z' }] } })
    }
    return route.fulfill({ json: { items: [{ productId: firstId, revision: 3, state: 'done', result: ready,
      error: null, updatedAt: '2026-11-05T00:00:05Z' }] } })
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '商品属性' }).click()
  await expect(dialog.getByText('自动预检待处理：品牌未填写')).toBeVisible()
  const precheckStatus = dialog.locator('.product-preview__missing')
  await dialog.getByRole('textbox', { name: '品牌' }).fill('测试品牌')
  await expect(precheckStatus).not.toContainText('品牌未填写')
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect(precheckStatus).toContainText('预检中')

  await dialog.getByRole('tab', { name: '基本信息' }).click()
  await dialog.getByRole('textbox', { name: '商品标题' }).fill('第二次保存标题')
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => saveCount).toBe(2)
  expect(runCount).toBe(0)
  await expect(precheckStatus).toContainText('排队中')
  await expect(precheckStatus).not.toContainText('品牌未填写')
  await expect(dialog.getByText('自动预检：已通过')).toBeVisible({ timeout: 7_000 })
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()
  await page.reload()
  await expect(page.getByRole('button', { name: `${firstId} 预检通过` })).toBeVisible()
})

test('自动预检的结果在列表和商品中显示具体待完善项', async ({ page }) => {
  await fixtures(page)
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: true, autoPrecheck: true,
  } }))
  await page.route('**/api/v1/prechecks/query', (route) => route.fulfill({ json: { items: [{
    productId: firstId, revision: 1, state: 'done', error: null, updatedAt: '2026-11-03T00:00:00Z',
    result: { productId: firstId, title: '厨房收纳盒', status: 'needs_completion', issues: ['品牌未填写'],
      issueDetails: [{ code: 'attribute_missing', message: '品牌未填写', tab: 'attributes', fieldId: '502' }] },
  }] } }))
  await page.goto('/#/products')
  const row = page.locator('.n-data-table-tbody tr').first()
  await expect(row.getByText('待完善 1 项', { exact: true })).toBeVisible()
  await row.getByRole('button', { name: '编辑' }).click()
  await expect(page.getByRole('dialog').getByText('自动预检待处理：品牌未填写')).toBeVisible()
})

test('商品库展示当前类目 SKU 规则，未获取时不冒充通过', async ({ page }) => {
  await fixtures(page)
  let ready = false
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: true, autoPrecheck: true, skuRulePrecheck: true,
  } }))
  await page.route('**/api/v1/prechecks/query', (route) => route.fulfill({ json: { items: [{
    productId: firstId, revision: ready ? 2 : 1, state: 'done', error: null,
    updatedAt: ready ? '2026-11-29T00:00:02Z' : '2026-11-29T00:00:01Z',
    result: ready ? { productId: firstId, title: '厨房收纳盒', status: 'ready', issues: [], issueDetails: [],
      skuRuleShopName: '测试店', skuCheck: { schemaVersion: 1, categoryId: '1000008509', status: 'verified', dimensions: [
        { sourceName: '尺码', platformName: '尺码大小', platformId: '4704', required: true, allowCustom: false,
          values: [{ name: '均码', status: 'standard', optionId: '38314' }] },
      ] } } : { productId: firstId, title: '厨房收纳盒', status: 'failed', issues: ['SKU 规格规则尚未获取'],
      issueDetails: [{ code: 'sku_rule_unknown', message: 'SKU 规格规则尚未获取', tab: 'sku', fieldId: 'specGroups' }] },
  }] } }))
  await page.goto('/#/products')
  const row = page.locator('.n-data-table-tbody tr').first()
  await expect(row.getByRole('button', { name: `${firstId} SKU规则待获取` })).toBeVisible()
  await row.getByRole('button', { name: `${firstId} SKU规则待获取` }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog).toContainText('SKU 规格规则尚未获取')
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()
  ready = true
  await page.reload()
  await expect(row.getByRole('button', { name: `${firstId} 预检通过` })).toBeVisible()
  await row.getByRole('button', { name: '编辑' }).click()
  const rules = page.getByTestId('listing-sku-rules')
  await rules.locator('summary').click()
  await expect(rules).toContainText('测试店')
  await expect(rules).toContainText('尺码大小')
  await expect(rules).toContainText('不可自定义')
  await expect(rules).toContainText('均码')
})

test('启用 SKU 检查后旧通过结果只提示待预检，点击时才入队', async ({ page }) => {
  await fixtures(page)
  let queued = false
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: false, importProducts: false,
    autoPrecheck: true, skuRulePrecheck: true,
  } }))
  await page.route('**/api/v1/prechecks/query', (route) => route.fulfill({ json: { items: [{
    productId: firstId, revision: queued ? 2 : 1, state: queued ? 'pending' : 'done', error: null,
    updatedAt: '2026-11-30T00:00:01Z', result: queued ? null : {
      productId: firstId, title: '厨房收纳盒', status: 'ready', issues: [], issueDetails: [],
    },
  }] } }))
  await page.route('**/api/v1/listing-readiness/query', (route) => route.fulfill({ json: { reports: [{
    productId: firstId, version: 'a'.repeat(64), groupId: null, shopId: '101', shopName: '旧上架检查',
    stage: 'check', status: 'ready', observedAt: '2026-11-29T00:00:00Z', stale: false, issues: [],
    skuCheck: { schemaVersion: 1, categoryId: '1000008509', status: 'verified', dimensions: [{
      sourceName: '尺码', platformName: '尺码大小', platformId: '4704', required: true, allowCustom: false,
      values: [{ name: '均码', status: 'standard', optionId: '38314' }],
    }] },
  }] } }))
  await page.route('**/api/v1/prechecks/run', (route) => {
    queued = true
    return route.fulfill({ json: { items: [{ productId: firstId, revision: 2, state: 'pending',
      result: null, error: null, updatedAt: '2026-11-30T00:00:01Z' }], missing: [] } })
  })
  await page.goto('/#/products')
  const row = page.locator('.n-data-table-tbody tr').first()
  await expect(row.getByRole('button', { name: `${firstId} SKU待预检` })).toBeVisible()
  expect(queued).toBe(false)
  await row.getByRole('button', { name: '编辑' }).click()
  await expect(page.getByRole('dialog')).toContainText('原预检已通过；SKU 尚未检查')
  await expect(page.getByTestId('listing-sku-rules')).toHaveCount(0)
  await page.getByRole('dialog').getByRole('button', { name: '关闭', exact: true }).click()
  await row.getByRole('button', { name: `${firstId} SKU待预检` }).click()
  await expect.poll(() => queued).toBe(true)
})

test('设备结果暂未确认时保留等待状态，补传后显示实际预检结果', async ({ page }) => {
  await fixtures(page)
  let received = false
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: false, autoPrecheck: true,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version: 'a'.repeat(64), specImageGroup: '规格', specImages: [], specGroups: [], skus: [],
  } }))
  await page.route('**/api/v1/prechecks/query', (route) => route.fulfill({ json: { items: [{
    productId: firstId, revision: 1, state: received ? 'done' : 'running', error: null,
    waitingForWorker: !received, updatedAt: received ? '2026-11-10T00:00:02Z' : '2026-11-10T00:00:01Z',
    result: received ? { productId: firstId, title: '测试商品', status: 'ready', issues: [], issueDetails: [] } : null,
  }] } }))
  await page.goto('/#/products')
  const row = page.locator('.n-data-table-tbody tr').first()
  await expect(row.getByText('等待设备结果', { exact: true })).toBeVisible()
  await row.getByRole('button', { name: '编辑' }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByText('自动预检：等待设备结果')).toBeVisible()
  received = true
  await expect(dialog.getByText('自动预检：已通过')).toBeVisible({ timeout: 7_000 })
  await expect(row.getByText('预检通过', { exact: true })).toBeVisible()
})

test('拼多多无推荐时可以手动选择类目并保存', async ({ page }) => {
  await fixtures(page)
  const shop = '00000000-0000-4000-8000-000000000111'
  let payload: Record<string, unknown> | null = null
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: true,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version: 'a'.repeat(64), specImageGroup: '', specImages: [], skus: [],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => {
    if (route.request().method() === 'PATCH') {
      payload = route.request().postDataJSON() as Record<string, unknown>
      return route.fulfill({ json: { version: 'b'.repeat(64) } })
    }
    return route.fulfill({ json: { product: product(firstId, 'pinduoduo'), skus: [], images: [] } })
  })
  await page.route('**/api/v1/category-lookup/predict', (route) => route.fulfill({ json: {
    status: 'no_recommendation', sourceVersion: 'a'.repeat(64), missing: [], shopId: shop,
    recommendedId: null, candidates: [],
  } }))
  await page.route('**/api/v1/category-lookup/tree', (route) => route.fulfill({ json: {
    shopId: shop, parentId: '0', items: [{ id: '100', name: '收纳用品', isLeaf: true, enabled: true }], fromCache: true,
  } }))
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('button', { name: '预检类目' }).click()
  await expect(dialog.getByText('未找到推荐类目，请手动选择')).toBeVisible()
  await dialog.getByRole('textbox', { name: '抖店类目' }).click()
  const categoryDialog = page.getByRole('dialog', { name: '选择抖店类目' })
  await categoryDialog.getByRole('button', { name: '收纳用品', exact: true }).click()
  await categoryDialog.getByRole('button', { name: '确认' }).click()
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => payload).toMatchObject({ expectedVersion: 'a'.repeat(64),
    category: [{ id: '100', name: '收纳用品' }] })
})

test('编辑商品保存原包字段，规格图在两个页签共用', async ({ page }) => {
  await fixtures(page)
  let title = '原商品标题', edited = false
  let payload: Record<string, unknown> | null = null
  await page.route('https://example.test/**', (route) => route.fulfill({ status: 200, contentType: 'image/svg+xml',
    body: '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="120"><rect width="120" height="120" fill="gray"/></svg>' }))
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: true,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version: 'a'.repeat(64), specImageGroup: '',
    specImages: [{ id: '9007199254740993123', name: '白色', url: 'https://example.test/white.jpg' }],
    skus: [{ skuId: 'sku-1', specIds: ['11', '22'], price: '19.99', stock: 999, enabled: true, merchantCode: '' }],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => {
    if (route.request().method() === 'PATCH') {
      payload = route.request().postDataJSON() as Record<string, unknown>
      title = String(payload.title ?? title); edited = true
      return route.fulfill({ json: { version: 'b'.repeat(64) } })
    }
    return route.fulfill({ json: { product: { ...product(firstId), title, title_status: edited ? '完整UU | 商品库已修改' : '' },
      sourceCategoryId: '100', sourceAttributes: [],
      skus: [{ sku_id: 'sku-1', sku_name: '颜色: 白色 / 尺码: 均码', current_price: '19.99', image_rel_path: '', sort_order: 0 }],
      images: [{ image_type: 'main', sort_order: 0, rel_path: '', source_url: 'https://example.test/main.jpg' }] } })
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  const titleInput = dialog.getByRole('textbox', { name: '商品标题' })
  await expect(titleInput).toBeEditable()
  await titleInput.fill('修改后的商品')
  await dialog.getByRole('tab', { name: '图文信息' }).click()
  await dialog.locator('.product-preview__image-section').nth(2).getByRole('button', { name: '更换链接', exact: true }).click()
  await confirmImageLink(page, 'https://example.test/new-white.jpg')
  await dialog.getByRole('tab', { name: '规格与 SKU' }).click()
  await expect(dialog.getByRole('switch', { name: '颜色规格图开关' })).toBeChecked()
  const skuImage = dialog.getByRole('img', { name: '白色规格图片' })
  await expect(skuImage).toHaveAttribute('src', 'https://example.test/new-white.jpg')
  await skuImage.click()
  const preview = page.locator('.n-image-preview-container')
  await expect(preview).toBeVisible()
  await expect(preview.locator('img.n-image-preview')).toHaveAttribute('src', 'https://example.test/new-white.jpg')
  await preview.locator('.n-image-preview-overlay').click({ position: { x: 10, y: 10 } })
  await expect(preview).not.toBeVisible()
  await dialog.getByRole('button', { name: '更换白色规格图片' }).click()
  await confirmImageLink(page, 'https://example.test/final-white.jpg')
  await expect(skuImage).toHaveAttribute('src', 'https://example.test/final-white.jpg')
  await dialog.getByRole('textbox', { name: 'SKU 价格' }).fill('25.50')
  await dialog.getByRole('textbox', { name: 'SKU 库存' }).fill('8')
  const merchantCode = dialog.getByRole('textbox', { name: 'SKU 商家编码' })
  await merchantCode.fill('sku-001')
  await expect(merchantCode).toHaveValue('sku-001')
  await dialog.getByRole('switch', { name: 'SKU 上架状态' }).click()
  await expect(merchantCode).toHaveValue('sku-001')
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => payload).not.toBeNull()
  expect(payload).toMatchObject({ expectedVersion: 'a'.repeat(64), title: '修改后的商品',
    specImages: [{ specId: '9007199254740993123', url: 'https://example.test/final-white.jpg' }],
    skus: [{ specIds: ['11', '22'], price: '25.50', stock: 8, merchantCode: 'sku-001', enabled: false }] })
  await expect(dialog.getByText('已修改', { exact: true })).toBeVisible()
})

test('只修改 SKU 商家编码后立即保存，仍按原 SKU 写入', async ({ page }) => {
  await fixtures(page)
  let payload: Record<string, unknown> | null = null
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: false,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version: 'a'.repeat(64), specImageGroup: '', specImages: [],
    skus: [{ skuId: 'sku-1', specIds: ['11', '22'], price: '19.99', stock: 999, enabled: true, merchantCode: '' }],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => {
    if (route.request().method() === 'PATCH') {
      payload = route.request().postDataJSON() as Record<string, unknown>
      return route.fulfill({ json: { version: 'b'.repeat(64) } })
    }
    return route.fulfill({ json: { product: product(firstId), sourceCategoryId: '100', sourceAttributes: [],
      skus: [{ sku_id: 'sku-1', sku_name: '白色', current_price: '19.99', image_rel_path: '', sort_order: 0 }], images: [] } })
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '规格与 SKU' }).click()
  const code = dialog.getByRole('textbox', { name: 'SKU 商家编码' })
  await expect(code).toBeEditable()
  await code.fill('SY-CODE-001')
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => payload).toMatchObject({ skus: [{ specIds: ['11', '22'], merchantCode: 'SY-CODE-001' }] })
})

test('切换规格图的组会置顶，图片与对应规格一起保存', async ({ page }) => {
  await fixtures(page)
  let payload: Record<string, unknown> | null = null
  await page.route('https://example.test/**', (route) => route.fulfill({ status: 200, contentType: 'image/svg+xml',
    body: '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="120"><rect width="120" height="120" fill="gray"/></svg>' }))
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: false,
  } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version: 'a'.repeat(64), specImageGroup: '',
    specImages: [{ id: '11', name: '黑色', url: 'https://example.test/black.jpg' },
      { id: '12', name: '白色', url: '' }],
    specGroups: [
      { index: 0, name: '规格（2）', movable: false, values: [{ id: '11', name: '黑色', url: 'https://example.test/black.jpg' },
        { id: '12', name: '白色', url: '' }] },
      { index: 1, name: '款式', movable: true, values: [{ id: '21', name: '长款', url: '' },
        { id: '22', name: '短款', url: '' }] },
    ],
    skus: [{ skuId: 'sku-1', specIds: ['11', '21'], price: '19.99', stock: 999, enabled: true, merchantCode: '' },
      { skuId: 'sku-2', specIds: ['12', '22'], price: '19.99', stock: 0, enabled: false, merchantCode: '' }],
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => {
    if (route.request().method() === 'PATCH') {
      payload = route.request().postDataJSON() as Record<string, unknown>
      return route.fulfill({ json: { version: 'b'.repeat(64) } })
    }
    return route.fulfill({ json: { product: product(firstId),
      skus: [{ sku_id: 'sku-1', sku_name: '规格: 黑色 / 款式: 长款', current_price: '19.99', image_rel_path: '', sort_order: 0 },
        { sku_id: 'sku-2', sku_name: '规格: 白色 / 款式: 短款', current_price: '19.99', image_rel_path: '', sort_order: 1 }],
      images: [] } })
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '规格与 SKU' }).click()
  await expect(dialog.getByRole('switch', { name: '规格规格图开关' })).toBeChecked()
  await expect(dialog.getByRole('img', { name: '黑色规格图片' }))
    .toHaveAttribute('src', 'https://example.test/black.jpg')
  page.once('dialog', (confirmation) => confirmation.dismiss())
  await dialog.getByRole('switch', { name: '款式规格图开关' }).click()
  await expect(dialog.locator('.product-preview__axis').first().getByRole('textbox', { name: '规格类型' })).toHaveValue('规格')
  await expect(dialog.getByRole('switch', { name: '规格规格图开关' })).toBeChecked()
  page.once('dialog', (confirmation) => confirmation.accept())
  await dialog.getByRole('switch', { name: '款式规格图开关' }).click()
  await expect(dialog.locator('.product-preview__axis').first().getByRole('textbox', { name: '规格类型' })).toHaveValue('款式')
  await expect(dialog.getByRole('switch', { name: '规格规格图开关' })).not.toBeChecked()
  await dialog.getByRole('button', { name: '更换长款规格图片' }).click()
  await confirmImageLink(page, 'https://example.test/long.jpg')
  await dialog.getByRole('tab', { name: '图文信息' }).click()
  await expect(dialog.getByText('长款', { exact: true })).toBeVisible()
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => payload).not.toBeNull()
  expect(payload).toMatchObject({ specImageGroupIndex: 1, specImages: [{ specId: '21', url: 'https://example.test/long.jpg' }] })
  expect(payload).not.toHaveProperty('skus')
})

test('规格增改会生成新 SKU，保留原有稀疏组合和来源 ID', async ({ page }) => {
  await fixtures(page)
  await page.addInitScript(() => { window.prompt = () => { throw new Error('prompt is unavailable') } })
  let payload: ProductPatch | null = null
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: false,
  } }))
  await page.route('**/api/v1/products/' + firstId + '/edit', (route) => route.fulfill({ json: {
    version: 'a'.repeat(64), specImageGroup: '颜色', specImages: [],
    specGroups: [
      { index: 0, name: '颜色', movable: false, values: [{ id: '11', name: '黑色', url: '' }, { id: '12', name: '白色', url: '' }] },
      { index: 1, name: '尺码', movable: true, values: [{ id: '21', name: '大', url: '' }, { id: '22', name: '小', url: '' }] },
    ],
    skus: [{ skuId: 'sku-1', specIds: ['11', '21'], price: '19.99', stock: 9, enabled: true, merchantCode: 'first' },
      { skuId: 'sku-2', specIds: ['12', '22'], price: '21.99', stock: 0, enabled: false, merchantCode: 'second' }],
  } }))
  await page.route('**/api/v1/products/' + firstId, (route) => {
    if (route.request().method() === 'PATCH') {
      payload = route.request().postDataJSON() as ProductPatch
      return route.fulfill({ json: { version: 'b'.repeat(64) } })
    }
    return route.fulfill({ json: { product: product(firstId), skus: [
      { sku_id: 'sku-1', sku_name: '颜色: 黑色 / 尺码: 大', current_price: '19.99', image_rel_path: '', sort_order: 0 },
      { sku_id: 'sku-2', sku_name: '颜色: 白色 / 尺码: 小', current_price: '21.99', image_rel_path: '', sort_order: 1 },
    ], images: [] } })
  })
  await page.goto('/#/products')
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '规格与 SKU' }).click()
  await expect(dialog.getByRole('button', { name: '添加规格类型' })).toBeEnabled()
  await dialog.locator('.product-preview__axis').first().getByRole('button', { name: '下移' }).click()
  await expect(dialog.locator('.product-preview__axis').first().getByRole('textbox', { name: '规格类型' })).toHaveValue('尺码')
  await dialog.locator('.product-preview__axis').nth(1).getByRole('button', { name: '上移' }).click()
  await expect(dialog.locator('.product-preview__axis').first().getByRole('textbox', { name: '规格类型' })).toHaveValue('颜色')
  await dialog.getByLabel('颜色规格值').first().fill('深黑色')
  await dialog.getByRole('button', { name: '添加规格值' }).first().click()
  await page.getByLabel('规格值名称').fill('取消的规格值')
  await page.keyboard.press('Escape')
  await expect(page.getByLabel('规格值名称')).not.toBeVisible()
  await expect(dialog.getByLabel('颜色规格值').first()).toHaveValue('深黑色')
  await dialog.getByRole('button', { name: '添加规格值' }).first().click()
  await page.getByLabel('规格值名称').fill('红色')
  await page.getByRole('button', { name: '添加', exact: true }).click()
  await expect(dialog.locator('.n-data-table-tbody .n-data-table-tr')).toHaveCount(4)
  await dialog.getByRole('button', { name: '添加规格类型' }).click()
  await page.getByLabel('规格类型名称').fill('包装')
  await page.getByLabel('第一个规格值').fill('常规')
  await page.getByRole('button', { name: '添加', exact: true }).click()
  await expect(dialog.locator('.product-preview__axis')).toHaveCount(3)
  await expect(dialog.locator('.n-data-table-tbody .n-data-table-tr')).toHaveCount(4)
  await dialog.getByLabel('SKU 价格').nth(2).fill('25.00')
  await dialog.getByLabel('SKU 价格').nth(3).fill('26.00')
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => payload).not.toBeNull()
  const structure = payload!.specStructure!
  expect(structure.groups[0].values.map((value) => value.name)).toEqual(['深黑色', '白色', '红色'])
  expect(structure.groups[2]).toMatchObject({ sourceIndex: null, name: '包装', values: [{ name: '常规' }] })
  const addedDimension = structure.groups[2].values[0].id
  expect(structure.skus).toHaveLength(4)
  expect(structure.skus[0]).toMatchObject({ sourceSpecIds: ['11', '21'], specIds: ['11', '21', addedDimension],
    price: '19.99', stock: '9', merchantCode: 'first', enabled: true })
  expect(structure.skus[1]).toMatchObject({ sourceSpecIds: ['12', '22'], enabled: false, stock: '0' })
  expect(structure.skus[2]).toMatchObject({ sourceSpecIds: null, price: '25.00', stock: '0' })
  expect(structure.skus[2].specIds[0]).toMatch(/^local-/)
  expect(structure.skus.map((row) => row.specIds.slice(0, 2).join('_'))).not.toContain('11_22')
  expect(structure.skus.map((row) => row.specIds.slice(0, 2).join('_'))).not.toContain('12_21')
})

test('SKU 表按规格分组展示，价格定位和保存仍对应原 SKU', async ({ page }) => {
  await fixtures(page)
  let payload: ProductPatch | null = null
  const combinations: Array<['black' | 'leopard', number]> = [
    ['leopard', 37], ['leopard', 36], ['black', 35], ['leopard', 39], ['black', 40], ['black', 38],
    ['leopard', 40], ['leopard', 38], ['black', 37], ['black', 36], ['leopard', 35], ['black', 39],
  ]
  const rows = combinations.map(([color, size]) => ({ skuId: `sku-${color}${size}`,
    specIds: [color === 'black' ? '11' : '12', String(size - 14)],
    name: `颜色: ${color === 'black' ? '黑色' : '豹纹'} / 尺码: ${size}`,
    price: color === 'leopard' && size === 35 ? '' : `${size + (color === 'black' ? 0 : 10)}.00`,
    stock: size + (color === 'black' ? 0 : 10),
  }))
  await page.route('**/api/v1/capabilities', (route) => route.fulfill({ json: {
    groupWrites: true, export: true, productEdit: true, importProducts: false, categoryLookup: false, autoPrecheck: true,
  } }))
  await page.route('**/api/v1/prechecks/query', (route) => route.fulfill({ json: { items: [{
    productId: firstId, revision: 1, state: 'done', error: null, updatedAt: '2026-11-08T00:00:00Z',
    result: { productId: firstId, title: '测试商品', status: 'needs_completion', issues: ['第 11 个 SKU 价格无效'],
      issueDetails: [{ code: 'sku_price_invalid', message: '第 11 个 SKU 价格无效', tab: 'sku',
        fieldId: 'price', skuIndex: 10, skuId: 'sku-leopard35' }] },
  }] } }))
  await page.route('**/api/v1/prechecks/run', (route) => route.fulfill({ json: { missing: [], items: [{
    productId: firstId, revision: 2, state: 'pending', result: null, error: null, updatedAt: '2026-11-08T00:00:01Z',
  }] } }))
  await page.route(`**/api/v1/products/${firstId}/edit`, (route) => route.fulfill({ json: {
    version: 'a'.repeat(64), specImageGroup: '颜色', specImages: [],
    specGroups: [
      { index: 0, name: '颜色', movable: false, values: [{ id: '11', name: '黑色', url: '' }, { id: '12', name: '豹纹', url: '' }] },
      { index: 1, name: '尺码', movable: true, values: Array.from({ length: 6 }, (_, i) => ({ id: String(21 + i), name: String(35 + i), url: '' })) },
    ],
    skus: rows.map(({ skuId, specIds, price, stock }) => ({ skuId, specIds, price, stock, enabled: true, merchantCode: '' })),
  } }))
  await page.route(`**/api/v1/products/${firstId}`, (route) => {
    if (route.request().method() === 'PATCH') {
      payload = route.request().postDataJSON() as ProductPatch
      return route.fulfill({ json: { version: 'b'.repeat(64) } })
    }
    return route.fulfill({ json: { product: product(firstId), skus: rows.map((row, index) => ({
      sku_id: row.skuId, sku_name: row.name, current_price: row.price || null, image_rel_path: '', sort_order: index,
    })), images: [{ image_type: 'main', sort_order: 0, rel_path: '', source_url: image }] } })
  })
  await page.goto('/#/products')
  await expect(page.getByText('待完善 1 项', { exact: true }).first()).toBeVisible()
  await page.getByRole('button', { name: '编辑', exact: true }).first().click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('tab', { name: '规格与 SKU' }).click()
  const tableRows = dialog.locator('.n-data-table-tbody .n-data-table-tr')
  await expect(tableRows).toHaveCount(12)
  for (const [index, color] of [[0, '黑色'], [6, '豹纹']] as const) {
    const groupCell = tableRows.nth(index).locator('.n-data-table-td').first()
    await expect(groupCell).toHaveText(color)
    await expect(groupCell).toHaveAttribute('rowspan', '6')
  }
  for (let index = 0; index < 12; index++) {
    const color = index < 6 ? 'black' : 'leopard'
    const size = 35 + index % 6
    const offset = index % 6 === 0 ? 1 : 0
    const row = tableRows.nth(index)
    await expect(row.locator('.n-data-table-td').nth(offset)).toHaveText(String(size))
    await expect(row.locator('.n-data-table-td').nth(offset + 3)).toHaveText(`sku-${color}${size}`)
    await expect(row.getByRole('textbox', { name: 'SKU 库存' })).toHaveValue(String(size + (color === 'black' ? 0 : 10)))
    await expect(row.getByRole('textbox', { name: `第 ${index + 1} 个 SKU 价格` }))
      .toHaveValue(color === 'leopard' && size === 35 ? '' : `${size + (color === 'black' ? 0 : 10)}.00`)
  }
  await expect(dialog.getByRole('status')).toContainText('第 7 个 SKU 价格无效')
  await dialog.getByRole('button', { name: '定位问题' }).click()
  const missingPrice = dialog.locator('[data-precheck-sku-id="sku-leopard35"] input')
  await expect(missingPrice).toBeFocused()
  await missingPrice.fill('45.00')
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => payload).not.toBeNull()
  expect(payload?.skus).toEqual([{ specIds: ['12', '21'], price: '45.00' }])
  expect(payload).not.toHaveProperty('specStructure')
})

test('同一分类多任务显示各自进度，统一账本关闭旧自动移组入口', async ({ page }) => {
  await fixtures(page)
  await page.route('**/api/v1/capabilities', route => route.fulfill({ json: {
    groupWrites: true, aiWorkflow: true, productEdit: true, permissions: ['product.read', 'product.update'],
  } }))
  await page.route('**/api/v1/products?*', route => route.fulfill({ json: {
    items: [{ ...product(firstId), group_name: '收纳' }], total: 1, totalIncluded: true, limit: 20, offset: 0,
  } }))
  await page.route('**/api/v1/ai-workflow/query', route => route.fulfill({ json: { items: [{
    productId: firstId, stageGroupName: '收纳', status: 'review', history: [],
    ledgerTasks: [
      { label: '改图', taskId: 'image-1', state: 'completed' },
      { label: '补属性', taskId: 'attr-1', state: 'review', reason: '材质待核实' },
    ],
  }] } }))
  await page.goto('/#/products')
  const row = page.locator('.n-data-table-tbody tr').filter({ hasText: firstId })
  await row.getByRole('button', { name: firstId + ' AI 已完成 1 · 待人工 1' }).click()
  const dialog = page.getByRole('dialog').filter({ hasText: 'AI 处理记录' })
  for (const value of ['当前分组 收纳', '改图 · 已完成', '补属性 · 待人工', '材质待核实', 'image-1', 'attr-1'])
    await expect(dialog).toContainText(value)
  await dialog.getByRole('button', { name: '关闭', exact: true }).last().click()
  for (const name of ['自动分组', 'AI 处理规则', '上架分组规则'])
    await expect(page.getByRole('button', { name, exact: true })).toHaveCount(0)
})
