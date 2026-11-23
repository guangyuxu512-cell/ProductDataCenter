import { describe, expect, it } from 'vitest'
import { currentListingIssues, listingFocus, type ListingReport } from './listing-readiness'

function report(value: Partial<ListingReport> = {}): ListingReport {
  return { productId: 'manual:12345678', version: 'a'.repeat(64), groupId: '12345678-1234-1234-1234-123456789012',
    shopId: '101', shopName: '测试店', stage: 'check', status: 'blocked', observedAt: '2026-11-22T00:00:00Z',
    issues: [{ kind: 'product', code: 'missing_attribute', message: '缺少材质', tab: 'attributes', fieldId: '20' }],
    stale: false, ...value }
}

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
})
