<script setup lang="ts">
import { computed } from 'vue'
import {
  NConfigProvider, NDialogProvider, NGlobalStyle, NLoadingBarProvider,
  NMessageProvider, NNotificationProvider, darkTheme, dateZhCN, zhCN,
} from 'naive-ui'
import { RouterView } from 'vue-router'
import { createNaiveThemeOverrides } from '@/app/providers/naive-theme'
import { APP_OVERLAY_HOST_SELECTOR } from '@/shared/ui/overlay-host'
import { useThemeStore } from '@/stores/theme'

const theme = useThemeStore()
const naiveTheme = computed(() => theme.resolvedTheme === 'dark' ? darkTheme : null)
const overrides = computed(() => createNaiveThemeOverrides(theme.resolvedPreset))
</script>

<template>
  <NConfigProvider abstract :theme="naiveTheme" :theme-overrides="overrides" :locale="zhCN" :date-locale="dateZhCN">
    <NGlobalStyle />
    <NLoadingBarProvider>
      <NDialogProvider :to="APP_OVERLAY_HOST_SELECTOR">
        <NNotificationProvider>
          <NMessageProvider>
            <RouterView />
          </NMessageProvider>
        </NNotificationProvider>
      </NDialogProvider>
    </NLoadingBarProvider>
  </NConfigProvider>
</template>
