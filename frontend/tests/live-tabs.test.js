import assert from 'node:assert/strict'
import test from 'node:test'

import { mergeLiveTabs, terminalTab } from '../src/utils/live-tabs.js'
import { paneIds } from '../src/utils/pane-layout.js'

function snapshot(ids, layouts = []) {
  return {
    sessions: ids.map((id) => ({ id, title: id, cwd: '/home', shell: '/bin/sh' })),
    layouts
  }
}

const pair = { direction: 'down', first: 'a', second: 'b' }
const nested = { direction: 'right', first: pair, second: 'c' }

test('login lists each live terminal once, grouping panes without activating a tab', () => {
  const data = snapshot(['a', 'd', 'b', 'c'], [nested])
  data.sessions[0].status = 'detached'
  const tabs = mergeLiveTabs(data, [])
  assert.equal(tabs.length, 2)
  assert.deepEqual(tabs.map((t) => paneIds(t.layout)), [['a', 'b', 'c'], ['d']])
  assert.ok(tabs.every((t) => !t.opened))
  assert.equal(tabs[0].layout.first.ratio, 0.5)
  assert.equal(tabs[0].panes.a.connection, 'disconnected')
  assert.equal(tabs[1].shell, '/bin/sh')
})

test('refresh reuses the selected tab, live pane state and resized tree', () => {
  const data = snapshot(['a', 'b'], [pair])
  const saved = { ...pair, ratio: 0.3 }
  const [tab] = mergeLiveTabs(data, [], saved)
  assert.equal(tab.layout, saved)
  tab.opened = true
  tab.sessionId = 'b'
  tab.title = 'local name'
  const pane = tab.panes.b
  pane.connection = 'connected'
  pane.cwd = '/current'
  const settings = { id: 'settings', type: 'settings' }
  const next = mergeLiveTabs(snapshot(['a', 'b', 'd'], [pair]), [settings, tab], null, tab.id)
  assert.equal(next[0], settings)
  assert.equal(next[1], tab)
  assert.equal(tab.panes.b, pane)
  assert.equal(tab.layout, saved)
  assert.equal(tab.title, 'local name')
  assert.equal(tab.cwd, '/current')
  assert.equal(next[2].sessionId, 'd')
  assert.deepEqual(mergeLiveTabs(snapshot([]), next), [settings])
})

test('a remote split or close cannot duplicate an already open terminal', () => {
  const a = terminalTab({ id: 'a' })
  const b = terminalTab({ id: 'b' })
  const merged = mergeLiveTabs(snapshot(['a', 'b'], [pair]), [a, b], null, b.id)
  assert.equal(merged.length, 1)
  assert.equal(merged[0], b)
  assert.equal(merged[0].sessionId, 'b')
  const [survivor] = mergeLiveTabs(snapshot(['a']), merged)
  assert.equal(survivor, b)
  assert.equal(survivor.sessionId, 'a')
  assert.deepEqual(Object.keys(survivor.panes), ['a'])
  assert.equal(survivor.layout, 'a')
})

test('a stale browser layout never reopens an absent pane or groups unrelated tabs', () => {
  const stale = { ...pair, ratio: 0.35 }
  const [a, c] = mergeLiveTabs(snapshot(['a', 'c']), [], stale)
  assert.equal(a.layout, 'a')
  assert.equal(c.layout, 'c')
  assert.deepEqual(Object.keys(a.panes), ['a'])
})
