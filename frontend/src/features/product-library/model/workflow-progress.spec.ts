import { describe, expect, it } from 'vitest'

import type { AiWorkflowState, LedgerTask } from '../api/products'
import { workflowProgress } from './workflow-progress'

const base: AiWorkflowState = {
  productId: 'manual:12345678', stageGroupId: null, stageGroupName: '厨房',
  status: 'completed', failureCount: 0, failureReason: '', lastFailureAt: null,
  manualGroupId: null, routingError: null, updatedAt: '', history: [],
}
function task(label: string, state: LedgerTask['state']): LedgerTask {
  return { kind: label, label, taskId: label, state, step: 'work', sequence: 1, ruleVersion: 1 }
}

describe('按工序显示进度', () => {
  it('同一商品可同时完成改图并等待核实属性，切换分类不修改进度', () => {
    const ledgerTasks = [task('改图', 'completed'), task('属性', 'review'), task('标题', 'completed')]
    for (const stageGroupName of ['厨房', '收纳']) {
      expect(workflowProgress({ ...base, stageGroupName, ledgerTasks })).toEqual({
        label: '已完成 2 · 待人工 1', tone: 'warning',
      })
    }
  })
  it('保留旧任务的进度，不将未开工的商品算成已领取', () => {
    expect(workflowProgress(base).label).toBe('已完成')
    expect(workflowProgress({ ...base, status: 'pending', hasStageRecord: false, ledgerTasks: [] }).label).toBe('暂无记录')
    expect(workflowProgress({ ...base, ledgerTasks: [task('标题', 'retry')] }).tone).toBe('warning')
    expect(workflowProgress({ ...base, ledgerTasks: [task('标题', 'running')] }).tone).toBe('running')
  })
})
