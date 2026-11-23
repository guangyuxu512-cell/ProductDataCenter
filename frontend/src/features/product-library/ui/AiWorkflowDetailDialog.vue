<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { NFormItem, NSpace, NText, useMessage } from 'naive-ui'
import { AppDialog, AppSelect } from '@/shared/ui'
import { resumeAiWorkflow, type AiWorkflowState } from '../api/products'
import type { ProductGroup } from '../model/nas-contracts'

const props = defineProps<{ show: boolean; state: AiWorkflowState | null; groups: ProductGroup[]; writable: boolean }>()
const emit = defineEmits<{ 'update:show': [value: boolean]; changed: [] }>()
const message = useMessage(), saving = ref(false), destination = ref('origin')
const options = computed(() => [
  { label: `返回原分组（${props.state?.stageGroupName || '未分组'}）`, value: 'origin' },
  { label: '未分组', value: 'ungrouped' },
  ...props.groups.filter((group) => group.groupId !== props.state?.manualGroupId)
    .map((group) => ({ label: group.name, value: group.groupId })),
])
const labels: Record<string, string> = { pending: '待处理', running: '处理中', paused: '已暂停', routing: '转组中',
  manual: '待人工处理', completed: '已完成', conflict: '待核对', excluded: '不参与', untracked: '暂无记录' }
const eventLabels: Record<string, string> = { claimed: '领取', failed: '失败', paused: '暂停', completed: '完成',
  expired: '领取超时', resumed: '人工恢复' }
watch(() => props.show, () => { destination.value = 'origin' })
async function confirm() {
  if (!props.state || props.state.status !== 'manual') { emit('update:show', false); return }
  saving.value = true
  try {
    await resumeAiWorkflow(props.state.productId, destination.value)
    message.success('商品已恢复处理'); emit('update:show', false); emit('changed')
  } catch (error) { message.error(error instanceof Error ? error.message : '恢复处理失败') }
  finally { saving.value = false }
}
</script>

<template>
  <AppDialog :show="show" title="AI 处理记录" size="md" :positive-text="state?.status === 'manual' ? '恢复处理' : '关闭'"
    :show-negative="state?.status === 'manual'" :loading="saving" :positive-disabled="saving || (state?.status === 'manual' && !writable)"
    @update:show="!saving && emit('update:show', $event)" @confirm="confirm">
    <NSpace v-if="state" vertical>
      <div>当前状态：{{ state.status === 'pending' && state.hasStageRecord === false ? '暂无记录' : labels[state.status] || state.status }}</div>
      <NText v-if="state.hasStageRecord === false && state.status === 'pending'" depth="3">当前环节没有本流程的处理记录；商品可能以前已由人工或其他系统处理。</NText>
      <div>原分组：{{ state.stageGroupName || '未分组' }}</div>
      <div>连续失败：{{ state.failureCount }} 次</div>
      <NText v-if="state.participation === 'excluded'" depth="3">当前分组不接受新的 AI 处理任务，也不会自动转人工；已有处理记录保留。</NText>
      <NText v-else-if="state.autoRoutingEnabled === false" depth="3">自动转人工未启用。</NText>
      <div v-if="state.failureReason">最近原因：{{ state.failureReason }}</div>
      <div v-if="state.routingError">{{ state.routingError }}</div>
      <NFormItem v-if="state.status === 'manual'" label="恢复到"><AppSelect v-model="destination" :options="options" filterable aria-label="恢复分组" /></NFormItem>
      <NText v-if="state.history.length" strong>最近处理记录</NText>
      <NText v-for="(item, index) in [...state.history].reverse()" :key="index" depth="3">
        {{ item.at }} · {{ item.groupName }} · {{ eventLabels[item.type] || item.type }}{{ item.reason ? `：${item.reason}` : '' }}
      </NText>
    </NSpace>
  </AppDialog>
</template>
