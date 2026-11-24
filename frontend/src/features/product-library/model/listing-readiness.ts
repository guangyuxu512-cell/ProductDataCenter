import type { PrecheckIssue } from './precheck'

export interface ListingIssue {
  kind: 'product' | 'shop' | 'compatibility' | 'platform'
  code: string
  message: string
  tab?: PrecheckIssue['tab'] | null
  fieldId?: string | null
}

export interface ListingReport {
  productId: string
  version: string
  groupId: string
  shopId: string
  shopName: string
  stage: 'check' | 'publish'
  status: 'ready' | 'blocked' | 'success' | 'failed' | 'unknown'
  observedAt: string
  issues: ListingIssue[]
  stale: boolean
  productVersionCurrent?: boolean
}

export interface ListingCheckView {
  label: string
  tone: 'ready' | 'warning' | 'idle' | 'failed' | 'running'
  report?: ListingReport
}

// One valid pass is reusable across shops. Keep per-shop publishing issues
// separate so a pass does not hide an actual store-specific failure.
export function listingCheckView(reports: ListingReport[]): ListingCheckView {
  const checks = reports.filter((report) => report.stage === 'check')
  const current = checks.filter((report) => report.productVersionCurrent ?? !report.stale)
    .sort((a, b) => Date.parse(b.observedAt) - Date.parse(a.observedAt))
  const passed = current.find((report) => report.status === 'ready' && !report.issues.length)
  if (passed) return { label: '聚水潭预检通过', tone: 'ready', report: passed }
  // A blocked result is specific to the checked shop and group; unlike a
  // pass, the listing tool does not reuse it after a group move.
  const blocked = current.find((report) => report.status === 'blocked' && !report.stale)
  if (blocked) return { label: '聚水潭预检未通过', tone: 'warning', report: blocked }
  if (checks.length) return { label: '聚水潭待复检', tone: 'warning' }
  return { label: '聚水潭未预检', tone: 'idle' }
}

export function currentListingIssues(reports: ListingReport[]) {
  const valid = reports.filter((report) => !report.stale)
  return valid.filter((report) => report.stage !== 'check' || !valid.some((result) =>
    result.shopId === report.shopId && result.stage === 'publish' && result.status === 'success' &&
    Date.parse(result.observedAt) >= Date.parse(report.observedAt)))
    .flatMap((report) => report.issues.map((issue) => ({ report, issue })))
}

export function listingFocus(issue: ListingIssue): PrecheckIssue | null {
  if (issue.kind !== 'product' || !issue.tab) return null
  return { code: issue.code, message: issue.message, tab: issue.tab, ...(issue.fieldId ? { fieldId: issue.fieldId } : {}) }
}
