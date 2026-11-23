<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { NFormItem, NInputNumber, NSpace, NSwitch, NText, useMessage } from 'naive-ui'
import { AppDialog, AppSelect } from '@/shared/ui'
import { fetchAiWorkflowConfig, saveAiWorkflowConfig, type AiWorkflowConfig } from '../api/products'
import type { ProductGroup } from '../model/nas-contracts'

const props = defineProps<{ show: boolean; groups: ProductGroup[] }>()
const emit = defineEmits<{ 'update:show': [value: boolean]; changed: [] }>()
const message = useMessage()
const loading = ref(false), saving = ref(false)
const config = ref<AiWorkflowConfig>({ version: 0, enabled: false, maxFailures: 3, manualGroupId: null, excludedGroupIds: [] })
const options = computed(() => props.groups.map((group) => ({ label: group.name, value: group.groupId })))

function updateExcludedGroups(values: Array<string | number>) {
  config.value.excludedGroupIds = values.map(String)
}

watch(() => props.show, async (show) => {
  if (!show) return
  loading.value = true
  try {
    const current = await fetchAiWorkflowConfig()
    if (!current.manualGroupId) current.manualGroupId = props.groups.find((group) => group.name === '待人工处理')?.groupId ?? null
    if (current.version === 0 && !current.excludedGroupIds.length) {
      current.excludedGroupIds = props.groups.filter((group) => group.name.includes('待上架') || group.name.includes('已上架'))
        .map((group) => group.groupId)
    }
    config.value = current
  } catch (error) {
    message.error(error instanceof Error ? error.message : '读取 AI 处理规则失败')
    emit('update:show', false)
  } finally { loading.value = false }
})

async function save() {
  if (saving.value || loading.value) return
  if (config.value.enabled && !config.value.manualGroupId) { message.error('请选择待人工处理分组'); return }
  if (config.value.manualGroupId && config.value.excludedGroupIds.includes(config.value.manualGroupId)) {
    message.error('待人工处理分组不能同时排除'); return
  }
  if (!Number.isInteger(config.value.maxFailures) || config.value.maxFailures < 1 || config.value.maxFailures > 20) {
    message.error('失败次数须为 1 至 20 的整数'); return
  }
  saving.value = true
  try {
    config.value = await saveAiWorkflowConfig(config.value)
    message.success('AI 处理规则已保存')
    emit('update:show', false); emit('changed')
  } catch (error) { message.error(error instanceof Error ? error.message : '保存 AI 处理规则失败') }
  finally { saving.value = false }
}
</script>

<template>
  <AppDialog :show="show" title="AI 处理规则" size="md" positive-text="保存规则" :loading="saving"
    :positive-disabled="loading || saving" @update:show="!saving && emit('update:show', $event)" @confirm="save">
    <NSpace vertical>
      <NText depth="3">AI 上报处理失败达到次数后自动转组。预检和上架检查不计入失败次数。</NText>
      <NFormItem label="自动转人工"><NSwitch v-model:value="config.enabled" aria-label="启用自动转人工" /></NFormItem>
      <NFormItem label="连续失败次数"><NInputNumber v-model:value="config.maxFailures" :min="1" :max="20" :precision="0" aria-label="连续失败次数" /></NFormItem>
      <NFormItem label="待人工处理分组"><AppSelect v-model="config.manualGroupId" :options="options" filterable aria-label="待人工处理分组" /></NFormItem>
      <NFormItem label="不参与 AI 处理的分组"><AppSelect :model-value="config.excludedGroupIds" :options="options"
        multiple filterable aria-label="排除分组" @update:values="updateExcludedGroups" /></NFormItem>
      <NText depth="3">排除的分组不接受新的 AI 处理任务，也不会触发自动转人工；仍可正常查看、编辑和上架。已开始的任务可以上报结果。</NText>
      <NText depth="3">“待上架”和“已上架”不参与前置 AI 处理；新建分组默认使用此规则，可在这里排除。</NText>
    </NSpace>
  </AppDialog>
</template>
