<script setup>
import { onMounted, onUnmounted, watch } from 'vue'
import { useThemeStore, mediaQuery } from './stores/theme'
import { useSettingsStore } from './stores/settings'
import { bindVisualViewport } from './utils/visual-viewport'

const themeStore = useThemeStore()
themeStore.apply()

const settingsStore = useSettingsStore()

watch(
  () => themeStore.resolved,
  () => settingsStore.applyThemeColors()
)

let handler = null
let unbindVisualViewport = null

// Another browser tab can sign out while this page still has live sockets.
// Reload on sign-out, but leave same-account access-token refreshes alone.
function handleStorage(event) {
  if (event.storageArea === localStorage && (!event.key || event.key === 'access_token') && !event.newValue) {
    window.location.reload()
  }
}

onMounted(async () => {
  window.addEventListener('storage', handleStorage)
  unbindVisualViewport = bindVisualViewport()
  handler = () => themeStore.onSystemThemeChange()
  mediaQuery.addEventListener('change', handler)
  await settingsStore.fetchSettings()
  themeStore.setMode(settingsStore.themeMode)
  settingsStore.applyThemeColors()
})

onUnmounted(() => {
  window.removeEventListener('storage', handleStorage)
  unbindVisualViewport?.()
  if (handler) {
    mediaQuery.removeEventListener('change', handler)
  }
})
</script>

<template>
  <router-view />
</template>

<style>
/* App-level styles are in global.css */
</style>
