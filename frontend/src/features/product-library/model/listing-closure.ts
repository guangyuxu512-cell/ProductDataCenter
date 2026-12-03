import type { ListingClosureProduct } from '../api/products'

const outcomes: Record<string, string> = { waiting: '等待执行', pending: '待核对', published: '已确认在售',
  attribute_failed: '属性待修正', failed: '失败', not_submitted: '未提交', draft_saved: '已存草稿', warehouse_saved: '已存仓库' }
const reasons: Record<string, string> = { missing_attribute: '平台必填属性缺失', attribute_unmatched: '属性与平台要求不符',
  preparation_not_started: '准备未启动', cancelled_before_claim: '领取前已取消', stopped_before_submit: '提交前已停止',
  lease_expired: '执行超时，待核对', receipt_pending: '等待执行回执' }

export function listingOutcome(value: string) { return outcomes[value] || value }
export function listingReason(value: string) { return reasons[value] || value }
export function listingSummary(item: ListingClosureProduct) {
  const done = item.shops.filter((shop) => shop.outcome === 'published').length
  const warning = item.move?.status === 'conflict' || item.shops.some((shop) => ['attribute_failed', 'failed'].includes(shop.outcome))
  return { label: `上架 ${done}/${item.shops.length}`, tone: warning ? 'warning' : done > 0 && done === item.shops.length ? 'ready' : 'idle' }
}
