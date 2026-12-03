<script setup lang="ts">
import { NSpace, NText } from 'naive-ui'
import { AppDialog } from '@/shared/ui'
import type { ListingClosureProduct } from '../api/products'
import { listingOutcome, listingReason } from '../model/listing-closure'

defineProps<{ show: boolean; state: ListingClosureProduct | null }>()
const emit = defineEmits<{ 'update:show': [value: boolean] }>()
</script>

<template>
  <AppDialog :show="show" title="逐店上架结果" size="md" positive-text="关闭" :show-negative="false"
    @update:show="emit('update:show', $event)" @confirm="emit('update:show', false)">
    <NSpace v-if="state" vertical>
      <NText depth="3">批次：{{ state.batchId }}</NText>
      <div v-for="shop in state.shops" :key="shop.shopId">
        店铺 {{ shop.shopId }}：{{ listingOutcome(shop.outcome) }} · 第 {{ shop.attempt }} 次
        <NText v-if="shop.reasonCode" depth="3">（{{ listingReason(shop.reasonCode) }}）</NText>
      </div>
      <NText v-if="state.move?.status === 'conflict'" type="warning">转组待核对：{{ state.move.error }}</NText>
      <NText v-else-if="state.move?.status === 'pending'" depth="3">正在转组</NText>
    </NSpace>
  </AppDialog>
</template>
