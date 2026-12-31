import { computed, onScopeDispose, reactive, ref, watch } from 'vue'
import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/vue-query'
import { fetchCapabilities, fetchDetail, fetchGroups, fetchProducts, fetchReviewCounts } from '../api/products'
import type { ProductFilters } from './nas-contracts'
import { detailView } from './format'

export function useProductLibrary() {
  const client = useQueryClient()
  const filters = reactive<ProductFilters>({ query: '', platform: '', groupId: '', capturedFrom: '', capturedTo: '', page: 1, pageSize: 20 })
  const selected = ref<string[]>([])
  const detailId = ref<string | null>(null)
  const backgroundRefreshing = ref(false)
  const counts = reactive(new Map<string, number>())
  const filterKey = computed(() => JSON.stringify([filters.query.trim(), filters.platform, filters.groupId, filters.capturedFrom, filters.capturedTo, !!filters.review]))
  const list = useQuery({
    queryKey: computed(() => ['products', filterKey.value, filters.page, filters.pageSize] as const),
    queryFn: async ({ signal, queryKey }) => {
      const [, current, page, pageSize] = queryKey
      const [query, platform, groupId, capturedFrom, capturedTo, review] = JSON.parse(current) as [string, ProductFilters['platform'], string, string, string, boolean]
      const response = await fetchProducts({ query, platform, groupId, capturedFrom, capturedTo, review, page, pageSize }, review || !counts.has(current), signal)
      if (!signal.aborted && current === filterKey.value && response.totalIncluded && response.total !== null) {
        counts.set(current, response.total)
      }
      return response
    },
    staleTime: 0,
    placeholderData: (data, previous) => previous?.queryKey[1] === filterKey.value ? data : undefined,
  })
  const groups = useQuery({ queryKey: ['product-groups'], queryFn: ({ signal }) => fetchGroups(signal) })
  const capabilities = useQuery({ queryKey: ['capabilities'], queryFn: ({ signal }) => fetchCapabilities(signal) })
  const summaries = useQuery({
    queryKey: ['workflow-review-counts'],
    enabled: computed(() => capabilities.data.value?.workflowReview === true),
    queryFn: ({ signal }) => fetchReviewCounts(signal),
    refetchInterval: 30_000,
  })
  watch(() => list.data.value?.total, (count) => {
    if (!filters.review || count == null || detailId.value || selected.value.length) return
    filters.page = Math.min(filters.page, Math.max(1, Math.ceil(count / filters.pageSize)))
  })
  const detail = useQuery({
    queryKey: computed(() => ['product-detail', detailId.value] as const),
    enabled: computed(() => detailId.value !== null),
    queryFn: ({ signal, queryKey }) => fetchDetail(queryKey[1]!, signal),
    select: detailView,
    staleTime: 0,
    placeholderData: keepPreviousData,
  })
  watch(filterKey, () => {
    counts.clear()
    filters.page = 1; selected.value = []; detailId.value = null
  }, { flush: 'sync' })
  watch(() => [filters.page, filters.pageSize], () => { selected.value = []; detailId.value = null }, { flush: 'sync' })

  async function refresh() {
    counts.clear()
    selected.value = []
    void client.invalidateQueries({ queryKey: ['product-category-paths'] })
    await Promise.all([
      client.invalidateQueries({ queryKey: ['products'] }),
      client.invalidateQueries({ queryKey: ['product-groups'] }),
      client.invalidateQueries({ queryKey: ['workflow-review-counts'] }),
      client.invalidateQueries({ queryKey: ['ai-workflow'] }),
      client.invalidateQueries({ queryKey: ['product-detail'] }),
    ])
  }

  // Refresh the current page and its count without blocking the table, resetting
  // selections or reloading an open edit draft. Pause while rows are selected so
  // arriving products cannot move selected rows out of view during a bulk action.
  async function refreshInBackground() {
    if (document.hidden || selected.value.length || list.isFetching.value || backgroundRefreshing.value) return
    backgroundRefreshing.value = true
    const current = filterKey.value
    const previousCount = counts.get(current)
    counts.delete(current)
    try {
      const [updated] = await Promise.all([list.refetch(), groups.refetch()])
      if (updated.isError && current === filterKey.value && previousCount !== undefined && !counts.has(current)) {
        counts.set(current, previousCount)
      }
    }
    finally { backgroundRefreshing.value = false }
  }
  const refreshTimer = window.setInterval(() => { void refreshInBackground() }, 30_000)
  onScopeDispose(() => window.clearInterval(refreshTimer))

  function reset() {
    Object.assign(filters, { query: '', platform: '', capturedFrom: '', capturedTo: '', page: 1 })
  }

  return { filters, selected, detailId, list, groups, capabilities, detail, backgroundRefreshing,
    total: computed(() => list.data.value?.total ?? counts.get(filterKey.value) ?? 0), refresh, summaries,
    refreshInBackground, reset }
}
