const DIVIDER = 6
const MIN_PANE = { width: 120, height: 80 }

// A leaf is a session ID. Keep unaffected subtrees (including their ratios)
// intact, and promote the surviving sibling when removing a leaf.
function replacePane(tree, id, replacement) {
  if (!tree || typeof tree === 'string') return tree === id ? replacement : tree
  const first = replacePane(tree.first, id, replacement)
  const second = replacePane(tree.second, id, replacement)
  if (!first || !second) return first || second
  if (first === tree.first && second === tree.second) return tree
  return { ...tree, first, second }
}

export function splitPane(tree, id, newId, direction) {
  return replacePane(tree, id, { direction, ratio: 0.5, first: id, second: newId })
}

export function removePane(tree, id) {
  return replacePane(tree, id, null)
}

export function paneIds(tree) {
  if (!tree) return []
  if (typeof tree === 'string') return [tree]
  return [...paneIds(tree.first), ...paneIds(tree.second)]
}

// Reserve enough space for nested splits before clamping a dragged divider.
function measure(node, sizes) {
  if (typeof node === 'string') return MIN_PANE
  const a = measure(node.first, sizes)
  const b = measure(node.second, sizes)
  const right = node.direction === 'right'
  const size = {
    width: right ? a.width + DIVIDER + b.width : Math.max(a.width, b.width),
    height: right ? Math.max(a.height, b.height) : a.height + DIVIDER + b.height
  }
  sizes.set(node, size)
  return size
}

export function paneLayout(tree, width, height) {
  const panes = []
  const dividers = []
  const sizes = new Map()

  function place(node, bounds) {
    if (typeof node === 'string') {
      panes.push({ id: node, ...bounds })
      return
    }
    const right = node.direction === 'right'
    const axis = right ? 'x' : 'y'
    const dimension = right ? 'width' : 'height'
    const gap = Math.min(DIVIDER, Math.floor(bounds[dimension] / 3))
    const available = bounds[dimension] - gap
    const a = (sizes.get(node.first) || MIN_PANE)[dimension]
    const b = (sizes.get(node.second) || MIN_PANE)[dimension]
    // On small screens, shrink the two subtrees in proportion to their needs
    // without overwriting the preferred ratio for when space returns.
    const first = available < a + b
      ? Math.round(available * a / (a + b))
      : Math.max(a, Math.min(available - b, Math.round(available * node.ratio)))
    const edge = bounds[axis] + first
    dividers.push({ node, bounds, ...bounds, [axis]: edge, [dimension]: gap })
    place(node.first, { ...bounds, [dimension]: first })
    place(node.second, { ...bounds, [axis]: edge + gap, [dimension]: available - first })
  }

  if (tree) {
    measure(tree, sizes)
    place(tree, {
      x: 0,
      y: 0,
      width: Math.max(0, Math.floor(width)),
      height: Math.max(0, Math.floor(height))
    })
  }
  return { panes, dividers }
}

export function neighborPane(panes, id, direction) {
  const current = panes.find((pane) => pane.id === id)
  if (!current) return null

  const horizontal = direction === 'left' || direction === 'right'
  const [axis, length, cross, span] = horizontal
    ? ['x', 'width', 'y', 'height']
    : ['y', 'height', 'x', 'width']
  const forward = direction === 'right' || direction === 'down'
  let nearest = null
  let distance = Infinity
  let overlap = 0
  for (const pane of panes) {
    if (pane === current) continue
    const gap = forward
      ? pane[axis] - (current[axis] + current[length])
      : current[axis] - (pane[axis] + pane[length])
    if (gap < 0 || gap > distance) continue
    const shared = Math.min(current[cross] + current[span], pane[cross] + pane[span]) -
      Math.max(current[cross], pane[cross])
    if (shared > 0 && (gap < distance || shared > overlap)) {
      nearest = pane.id
      distance = gap
      overlap = shared
    }
  }
  return nearest
}

// Recover only the group containing the URL's session, never arbitrary open
// sessions. Ignore malformed or duplicated leaves from stale browser state.
export function readPaneLayout(saved, id) {
  try {
    const tree = JSON.parse(saved)
    const seen = new Set()
    function valid(node) {
      if (typeof node === 'string') {
        if (!node || seen.has(node)) return false
        seen.add(node)
        return true
      }
      return node && ['right', 'down'].includes(node.direction) &&
        Number.isFinite(node.ratio) && node.ratio >= 0 && node.ratio <= 1 &&
        valid(node.first) && valid(node.second)
    }
    if (valid(tree) && seen.has(id)) return tree
  } catch {
    // Corrupt browser storage should never prevent opening a terminal.
  }
  return null
}
