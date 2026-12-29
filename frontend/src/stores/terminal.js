import { defineStore } from 'pinia'
import api from '../services/api'
import router from '../router'
import { paneIds, removePane, splitPane } from '../utils/pane-layout.js'
import { mergeLiveTabs, nextTabId, paneFromSession, terminalTab } from '../utils/live-tabs.js'

function tabPath(tab) {
  return tab?.panes ? `/terminal/${tab.sessionId}` : '/terminal'
}

export const useTerminalStore = defineStore('terminal', {
  state: () => ({
    tabs: [],
    sessions: [],
    activeTabId: null,
    revision: 0
  }),

  getters: {
    activeTab: (state) => state.tabs.find((t) => t.id === state.activeTabId) || null,
    activeSession() { return this.activeTab?.sessionId || null },
    settingsTab: (state) => state.tabs.find((t) => t.type === 'settings') || null,
    tabForSession: (state) => (id) => state.tabs.find((t) => t.panes && Object.hasOwn(t.panes, id))
  },

  actions: {
    async createSession(shell = '/bin/bash', localUser = '', localPassword = '', split = null) {
      const { data } = await api.post('/api/sessions', {
        title: `${shell.split('/').pop()} session`,
        shell,
        local_user: localUser,
        local_password: localPassword,
        split_from: split?.id,
        direction: split?.direction
      })
      if (split) {
        await this.attachSplit(split, data)
      } else {
        this.addTabForSession(data.id, data.title, data.shell, data.cwd, data.username)
        router.push(tabPath(this.activeTab))
      }
      return data
    },

    async splitSession(target) {
      const { data } = await api.post(`/api/sessions/${target.id}/split`, { direction: target.direction })
      await this.attachSplit(target, data)
    },

    async attachSplit({ id, direction }, data) {
      const tab = this.tabForSession(id)
      if (!tab) {
        // The source was closed while its new PTY was starting.
        await api.delete(`/api/sessions/${data.id}`)
        return
      }
      this.revision++
      tab.panes[data.id] = paneFromSession(data)
      tab.layout = splitPane(tab.layout, id, data.id, direction)
      if (tab.sessionId === id) {
        tab.sessionId = data.id
        if (tab.id === this.activeTabId) router.replace(tabPath(tab))
      }
    },

    focusPane(id, navigate = true) {
      const tab = this.tabForSession(id)
      if (!tab) return
      tab.sessionId = id
      this.activeTabId = tab.id
      if (navigate) router.replace(tabPath(tab))
    },

    openSettingsTab() {
      if (!this.settingsTab) {
        this.tabs.push({
          id: nextTabId(), title: 'Settings', sessionId: '__settings__',
          shell: '', status: '', type: 'settings'
        })
      }
      this.switchTab(this.settingsTab.id)
    },

    removeTab(tab) {
      const idx = this.tabs.indexOf(tab)
      if (idx < 0) return
      this.tabs.splice(idx, 1)
      if (this.activeTabId === tab.id) {
        this.activeTabId = (this.tabs[idx] || this.tabs.at(-1))?.id ?? null
      }
    },

    async closeTab(tabId) {
      const tab = this.tabs.find((t) => t.id === tabId)
      if (!tab) return
      if (tab.type === 'settings') {
        this.removeTab(tab)
        router.replace(tabPath(this.activeTab))
        return
      }
      const ids = paneIds(tab.layout)
      const results = await Promise.allSettled(ids.map((id) => this.deleteSession(id)))
      if (ids.includes(router.currentRoute.value.params.sessionId)) router.replace(tabPath(this.activeTab))
      const failed = results.find((result) => result.status === 'rejected')
      if (failed) throw failed.reason
    },

    async closePane(id) {
      await this.deleteSession(id)
      if (router.currentRoute.value.params.sessionId === id) router.replace(tabPath(this.activeTab))
    },

    switchTab(tabId) {
      const tab = this.tabs.find((t) => t.id === tabId)
      if (tab) {
        this.activeTabId = tabId
        router.push(tabPath(tab))
      }
    },

    renameTab(tabId, newTitle) {
      const tab = this.tabs.find((t) => t.id === tabId)
      if (tab) tab.title = newTitle
    },

    reorderTabs(fromIndex, toIndex) {
      const [moved] = this.tabs.splice(fromIndex, 1)
      this.tabs.splice(toIndex, 0, moved)
    },

    addTabForSession(sessionId, title, shell, cwd = '', username = '') {
      this.revision++
      const existing = this.tabForSession(sessionId)
      if (existing) {
        this.focusPane(sessionId, false)
        return existing
      }
      const tab = terminalTab({ id: sessionId, title, shell, cwd, username })
      this.tabs.push(tab)
      this.activeTabId = tab.id
      return this.activeTab
    },

    updateTabStatus(sessionId, status) {
      const tab = this.tabForSession(sessionId)
      if (tab) tab.panes[sessionId].status = status
    },

    updateTabCwd(sessionId, cwd) {
      this.updateTabRuntimeStatus(sessionId, { cwd })
    },

    updateTabRuntimeStatus(sessionId, status = {}) {
      const pane = this.tabForSession(sessionId)?.panes[sessionId]
      const session = this.sessions.find((s) => s.id === sessionId)
      for (const target of [pane, session]) {
        if (!target) continue
        if (typeof status.cwd === 'string' && status.cwd) target.cwd = status.cwd
        if (typeof status.username === 'string' && status.username) target.username = status.username
      }
      if (pane && typeof status.process === 'string') pane.processName = status.process
    },

    setTabIcon(tabId, icon) {
      const tab = this.tabs.find((t) => t.id === tabId)
      if (tab) tab.iconOverride = icon || null
    },

    async fetchSessions() {
      try {
        const { data } = await api.get('/api/sessions')
        this.sessions = data
      } catch {
        this.sessions = []
      }
    },

    syncLiveTabs(snapshot, savedLayout = null) {
      const active = this.activeSession
      this.tabs = mergeLiveTabs(snapshot, this.tabs, savedLayout, this.activeTabId)
      this.sessions = snapshot.sessions
      if (!this.activeTab) this.activeTabId = null
      if (active && active !== this.activeSession && active === router.currentRoute.value.params.sessionId) {
        router.replace(tabPath(this.activeTab))
      }
    },

    // Only an explicit reconnect request can start a replacement shell.
    async reconnectSession(sessionId) {
      const { data } = await api.post(`/api/sessions/${sessionId}/reconnect`)
      const tab = this.addTabForSession(data.id, data.title, data.shell, data.cwd, data.username)
      router.push(tabPath(tab))
      return data
    },

    forgetSession(id) {
      if (this.activeTab?.layout === id) this.activeTabId = null
      this.removeSession(id)
      if (router.currentRoute.value.params.sessionId === id) router.replace(tabPath(this.activeTab))
    },

    async deleteSession(sessionId) {
      try {
        await api.delete(`/api/sessions/${sessionId}`)
      } catch (err) {
        if (err.response?.status !== 404) throw err
      }
      this.removeSession(sessionId)
    },

    removeSession(sessionId) {
      this.revision++
      // HomeView also deletes sessions without navigating away.
      const tab = this.tabForSession(sessionId)
      if (tab) {
        const layout = removePane(tab.layout, sessionId)
        if (layout) {
          const ids = paneIds(tab.layout)
          const index = ids.indexOf(sessionId)
          if (tab.sessionId === sessionId) tab.sessionId = ids[index + 1] || ids[index - 1]
          tab.layout = layout
          delete tab.panes[sessionId]
        } else {
          this.removeTab(tab)
        }
      }
      this.sessions = this.sessions.filter((s) => s.id !== sessionId)
    }
  }
})
