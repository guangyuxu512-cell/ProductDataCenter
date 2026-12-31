import type { AiWorkflowState } from '../api/products'

export const workflowLabels = {
  pending: '待处理', running: '处理中', paused: '已暂停', routing: '待人工', manual: '待人工',
  completed: '已完成', conflict: '待核对', excluded: '不参与', untracked: '暂无记录',
  review: '待人工', failed: '失败', retry: '待重试',
}

export function workflowProgress(item: AiWorkflowState) {
  const tasks = item.ledgerTasks?.filter(task => !task.automatic)
  if (tasks?.length && !['manual', 'routing', 'conflict'].includes(item.status)) {
    const counts = new Map<string, number>()
    for (const { state } of tasks) {
      const label = workflowLabels[state]
      counts.set(label, (counts.get(label) ?? 0) + 1)
    }
    const tone = tasks.some(t => ['failed', 'review', 'retry'].includes(t.state)) ? 'warning'
      : tasks.some(t => t.state === 'running') ? 'running' : 'ready'
    return { tone, label: Array.from(counts, ([name, n]) => name + ' ' + n).join(' · ') }
  }
  const tone = ['manual', 'paused', 'conflict', 'failed', 'review'].includes(item.status) ? 'warning'
    : item.status === 'running' ? 'running' : item.status === 'completed' ? 'ready' : 'idle'
  const excluded = item.participation === 'excluded' && item.status !== 'excluded' ? '（已排除）' : ''
  const failures = item.failureCount ? ' · ' + item.failureCount + (item.maxFailures ? '/' + item.maxFailures : '次') : ''
  const status = item.status === 'pending' && item.hasStageRecord === false ? '暂无记录' : workflowLabels[item.status]
  return { tone, label: status + excluded + failures }
}
