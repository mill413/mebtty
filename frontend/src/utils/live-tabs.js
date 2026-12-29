import { paneIds } from './pane-layout.js'

let tabIdCounter = 0

export function nextTabId() {
  return ++tabIdCounter
}

export function paneFromSession(data) {
  return {
    shell: data.shell || '/bin/bash',
    cwd: data.cwd || '',
    localUser: data.local_user || data.username || '',
    username: data.username || '',
    processName: data.process || '',
    status: 'running',
    connection: 'disconnected'
  }
}

export function terminalTab(data) {
  return {
    id: nextTabId(),
    title: data.title || `Session ${data.id}`,
    iconOverride: null,
    sessionId: data.id,
    layout: data.id,
    panes: { [data.id]: paneFromSession(data) },
    // Preserve the tab API for the tab strip, file browser and plugins.
    get shell() { return this.panes[this.sessionId].shell },
    get cwd() { return this.panes[this.sessionId].cwd },
    get username() { return this.panes[this.sessionId].username },
    get processName() { return this.panes[this.sessionId].processName },
    get status() { return this.panes[this.sessionId].status }
  }
}

// Only topology is shared across devices. Reuse matching local subtrees so a
// background refresh never resets a divider, zoom, or the terminal itself.
function withLocalSizes(tree, local) {
  if (typeof tree === 'string') return tree
  const first = withLocalSizes(tree.first, local?.first)
  const second = withLocalSizes(tree.second, local?.second)
  const direction = tree.direction
  if (local?.direction === direction && first === local.first && second === local.second) return local
  return { direction, first, second, ratio: local?.direction === direction ? local.ratio : 0.5 }
}

// Reconcile metadata without opening sockets. Keep the original tab objects,
// IDs and pane state for Vue, including across remote splits and closes.
export function mergeLiveTabs({ sessions, layouts }, tabs, savedLayout, activeTabId) {
  const remaining = new Map(sessions.map((s) => [s.id, s]))
  const previous = new Map()
  for (const tab of tabs) {
    for (const id of Object.keys(tab.panes || {})) previous.set(id, tab)
  }
  const splits = new Map()
  for (const layout of layouts) {
    for (const id of paneIds(layout)) splits.set(id, layout)
  }

  const kept = new Set()
  const added = []
  const savedIds = new Set(paneIds(savedLayout))
  for (const { id } of sessions) {
    if (!remaining.has(id)) continue
    const tree = splits.get(id) || id
    const ids = paneIds(tree)
    const candidates = ids.map((key) => previous.get(key)).filter((t) => t && !kept.has(t))
    let tab = candidates.find((t) => t.id === activeTabId) || candidates[0]
    const local = tab?.layout || (savedIds.has(id) ? savedLayout : null)
    if (!tab) {
      tab = terminalTab(remaining.get(ids[0]))
      added.push(tab)
    }
    kept.add(tab)
    const panes = {}
    for (const key of ids) {
      const session = remaining.get(key)
      const pane = tab.panes[key] || paneFromSession(session)
      if (pane.connection !== 'connected') pane.cwd = session.cwd || pane.cwd
      panes[key] = pane
      remaining.delete(key)
    }
    if (!panes[tab.sessionId]) tab.sessionId = ids[0]
    tab.panes = panes
    tab.layout = withLocalSizes(tree, local)
  }
  return [...tabs.filter((tab) => !tab.panes || kept.has(tab)), ...added]
}
