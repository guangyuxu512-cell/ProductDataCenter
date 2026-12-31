<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { NFormItem, NSpace, NText, useMessage } from 'naive-ui'
import { AppDialog, AppInput, AppSelect } from '@/shared/ui'
import { workflowLabels as labels, workflowProgress } from '../model/workflow-progress'
import { resumeAiWorkflow, type AiWorkflowState } from '../api/products'

const props = defineProps<{ show: boolean; state: AiWorkflowState | null; writable: boolean }>()
const emit = defineEmits<{ 'update:show': [value: boolean]; changed: [] }>()
const message = useMessage(), saving = ref(false)
const selected = ref(''), answer = ref('')
const reviews = computed(() => props.state?.ledgerTasks?.filter(t => t.state === 'review') ?? [])
const legacy = computed(() => !!props.state?.legacyReview || !!props.state && ['manual', 'conflict', 'routing'].includes(props.state.status))
const key = (t: { taskId: string; sequence: number }) => t.taskId + ':' + t.sequence
const options = computed(() => [
  ...reviews.value.map(t => ({ label: t.label || t.taskId, value: key(t) })),
  ...(legacy.value ? [{ label: '旧版待处理记录', value: 'legacy' }] : []),
])
const target = computed(() => reviews.value.find(t => key(t) === selected.value))
const canAnswer = computed(() => props.writable && (!!target.value || (legacy.value && selected.value === 'legacy')))
const eventLabels: Record<string, string> = { claimed: '领取', failed: '失败', paused: '暂停', completed: '完成',
  review: '待核实', expired: '领取超时', resumed: '人工恢复' }
watch([() => props.show, () => props.state?.productId], () => {
  selected.value = options.value[0]?.value ?? ''
  answer.value = ''
})
watch(selected, () => { answer.value = '' })
async function confirm() {
  if (!props.state || !canAnswer.value) { emit('update:show', false); return }
  if (saving.value || !answer.value.trim()) return
  saving.value = true
  try {
    await resumeAiWorkflow(props.state.productId, answer.value.trim(), target.value)
    message.success('已交回原任务，等待继续处理')
    emit('update:show', false)
    emit('changed')
  } catch (error) { message.error(error instanceof Error ? error.message : '提交失败') }
  finally { saving.value = false }
}
</script>

<template>
  <AppDialog :show="show" title="AI 处理记录" size="md" :positive-text="canAnswer ? '交回原任务' : '关闭'"
    :show-negative="canAnswer" :loading="saving" :positive-disabled="saving || (canAnswer && !answer.trim())"
    @update:show="!saving && emit('update:show', $event)" @confirm="confirm">
    <NSpace v-if="state" vertical>
      <div>当前分组 {{ state.stageGroupName || '未分组' }}</div>
      <div>处理进度 {{ workflowProgress(state).label }}</div>
      <NFormItem v-if="writable && options.length > 1" label="要处理的任务">
        <AppSelect v-model="selected" :options="options" aria-label="要处理的任务" />
      </NFormItem>
      <template v-if="canAnswer">
        <NText strong>{{ target?.label || '旧版待处理记录' }} · {{ target?.reason || state.legacyReview || state.failureReason || '请核对原记录' }}</NText>
        <NFormItem label="处理意见">
          <AppInput v-model="answer" type="textarea" :maxlength="500" aria-label="处理意见" placeholder="告诉 AI 应该怎样继续，当前分组不变" />
        </NFormItem>
      </template>
      <NSpace v-for="task in state.ledgerTasks" :key="task.taskId" vertical size="small">
        <NText strong>{{ task.label || '任务' }} · {{ labels[task.state] }}</NText>
        <NText v-if="task.reason">{{ task.reason }}</NText>
        <NText v-if="task.answer">处理意见 {{ task.answer }}</NText>
        <NText depth="3">{{ task.taskId }}</NText>
      </NSpace>
      <NText v-if="state.hasStageRecord === false && !state.ledgerTasks?.length" depth="3">暂无处理记录，商品可能以前已由人工或其他系统处理。</NText>
      <div v-if="!state.ledgerTasks">连续失败 {{ state.failureCount }} 次</div>
      <div v-if="state.failureReason && !state.ledgerTasks?.length">最近原因：{{ state.failureReason }}</div>
      <div v-if="state.routingError">{{ state.routingError }}</div>
      <NText v-if="state.history.length" strong>最近处理记录</NText>
      <NText v-for="(item, index) in [...state.history].reverse()" :key="index" depth="3">
        {{ item.at }} · {{ item.label || item.groupName }} · {{ eventLabels[item.type] || item.type }}{{ item.reason ? `：${item.reason}` : '' }}
      </NText>
    </NSpace>
  </AppDialog>
</template>
