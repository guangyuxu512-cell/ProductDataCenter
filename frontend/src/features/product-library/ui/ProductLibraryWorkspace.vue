<script setup lang="ts">
import { computed, h, ref, watch } from 'vue'
import { useQuery } from '@tanstack/vue-query'
import { createReusableTemplate, useMediaQuery } from '@vueuse/core'
import { useRoute } from 'vue-router'
import { NDatePicker, NEllipsis, NFormItem, NSpin, NTooltip, useMessage, type DataTableColumns } from 'naive-ui'
import { ProductInfoCell } from '@/entities/product'
import { PlatformDisplay } from '@/entities/platform'
import { Plus, RefreshCw, SlidersHorizontal } from '@lucide/vue'
import { DataTable, FilterBar, FilterField, FormDialog,
  ManagementListSection, PaginationBar, TableToolbar } from '@/shared/components'
import { AppButton, AppDrawer, AppInput, AppOverlayHost, AppSelect } from '@/shared/ui'
import { useProductLibrary } from '../model/useProductLibrary'
import { capturedTime, OPERATIONS_SOURCE, platformCode, priceRange } from '../model/format'
import { deleteProducts, exportProducts, fetchAiWorkflow, fetchAutoPrechecks, fetchListingReadiness, fetchListingClosureProducts, moveProducts, queuePrechecks, resolveProductCategories } from '../api/products'
import type { LibraryProduct } from '../model/contracts'
import type { ProductRow } from '../model/nas-contracts'
import { mergePrecheck, precheckIssueCount, type AutoPrecheck, type PrecheckIssue } from '../model/precheck'
import { currentListingIssues, listingCheckView, listingFocus, type ListingCheckView, type ListingReport } from '../model/listing-readiness'
import { listingSummary } from '../model/listing-closure'
import ProductPreviewDialog from './ProductPreviewDialog.vue'
import ProductLibraryNavigation from './ProductLibraryNavigation.vue'
import ProductGroupManager from './ProductGroupManager.vue'
import { workflowProgress } from '../model/workflow-progress'
import AiWorkflowDetailDialog from './AiWorkflowDetailDialog.vue'
import ListingClosureDetailDialog from './ListingClosureDetailDialog.vue'

const { filters, selected, detailId, list, groups, capabilities, detail, total, refresh, summaries, backgroundRefreshing, reset } = useProductLibrary()
const route = useRoute()
watch(() => route.query.productId, (id) => {
  if (typeof id === 'string' && /^(?:\d{8,}|[a-z][a-z0-9_-]{1,63}:\d{8,})$/i.test(id)) detailId.value = id
}, { immediate: true })
const message = useMessage()
const keyword = ref(''), capturedFrom = ref<string | null>(null), capturedTo = ref<string | null>(null)
const managerOpen = ref(false), moveOpen = ref(false), moveTarget = ref('ungrouped'), moveIds = ref<string[]>([]), busy = ref(false)
const aiDetailId = ref<string | null>(null)
const filtering = ref(false)
const useFilterDrawer = useMediaQuery('(max-width: 1365px)')
const [DefineFilters, LibraryFilters] = createReusableTemplate()
const listingClosureId = ref<string | null>(null)
const manualOpen = ref(false), manualSeed = ref('')
const manualProduct = ref<LibraryProduct | null>(null)
const precheckRunning = ref(false)
const precheckIds = ref<string[]>([])
const precheckTargets = ref<Record<string, number>>({})
const precheckRecords = ref<Record<string, AutoPrecheck>>({})
const precheckPending = ref(new Set<string>())
const precheckRequestErrors = ref<Record<string, string>>({})
const savedPrecheckRequests = new Map<string, number>()
const requestedIssue = ref<PrecheckIssue | null>(null)
const rows = computed(() => list.data.value?.items ?? [])
const hasCategoryName = (path: string | null | undefined) => !!path?.trim() && !/^[\d\s→>\/\\-]+$/.test(path.trim())
const categoryKeys = computed(() => rows.value.filter((row) => row.source_platform === 'douyin' && !hasCategoryName(row.category_path))
  .map((row) => `${row.product_id}|${row.updated_at ?? ''}`))
const categories = useQuery({
  queryKey: computed(() => ['product-category-paths', categoryKeys.value] as const),
  enabled: computed(() => capabilities.data.value?.categoryLookup === true && categoryKeys.value.length > 0),
  queryFn: ({ signal, queryKey }) => resolveProductCategories(queryKey[1].map((key) => key.split('|')[0]), signal),
  staleTime: 300_000, retry: false,
  refetchInterval: (query) => !query.state.data || query.state.data.some((item) => item.status === 'unavailable') ? 60_000 : false,
})
const categoryById = computed(() => new Map((categories.data.value ?? []).map((item) => [item.productId, item])))
function categoryPath(row: ProductRow) {
  if (['jushuitan', 'pinduoduo', 'pdd'].includes(row.source_platform)) {
    return row.target_category_path || '类目待确认'
  }
  if (row.source_platform !== 'douyin') return row.category_path || '—'
  if (hasCategoryName(row.category_path)) return row.category_path
  const mapping = categoryById.value.get(row.product_id)
  if (mapping?.status === 'resolved') return mapping.path
  return categories.isFetching.value ? '类目解析中' : '类目待确认'
}
const autoIds = computed(() => [...new Set([
  ...rows.value.map((row) => row.product_id), ...precheckIds.value, ...(detailId.value ? [detailId.value] : []),
])].slice(0, 200))
const autoChecks = useQuery({
  queryKey: computed(() => ['auto-prechecks', autoIds.value] as const),
  enabled: computed(() => capabilities.data.value?.autoPrecheck === true && autoIds.value.length > 0),
  queryFn: ({ signal, queryKey }) => fetchAutoPrechecks([...queryKey[1]], signal),
  refetchInterval: 5_000, retry: false,
})
const listingIds = computed(() => [...new Set([...(detailId.value ? [detailId.value] : []), ...rows.value.map((row) => row.product_id)])].slice(0, 200))
const listingClosure = useQuery({
  queryKey: computed(() => ['listing-closure', listingIds.value] as const),
  enabled: computed(() => capabilities.data.value?.listingClosureRead === true && listingIds.value.length > 0),
  queryFn: ({ signal, queryKey }) => fetchListingClosureProducts([...queryKey[1]], signal),
  refetchInterval: 15_000, retry: false,
})
const closureById = computed(() => new Map((listingClosure.data.value ?? []).map((item) => [item.productId, item])))
const listingChecks = useQuery({
  queryKey: computed(() => ['listing-readiness', listingIds.value] as const),
  enabled: computed(() => !!capabilities.data.value && listingIds.value.length > 0),
  queryFn: ({ signal, queryKey }) => fetchListingReadiness([...queryKey[1]], signal),
  refetchInterval: 30_000, retry: false,
})
const listingById = computed(() => {
  const byId = new Map<string, ListingReport[]>()
  for (const report of listingChecks.data.value ?? []) byId.set(report.productId, [...(byId.get(report.productId) ?? []), report])
  return byId
})
const aiWorkflowIds = computed(() => [...new Set([...(aiDetailId.value ? [aiDetailId.value] : []),
  ...rows.value.map((row) => row.product_id)])].slice(0, 200))
const aiWorkflow = useQuery({
  queryKey: computed(() => ['ai-workflow', aiWorkflowIds.value] as const),
  enabled: computed(() => capabilities.data.value?.aiWorkflow === true && aiWorkflowIds.value.length > 0),
  queryFn: ({ signal, queryKey }) => fetchAiWorkflow([...queryKey[1]], signal),
  refetchInterval: 5_000, retry: false,
})
const aiWorkflowById = computed(() => new Map((aiWorkflow.data.value ?? []).map((item) => [item.productId, item])))
const aiDetail = computed(() => aiDetailId.value ? aiWorkflowById.value.get(aiDetailId.value) ?? null : null)
const canResumeAi = computed(() => capabilities.data.value?.reviewWrite === true)
watch(() => autoChecks.data.value, (items) => {
  if (!items) return
  const next = { ...precheckRecords.value }
  for (const item of items) next[item.productId] = mergePrecheck(next[item.productId], item)
  precheckRecords.value = next
}, { immediate: true })
const autoResults = computed(() => precheckRecords.value)
const precheckCompleted = computed(() => precheckIds.value.filter((id) => {
  if (precheckRequestErrors.value[id]) return true
  const record = precheckRecords.value[id]
  const target = precheckTargets.value[id]
  return target !== undefined && !!record && record.revision >= target && (!!record.error || record.state === 'done')
}).length)
watch(precheckCompleted, (completed) => {
  if (precheckIds.value.length && completed >= precheckIds.value.length) precheckRunning.value = false
})
const groupItems = computed(() => groups.data.value ?? [])
const canWriteGroups = computed(() => capabilities.data.value?.groupWrites === true)
const preview = computed(() => {
  const product = detailId.value ? detail.data.value ?? null : null
  if (!product || product.platform !== 'douyin' || hasCategoryName(product.category)) return product
  const row = rows.value.find((item) => item.product_id === product.id)
  return row ? { ...product, category: categoryPath(row) } : product
})
const previewIndex = computed(() => rows.value.findIndex((row) => row.product_id === detailId.value))
function navigatePreview(direction: 'previous' | 'next') {
  const index = previewIndex.value + (direction === 'previous' ? -1 : 1)
  if (previewIndex.value >= 0 && rows.value[index]) detailId.value = rows.value[index].product_id
}
const groupOptions = computed(() => [
  { label: '全部分组', value: '' }, { label: '未分组', value: 'ungrouped' },
  ...groupItems.value.map((group) => ({ label: `${group.name}（${group.productCount}）`, value: group.groupId })),
])
const platformOptions = [{ label: '全部平台', value: '' }, { label: '抖音/抖店', value: 'douyin' },
  { label: '拼多多', value: 'pinduoduo' }, { label: '聚水潭', value: 'jushuitan' }]
const allCount = computed(() => {
  if (summaries.data.value && groups.data.value) {
    return groupItems.value.reduce((n, group) => n + group.productCount, summaries.data.value.ungrouped)
  }
  if (!filters.review && !filters.groupId && !filters.platform && !filters.query && !filters.capturedFrom && !filters.capturedTo) {
    return list.data.value ? total.value : undefined
  }
  return undefined
})
function selectView(key: string) {
  filters.review = key === 'review'
  filters.groupId = key === 'ungrouped' ? 'ungrouped' : ''
}
function selectGroup(id: string) { filters.groupId = id }
const errorText = (error: unknown) => error instanceof Error ? error.message : '操作失败'

function search() {
  if (capturedFrom.value && capturedTo.value && capturedFrom.value > capturedTo.value) {
    message.error('采集开始时间不能晚于结束时间'); return
  }
  Object.assign(filters, { query: keyword.value, capturedFrom: capturedFrom.value ?? '', capturedTo: capturedTo.value ?? '', page: 1 })
  if (useFilterDrawer.value) filtering.value = false
  void refresh()
}

function resetFilters() {
  keyword.value = ''; capturedFrom.value = null; capturedTo.value = null; reset()
}

function openMove(ids: string[]) {
  if (!canWriteGroups.value || busy.value || !ids.length) return
  moveIds.value = [...ids]; moveTarget.value = 'ungrouped'; moveOpen.value = true
}

async function submitMove() {
  if (!canWriteGroups.value || busy.value) return
  busy.value = true
  try {
    const result = await moveProducts(moveIds.value, moveTarget.value === 'ungrouped' ? null : moveTarget.value)
    message.success(`已移动 ${result.updated.length} 个商品`); moveOpen.value = false
    await refresh()
  } catch (error) { message.error(errorText(error)) }
  finally { busy.value = false }
}

async function download(ids: string[]) {
  if (busy.value || !ids.length) return
  busy.value = true
  try {
    const result = await exportProducts(ids)
    const url = URL.createObjectURL(result.blob)
    const anchor = document.createElement('a'); anchor.href = url; anchor.download = result.filename
    document.body.append(anchor); anchor.click(); anchor.remove()
    setTimeout(() => URL.revokeObjectURL(url), 10_000)
    if (result.missing) message.warning(`已导出 ${result.exported} 个商品，${result.missing} 个缺少商品数据包`)
    else message.success(`已导出 ${result.exported} 个商品`)
  } catch (error) { message.error(errorText(error)) }
  finally { busy.value = false }
}

async function removeProducts(ids: string[]) {
  if (busy.value || !ids.length || !capabilities.data.value?.productEdit) return
  if (!window.confirm(`确定删除选中的 ${ids.length} 个商品吗？`)) return
  busy.value = true
  try {
    const result = await deleteProducts(ids)
    const removed = new Set(result.deleted)
    if (detailId.value && removed.has(detailId.value)) detailId.value = null
    precheckIds.value = precheckIds.value.filter((id) => !removed.has(id))
    if (!precheckIds.value.length) precheckRunning.value = false
    message.success(`已删除 ${result.deleted.length} 个商品`)
    await refresh()
    const lastPage = Math.max(1, Math.ceil(total.value / filters.pageSize))
    if (filters.page > lastPage) filters.page = lastPage
  } catch (error) { message.error(errorText(error)) }
  finally { busy.value = false }
}

async function groupsChanged() {
  await refresh()
  if (filters.groupId && filters.groupId !== 'ungrouped' && !groupItems.value.some((group) => group.groupId === filters.groupId)) {
    filters.groupId = ''
  }
}

function openManual() {
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  manualSeed.value = Array.from(bytes, (value) => value.toString(16).padStart(2, '0')).join('')
  const skuId = `local-${manualSeed.value}-sku`
  manualProduct.value = { id: 'manual-draft', productId: '', platform: 'douyin', title: '', groupId: null,
    groupName: null, category: null, currentPrice: null, collectedAt: '', sourceUrl: null, mainImageUrl: null,
    detailImageUrls: [], specDimensions: [], skus: [{ draftKey: skuId, sourceSkuId: null, name: '规格: 默认',
      currentPrice: null, stockLabel: null, imageUrl: null, specValues: {} }], attributes: [],
    mockEditedAt: null, packageFiles: [], history: [] }
  manualOpen.value = true
}

async function manualCreated(id: string) {
  manualOpen.value = false
  manualProduct.value = null
  void syncSavedPrecheck(id)
  await refresh()
  detailId.value = id
}

function markRequestPending(ids: string[]) {
  precheckPending.value = new Set([...precheckPending.value, ...ids])
  const errors = { ...precheckRequestErrors.value }
  for (const id of ids) delete errors[id]
  precheckRequestErrors.value = errors
}

function clearRequestPending(ids: string[]) {
  const pending = new Set(precheckPending.value)
  for (const id of ids) pending.delete(id)
  precheckPending.value = pending
}

async function syncSavedPrecheck(id: string, revision?: number | null) {
  if (!capabilities.data.value?.autoPrecheck) return
  const request = (savedPrecheckRequests.get(id) ?? 0) + 1
  savedPrecheckRequests.set(id, request)
  const previous = precheckRecords.value[id]
  if (revision != null && (!previous || revision > previous.revision)) {
    precheckRecords.value = { ...precheckRecords.value, [id]: {
      productId: id, revision, state: 'pending', result: null, error: null, updatedAt: '1970-01-01T00:00:00Z',
    } }
  }
  markRequestPending([id])
  try {
    // The database trigger owns automatic enqueueing. Reading its result avoids
    // issuing a second precheck after every create or save.
    const items = await fetchAutoPrechecks([id])
    if (!items.length) throw new Error('未找到自动预检状态')
    const next = { ...precheckRecords.value }
    for (const item of items) next[item.productId] = mergePrecheck(next[item.productId], item)
    precheckRecords.value = next
  } catch (error) {
    if (savedPrecheckRequests.get(id) === request) {
      precheckRequestErrors.value = { ...precheckRequestErrors.value, [id]: errorText(error) }
    }
  } finally {
    if (savedPrecheckRequests.get(id) === request) clearRequestPending([id])
  }
}

async function requestPrechecks(ids: string[], trackBatch: boolean) {
  const unique = [...new Set(ids)]
  if (!unique.length || !capabilities.data.value?.autoPrecheck) return
  markRequestPending(unique)
  if (trackBatch) {
    precheckIds.value = unique
    precheckTargets.value = {}
    precheckRunning.value = true
  }
  try {
    const response = await queuePrechecks(unique)
    const next = { ...precheckRecords.value }
    for (const item of response.items) next[item.productId] = mergePrecheck(next[item.productId], item)
    precheckRecords.value = next
    if (trackBatch) precheckTargets.value = Object.fromEntries(response.items.map((item) => [item.productId, item.revision]))
    if (response.missing.length) {
      const errors = { ...precheckRequestErrors.value }
      for (const id of response.missing) errors[id] = '商品不存在或缺少数据包'
      precheckRequestErrors.value = errors
      message.warning(`${response.missing.length} 个商品缺少可预检的数据包`)
    }
    void autoChecks.refetch()
  } catch (error) {
    const text = errorText(error)
    const errors = { ...precheckRequestErrors.value }
    for (const id of unique) errors[id] = text
    precheckRequestErrors.value = errors
    message.error(`预检请求失败：${text}；商品数据未受影响`)
  } finally {
    clearRequestPending(unique)
  }
}

function startPrecheck() {
  if (!selected.value.length || precheckRunning.value || !capabilities.data.value?.autoPrecheck) return
  void requestPrechecks([...selected.value], true)
}

function precheckView(id: string) {
  if (precheckPending.value.has(id)) return { label: '排队中', tone: 'idle', issues: [] as string[], retry: false }
  const requestError = precheckRequestErrors.value[id]
  if (requestError) return { label: '预检失败', tone: 'failed', issues: [requestError], retry: true }
  const record = autoResults.value[id]
  if (!record) return { label: '未预检', tone: 'idle', issues: [] as string[], retry: false }
  if (record.waitingForDevice) return { label: '等待预检设备', tone: 'idle', issues: [] as string[], retry: false }
  if (record.waitingForWorker) return { label: '等待设备结果', tone: 'idle', issues: [] as string[], retry: false }
  if (record.error) return { label: '预检失败', tone: 'failed', issues: [record.error], retry: true }
  if (record.state === 'pending') return { label: '排队中', tone: 'idle', issues: [] as string[], retry: false }
  if (record.state === 'running') return { label: '预检中', tone: 'running', issues: [] as string[], retry: false }
  const result = record.result
  if (!result) return { label: '预检失败', tone: 'failed', issues: ['预检结果为空'], retry: true }
  if (result.status === 'ready' && capabilities.data.value?.skuRulePrecheck && result.skuCheck?.status !== 'verified')
    return { label: 'SKU待预检', tone: 'warning', issues: ['原预检未检查 SKU，点击重新预检'], retry: false }
  if (result.status === 'ready') return { label: '预检通过', tone: 'ready',
    issues: result.skuRuleShopName ? [`SKU 规格规则来自 ${result.skuRuleShopName}`] : [], retry: false }
  const issues = result.issues
  if (result.status === 'needs_category') return { label: '待选择类目', tone: 'warning', issues, retry: false }
  if (result.status === 'needs_completion') return {
    label: `待完善 ${precheckIssueCount(result)} 项`, tone: 'warning', issues, retry: false,
  }
  if (result.status === 'failed' && result.issueDetails?.some((issue) => issue.code === 'sku_rule_unknown'))
    return { label: 'SKU规则待获取', tone: 'warning', issues, retry: false }
  return { label: '预检失败', tone: 'failed', issues: result.issues, retry: true }
}

function activatePrecheck(id: string) {
  const view = precheckView(id)
  if (view.retry || view.label === '未预检' || view.label === 'SKU待预检') { void requestPrechecks([id], false); return }
  const result = precheckRecords.value[id]?.result
  if (!result || (!['needs_completion', 'needs_category'].includes(result.status) &&
      !result.issueDetails?.some((issue) => issue.code === 'sku_rule_unknown'))) return
  requestedIssue.value = result.issueDetails?.find((issue) => issue.code === 'sku_rule_unknown') ?? result.issueDetails?.[0] ?? null
  detailId.value = id
}

function renderPrecheckStatus(id: string) {
  const view = precheckView(id)
  const canActivate = view.retry || view.label === '未预检' || view.tone === 'warning'
  const status = h('button', {
    type: 'button', class: ['product-library-precheck', `product-library-precheck--${view.tone}`],
    disabled: !canActivate,
    'aria-label': `${id} ${view.label}`, onClick: () => activatePrecheck(id),
  }, [view.tone === 'running' ? h(NSpin, { size: 12, strokeWidth: 18 }) : null, h('span', view.label)])
  return view.issues.length
    ? h(NTooltip, { placement: 'top-start' }, { trigger: () => status, default: () => view.issues.join('；') })
    : status
}

function renderListingStatus(id: string) {
  const issues = currentListingIssues(listingById.value.get(id) ?? [])
  if (!issues.length) return null
  const status = h('button', {
    type: 'button', class: ['product-library-precheck', 'product-library-precheck--warning'],
    'aria-label': `${id} 上架反馈 ${issues.length} 项`,
    onClick: () => { requestedIssue.value = listingFocus(issues[0].issue); detailId.value = id },
  }, [h('span', `上架反馈 ${issues.length}`)])
  return h(NTooltip, { placement: 'top-start' }, { trigger: () => status,
    default: () => issues.map(({ report, issue }) => `${report.shopName}：${issue.message}`).join('；') })
}

function renderClosureStatus(id: string) {
  const item = closureById.value.get(id)
  if (!item) return null
  const summary = listingSummary(item)
  return h('button', { type: 'button', class: ['product-library-precheck', `product-library-precheck--${summary.tone}`],
    'aria-label': `${id} ${summary.label} 查看逐店结果`, onClick: () => { listingClosureId.value = id } }, [h('span', summary.label)])
}

function listingState(id: string): ListingCheckView {
  if (listingChecks.isError.value) return { label: '聚水潭状态读取失败', tone: 'failed' }
  if (!listingChecks.data.value) return { label: '聚水潭状态读取中', tone: 'running' }
  return listingCheckView(listingById.value.get(id) ?? [])
}

function renderListingCheck(id: string) {
  const state = listingState(id)
  const status = h('button', {
    type: 'button', class: ['product-library-precheck', `product-library-precheck--${state.tone}`],
    'aria-label': `${id} ${state.label}`,
    onClick: () => { if (listingChecks.isError.value) void listingChecks.refetch(); else detailId.value = id },
  }, [h('span', state.label)])
  return state.report ? h(NTooltip, { placement: 'top-start' }, { trigger: () => status,
    default: () => `检查店铺：${state.report!.shopName}` }) : status
}

function renderAiStatus(id: string) {
  const item = aiWorkflowById.value.get(id)
  if (!item) {
    if (aiWorkflow.isError.value) return h('button', { type: 'button', class: 'product-library-precheck product-library-precheck--warning',
      'aria-label': `${id} AI 状态读取失败，重试`, onClick: () => { void aiWorkflow.refetch() } }, '读取失败，重试')
    if (!capabilities.data.value?.aiWorkflow) return '未启用'
    return aiWorkflow.isFetching.value ? '加载中' : '暂无记录'
  }
  const pending = item.ledgerTasks?.filter(task => task.state === 'review') ?? []
  const reasons = pending.map(task => [task.label, task.reason].filter(Boolean).join(' · ')).join('、')
  const { tone, label: progress } = workflowProgress(item)
  const label = filters.review ? reasons || item.legacyReview || item.failureReason || item.routingError || progress : 'AI ' + progress
  const button = h('button', { type: 'button', class: ['product-library-precheck', 'product-library-ai-status', `product-library-precheck--${tone}`],
    'aria-label': `${id} ${label}`, onClick: () => { aiDetailId.value = id } }, [h(NEllipsis, { lineClamp: 2, tooltip: false }, () => label)])
  return h(NTooltip, { placement: 'top-start' }, { trigger: () => button,
    default: () => [item.hasStageRecord === false ? '当前环节没有本流程的记录，不代表商品以前未处理' : `当前分类：${item.stageGroupName}`,
      reasons || item.failureReason, item.routingError].filter(Boolean).join('；') })
}

function productSaved(id: string, revision?: number | null) {
  requestedIssue.value = null
  void syncSavedPrecheck(id, revision)
  void refresh()
  void listingChecks.refetch()
}

const columns = computed<DataTableColumns<ProductRow>>(() => [
  { type: 'selection', width: 40, fixed: 'left' },
  { title: '商品信息', key: 'title', width: 'clamp(280px, 19vw, 400px)', fixed: 'left', render: row => h(ProductInfoCell, {
    title: row.title, productId: row.source_product_id || row.product_id, imageUrl: row.main_image_url, density: 'compact',
  }) },
  { title: '分组 / 类目', key: 'group_name', render: row => h('div', { class: 'library-stack' }, [
    h(NEllipsis, { tooltip: true }, () => row.group_name || '未分组'),
    h(NEllipsis, { tooltip: true, class: 'library-sub' }, () => categoryPath(row)),
  ]) },
  { title: '来源 / 采集时间', key: 'source_platform', width: 'var(--library-source-width, auto)', render: row => {
    const code = platformCode(row.source_platform)
    const platform = code === 'jushuitan' ? '聚水潭' : code ? h(PlatformDisplay, { code }) : (row.source_platform || '—')
    return h('div', { class: 'library-stack' }, [
      h('div', { class: 'library-source' }, [
        platform, row.from_operations ? h('span', OPERATIONS_SOURCE)
          : h(NEllipsis, { tooltip: true }, () => row.shop_name?.trim() || '未采集'),
      ]),
      h('span', { class: 'library-sub' }, capturedTime(row.captured_at)),
    ])
  } },
  { title: '当前价格', key: 'price', width: 'clamp(108px, 8vw, 176px)', render: row => priceRange(row) },
  { title: '预检结果', key: 'checks', width: 'clamp(124px, 8vw, 160px)', render: row => h('div', { class: 'library-stack' }, [
    capabilities.data.value?.autoPrecheck ? renderPrecheckStatus(row.product_id) : null,
    renderListingCheck(row.product_id), renderListingStatus(row.product_id),
  ]) },
  { title: filters.review ? '待人工原因' : 'AI 进度', key: 'ai_workflow',
    width: filters.review ? 'clamp(140px, 11vw, 232px)' : 'clamp(120px, 7.5vw, 152px)', render: row =>
    h('div', { class: 'library-stack' }, [renderAiStatus(row.product_id), renderClosureStatus(row.product_id)]) },
  { title: '操作', key: 'actions', width: 144, fixed: 'right', align: 'center', render: (row) => h('div', { class: 'product-library-actions' }, [
    filters.review ? h(AppButton, { tone: 'link', size: 'small', onClick: () => { aiDetailId.value = row.product_id } },
      () => canResumeAi.value ? '处理' : '查看') : null,
    h(AppButton, { tone: 'link', size: 'small', onClick: () => { detailId.value = row.product_id } }, () => '编辑'),
    h(AppButton, { tone: 'link', size: 'small', disabled: busy.value, onClick: () => download([row.product_id]) }, () => '导出'),
    filters.review ? null : h(AppButton, { tone: 'link', size: 'small', disabled: busy.value || !capabilities.data.value?.productEdit,
      onClick: () => removeProducts([row.product_id]) }, () => '删除'),
  ]) },
])
</script>

<template>
  <div class="product-library-workspace">
    <AppOverlayHost />
    <ProductLibraryNavigation :active-group="filters.groupId" :groups="groupItems" :writable="canWriteGroups"
      :review="!!filters.review" :has-review="capabilities.data.value?.workflowReview === true" :all="allCount"
      :counts="summaries.data.value" :counts-error="summaries.isError.value"
      @manage="managerOpen = true" @group="selectGroup" @view="selectView" />
    <main class="library-content">
      <DefineFilters>
        <FilterBar class="library-filters" :class="{ 'library-filters--drawer': useFilterDrawer }">
          <FilterField width="xs"><AppSelect v-model="filters.platform" :options="platformOptions" aria-label="来源平台" /></FilterField>
          <FilterField width="md">
            <NDatePicker type="datetime" :formatted-value="capturedFrom" value-format="yyyy-MM-dd'T'HH:mm:ss"
              format="yyyy-MM-dd HH:mm:ss" placeholder="采集开始时间" clearable
              @update:formatted-value="capturedFrom = typeof $event === 'string' ? $event : null" />
          </FilterField>
          <FilterField width="md">
            <NDatePicker type="datetime" :formatted-value="capturedTo" value-format="yyyy-MM-dd'T'HH:mm:ss"
              format="yyyy-MM-dd HH:mm:ss" placeholder="采集结束时间" clearable
              @update:formatted-value="capturedTo = typeof $event === 'string' ? $event : null" />
          </FilterField>
          <template #actions>
            <AppButton @click="resetFilters">重置</AppButton>
            <AppButton @click="search">应用筛选</AppButton>
          </template>
        </FilterBar>
      </DefineFilters>
      <TableToolbar class="library-toolbar">
        <AppInput v-model="keyword" class="library-search" placeholder="搜索商品标题、ID、店铺或类目" aria-label="商品搜索"
          clearable @keyup.enter="search" @update:model-value="!$event && filters.query && (filters.query = '')" />
        <AppButton @click="search">查询</AppButton>
        <AppButton :aria-expanded="filtering" :tone="filters.platform || filters.capturedFrom || filters.capturedTo ? 'primary' : 'secondary'"
          @click="filtering = !filtering"><SlidersHorizontal :size="15" />筛选</AppButton>
        <LibraryFilters v-if="filtering && !useFilterDrawer" />
        <template #actions>
          <AppButton aria-label="刷新" title="刷新" @click="refresh"><RefreshCw :size="15" /></AppButton>
          <AppButton tone="primary" :disabled="busy || !capabilities.data.value?.productEdit" @click="openManual">
            <Plus :size="16" />新建商品
          </AppButton>
        </template>
      </TableToolbar>
      <AppDrawer v-if="useFilterDrawer" v-model:show="filtering" title="筛选" size="sm">
        <LibraryFilters />
      </AppDrawer>
      <ManagementListSection density="compact">
      <TableToolbar v-if="selected.length || precheckRunning" density="compact">
        <span v-if="selected.length">已选 {{ selected.length }} 项</span>
        <span v-if="precheckIds.length" class="product-library-precheck-progress">预检 <span>{{ precheckCompleted }}/{{ precheckIds.length }}</span></span>
        <template #actions>
          <AppButton size="small" :disabled="!selected.length || busy" @click="download(selected)">批量导出</AppButton>
          <AppButton size="small" :disabled="!selected.length || busy || !capabilities.data.value?.productEdit" @click="removeProducts(selected)">批量删除</AppButton>
          <AppButton size="small" :disabled="!selected.length || precheckRunning || !capabilities.data.value?.autoPrecheck" @click="startPrecheck">批量预检</AppButton>
          <AppButton size="small" :disabled="!selected.length || busy || !canWriteGroups" @click="openMove(selected)">移动分组</AppButton>
        </template>
      </TableToolbar>
      <DataTable class="product-library-table" :columns="columns" :data="rows" :loading="list.isFetching.value && (!backgroundRefreshing || list.isPlaceholderData.value)"
        :inert="(list.isFetching.value && (!backgroundRefreshing || list.isPlaceholderData.value)) || undefined"
        :error="list.error.value && !list.data.value ? errorText(list.error.value) : null" :row-key="(row: ProductRow) => row.product_id"
        :checked-row-keys="selected" :scroll-x="1104" viewport="fill" appearance="list" show-header-when-empty
         :empty-description="filters.review ? '没有待人工商品' : '暂无商品'" @update:checked-row-keys="selected = $event.map(String)" @retry="refresh" />
      <PaginationBar :inert="(list.isFetching.value && (!backgroundRefreshing || list.isPlaceholderData.value)) || undefined" :page="filters.page" :page-size="filters.pageSize" :item-count="total" density="compact"
        @update:page="filters.page = $event" @update:page-size="filters.pageSize = $event; filters.page = 1" />
      </ManagementListSection>
    </main>
    <ProductPreviewDialog :show="!!detailId" :product="preview" :exportable="!busy"
      :editable="capabilities.data.value?.productEdit === true" @saved="productSaved"
      :category-lookup-enabled="capabilities.data.value?.categoryLookup === true"
      :sku-rule-precheck-enabled="capabilities.data.value?.skuRulePrecheck === true"
      :auto-result="detailId && preview?.id === detailId ? autoResults[detailId] : undefined"
      :batch-prediction="detailId && preview?.id === detailId ? autoResults[detailId]?.result?.prediction : undefined"
      :precheck-pending="!!detailId && precheckPending.has(detailId)"
      :precheck-request-error="detailId ? precheckRequestErrors[detailId] : undefined"
      :listing-reports="detailId ? listingById.get(detailId) ?? [] : []"
      :listing-check-state="detailId ? listingState(detailId) : undefined"
      :focus-issue="requestedIssue"
      :loading="detail.isFetching.value" :error="detail.error.value ? errorText(detail.error.value) : null"
      :can-previous="previewIndex > 0 && !detail.isFetching.value"
      :can-next="previewIndex >= 0 && previewIndex < rows.length - 1 && !detail.isFetching.value"
      :groupable="canWriteGroups" :navigation-items="rows.map((row) => ({ id: row.product_id, title: row.title,
        subtitle: row.source_product_id || row.product_id, imageUrl: row.main_image_url }))"
      @update:show="!$event && (detailId = null)" @navigate-to="requestedIssue = null; detailId = $event" @navigate="requestedIssue = null; navigatePreview($event)"
      @retry="detail.refetch()"
      @export="download([$event.id])" @group="openMove([$event.id])" />
    <ProductGroupManager v-model:show="managerOpen" :groups="groupItems" :writable="canWriteGroups" @changed="groupsChanged" />
    <ListingClosureDetailDialog :show="listingClosureId !== null" :state="listingClosureId ? closureById.get(listingClosureId) ?? null : null"
      @update:show="!$event && (listingClosureId = null)" />
    <AiWorkflowDetailDialog :show="aiDetailId !== null" :state="aiDetail" :writable="canResumeAi"
      @update:show="!$event && (aiDetailId = null)" @changed="refresh()" />
    <ProductPreviewDialog :show="manualOpen" :product="manualProduct" :manual-seed="manualSeed"
      creating :editable="capabilities.data.value?.productEdit === true"
      :category-lookup-enabled="capabilities.data.value?.categoryLookup === true"
      @update:show="manualOpen = $event" @created="manualCreated" />
    <FormDialog v-model:show="moveOpen" title="移动商品分组" :submitting="busy" :submit-disabled="!canWriteGroups" @submit="submitMove">
      <NFormItem label="目标分组"><AppSelect v-model="moveTarget" :options="groupOptions.filter((item) => item.value !== '')" /></NFormItem>
    </FormDialog>
  </div>
</template>

<style scoped>
.product-library-workspace {
  --library-rail: clamp(216px, 16vw, 280px);
  --layout-topbar-height: 52px;
  position: relative;
  isolation: isolate;
  --library-rail-bg: color-mix(in srgb, var(--bg-subtle) 50%, var(--bg-surface));
  display: grid;
  height: 100%;
  grid-template-columns: var(--library-rail) minmax(0, 1fr);
  grid-template-rows: var(--layout-topbar-height) minmax(0, 1fr);
  color: var(--text-primary);
  background: var(--bg-surface);
}
.library-content {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  padding: var(--space-3) var(--space-4);
  isolation: isolate;
  min-width: 0;
  min-height: 0;
}
.library-content :deep(.management-list-section) { padding: 0; border: 0; box-shadow: none; }
.library-toolbar :deep(.table-toolbar__leading) { flex: 1; min-width: 0; gap: var(--space-2); }
.library-toolbar .library-search { width: clamp(180px, 24vw, 400px); }
.library-filters { flex: none; padding: 0; border: 0; gap: var(--space-2); }
.library-filters :deep(.filter-bar__fields) { flex-wrap: nowrap; gap: var(--space-2); }
.library-filters:not(.library-filters--drawer) :deep(.filter-field--md) { flex-basis: 196px; width: 196px; }
.library-filters--drawer, .library-filters--drawer :deep(.filter-bar__fields) {
  flex-direction: column;
  align-items: stretch;
  gap: var(--space-3);
}
.library-filters--drawer :deep(.filter-field) { flex: auto; width: 100%; }
.library-content :deep(.table-toolbar .n-button__content) { gap: var(--space-2); }
.library-content :deep(.library-stack) { display: grid; gap: var(--space-1); grid-template-columns: minmax(0, 1fr); }
.library-content :deep(.library-stack button) { text-align: left; white-space: normal; }
.library-content :deep(.library-sub) { color: var(--text-secondary); font-size: 12px; }
.library-content :deep(.library-source) { display: flex; align-items: center; gap: var(--space-2); }
.library-content :deep(.library-source > :first-child) { flex: none; }
@media (max-width: 1480px) {
  .product-library-workspace { --library-source-width: 180px; }
}
@media (max-width: 960px) {
  .product-library-workspace { --library-rail: 180px; }
  .library-content { overflow: auto; }
  .library-content :deep(.table-toolbar) { flex-wrap: wrap; }
}
:global(.product-library-actions) {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--space-3);
  white-space: nowrap;
}
.product-library-table :deep(.n-data-table-th),
.product-library-table :deep(.n-data-table-td) { padding-left:var(--space-2); padding-right:var(--space-2); }
.library-content .product-library-table :deep(:is(.n-data-table-th,.n-data-table-td):not(:first-child,:last-child)) {
  text-align: left;
}
.library-content .product-library-table :deep(:is(.n-data-table-th,.n-data-table-td)) {
  border-right: 0;
  font-size: 13px;
  padding-block: var(--space-3);
}
.library-content .product-library-table :deep(.n-data-table-th) {
  background: var(--library-rail-bg);
  color: var(--text-secondary);
}
.library-content .product-library-table :deep(.n-data-table-td:nth-child(5)) {
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.library-content .product-library-table :deep(.product-library-precheck span) { font-size: 13px; }

:global(.product-library-ai-status) { max-width:100%; overflow:hidden; }
:global(.product-library-ai-status > span) {
  overflow:hidden;
  text-overflow:ellipsis;
  white-space:normal;
  overflow-wrap:anywhere;
  text-wrap:balance;
  text-align:left;
}
:global(.product-library-precheck) { display:inline-flex; align-items:center; gap:4px; min-width:0; padding:0; border:0; background:transparent; font:inherit; white-space:nowrap; }
:global(.product-library-precheck:not(:disabled)) { cursor:pointer; }
:global(.product-library-precheck--idle) { color:var(--text-secondary); }
:global(.product-library-precheck--running) { color:var(--color-primary); }
:global(.product-library-precheck--ready) { color:var(--status-success); }
:global(.product-library-precheck--warning) { color:var(--status-warning); }
:global(.product-library-precheck--failed) { color:var(--status-danger); }
.product-library-precheck-progress { color:var(--text-secondary); font-variant-numeric:tabular-nums; }
</style>
