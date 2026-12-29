<script setup>
import { ref, computed, defineAsyncComponent, onMounted, onUnmounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useTerminalStore } from '../stores/terminal'
import { useAuthStore } from '../stores/auth'
import { useSettingsStore } from '../stores/settings'
import TerminalTabs from '../components/terminal/TerminalTabs.vue'
import TerminalWorkspace from '../components/terminal/TerminalWorkspace.vue'
import { readPaneLayout } from '../utils/pane-layout.js'
import StatusBar from '../components/layout/StatusBar.vue'
import { useI18n } from 'vue-i18n'
import api from '../services/api'
import { usePluginRuntime } from '../plugins/registry'
import { isLocalFileProvider } from '../plugins/file-providers'

import bashIcon from '../assets/shell-icons/gnubash.svg'
import zshIcon from '../assets/shell-icons/zsh.svg'
import fishIcon from '../assets/shell-icons/fishshell.svg'
import nuIcon from '../assets/shell-icons/nushell.svg'
import terminalIcon from '../assets/shell-icons/terminal.svg'

const { t } = useI18n()
const SettingsView = defineAsyncComponent(() => import('./SettingsView.vue'))
const FileBrowser = defineAsyncComponent(() => import('../components/terminal/FileBrowser.vue'))
const FileEditorPane = defineAsyncComponent(() => import('../components/terminal/FileEditorPane.vue'))
const PluginPanelHost = defineAsyncComponent(() => import('../components/plugins/PluginPanelHost.vue'))
const route = useRoute()
const router = useRouter()
const terminalStore = useTerminalStore()
const authStore = useAuthStore()
const settingsStore = useSettingsStore()
const pluginRuntime = usePluginRuntime()

// Restored tabs do not open a WebSocket or resize the remote PTY until selected.
const hasTerminals = computed(() => terminalStore.tabs.some((tab) => tab.panes))
const terminalTabs = computed(() => terminalStore.tabs.filter((tab) => tab.opened))
watch(() => terminalStore.activeTab, (tab) => {
  if (tab?.panes) tab.opened = true
}, { immediate: true })
const currentPane = computed(() => terminalStore.activeTab?.panes?.[terminalStore.activeSession])
const splitting = ref(false)
const splitTarget = ref(null)
const splitError = ref('')
const closing = new Set()
const splitButtons = [
  { direction: 'right', label: 'terminal.splitRight', shortcut: 'Ctrl+Shift+5' },
  { direction: 'down', label: 'terminal.splitDown', shortcut: "Ctrl+Shift+'" }
]
const showFileBrowser = ref(false)
const activeFileItem = ref(null)
const fileEditorRef = ref(null)
let fileOpenVersion = 0
const showUserMenu = ref(false)
const zenMode = ref(false)
const activePluginPanelId = ref('')

function toggleZenMode() {
  if (!document.fullscreenElement) {
    document.documentElement.requestFullscreen().then(() => {
      zenMode.value = true
    }).catch(() => {})
  } else {
    document.exitFullscreen().then(() => {
      zenMode.value = false
    }).catch(() => {})
  }
}

function syncFullscreen() {
  zenMode.value = !!document.fullscreenElement
}

const showShellDialog = ref(false)
const selectedShell = ref('')
const localUsername = ref('')
const localPassword = ref('')
const createError = ref('')
const creating = ref(false)

const isSettingsTab = computed(() => terminalStore.activeTab?.type === 'settings')
const fileBrowserSessionId = computed(() => isSettingsTab.value ? null : terminalStore.activeSession)
const fileBrowserInitialPath = computed(() => fileBrowserSessionId.value ? terminalStore.activeTab?.cwd || '' : '')

watch(fileBrowserSessionId, () => { fileOpenVersion++ }, { flush: 'sync' })
const pluginSidebarPanels = computed(() => pluginRuntime.panels.value.filter((panel) => {
  if (panel.pluginId === 'builtin.file-browser' || panel.id === 'builtin.file-browser.panel') return false
  return !panel.slot || panel.slot === 'terminal.sidebar'
}))
const pluginToolbarItems = computed(() => pluginRuntime.toolbarItems.value.filter((item) => {
  return !item.slot || item.slot === 'terminal.toolbar'
}))
const pluginPanelButtons = computed(() => pluginSidebarPanels.value.filter((panel) => {
  return !pluginToolbarItems.value.some((item) => item.panelId === panel.id || item.panelId === panel.key)
}))
const fileProviders = computed(() => pluginRuntime.fileProviders.value.filter((provider) => {
  return typeof provider?.browse === 'function'
}))
const activeIconPack = computed(() => {
  const configuredIconPack = settingsStore.pluginSettings.activeIconPackId
  return pluginRuntime.iconPacks.value.find((pack) => pack.id === configuredIconPack) ||
    pluginRuntime.iconPacks.value[0] ||
    null
})
const activePluginPanel = computed(() => {
  if (!activePluginPanelId.value) return null
  return pluginSidebarPanels.value.find((panel) => {
    return panel.id === activePluginPanelId.value || panel.key === activePluginPanelId.value
  }) || null
})

// Supported shells with icons — only these are shown if available on the system
const SUPPORTED_SHELLS = [
  { name: 'bash', icon: bashIcon, label: 'Bash' },
  { name: 'zsh', icon: zshIcon, label: 'Zsh' },
  { name: 'fish', icon: fishIcon, label: 'Fish' },
  { name: 'nu', icon: nuIcon, label: 'Nushell' },
  { name: 'sh', icon: terminalIcon, label: 'SH' },
  { name: 'dash', icon: terminalIcon, label: 'Dash' },
  { name: 'ksh', icon: terminalIcon, label: 'Ksh' },
  { name: 'csh', icon: terminalIcon, label: 'Csh' },
  { name: 'tcsh', icon: terminalIcon, label: 'Tcsh' }
]

const availableShells = ref([])
const shells = computed(() => {
  // Resolve the empty selection only after authenticating the local account.
  const options = [{ value: '', label: t('home.defaultShell'), icon: terminalIcon }]
  const inherited = splitTarget.value?.shell
  if (inherited && !availableShells.value.some((shell) => shell.value === inherited)) {
    // A login shell can live outside the discovered paths, including /usr/bin aliases.
    const name = inherited.split('/').pop()
    const known = SUPPORTED_SHELLS.find((shell) => shell.name === name)
    options.push({ value: inherited, label: known?.label || name, icon: known?.icon || terminalIcon })
    return options.concat(availableShells.value.filter((shell) => shell.name !== name))
  }
  return options.concat(availableShells.value)
})

onMounted(async () => {
  document.addEventListener('fullscreenchange', syncFullscreen)
  if (!authStore.user) {
    await authStore.fetchUser()
  }

  if (!settingsStore.loaded) {
    await settingsStore.fetchSettings()
  }

  try {
    await pluginRuntime.loadPlugins()
  } catch (err) {
    console.error('Failed to load plugins:', err)
  }

  if (disposed || !authStore.user) return
  await refreshSessions()
  if (disposed) return
  refreshTimer = setInterval(refreshIfVisible, 8000)
  document.addEventListener('visibilitychange', refreshIfVisible)
  window.addEventListener('focus', refreshIfVisible)
  window.addEventListener('online', refreshIfVisible)

  // Fetch available shells from backend, filter to supported ones
  try {
    const { data } = await api.get('/api/sessions/shells')
    const availableNames = new Set(data.map((s) => s.name))
    availableShells.value = SUPPORTED_SHELLS.filter((s) => availableNames.has(s.name)).map((s) => ({
      value: data.find((d) => d.name === s.name).path,
      ...s
    }))
  } catch {
    // Fallback if API fails
    availableShells.value = [{ name: 'sh', value: '/bin/sh', icon: terminalIcon, label: 'SH' }]
  }

  if (disposed) return
  document.addEventListener('click', closeUserMenu)

  // Auto-open file browser if query param is set
  if (route.query.files === '1') {
    showFileBrowser.value = true
  }
})

watch(
  [
    () => terminalStore.activeTab,
    () => terminalStore.activeTab?.cwd,
    () => terminalStore.activeTab?.username,
    () => settingsStore.tabTitleFormat
  ],
  ([tab]) => {
    if (tab?.type === 'settings') {
      document.title = 'MebTTY - Settings'
    } else if (tab) {
      const title = settingsStore.formatTabTitle(
      settingsStore.tabTitleFormat,
      tab.shell,
      terminalStore.tabs.indexOf(tab) + 1,
      tab.title,
      tab.username,
      tab.cwd
    )
      document.title = `MebTTY - ${title}`
    } else {
      document.title = 'MebTTY'
    }
  },
  { immediate: true }
)

function layoutKey() {
  return `mebtty.split.${authStore.user?.id}`
}

watch(() => terminalStore.activeTab?.layout, (layout) => {
  if (!layout || !authStore.user) return
  try {
    if (typeof layout === 'string') sessionStorage.removeItem(layoutKey())
    else sessionStorage.setItem(layoutKey(), JSON.stringify(layout))
  } catch {
    // Browser storage may be disabled.
  }
}, { deep: true })

let disposed = false
let refreshing = false
let refreshTimer

function closeUserMenu() {
  showUserMenu.value = false
}

function refreshIfVisible() {
  if (!document.hidden) refreshSessions()
}

async function refreshSessions() {
  const user = authStore.user
  const revision = terminalStore.revision
  if (!user || disposed || refreshing || creating.value || splitting.value || closing.size) return
  refreshing = true
  try {
    const { data } = await api.get('/api/sessions/live')
    // Discard stale responses after login changes or a local tab mutation.
    if (disposed || user !== authStore.user || revision !== terminalStore.revision ||
        creating.value || splitting.value || closing.size) return
    if (!data?.user_id || !Array.isArray(data.sessions) || !Array.isArray(data.layouts)) return
    if (data.user_id !== user.id) {
      window.location.reload()
      return
    }
    const id = route.params.sessionId
    const needsFocus = id && !terminalStore.tabForSession(id)
    let saved = null
    if (needsFocus) {
      try {
        saved = readPaneLayout(sessionStorage.getItem(layoutKey()), id)
      } catch {
        // Storage may be disabled. The server still knows the split topology.
      }
    }
    terminalStore.syncLiveTabs(data, saved)
    if (needsFocus) {
      if (terminalStore.tabForSession(id)) terminalStore.focusPane(id, false)
      else router.replace('/terminal')
    }
  } catch (err) {
    // A failed request is not an empty list. Keep active terminals connected.
    console.warn('Failed to refresh live terminals:', err)
  } finally {
    refreshing = false
  }
}

watch(() => route.params.sessionId, (id) => {
  if (!id) return
  if (terminalStore.tabForSession(id)) terminalStore.focusPane(id, false)
  else refreshSessions()
})

onUnmounted(() => {
  disposed = true
  clearInterval(refreshTimer)
  document.removeEventListener('fullscreenchange', syncFullscreen)
  document.removeEventListener('click', closeUserMenu)
  document.removeEventListener('visibilitychange', refreshIfVisible)
  window.removeEventListener('focus', refreshIfVisible)
  window.removeEventListener('online', refreshIfVisible)
})

function handleNewTerminal() {
  splitTarget.value = null
  selectedShell.value = ''
  createError.value = ''
  showShellDialog.value = true
}

function cancelDialog() {
  if (creating.value) return
  localPassword.value = ''
  splitTarget.value = null
  showShellDialog.value = false
}

async function handleSplit(direction) {
  const id = terminalStore.activeSession
  const pane = currentPane.value
  if (!pane || splitting.value || closing.has(id) || showShellDialog.value) return
  splitting.value = true
  splitError.value = ''
  try {
    await terminalStore.splitSession({ id, direction })
  } catch (err) {
    if (err.response?.status === 409 && terminalStore.activeSession === id) {
      splitTarget.value = { id, direction, shell: pane.shell }
      selectedShell.value = pane.shell
      localUsername.value = pane.localUser
      localPassword.value = ''
      createError.value = ''
      showShellDialog.value = true
    } else {
      splitError.value = t('terminal.splitFailed')
    }
  } finally {
    splitting.value = false
  }
}

function handleTabSwitch(tabId) {
  terminalStore.switchTab(tabId)
}

async function handleTabClose(tabId) {
  const tab = terminalStore.tabs.find((tab) => tab.id === tabId)
  if (!tab) return
  const ids = Object.keys(tab.panes || {})
  if (ids.some((id) => closing.has(id))) return
  if (ids.length > 1 && !window.confirm(t('terminal.closeGroup', { count: ids.length }))) return
  ids.forEach((id) => closing.add(id))
  try {
    await terminalStore.closeTab(tabId)
  } catch {
    splitError.value = t('terminal.closeFailed')
  } finally {
    ids.forEach((id) => closing.delete(id))
  }
}

async function handlePaneClose(id) {
  if (closing.has(id)) return
  closing.add(id)
  try {
    await terminalStore.closePane(id)
  } catch {
    splitError.value = t('terminal.closeFailed')
  } finally {
    closing.delete(id)
  }
}

function handlePaneExit(id) {
  // An explicit local close selects the next tab after DELETE succeeds.
  // A remote close must not redirect keystrokes into an unrelated shell.
  if (!closing.has(id)) terminalStore.forgetSession(id)
}

function handleTabRename(tabId, title) {
  terminalStore.renameTab(tabId, title)
}

function handleTabIconChange(tabId, icon) {
  terminalStore.setTabIcon(tabId, icon)
}

function toggleFileBrowser() {
  showFileBrowser.value = !showFileBrowser.value
}

function closeFileBrowser() {
  showFileBrowser.value = false
}

async function handleOpenFile(item) {
  const provider = fileProviders.value.find((candidate) =>
    candidate.id === item.providerId && (!item.providerKey || item.providerKey === candidate.key))
  const local = isLocalFileProvider(provider)
  if (!provider || (local && item.sessionId !== fileBrowserSessionId.value)) return

  const version = ++fileOpenVersion
  const previous = activeFileItem.value
  if (previous && previous.providerId === item.providerId && previous.providerKey === item.providerKey &&
      previous.path === item.path && (!local || previous.sessionId === item.sessionId)) return

  if (fileEditorRef.value && !(await fileEditorRef.value.confirmLeave())) return
  if (version === fileOpenVersion) activeFileItem.value = item
}

function closeFileEditor() {
  fileOpenVersion++
  activeFileItem.value = null
}

function togglePluginPanel(panel) {
  const panelId = panel.id || panel.key
  activePluginPanelId.value = activePluginPanelId.value === panelId ? '' : panelId
}

function closePluginPanel() {
  activePluginPanelId.value = ''
}

function handlePluginToolbarItem(item) {
  if (typeof item.action === 'function') {
    item.action({ terminalStore, settingsStore, activeTab: terminalStore.activeTab })
    return
  }

  if (item.panelId) {
    const panel = pluginSidebarPanels.value.find((candidate) => {
      return candidate.id === item.panelId || candidate.key === item.panelId
    })
    if (panel) togglePluginPanel(panel)
  }
}

function pluginButtonLabel(item) {
  return item.icon || item.title?.charAt(0)?.toUpperCase() || item.name?.charAt(0)?.toUpperCase() || '*'
}

function openSettings() {
  showUserMenu.value = false
  terminalStore.openSettingsTab()
}

async function createNewSession() {
  if (creating.value || !localUsername.value.trim() || !localPassword.value) return
  createError.value = ''
  creating.value = true
  try {
    await terminalStore.createSession(
      selectedShell.value,
      localUsername.value.trim(),
      localPassword.value,
      splitTarget.value
    )
    showShellDialog.value = false
    splitTarget.value = null
    localPassword.value = ''
  } catch (err) {
    createError.value = err.response?.data?.detail || t('home.localLoginFailed')
    console.error('Failed to create session:', err)
  } finally {
    creating.value = false
  }
}

function goHome() {
  terminalStore.activeTabId = null
  router.push('/terminal')
}

function logout() {
  authStore.logout()
  router.push('/login')
}
</script>

<template>
  <!-- The login dialog is teleported outside this subtree. A restoring
       terminal must never take focus while credentials are being entered. -->
  <div class="terminal-page" :class="{ 'zen-mode': zenMode }" :inert="showShellDialog">
    <div class="terminal-header">
      <div class="header-left">
        <button class="btn-home" @click="goHome" :title="t('terminal.home')">
          <img src="/logo.svg" alt="" aria-hidden="true" />
        </button>
        <span class="header-brand">MebTTY</span>
      </div>
      <div class="header-tabs">
        <TerminalTabs
          :tabs="terminalStore.tabs"
          :activeTabId="terminalStore.activeTabId"
          @switch="handleTabSwitch"
          @close="handleTabClose"
          @rename="handleTabRename"
          @icon-change="handleTabIconChange"
          @new-tab="handleNewTerminal"
        />
      </div>
      <div class="header-right">
        <template v-if="currentPane">
          <button
            v-for="button in splitButtons"
            :key="button.direction"
            class="toolbar-btn"
            :data-split="button.direction"
            :title="t(button.label) + ' (' + button.shortcut + ')'"
            :aria-label="t(button.label)"
            :disabled="splitting"
            @click="handleSplit(button.direction)"
          >
            <svg width="16" height="16" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.5">
              <rect x="1.75" y="2.75" width="16.5" height="14.5" rx="1.5" />
              <path :d="button.direction === 'right' ? 'M10 3v14' : 'M2 10h16'" />
            </svg>
          </button>
        </template>
        <button
          class="toolbar-btn"
          :class="{ active: showFileBrowser }"
          @click="toggleFileBrowser"
          :title="t('toolbar.fileBrowser')"
        >
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M22 19a2 2 0 01-2 2H4a2 2 0 01-2-2V5a2 2 0 012-2h5l2 3h9a2 2 0 012 2z"/>
          </svg>
        </button>
        <button
          v-for="panel in pluginPanelButtons"
          :key="panel.key"
          class="toolbar-btn"
          :class="{ active: activePluginPanelId === (panel.id || panel.key) }"
          @click="togglePluginPanel(panel)"
          :title="panel.title || panel.name || panel.pluginName"
        >
          <span class="toolbar-plugin-icon">{{ pluginButtonLabel(panel) }}</span>
        </button>
        <button
          v-for="item in pluginToolbarItems"
          :key="item.key"
          class="toolbar-btn"
          :class="{ active: item.panelId && activePluginPanelId === item.panelId }"
          @click="handlePluginToolbarItem(item)"
          :title="item.title || item.name || item.pluginName"
        >
          <span class="toolbar-plugin-icon">{{ pluginButtonLabel(item) }}</span>
        </button>
        <button
          class="toolbar-btn"
          :class="{ active: zenMode }"
          @click="toggleZenMode"
          :title="t('toolbar.zenMode')"
        >
          <!-- Expand icon (non-zen) -->
          <svg v-if="!zenMode" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <polyline points="15 3 21 3 21 9"/>
            <polyline points="9 21 3 21 3 15"/>
            <line x1="21" y1="3" x2="14" y2="10"/>
            <line x1="3" y1="21" x2="10" y2="14"/>
          </svg>
          <!-- Contract icon (zen/fullscreen) -->
          <svg v-else width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <polyline points="4 14 10 14 10 20"/>
            <polyline points="20 10 14 10 14 4"/>
            <line x1="14" y1="10" x2="21" y2="3"/>
            <line x1="3" y1="21" x2="10" y2="14"/>
          </svg>
        </button>
        <div class="user-menu-wrapper" @click.stop>
          <button class="user-label" @click="showUserMenu = !showUserMenu">
            <img v-if="authStore.avatar" :src="authStore.avatar" class="user-avatar" :alt="authStore.username" />
            <span v-else class="username">{{ authStore.username }}</span>
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <polyline points="6 9 12 15 18 9" />
            </svg>
          </button>
          <div v-if="showUserMenu" class="user-dropdown">
            <button class="dropdown-item" @click="openSettings">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <circle cx="12" cy="12" r="3" />
                <path d="M19.4 15a1.65 1.65 0 00.33 1.82l.06.06a2 2 0 010 2.83 2 2 0 01-2.83 0l-.06-.06a1.65 1.65 0 00-1.82-.33 1.65 1.65 0 00-1 1.51V21a2 2 0 01-2 2 2 2 0 01-2-2v-.09A1.65 1.65 0 009 19.4a1.65 1.65 0 00-1.82.33l-.06.06a2 2 0 01-2.83 0 2 2 0 010-2.83l.06-.06A1.65 1.65 0 004.68 15a1.65 1.65 0 00-1.51-1H3a2 2 0 01-2-2 2 2 0 012-2h.09A1.65 1.65 0 004.6 9a1.65 1.65 0 00-.33-1.82l-.06-.06a2 2 0 010-2.83 2 2 0 012.83 0l.06.06A1.65 1.65 0 009 4.68a1.65 1.65 0 001-1.51V3a2 2 0 012-2 2 2 0 012 2v.09a1.65 1.65 0 001 1.51 1.65 1.65 0 001.82-.33l.06-.06a2 2 0 012.83 0 2 2 0 010 2.83l-.06.06A1.65 1.65 0 0019.32 9a1.65 1.65 0 001.51 1H21a2 2 0 012 2 2 2 0 01-2 2h-.09a1.65 1.65 0 00-1.51 1z" />
              </svg>
              {{ t('toolbar.settings') }}
            </button>
            <button class="dropdown-item" @click="logout">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <path d="M9 21H5a2 2 0 01-2-2V5a2 2 0 012-2h4" />
                <polyline points="16 17 21 12 16 7" />
                <line x1="21" y1="12" x2="9" y2="12" />
              </svg>
              {{ t('terminal.logout') }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <div
      class="terminal-main"
      :class="{ 'sidebar-overlay': settingsStore.sidebarMode === 'overlay' }"
    >
      <div
        v-if="settingsStore.sidebarOnLeft && (showFileBrowser || activeFileItem || activePluginPanel)"
        class="sidebar-stack sidebar-left"
      >
        <FileBrowser
          v-if="showFileBrowser"
          :position="settingsStore.sidebarPosition"
          :sessionId="fileBrowserSessionId"
          :initialPath="fileBrowserInitialPath"
          :providers="fileProviders"
          :iconPack="activeIconPack"
          @close="closeFileBrowser"
          @open-file="handleOpenFile"
        />
        <FileEditorPane
          v-if="activeFileItem"
          ref="fileEditorRef"
          :item="activeFileItem"
          :position="settingsStore.sidebarPosition"
          @close="closeFileEditor"
        />
        <PluginPanelHost
          v-if="activePluginPanel"
          :panel="activePluginPanel"
          :position="settingsStore.sidebarPosition"
          @close="closePluginPanel"
        />
      </div>
      <div class="terminal-body">
        <!-- Settings tab content -->
        <SettingsView
          v-if="isSettingsTab"
          :embedded="true"
        />
        <TerminalWorkspace
          v-for="tab in terminalTabs"
          :key="tab.id"
          v-show="tab.id === terminalStore.activeTabId"
          :active="tab.id === terminalStore.activeTabId"
          :tab="tab"
          @split="handleSplit"
          @close="handlePaneClose"
          @exit="handlePaneExit"
        />
        <button v-if="splitError" role="alert" class="pane-error dialog-error" @click="splitError = ''">
          {{ splitError }} ×
        </button>
        <!-- Welcome / empty state -->
        <div v-if="!isSettingsTab && !terminalStore.activeTab" class="welcome-page">
          <div class="welcome-hero">
            <div class="welcome-logo">
              <img src="/logo.svg" alt="MebTTY" />
            </div>
            <h1>{{ t('terminal.welcome') }}, <span class="accent">{{ authStore.username }}</span></h1>
            <p class="text-subtext">{{ t(hasTerminals ? 'terminal.resumeSubtitle' : 'terminal.welcomeSubtitle') }}</p>
            <button class="btn-new-terminal" @click="handleNewTerminal">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <line x1="12" y1="5" x2="12" y2="19" />
                <line x1="5" y1="12" x2="19" y2="12" />
              </svg>
              {{ t('terminal.newTerminal') }}
            </button>
          </div>

          <div class="quick-start">
            <h3>{{ t('terminal.quickStart') }}</h3>
            <div class="tips-grid">
              <div class="tip-item">
                <div class="tip-icon tip-icon-primary">
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <line x1="12" y1="5" x2="12" y2="19" />
                    <line x1="5" y1="12" x2="19" y2="12" />
                  </svg>
                </div>
                <div class="tip-text">{{ t('terminal.tipNew') }}</div>
              </div>
              <div class="tip-item">
                <div class="tip-icon tip-icon-info">
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <rect x="2" y="4" width="20" height="16" rx="2" />
                    <line x1="8" y1="4" x2="8" y2="20" />
                  </svg>
                </div>
                <div class="tip-text">{{ t('terminal.tipSwitch') }}</div>
              </div>
              <div class="tip-item">
                <div class="tip-icon tip-icon-info">
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <path d="M17 3a2.83 2.83 0 114 4L7.5 20.5 2 22l1.5-5.5L17 3z" />
                  </svg>
                </div>
                <div class="tip-text">{{ t('terminal.tipRename') }}</div>
              </div>
              <div class="tip-item">
                <div class="tip-icon tip-icon-warning">
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <line x1="18" y1="6" x2="6" y2="18" />
                    <line x1="6" y1="6" x2="18" y2="18" />
                  </svg>
                </div>
                <div class="tip-text">{{ t('terminal.tipClose') }}</div>
              </div>
              <div class="tip-item">
                <div class="tip-icon tip-icon-info">
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <path d="M22 19a2 2 0 01-2 2H4a2 2 0 01-2-2V5a2 2 0 012-2h5l2 3h9a2 2 0 012 2z"/>
                  </svg>
                </div>
                <div class="tip-text">{{ t('terminal.tipFiles') }}</div>
              </div>
              <div class="tip-item">
                <div class="tip-icon tip-icon-info">
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <circle cx="12" cy="12" r="3" />
                    <path d="M19.4 15a1.65 1.65 0 00.33 1.82l.06.06a2 2 0 010 2.83 2 2 0 01-2.83 0l-.06-.06a1.65 1.65 0 00-1.82-.33 1.65 1.65 0 00-1 1.51V21a2 2 0 01-2 2 2 2 0 01-2-2v-.09A1.65 1.65 0 009 19.4a1.65 1.65 0 00-1.82.33l-.06.06a2 2 0 01-2.83 0 2 2 0 010-2.83l.06-.06A1.65 1.65 0 004.68 15a1.65 1.65 0 00-1.51-1H3a2 2 0 01-2-2 2 2 0 012-2h.09A1.65 1.65 0 004.6 9a1.65 1.65 0 00-.33-1.82l-.06-.06a2 2 0 010-2.83 2 2 0 012.83 0l.06.06A1.65 1.65 0 009 4.68a1.65 1.65 0 001-1.51V3a2 2 0 012-2 2 2 0 012 2v.09a1.65 1.65 0 001 1.51 1.65 1.65 0 001.82-.33l.06-.06a2 2 0 012.83 0 2 2 0 010 2.83l-.06.06A1.65 1.65 0 0019.32 9a1.65 1.65 0 001.51 1H21a2 2 0 012 2 2 2 0 01-2 2h-.09a1.65 1.65 0 00-1.51 1z" />
                  </svg>
                </div>
                <div class="tip-text">{{ t('terminal.tipSettings') }}</div>
              </div>
            </div>
          </div>
        </div>
      </div>
      <div
        v-if="!settingsStore.sidebarOnLeft && (showFileBrowser || activeFileItem || activePluginPanel)"
        class="sidebar-stack sidebar-right"
      >
        <FileEditorPane
          v-if="activeFileItem"
          ref="fileEditorRef"
          :item="activeFileItem"
          :position="settingsStore.sidebarPosition"
          @close="closeFileEditor"
        />
        <PluginPanelHost
          v-if="activePluginPanel"
          :panel="activePluginPanel"
          :position="settingsStore.sidebarPosition"
          @close="closePluginPanel"
        />
        <FileBrowser
          v-if="showFileBrowser"
          :position="settingsStore.sidebarPosition"
          :sessionId="fileBrowserSessionId"
          :initialPath="fileBrowserInitialPath"
          :providers="fileProviders"
          :iconPack="activeIconPack"
          @close="closeFileBrowser"
          @open-file="handleOpenFile"
        />
      </div>
    </div>

    <StatusBar
      v-if="settingsStore.statusBarVisible && terminalStore.activeTab && !isSettingsTab"
      :shell="terminalStore.activeTab?.shell || ''"
      :status="terminalStore.activeTab?.status || ''"
      :connectionStatus="currentPane?.connection"
      :leftItems="settingsStore.statusBarLeftItems"
      :rightItems="settingsStore.statusBarRightItems"
    />

    <!-- Shell selector dialog -->
    <Teleport to="body">
      <div v-if="showShellDialog" class="dialog-overlay" @click.self="cancelDialog" @keydown.esc="cancelDialog">
        <div class="dialog-card">
          <h3>{{ splitTarget ? t('terminal.splitLogin') : t('home.newSession') }}</h3>

          <div class="form-group">
            <label>{{ t('home.shell') }}</label>
            <div class="shell-grid">
              <button
                v-for="shell in shells"
                :key="shell.value"
                class="shell-option"
                :aria-pressed="selectedShell === shell.value"
                :title="shell.value || t('home.defaultShellHint')"
                :class="{ active: selectedShell === shell.value }"
                @click="selectedShell = shell.value"
              >
                <img class="shell-icon" :src="shell.icon" alt="" />
                <span>{{ shell.label }}</span>
              </button>
            </div>
          </div>

          <div class="form-group">
            <label>{{ t('home.localUsername') }}</label>
            <input
              v-model="localUsername"
              type="text"
              autocomplete="username"
              :placeholder="t('home.localUsernamePlaceholder')"
            />
          </div>

          <div class="form-group">
            <label>{{ t('home.localPassword') }}</label>
            <input
              v-model="localPassword"
              type="password"
              autocomplete="current-password"
              :placeholder="t('home.localPasswordPlaceholder')"
              @keyup.enter="createNewSession"
            />
          </div>

          <p v-if="createError" class="dialog-error">{{ createError }}</p>

          <div class="dialog-actions">
            <button class="btn-secondary" @click="cancelDialog">{{ t('home.cancel') }}</button>
            <button class="btn-primary" @click="createNewSession" :disabled="creating || !localUsername || !localPassword">
              {{ creating ? t('home.creating') : t('home.create') }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.terminal-page {
  height: 100%;
  display: flex;
  flex-direction: column;
  background: var(--bg);
  padding-top: 0;
}

.terminal-header {
  display: flex;
  align-items: stretch;
  height: 36px;
  background: var(--bg-deep);
  flex-shrink: 0;
}

.header-left {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 0 10px;
  flex-shrink: 0;
}

.btn-home {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  background: transparent;
  border: none;
  border-radius: 4px;
  color: var(--subtext);
  transition: all var(--transition);
}

.btn-home:hover {
  background: var(--surface);
  color: var(--text);
}

.btn-home img {
  width: 18px;
  height: 18px;
  display: block;
}

.header-brand {
  font-weight: 600;
  font-size: 13px;
  color: var(--subtext);
  white-space: nowrap;
}

.header-tabs {
  flex: 1;
  min-width: 0;
  height: 36px;
}

.header-right {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 0 12px;
  flex-shrink: 0;
}

.toolbar-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  background: transparent;
  border: none;
  border-radius: 4px;
  color: var(--subtext);
  transition: all var(--transition);
  cursor: pointer;
}

.pane-error {
  position: absolute;
  z-index: 5;
  top: 8px;
  right: 10px;
  background-color: var(--bg-deep);
}

@media (max-width: 640px) {
  .header-brand { display: none; }
  .header-left, .header-right { padding: 0 4px; gap: 2px; }
  .username { max-width: 64px; overflow: hidden; text-overflow: ellipsis; }
}

.toolbar-btn:disabled { opacity: 0.5; }
.toolbar-btn:hover {
  background: var(--surface);
  color: var(--text);
}

.toolbar-btn.active {
  background: var(--surface);
  color: var(--accent);
}

.toolbar-plugin-icon {
  min-width: 14px;
  height: 14px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 10px;
  font-weight: 700;
  line-height: 1;
}

.user-menu-wrapper {
  position: relative;
}

.user-label {
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 4px 8px;
  background: transparent;
  border: none;
  border-radius: 4px;
  color: var(--subtext);
  font-size: 12px;
  cursor: pointer;
  transition: all var(--transition);
}

.username {
  color: var(--subtext);
  font-size: 12px;
}

.user-avatar {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  object-fit: cover;
}

.user-label:hover {
  background: var(--surface);
  color: var(--text);
}

.user-dropdown {
  position: absolute;
  top: calc(100% + 4px);
  right: 0;
  min-width: 140px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 4px;
  z-index: 9999;
  box-shadow: 0 4px 16px rgba(0, 0, 0, 0.2);
}

.dropdown-item {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 8px 12px;
  background: transparent;
  border: none;
  border-radius: 4px;
  color: var(--text);
  font-size: 12px;
  text-align: left;
  cursor: pointer;
  transition: background var(--transition);
}

.dropdown-item:hover {
  background: var(--overlay);
}

.terminal-body {
  flex: 1;
  overflow: hidden;
  position: relative;
}

.terminal-main {
  flex: 1;
  display: flex;
  overflow: hidden;
  position: relative;
}

.sidebar-stack {
  display: flex;
  height: 100%;
  min-width: 0;
  flex-shrink: 0;
}

.terminal-main.sidebar-overlay .sidebar-stack {
  position: absolute;
  top: 0;
  bottom: 0;
  z-index: 20;
  max-width: 100%;
  overflow-x: auto;
  box-shadow: 0 0 20px rgba(0, 0, 0, 0.28);
}

.terminal-main.sidebar-overlay .sidebar-left {
  left: 0;
}

.terminal-main.sidebar-overlay .sidebar-right {
  right: 0;
}

.welcome-page {
  height: 100%;
  overflow-y: auto;
  padding: 60px 40px;
  max-width: 640px;
  margin: 0 auto;
  width: 100%;
  box-sizing: border-box;
}

.welcome-hero {
  text-align: center;
  margin-bottom: 48px;
}

.welcome-logo {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 64px;
  height: 64px;
  margin-bottom: 20px;
}

.welcome-logo img {
  width: 64px;
  height: 64px;
  display: block;
}

.welcome-hero h1 {
  font-size: 24px;
  font-weight: 700;
  margin-bottom: 8px;
}

.accent {
  color: var(--accent);
}

.welcome-hero p {
  font-size: 14px;
  margin-bottom: 24px;
}

.btn-new-terminal {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 10px 20px;
  background: var(--accent);
  color: white;
  border: none;
  border-radius: var(--radius);
  font-size: 14px;
  font-weight: 600;
  transition: background var(--transition);
  cursor: pointer;
}

.btn-new-terminal:hover {
  background: var(--accent-hover);
}

.quick-start {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 24px;
}

.quick-start h3 {
  font-size: 14px;
  font-weight: 600;
  color: var(--text);
  margin-bottom: 16px;
}

.tips-grid {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.tip-item {
  display: flex;
  align-items: center;
  gap: 12px;
}

.tip-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  border-radius: 8px;
  flex-shrink: 0;
}

.tip-icon-primary {
  background: rgba(124, 58, 237, 0.1);
  color: var(--accent);
}

.tip-icon-info {
  background: var(--bg);
  color: var(--subtext);
}

.tip-icon-warning {
  background: rgba(243, 139, 168, 0.1);
  color: var(--error);
}

.tip-text {
  font-size: 13px;
  color: var(--text);
  line-height: 1.4;
}

/* Shell dialog */
.dialog-overlay {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.6);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 1000;
  backdrop-filter: blur(4px);
}

.dialog-card {
  width: 440px;
  max-width: 90vw;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 28px;
  box-shadow: 0 20px 60px rgba(0, 0, 0, 0.5);
}

.dialog-card h3 {
  font-size: 18px;
  font-weight: 600;
  margin-bottom: 20px;
}

.form-group {
  margin-bottom: 16px;
}

.form-group label {
  display: block;
  font-size: 13px;
  font-weight: 500;
  color: var(--subtext);
  margin-bottom: 6px;
}

.form-group input {
  width: 100%;
  padding: 9px 12px;
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  color: var(--text);
  outline: none;
  transition: border-color var(--transition);
  box-sizing: border-box;
}

.form-group input:focus {
  border-color: var(--accent);
}

.dialog-error {
  margin: 0;
  padding: 10px 12px;
  border: 1px solid color-mix(in srgb, var(--error) 35%, transparent);
  border-radius: var(--radius);
  background: color-mix(in srgb, var(--error) 10%, transparent);
  color: var(--error);
  font-size: 13px;
}

.shell-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(80px, 1fr));
  gap: 8px;
}

.shell-option {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
  padding: 12px 8px;
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  color: var(--text);
  font-size: 13px;
  transition: all var(--transition);
  cursor: pointer;
}

.shell-option:hover {
  border-color: var(--accent);
}

.shell-option.active {
  border-color: var(--accent);
  background: rgba(124, 58, 237, 0.12);
}

.shell-icon {
  width: 24px;
  height: 24px;
  object-fit: contain;
}

.dialog-actions {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
  margin-top: 24px;
}

.btn-secondary {
  padding: 9px 18px;
  background: transparent;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  color: var(--text);
  font-size: 13px;
  transition: all var(--transition);
  cursor: pointer;
}

.btn-secondary:hover {
  background: var(--bg);
}

.btn-primary {
  padding: 9px 18px;
  background: var(--accent);
  border: none;
  border-radius: var(--radius);
  color: white;
  font-size: 13px;
  font-weight: 600;
  transition: background var(--transition);
  cursor: pointer;
}

.btn-primary:hover:not(:disabled) {
  background: var(--accent-hover);
}

.btn-primary:disabled {
  opacity: 0.7;
  cursor: not-allowed;
}
</style>
