import { http } from '@/shared/api/http-client'
import type { Capabilities, NasDetail, ProductFilters, ProductGroup, ProductListResponse } from '../model/nas-contracts'
import type { AutoPrecheck } from '../model/precheck'
import type { ListingReport } from '../model/listing-readiness'

export async function uploadProductImage(file: File) {
  return (await http.post<{ url: string }>('/product-images', file, {
    headers: { 'Content-Type': file.type || 'application/octet-stream' }, timeout: 120_000,
  })).data
}

const EXACT_PRODUCT_ID = /^(?:\d{8,}|[a-z][a-z0-9_-]{1,63}:\d{8,})$/i

export interface SpecImage { id: string; name: string; url: string }
export interface SpecGroup { index: number; name: string; values: SpecImage[]; movable: boolean; sourceIndex?: number | null }
export interface EditableSku { goodsCost?: string; skuId: string; specIds: string[]; price: string; stock: number | null; enabled: boolean | null; merchantCode: string }
export interface EditSnapshot {
  version: string
  category?: Array<{ id: string; name: string }>
  sourceCategoryId?: string | null
  attributes?: Array<{ id: string | null; name: string; values: Array<{ id: string; name: string }> }>
  attributePictures?: Array<{ id: string; url: string; label: string }>
  specImageGroup: string
  specImages: SpecImage[]
  specGroups?: SpecGroup[]
  specImagesEditable?: boolean
  skus: EditableSku[]
}
export interface ProductPatch {
  expectedVersion: string
  title?: string
  category?: Array<{ id: string; name: string }>
  attributes?: Array<{ id: string; name: string; values: Array<{ valueId: string; name: string }> }>
  attributePictures?: Array<{ id: string; url: string; label: string }>
  mainImages?: string[]
  detailImages?: string[]
  specImages?: Array<{ specId: string; url: string }>
  specImageGroupIndex?: number
  skus?: Array<{ specIds: string[]; price?: string; stock?: number; merchantCode?: string; enabled?: boolean; delete?: boolean }>
  specStructure?: {
    groups: Array<{ sourceIndex: number | null; name: string; values: SpecImage[] }>
    skus: Array<{ sourceSpecIds: string[] | null; specIds: string[]; price: string; stock: string; merchantCode: string; enabled: boolean | null }>
  }
}

export async function fetchEditSnapshot(id: string) {
  return (await http.get<EditSnapshot>(`/products/${encodeURIComponent(id)}/edit`)).data
}

export async function saveProduct(id: string, patch: ProductPatch) {
  return (await http.patch<{ version: string; precheckRevision?: number | null }>(`/products/${encodeURIComponent(id)}`, patch)).data
}

export async function createManualProduct(title: string, draftSeed?: string, edit?: ProductPatch) {
  return (await http.post<{ productId: string }>('/products', { title, draftSeed, edit })).data
}

export async function fetchAutoPrechecks(productIds: string[], signal?: AbortSignal) {
  return (await http.post<{ items: AutoPrecheck[] }>('/prechecks/query', { productIds }, { signal })).data.items
}

export async function fetchListingReadiness(productIds: string[], signal?: AbortSignal) {
  return (await http.post<{ reports: ListingReport[] }>('/listing-readiness/query', { productIds }, { signal })).data.reports
}

export interface AiWorkflowEvent {
  label?: string
  taskId?: string
  kind?: string
  type: string
  groupId: string | null
  groupName: string
  reason: string
  at: string
}
export interface LedgerTask {
  reason?: string
  leaseUntil?: string | null
  kind: string
  label?: string
  taskId: string
  state: 'running' | 'retry' | 'review' | 'completed' | 'failed'
  step: string
  sequence: number
  ruleVersion: number
}

export interface AiWorkflowState {
  ledgerTasks?: LedgerTask[]
  productId: string
  stageGroupId: string | null
  stageGroupName: string
  status: 'pending' | 'running' | 'paused' | 'routing' | 'manual' | 'completed' | 'conflict' | 'excluded' | 'untracked' | 'review' | 'failed'
  participation?: 'active' | 'excluded'
  hasStageRecord?: boolean
  maxFailures?: number
  autoRoutingEnabled?: boolean
  failureCount: number
  failureReason: string
  lastFailureAt: string | null
  manualGroupId: string | null
  routingError: string | null
  updatedAt: string
  history: AiWorkflowEvent[]
}
export interface AiWorkflowConfig {
  version: number
  enabled: boolean
  maxFailures: number
  manualGroupId: string | null
  excludedGroupIds: string[]
}
export async function fetchAiWorkflow(productIds: string[], signal?: AbortSignal) {
  return (await http.post<{ items: AiWorkflowState[] }>('/ai-workflow/query', { productIds }, { signal })).data.items
}
export async function fetchAiWorkflowConfig() {
  return (await http.get<AiWorkflowConfig>('/ai-workflow/config')).data
}
export async function saveAiWorkflowConfig(config: AiWorkflowConfig) {
  return (await http.put<AiWorkflowConfig>('/ai-workflow/config', config)).data
}
export async function resumeAiWorkflow(productId: string, destination: string) {
  return (await http.post<AiWorkflowState>('/ai-workflow/resume', { productId, destination })).data
}

export interface ResolvedProductCategory {
  productId: string
  status: 'resolved' | 'unavailable' | 'unsupported'
  path: string
  levels: Array<{ id: string; name: string }>
}

export async function resolveProductCategories(productIds: string[], signal?: AbortSignal) {
  return (await http.post<{ items: ResolvedProductCategory[] }>('/category-lookup/resolve-products',
    { productIds }, { signal, timeout: 120_000 })).data.items
}

export async function queuePrechecks(productIds: string[]) {
  return (await http.post<{ items: AutoPrecheck[]; missing: string[] }>('/prechecks/run', { productIds })).data
}

export interface PrecheckGroupRule {
  id: string
  enabled: boolean
  source: string
  passed: string
  incomplete: string
}
export interface PrecheckGroupRules { version: number; rules: PrecheckGroupRule[] }

export async function fetchPrecheckGroupRules() {
  return (await http.get<PrecheckGroupRules>('/prechecks/group-rules')).data
}

export async function savePrecheckGroupRules(config: PrecheckGroupRules) {
  return (await http.put<PrecheckGroupRules>('/prechecks/group-rules', config)).data
}

export interface ListingClosureRules {
  version: number
  enabled: boolean
  publishedGroupId: string | null
  attributeFailedGroupId: string | null
}

export async function fetchListingClosureRules() {
  return (await http.get<ListingClosureRules>('/listing-closure/rules')).data
}

export async function saveListingClosureRules(config: ListingClosureRules) {
  return (await http.put<ListingClosureRules>('/listing-closure/rules', config)).data
}

export interface ListingClosureProduct {
  productId: string
  batchId: string
  saleType: number
  shops: Array<{ shopId: string; attemptId: string; attempt: number; taskId: string | null; outcome: string;
    submissionState: string | null; reasonCode: string | null }>
  move: { status: string; kind: string; targetGroupId: string; error: string | null } | null
}

export async function fetchListingClosureProducts(productIds: string[], signal?: AbortSignal) {
  return (await http.post<{ items: ListingClosureProduct[] }>('/listing-closure/query', { productIds }, { signal })).data.items
}

export function productListParams(filters: ProductFilters, includeTotal: boolean) {
  return {
    q: filters.query.trim(),
    productId: EXACT_PRODUCT_ID.test(filters.query.trim()) ? filters.query.trim() : undefined,
    platform: filters.platform, groupId: filters.groupId,
    capturedFromTime: filters.capturedFrom, capturedToTime: filters.capturedTo,
    limit: filters.pageSize, offset: (filters.page - 1) * filters.pageSize, includeTotal,
  }
}

export async function fetchProducts(filters: ProductFilters, includeTotal: boolean, signal?: AbortSignal) {
  return (await http.get<ProductListResponse>('/products', { params: productListParams(filters, includeTotal), signal })).data
}

export async function fetchGroups(signal?: AbortSignal) {
  return (await http.get<{ groups: ProductGroup[] }>('/product-groups', { signal })).data.groups
}

export async function fetchCapabilities(signal?: AbortSignal) {
  return (await http.get<Capabilities>('/capabilities', { signal })).data
}

export async function saveGroup(name: string, groupId?: string) {
  const body = { name }
  return groupId
    ? (await http.patch(`/product-groups/${encodeURIComponent(groupId)}`, body)).data
    : (await http.post('/product-groups', body)).data
}

export async function deleteGroup(groupId: string) {
  return (await http.delete(`/product-groups/${encodeURIComponent(groupId)}`)).data
}

export async function moveProducts(productIds: string[], groupId: string | null) {
  return (await http.patch<{ updated: string[] }>('/products/group', { productIds, groupId })).data
}

export async function deleteProducts(productIds: string[]) {
  return (await http.post<{ deleted: string[]; missing: string[] }>('/products/delete', { productIds })).data
}

export async function fetchDetail(id: string, signal?: AbortSignal) {
  return (await http.get<NasDetail>(`/products/${encodeURIComponent(id)}`, { signal })).data
}

export async function exportProducts(productIds: string[]) {
  try {
    const response = await http.post<Blob>('/products/export-uu', { productIds }, { responseType: 'blob', timeout: 120_000 })
    const filename = String(response.headers['content-disposition'] ?? '').match(/filename="([^"]+)"/)?.[1] ?? 'uu-export.zip'
    return { blob: response.data, filename, exported: Number(response.headers['x-export-count'] ?? 0), missing: Number(response.headers['x-export-missing-count'] ?? 0) }
  } catch (error) {
    const response = (error as { response?: { data?: Blob } }).response
    if (response?.data instanceof Blob) {
      const message = await response.data.text().then((value) => JSON.parse(value).message).catch(() => null)
      if (typeof message === 'string') throw new Error(message)
    }
    throw error
  }
}
