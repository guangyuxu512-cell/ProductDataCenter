<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { NFormItem, NSpace, NSwitch, NText, useMessage } from 'naive-ui'
import { AppDialog, AppSelect } from '@/shared/ui'
import { fetchListingClosureRules, saveListingClosureRules, type ListingClosureRules } from '../api/products'
import type { ProductGroup } from '../model/nas-contracts'

const props = defineProps<{ show: boolean; groups: ProductGroup[] }>()
const emit = defineEmits<{ 'update:show': [value: boolean] }>()
const message = useMessage()
const loading = ref(false), saving = ref(false)
const config = ref<ListingClosureRules>({ version: 0, enabled: false, publishedGroupId: null, attributeFailedGroupId: null })
const options = computed(() => props.groups.map((group) => ({ label: group.name, value: group.groupId })))

watch(() => props.show, async (show) => {
  if (!show) return
  loading.value = true
  try { config.value = await fetchListingClosureRules() }
  catch (error) { message.error(error instanceof Error ? error.message : '读取上架分组规则失败'); emit('update:show', false) }
  finally { loading.value = false }
})

async function save() {
  if (saving.value || loading.value) return
  if (config.value.enabled && (!config.value.publishedGroupId || !config.value.attributeFailedGroupId ||
      config.value.publishedGroupId === config.value.attributeFailedGroupId)) {
    message.error('请分别选择不同的已上架和待修正分组'); return
  }
  saving.value = true
  try { config.value = await saveListingClosureRules(config.value); message.success('上架分组规则已保存'); emit('update:show', false) }
  catch (error) { message.error(error instanceof Error ? error.message : '保存上架分组规则失败') }
  finally { saving.value = false }
}
</script>

<template>
  <AppDialog :show="show" title="上架分组规则" size="md" positive-text="保存规则" :loading="saving"
    :positive-disabled="loading || saving" @update:show="!saving && emit('update:show', $event)" @confirm="save">
    <NSpace vertical>
      <NText depth="3">所有目标店铺确认在售后转入已上架；明确的属性失败转入待修正。</NText>
      <NFormItem label="自动转组"><NSwitch v-model:value="config.enabled" aria-label="启用上架自动转组" /></NFormItem>
      <NFormItem label="已上架分组"><AppSelect v-model="config.publishedGroupId" :options="options" filterable aria-label="已上架分组" /></NFormItem>
      <NFormItem label="属性待修正分组"><AppSelect v-model="config.attributeFailedGroupId" :options="options" filterable aria-label="属性待修正分组" /></NFormItem>
      <NText depth="3">待确认、未提交、草稿或仓库不会当作已上架。商品或规则变化时保留当前分组。</NText>
    </NSpace>
  </AppDialog>
</template>
