<script setup lang="ts">
import { computed } from 'vue'
import { Folder, Layers, LayoutGrid, Plus, Settings2 } from '@lucide/vue'
import { NEllipsis } from 'naive-ui'
import { ContextSwitchBar } from '@/shared/components'
import ThemeSelector from '@/shared/components/ThemeSelector.vue'
import { AppButton } from '@/shared/ui'
import type { ReviewCounts } from '../api/products'
import type { ProductGroup } from '../model/nas-contracts'

const props = defineProps<{
  groups: ProductGroup[]
  activeGroup: string
  review: boolean
  writable: boolean
  hasReview: boolean
  counts?: ReviewCounts
  countsError: boolean
  all?: number
}>()
defineEmits<{ view: [key: string]; group: [id: string]; manage: [] }>()
const tabs = computed(() => [
  { key: 'all', label: '全部商品', count: props.all },
  { key: 'ungrouped', label: '未分组', count: props.counts?.ungrouped },
  ...(props.hasReview ? [{ key: 'review', label: '待人工', count: props.counts?.review }] : []),
])
const current = computed(() => props.review ? 'review' : props.activeGroup === 'ungrouped' ? 'ungrouped' : 'all')
const folders = computed(() => [
  { groupId: '', name: '全部分组', count: props.review ? props.counts?.review : props.all },
  ...props.groups.map(group => ({ ...group, count: props.review
    ? props.counts && (props.counts.byGroup[group.groupId] ?? 0) : group.productCount })),
])
</script>

<template>
  <header class="library-top">
    <strong><Layers :size="21" />商品云库</strong>
    <ContextSwitchBar label="商品库视图" appearance="bare" :items="tabs" :active-key="current" @select="$emit('view', $event)">
      <template #icon="{ item }">
        <small :title="countsError ? '统计读取失败，请刷新' : undefined">
          {{ tabs.find(tab => tab.key === item.key)?.count?.toLocaleString() ?? '—' }}
        </small>
      </template>
    </ContextSwitchBar>
    <ThemeSelector />
  </header>
  <aside class="library-rail">
    <div class="rail-heading">
      商品分组
      <AppButton v-if="writable" size="small" tone="text" aria-label="新建分组" title="新建分组" @click="$emit('manage')">
        <Plus :size="16" />
      </AppButton>
    </div>
    <nav aria-label="选择分组">
      <AppButton v-for="group in folders" :key="group.groupId" tone="text" block
        :aria-label="group.name" :aria-pressed="activeGroup === group.groupId" @click="$emit('group', group.groupId)">
        <LayoutGrid v-if="!group.groupId" :size="15" /><Folder v-else :size="15" />
        <NEllipsis class="group-name" :line-clamp="2">{{ group.name }}</NEllipsis>
        <small>{{ group.count?.toLocaleString() ?? '—' }}</small>
      </AppButton>
    </nav>
    <AppButton class="manage" block tone="text" @click="$emit('manage')">
      <Settings2 :size="16" />分组管理
    </AppButton>
  </aside>
</template>

<style scoped>
.library-top, .library-top strong, .rail-heading {
  display: flex;
  align-items: center;
}
.library-top {
  grid-column: 1 / -1;
  padding-right: var(--space-3);
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border-subtle);
}
.library-top strong {
  flex: 0 0 var(--library-rail);
  padding-inline: var(--space-4);
  gap: var(--space-2);
  font-size: 16px;
}
.library-top strong svg { color: var(--color-primary); }
.library-top :deep(nav) { height: 100%; margin-right: auto; gap: var(--space-4); }
.library-top :deep(nav button) {
  height: 100%;
  padding: 0 var(--space-2);
  border-radius: 0;
  background: transparent;
  color: var(--text-secondary);
}
.library-top :deep(nav button[aria-pressed=true]) {
  color: var(--text-link);
  box-shadow: inset 0 -3px currentColor;
  font-weight: 600;
}
.library-top :deep(nav .n-button__border), .library-top :deep(nav .n-button__state-border) { display: none; }
small { font-size: 12px; font-variant-numeric: tabular-nums; font-weight: 500; opacity: .85; }
.library-top small { order: 1; }
.library-rail {
  display: grid;
  grid-template-rows: auto minmax(0, 1fr) auto;
  border-right: 1px solid var(--border-subtle);
  background: var(--library-rail-bg);
  padding: var(--space-2);
}
.rail-heading {
  min-height: 36px;
  justify-content: space-between;
  color: var(--text-secondary);
  font-size: var(--font-size-secondary);
  padding-left: var(--space-2);
  margin-bottom: var(--space-1);
}
.rail-heading button { padding: var(--space-1); }
.library-rail nav { overflow-y: auto; scrollbar-width: thin; }
.library-rail :deep(nav button), .manage {
  min-height: 36px;
  height: auto;
  padding-block: var(--space-1);
  padding-inline: var(--space-2);
  margin-bottom: var(--space-1);
  color: var(--text-secondary);
}
.library-rail :deep(.n-button__content) { min-width: 0; width: 100%; gap: var(--space-2); justify-content: start; }
.library-rail :deep(.group-name) {
  min-width: 0;
  white-space: normal;
  overflow-wrap: anywhere;
  line-height: var(--line-height-compact);
  text-align: left;
  text-wrap: balance;
}
.library-rail :deep(svg), small { flex-shrink: 0; }
.library-rail small { margin-left: auto; }
.library-rail :deep(nav button[aria-pressed=true]) {
  background: var(--color-primary-soft);
  color: var(--text-link);
  font-weight: 600;
  box-shadow: inset 3px 0 currentColor;
}
.manage { margin-top: var(--space-2); border-top: 1px solid var(--border-subtle); }
@media (max-width: 840px) {
  .library-top :deep(nav) { gap: var(--space-1); }
  .library-top :deep(.theme-selector__current) { display: none; }
}
</style>
