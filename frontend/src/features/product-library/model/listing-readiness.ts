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
