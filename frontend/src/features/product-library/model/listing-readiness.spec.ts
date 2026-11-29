import { describe, expect, it } from 'vitest'
import { currentListingIssues, listingCheckView, listingFocus, type ListingReport, type ListingSkuCheck } from './listing-readiness'

function report(value: Partial<ListingReport> = {}): ListingReport {
  return { productId: 'manual:12345678', version: 'a'.repeat(64), groupId: '12345678-1234-1234-1234-123456789012',
    shopId: '101', shopName: '测试店', stage: 'check', status: 'blocked', observedAt: '2026-11-22T00:00:00Z',
    issues: [{ kind: 'product', code: 'missing_attribute', message: '缺少材质', tab: 'attributes', fieldId: '20' }],
    stale: false, ...value }
}

const checkedSku: ListingSkuCheck = { schemaVersion: 1, categoryId: '1000008509', status: 'verified', dimensions: [
  { sourceName: '尺码', platformName: '尺码大小', platformId: '4704', required: true, allowCustom: false,
    values: [{ name: '均码', status: 'standard', optionId: '38314' }] },
] }

describe('上架反馈', () => {
  it('仅展示当前商品版本的问题，且只在同店后续成功时收起旧检查', () => {
    const failed = report(), stale = report({ shopId: '102', stale: true })
    const success = report({ stage: 'publish', status: 'success', issues: [], observedAt: '2026-11-22T01:00:00Z' })
    expect(currentListingIssues([failed, stale])).toHaveLength(1)
    expect(currentListingIssues([failed, stale, success])).toHaveLength(0)
    expect(currentListingIssues([failed, { ...success, shopId: 'other' }])).toHaveLength(1)
  })
  it('只有可定位的商品资料问题跳转到商品字段', () => {
    expect(listingFocus(report().issues[0])).toMatchObject({ tab: 'attributes', fieldId: '20' })
    expect(listingFocus({ kind: 'shop', code: 'template', message: '缺尺码模板', tab: 'sku' })).toBeNull()
  })
  it('平台规格规则问题可定位到 SKU，其他兼容问题不误跳转', () => {
    const issue = { kind: 'compatibility', code: 'sku_platform_rule', message: '尺码值不在平台选项中', tab: 'sku' } as const
    expect(listingFocus(issue)).toEqual({ code: issue.code, message: issue.message, tab: 'sku' })
    expect(listingFocus({ ...issue, code: 'conversion' })).toBeNull()
    expect(listingFocus({ ...issue, tab: 'attributes' })).toBeNull()
  })
  it('按商品版本展示聚水潭预检，不混淆各店上架失败', () => {
    const passed = report({ status: 'ready', issues: [], stale: true, productVersionCurrent: true, skuCheck: checkedSku })
    const blocked = report({ shopId: '102', productVersionCurrent: true })
    expect(listingCheckView([]).label).toBe('聚水潭未预检')
    expect(listingCheckView([passed, blocked]).label).toBe('聚水潭预检通过')
    expect(listingCheckView([blocked]).label).toBe('聚水潭预检未通过')
    expect(listingCheckView([{ ...blocked, stale: true }]).label).toBe('聚水潭待复检')
    expect(listingCheckView([{ ...passed, productVersionCurrent: false }]).label).toBe('聚水潭待复检')
    expect(listingCheckView([{ ...passed, productVersionCurrent: undefined, stale: false }]).label).toBe('聚水潭预检通过')
    expect(listingCheckView([{ ...passed, productVersionCurrent: undefined, stale: true }]).label).toBe('聚水潭待复检')
    expect(listingCheckView([{ ...passed, stale: false, skuCheck: null }]).label).toBe('聚水潭待复检')
  })
  it('其他店铺的通过结果不能掩盖当前店铺的 SKU 规则失败', () => {
    const passed = report({ status: 'ready', issues: [], productVersionCurrent: true, skuCheck: checkedSku })
    const blocked = report({ shopId: '102', productVersionCurrent: true, issues: [
      { kind: 'compatibility', code: 'sku_platform_rule', message: '尺码不在平台选项中', tab: 'sku' },
    ] })
    expect(listingCheckView([passed, blocked])).toMatchObject({ label: '聚水潭预检未通过', report: blocked })
    expect(listingCheckView([passed, { ...blocked, stale: true }]).label).toBe('聚水潭预检通过')
    expect(listingCheckView([passed, { ...blocked, productVersionCurrent: false }]).label).toBe('聚水潭预检通过')
    const unknown = report({ shopId: '103', status: 'unknown', issues: [],
      skuCheck: { ...checkedSku, status: 'unknown' } })
    expect(listingCheckView([passed, unknown]).label).toBe('聚水潭待复检')
    expect(listingCheckView([passed, { ...unknown, stale: true }]).label).toBe('聚水潭预检通过')
  })
})
