<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { NFormItem, NSpace, NText, useMessage } from 'naive-ui'
import { AppDialog, AppSelect } from '@/shared/ui'
import { workflowLabels as labels, workflowProgress } from '../model/workflow-progress'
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
const eventLabels: Record<string, string> = { claimed: '领取', failed: '失败', paused: '暂停', completed: '完成',
  review: '待核实', expired: '领取超时', resumed: '人工恢复' }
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
      <template v-if="state.ledgerTasks && state.status !== 'manual'">
        <div>当前分类 {{ state.stageGroupName || '未分组' }}</div>
        <div>处理进度 {{ workflowProgress(state).label }}</div>
      </template>
      <template v-else>
        <div>原分组：{{ state.stageGroupName || '未分组' }}</div>
        <div>当前状态：{{ workflowProgress(state).label }}</div>
      </template>
      <NSpace v-for="task in state.ledgerTasks" :key="task.taskId" vertical size="small">
        <NText strong>{{ task.label || '任务' }} · {{ labels[task.state] }}</NText>
        <NText v-if="task.reason">{{ task.reason }}</NText>
        <NText depth="3">{{ task.taskId }}</NText>
      </NSpace>
      <NText v-if="state.hasStageRecord === false && !state.ledgerTasks?.length" depth="3">暂无处理记录，商品可能以前已由人工或其他系统处理。</NText>
      <div v-if="!state.ledgerTasks">连续失败 {{ state.failureCount }} 次</div>
      <NText v-if="state.participation === 'excluded'" depth="3">当前分组不接受新的 AI 处理任务，也不会自动转人工；已有处理记录保留。</NText>
      <NText v-else-if="!state.ledgerTasks && state.autoRoutingEnabled === false" depth="3">自动转人工未启用。</NText>
      <div v-if="state.failureReason && !state.ledgerTasks?.length">最近原因：{{ state.failureReason }}</div>
      <div v-if="state.routingError">{{ state.routingError }}</div>
      <NFormItem v-if="state.status === 'manual'" label="恢复到"><AppSelect v-model="destination" :options="options" filterable aria-label="恢复分组" /></NFormItem>
      <NText v-if="state.history.length" strong>最近处理记录</NText>
      <NText v-for="(item, index) in [...state.history].reverse()" :key="index" depth="3">
        {{ item.at }} · {{ item.label || item.groupName }} · {{ eventLabels[item.type] || item.type }}{{ item.reason ? `：${item.reason}` : '' }}
      </NText>
    </NSpace>
  </AppDialog>
</template>
