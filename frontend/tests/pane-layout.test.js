import assert from 'node:assert/strict'
import test from 'node:test'

import {
  neighborPane,
  paneIds,
  paneLayout,
  readPaneLayout,
  removePane,
  splitPane
} from '../src/utils/pane-layout.js'

test('splitting and removing panes retains the other sessions and their ratios', () => {
  const pair = splitPane('a', 'a', 'b', 'right')
  pair.ratio = 0.35
  const three = splitPane(pair, 'b', 'c', 'down')
  const four = splitPane(three, 'a', 'd', 'right')
  assert.deepEqual(paneIds(pair), ['a', 'b'])
  assert.deepEqual(paneIds(four), ['a', 'd', 'b', 'c'])
  assert.equal(four.ratio, 0.35)
  assert.equal(four.second, three.second)
  assert.deepEqual(removePane(four, 'd'), three)
  assert.equal(removePane(three, 'a'), three.second)
  assert.deepEqual(removePane(three, 'c'), pair)
  assert.equal(removePane(three, 'unknown'), three)
  assert.equal(splitPane(three, 'missing', 'e', 'right'), three)
  assert.equal(removePane('a', 'a'), null)
  assert.deepEqual(paneIds(null), [])
  assert.deepEqual(paneLayout(null, 10, 10), { panes: [], dividers: [] })
})

test('each divider refers to its original node and only resizes its descendants', () => {
  const tree = splitPane(splitPane('a', 'a', 'b', 'right'), 'b', 'c', 'down')
  const { dividers } = paneLayout(tree, 806, 406)
  assert.equal(dividers[0].node, tree)
  assert.equal(dividers[1].node, tree.second)
  assert.deepEqual(dividers[1].bounds, { x: 406, y: 0, width: 400, height: 406 })
  dividers[1].node.ratio = 0.25
  const resized = paneLayout(tree, 806, 406)
  assert.deepEqual(resized.panes, [
    { id: 'a', x: 0, y: 0, width: 400, height: 406 },
    { id: 'b', x: 406, y: 0, width: 400, height: 100 },
    { id: 'c', x: 406, y: 106, width: 400, height: 300 }
  ])
  assert.equal(resized.dividers[0].width, 6)
  assert.equal(resized.dividers[1].height, 6)
  assert.equal(resized.dividers[1].y, 100)
})

test('dragging to either extreme reserves space for nested panes', () => {
  const tree = splitPane(splitPane('a', 'a', 'b', 'right'), 'b', 'c', 'right')
  tree.ratio = 2
  tree.second.ratio = -1
  const { panes } = paneLayout(tree, 600, 400)
  assert.deepEqual(panes.map((pane) => pane.width), [348, 120, 120])
  tree.ratio = -1
  assert.deepEqual(paneLayout(tree, 600, 400).panes.map((pane) => pane.width), [120, 120, 348])
})

test('shrinking the container preserves the ratios and exactly covers the available space', () => {
  const tree = splitPane(splitPane('a', 'a', 'b', 'down'), 'a', 'c', 'right')
  tree.ratio = 0.75
  for (const [width, height] of [[312, 131], [49, 21], [5, 4], [0, 0]]) {
    const { panes, dividers } = paneLayout(tree, width, height)
    let area = 0
    for (const rect of [...panes, ...dividers]) {
      assert.ok(rect.x >= 0 && rect.y >= 0 && rect.width >= 0 && rect.height >= 0)
      assert.ok(rect.x + rect.width <= width && rect.y + rect.height <= height)
      area += rect.width * rect.height
    }
    assert.equal(area, width * height)
  }
  assert.equal(paneLayout(tree, 600, 406).panes[0].height, 300)
})

test('directional navigation picks adjacent panes by shared edge and stops at the boundary', () => {
  const tree = splitPane(splitPane('a', 'a', 'b', 'right'), 'b', 'c', 'down')
  tree.second.ratio = 0.25
  const { panes } = paneLayout(tree, 806, 406)
  assert.equal(neighborPane(panes, 'a', 'right'), 'c')
  assert.equal(neighborPane(panes, 'a', 'down'), null)
  assert.equal(neighborPane(panes, 'b', 'left'), 'a')
  assert.equal(neighborPane(panes, 'c', 'left'), 'a')
  assert.equal(neighborPane(panes, 'c', 'up'), 'b')
  assert.equal(neighborPane(panes, 'b', 'down'), 'c')
  assert.equal(neighborPane(panes, 'b', 'right'), null)
  assert.equal(neighborPane(panes, 'missing', 'right'), null)
})

test('reload restores a valid layout only for one of its own sessions', () => {
  const tree = splitPane('a', 'a', 'b', 'right')
  assert.deepEqual(readPaneLayout(JSON.stringify(tree), 'b'), tree)
  assert.equal(readPaneLayout(JSON.stringify(tree), 'other'), null)
  assert.equal(readPaneLayout('broken', 'a'), null)
  for (const invalid of [{ second: 'a' }, { ratio: -1 }, { first: null }, { direction: '' }]) {
    assert.equal(readPaneLayout(JSON.stringify({ ...tree, ...invalid }), 'a'), null)
  }
})
