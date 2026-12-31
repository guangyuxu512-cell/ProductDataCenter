import { describe, expect, it } from 'vitest'
import type { ListingClosureProduct } from '../api/products'
import { listingOutcome, listingReason, listingSummary } from './listing-closure'

describe('逐店上架结果', () => {
  it('只把确认在售计入成功，属性失败待处理，历史转组冲突不改变在售状态', () => {
    const item: ListingClosureProduct = { productId: 'manual:12345678', batchId: 'batch', saleType: 0,
      shops: ['published', 'attribute_failed', 'pending', 'draft_saved'].map((outcome, index) => ({
        shopId: String(index + 1), attemptId: 'attempt', attempt: 1, taskId: null, outcome, submissionState: null, reasonCode: null,
      })), move: null }
    expect(listingSummary(item)).toEqual({ label: '上架 1/4', tone: 'warning' })
    item.shops = item.shops.slice(0, 1)
    expect(listingSummary(item).tone).toBe('ready')
    item.move = { status: 'conflict', kind: 'published', targetGroupId: 'group', error: '商品分组已变化' }
    expect(listingSummary(item).tone).toBe('ready')
  })
  it('解释常见失败及未提交原因，并保留未知原因代码', () => {
    expect(listingOutcome('warehouse_saved')).toBe('已存仓库')
    expect(listingReason('stopped_before_submit')).toBe('提交前已停止')
    expect(listingReason('future_code')).toBe('future_code')
  })
})
