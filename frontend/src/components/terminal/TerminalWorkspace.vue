<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useTerminalStore } from '../../stores/terminal'
import { neighborPane, paneLayout } from '../../utils/pane-layout.js'
import TerminalPane from './TerminalPane.vue'

const props = defineProps({
  tab: { type: Object, required: true },
  active: Boolean
})
const emit = defineEmits(['split', 'close', 'exit'])
const { t } = useI18n()
const store = useTerminalStore()
const area = ref(null)
const mobileHost = ref(null)
const width = ref(0)
const height = ref(0)
const zoomed = ref(false)
const layout = computed(() => paneLayout(props.tab.layout, width.value, height.value))
const multiple = computed(() => layout.value.panes.length > 1)
let observer

onMounted(() => {
  observer = new ResizeObserver(([entry]) => {
    if (!entry.contentRect.width || !entry.contentRect.height) return
    width.value = entry.contentRect.width
    height.value = entry.contentRect.height
  })
  observer.observe(area.value)
})
onUnmounted(() => observer.disconnect())
watch(() => props.tab.layout, () => { zoomed.value = false })

function rectStyle(rect) {
  return {
    left: rect.x + 'px', top: rect.y + 'px',
    width: rect.width + 'px', height: rect.height + 'px'
  }
}

function activate(id) {
  if (props.active && props.tab.sessionId !== id) store.focusPane(id)
}

function handleExit(id, reason) {
  // The server already ended this shell. Don't issue a second DELETE from
  // every browser watching the same pane.
  if (reason === 'deleted' || multiple.value) emit('exit', id)
  else store.updateTabStatus(id, 'exited')
}

function focus() {
  area.value?.querySelector('.current .xterm-helper-textarea')?.focus({ preventScroll: true })
}

function toggleZoom(id) {
  activate(id)
  zoomed.value = !zoomed.value
  focus()
}

function handleShortcut(event) {
  if (!event.ctrlKey || !event.shiftKey || event.metaKey || event.altKey || event.isComposing) return
  const id = props.tab.sessionId
  const direction = { Digit5: 'right', Quote: 'down' }[event.code]
  const arrow = event.key.startsWith('Arrow') && event.key.slice(5).toLowerCase()
  if (!direction && !(multiple.value && (arrow || event.key === 'Enter'))) return
  event.preventDefault()
  event.stopPropagation()
  if (event.repeat) return
  if (direction) emit('split', direction)
  else if (arrow) {
    const next = neighborPane(layout.value.panes, id, arrow)
    if (next) activate(next)
  } else toggleZoom(id)
}

function drag(event, divider) {
  if (!event.currentTarget.hasPointerCapture(event.pointerId)) return
  const rect = area.value.getBoundingClientRect()
  const horizontal = divider.node.direction === 'right'
  const size = horizontal ? 'width' : 'height'
  const position = horizontal
    ? event.clientX - rect.left - divider.bounds.x
    : event.clientY - rect.top - divider.bounds.y
  const available = divider.bounds[size] - divider[size]
  if (available > 0) {
    divider.node.ratio = Math.max(0, Math.min(1, (position - divider[size] / 2) / available))
  }
}

function resizeByKey(event, divider) {
  const horizontal = divider.node.direction === 'right'
  const delta = horizontal ? { ArrowLeft: -1, ArrowRight: 1 } : { ArrowUp: -1, ArrowDown: 1 }
  if (!delta[event.key]) return
  event.preventDefault()
  divider.node.ratio = Math.max(0, Math.min(1, divider.node.ratio + delta[event.key] * 0.05))
}
</script>

<template>
  <div class="workspace">
    <div ref="area" class="pane-area">
      <!-- Keep each keyed terminal at the same DOM depth across split and merge. -->
      <section
        v-for="(rect, index) in layout.panes"
        :key="rect.id"
        v-show="!zoomed || rect.id === tab.sessionId"
        class="pane-slot"
        :class="{ current: rect.id === tab.sessionId }"
        :style="zoomed ? { inset: '0' } : rectStyle(rect)"
        @pointerdown="activate(rect.id)"
        @focusin="activate(rect.id)"
        @keydown.capture="handleShortcut"
      >
        <header v-if="multiple" class="pane-title" @mousedown.prevent @click="focus" @dblclick="toggleZoom(rect.id)">
          <span class="pane-index">{{ index + 1 }}</span>
          <span class="pane-process">{{ tab.panes[rect.id].processName || tab.panes[rect.id].shell.split('/').pop() }}</span>
          <span class="pane-path" :title="tab.panes[rect.id].cwd">{{ tab.panes[rect.id].cwd }}</span>
          <button
            class="zoom-pane"
            :title="t(zoomed ? 'terminal.restorePane' : 'terminal.zoomPane') + ' (Ctrl+Shift+Enter)'"
            @dblclick.stop
            @click.stop="toggleZoom(rect.id)"
          >
            <i class="codicon" :class="zoomed ? 'codicon-screen-normal' : 'codicon-screen-full'" />
          </button>
          <button class="close-pane" @pointerdown.stop :title="t('terminal.closePane')" @dblclick.stop @click.stop="emit('close', rect.id)">
            <i class="codicon codicon-close" />
          </button>
        </header>
        <TerminalPane
          :sessionId="rect.id"
          :active="active && rect.id === tab.sessionId"
          :mobileHost="mobileHost"
          @connection-change="tab.panes[rect.id].connection = $event"
          @cwd-change="store.updateTabCwd(rect.id, $event.cwd)"
          @status-change="store.updateTabRuntimeStatus(rect.id, $event)"
          @exit="handleExit(rect.id, $event)"
        />
      </section>
      <template v-if="!zoomed">
        <div
          v-for="(divider, index) in layout.dividers"
          :key="index"
          class="divider"
          :class="divider.node.direction"
          :style="rectStyle(divider)"
          role="separator"
          tabindex="0"
          :aria-label="t('terminal.resizePane')"
          :aria-orientation="divider.node.direction === 'right' ? 'vertical' : 'horizontal'"
          :aria-valuenow="Math.round(divider.node.ratio * 100)"
          @pointerdown.left.prevent="$event.currentTarget.setPointerCapture($event.pointerId)"
          @pointermove="drag($event, divider)"
          @dblclick="divider.node.ratio = 0.5"
          @keydown="resizeByKey($event, divider)"
        />
      </template>
    </div>
    <div ref="mobileHost" />
  </div>
</template>

<style scoped>
.workspace, .pane-slot {
  position: absolute;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.workspace { inset: 0; }

.pane-title + .terminal-pane {
  padding: 2px 0 0 6px;
}

.pane-area, .pane-slot > .terminal-pane {
  position: relative;
  flex: 1;
  min-height: 0;
}

.pane-title {
  display: flex;
  align-items: center;
  flex: 0 0 26px;
  gap: 6px;
  padding: 0 4px 0 7px;
  background: var(--bg-deep);
  color: var(--subtext);
  font: 11px var(--font-mono);
  user-select: none;
}

.current .pane-title {
  color: var(--text);
  background: color-mix(in srgb, var(--accent) 14%, var(--bg-deep));
  box-shadow: inset 3px 0 var(--accent);
}

.pane-index {
  padding: 0 4px;
  border-radius: 3px;
  background: var(--surface);
}

.current .pane-index {
  background: var(--accent);
  color: white;
}

.pane-process, .pane-path {
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.pane-path {
  flex: 1;
  color: var(--subtext);
}

.pane-title button {
  display: grid;
  place-items: center;
  flex: 0 0 22px;
  height: 22px;
  border-radius: 4px;
  background: transparent;
  color: var(--subtext);
  border: 0;
}

.pane-title button:hover, .pane-title button:focus-visible {
  color: var(--text);
  background: var(--surface-hover);
}

.pane-title .close-pane:hover { color: var(--error); }
.pane-title .codicon { font-size: 14px; }

.divider {
  position: absolute;
  z-index: 1;
  background: var(--surface);
  touch-action: none;
  user-select: none;
}

.divider.right { cursor: col-resize; }
.divider.down { cursor: row-resize; }
.divider:hover, .divider:active, .divider:focus-visible { background: var(--accent); }

@media (pointer: coarse) {
  .divider::before {
    content: '';
    position: absolute;
    inset: -4px;
  }

  .pane-title { flex-basis: 32px; gap: 3px; }
  .pane-title button { flex-basis: 28px; height: 28px; }
}
</style>
