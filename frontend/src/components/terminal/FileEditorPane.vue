<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useSettingsStore } from '../../stores/settings'
import { useI18n } from 'vue-i18n'
import { formatFileSize } from '../../utils/format'
import { fileErrorMessage } from '../../utils/files'
import { usePluginRuntime } from '../../plugins/registry'
import { fileDownloadUrl, fileProviderArgs, isLocalFileProvider, LOCAL_FILE_PROVIDER_ID } from '../../plugins/file-providers'

const props = defineProps({
  item: { type: Object, required: true },
  position: { type: String, default: 'right' }
})

const emit = defineEmits(['close'])
defineExpose({ confirmLeave })

const { t } = useI18n()
const settingsStore = useSettingsStore()
const pluginRuntime = usePluginRuntime()

const loading = ref(false)
const saving = ref(false)
const error = ref('')
const content = ref('')
const originalContent = ref('')
const metadata = ref(null)
const mode = ref('info')
const imageUrl = ref('')
const saveTimer = ref(null)
const lastSavedAt = ref(null)
const editorWidth = ref(420)
const isResizing = ref(false)
const lineNumbersEl = ref(null)
let resizeStartX = 0
let resizeStartWidth = 0
let itemVersion = 0
let openedItem = null
let saveRequest = null

const isLeft = computed(() => props.position === 'left')
const provider = computed(() => {
  const { providerId = LOCAL_FILE_PROVIDER_ID, providerKey } = props.item
  return pluginRuntime.fileProviders.value.find((candidate) =>
    candidate.id === providerId && (!providerKey || candidate.key === providerKey))
})
const canWrite = computed(() => typeof provider.value?.write === 'function')
const isDirty = computed(() => mode.value === 'text' && content.value !== originalContent.value)
const title = computed(() => metadata.value?.name || props.item?.name || '')
const lineCount = computed(() => Math.max(1, content.value.split('\n').length))
const lineNumberWidth = computed(() => `${Math.max(3, String(lineCount.value).length) + 1}ch`)
const fileSize = computed(() => metadata.value?.size ?? props.item?.size ?? null)
const fileSizeText = computed(() => formatFileSize(fileSize.value))
const statusText = computed(() => {
  if (loading.value) return t('fileEditor.loading')
  if (saving.value) return t('fileEditor.saving')
  if (error.value) return error.value
  if (isDirty.value) return t('fileEditor.unsaved')
  if (lastSavedAt.value) return t('fileEditor.saved')
  return mode.value === 'text' ? t('fileEditor.ready') : t('fileEditor.readOnly')
})

watch(() => props.item, openItem, { immediate: true })
watch(content, scheduleAutoSave)

onBeforeUnmount(() => {
  itemVersion++
  clearSaveTimer()
  revokeImageUrl()
  stopResize()
})

function clearSaveTimer() {
  if (saveTimer.value) {
    clearTimeout(saveTimer.value)
    saveTimer.value = null
  }
}

function scheduleAutoSave() {
  if (!settingsStore.fileAutoSave || !isDirty.value) return
  clearSaveTimer()
  saveTimer.value = setTimeout(saveFile, 900)
}

function revokeImageUrl() {
  if (imageUrl.value.startsWith('blob:')) URL.revokeObjectURL(imageUrl.value)
  imageUrl.value = ''
}

function isCurrentItem(item, version) {
  return item === props.item && version === itemVersion
}

async function openItem(item) {
  const version = ++itemVersion
  const fileProvider = provider.value
  const isLocal = isLocalFileProvider(fileProvider)
  openedItem = item
  clearSaveTimer()
  revokeImageUrl()
  saveRequest = null
  loading.value = true
  saving.value = false
  error.value = ''
  mode.value = 'info'
  content.value = ''
  originalContent.value = ''
  metadata.value = item
  lastSavedAt.value = null

  try {
    if (!fileProvider) {
      error.value = t('fileBrowser.noProvider')
      return
    }
    if (isLocal && !item.sessionId) {
      error.value = t('fileBrowser.noTerminal')
      return
    }

    const isImage = item.mime?.startsWith('image/')
    if (item.is_text && fileProvider.read) {
      try {
        const data = await fileProvider.read(fileProviderArgs(fileProvider, { path: item.path, item }, item.sessionId))
        if (!isCurrentItem(item, version)) return
        mode.value = 'text'
        metadata.value = data
        originalContent.value = data.content
        content.value = data.content
        return
      } catch (err) {
        if (!isCurrentItem(item, version)) return
        if (err.response?.status !== 415 || !isImage) throw err
      }
    }
    if (isImage && fileProvider.downloadUrl) {
      const url = await fileDownloadUrl(fileProvider, item, item.sessionId)
      if (!isCurrentItem(item, version)) return
      if (!url) throw new Error('Missing preview URL')
      mode.value = 'image'
      imageUrl.value = String(url)
    }
  } catch (err) {
    if (isCurrentItem(item, version)) error.value = fileErrorMessage(t, 'fileEditor.openFailed', {}, err, isLocal)
  } finally {
    if (isCurrentItem(item, version)) loading.value = false
  }
}

function saveFile() {
  if (saveRequest) return saveRequest
  if (!isDirty.value || !canWrite.value || openedItem !== props.item) return
  clearSaveTimer()
  saving.value = true
  error.value = ''

  // Both the target and the content must come from the file being saved,
  // not from the current terminal tab or later edits while the save is pending.
  const item = openedItem
  const version = itemVersion
  const fileProvider = provider.value
  const path = metadata.value.path || item.path
  const mtime = metadata.value.mtime
  const savedContent = content.value
  const save = async () => {
    try {
      const data = await fileProvider.write(fileProviderArgs(fileProvider, { path, content: savedContent, mtime, item }, item.sessionId))
      if (!isCurrentItem(item, version)) return
      metadata.value = { ...metadata.value, ...data }
      originalContent.value = savedContent
      lastSavedAt.value = new Date()
      scheduleAutoSave()
    } catch (err) {
      if (isCurrentItem(item, version)) {
        error.value = fileErrorMessage(t, 'fileEditor.saveFailed', {}, err, isLocalFileProvider(fileProvider))
      }
    }
  }
  const request = save().finally(() => {
    if (saveRequest !== request) return
    saveRequest = null
    saving.value = false
  })
  saveRequest = request
  return request
}

async function confirmLeave() {
  if (!isDirty.value) return true
  if (!settingsStore.fileAutoSave) return window.confirm(t('fileEditor.discardConfirm'))
  if (saveRequest) {
    await saveRequest
    if (error.value) return false
  }
  await saveFile()
  return !isDirty.value
}

async function closePane() {
  const version = itemVersion
  if (await confirmLeave() && version === itemVersion) emit('close')
}

function handleImageError(event) {
  if (mode.value !== 'image' || event.target.getAttribute('src') !== imageUrl.value) return
  revokeImageUrl()
  mode.value = 'info'
  error.value = t('fileEditor.openFailed')
}

function handleKeydown(e) {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
    e.preventDefault()
    saveFile()
  }
}

function syncLineNumberScroll(e) {
  if (lineNumbersEl.value) {
    lineNumbersEl.value.scrollTop = e.target.scrollTop
  }
}

function startResize(e) {
  isResizing.value = true
  resizeStartX = e.clientX
  resizeStartWidth = editorWidth.value
  document.addEventListener('mousemove', onResize)
  document.addEventListener('mouseup', stopResize)
  document.body.style.cursor = 'col-resize'
  document.body.style.userSelect = 'none'
}

function onResize(e) {
  const diff = isLeft.value ? e.clientX - resizeStartX : resizeStartX - e.clientX
  editorWidth.value = Math.max(260, Math.min(760, resizeStartWidth + diff))
}

function stopResize() {
  if (!isResizing.value) return
  isResizing.value = false
  document.removeEventListener('mousemove', onResize)
  document.removeEventListener('mouseup', stopResize)
  document.body.style.cursor = ''
  document.body.style.userSelect = ''
}
</script>

<template>
  <aside
    class="file-editor"
    :class="{ 'is-left': isLeft, resizing: isResizing }"
    :style="{ width: editorWidth + 'px' }"
  >
    <div class="fe-resize-handle" @mousedown="startResize"></div>

    <header class="fe-header">
      <div class="fe-title">
        <span class="fe-name">{{ title }}</span>
        <span class="fe-path">{{ metadata?.path || item.path }}</span>
      </div>
      <div class="fe-actions">
        <button
          v-if="mode === 'text'"
          class="fe-btn"
          :disabled="!isDirty || saving"
          @click="saveFile"
          :title="t('fileEditor.save')"
        >
          {{ t('fileEditor.save') }}
        </button>
        <button class="fe-icon-btn" @click="closePane" :title="t('fileEditor.close')">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <line x1="18" y1="6" x2="6" y2="18" />
            <line x1="6" y1="6" x2="18" y2="18" />
          </svg>
        </button>
      </div>
    </header>

    <div class="fe-status" :class="{ error: !!error, dirty: isDirty }">
      <span class="fe-status-text">{{ statusText }}</span>
      <span v-if="fileSizeText" class="fe-status-size">{{ fileSizeText }}</span>
    </div>

    <div class="fe-body">
      <div v-if="loading" class="fe-empty">{{ t('fileEditor.loading') }}</div>

      <div
        v-else-if="mode === 'text'"
        class="fe-text-editor"
        :class="{ 'show-line-numbers': settingsStore.fileShowLineNumbers }"
        :style="{ '--line-number-width': lineNumberWidth }"
      >
        <div v-if="settingsStore.fileShowLineNumbers" ref="lineNumbersEl" class="fe-line-numbers" aria-hidden="true">
          <div v-for="line in lineCount" :key="line" class="fe-line-number">{{ line }}</div>
        </div>
        <textarea
          v-model="content"
          class="fe-textarea"
          spellcheck="false"
          wrap="off"
          :readonly="!canWrite"
          @keydown="handleKeydown"
          @scroll="syncLineNumberScroll"
        />
      </div>

      <div v-else-if="mode === 'image'" class="fe-image-wrap">
        <img :key="imageUrl" :src="imageUrl" :alt="title" @error="handleImageError" />
      </div>

      <div v-else class="fe-empty">
        <div class="fe-empty-title">{{ t('fileEditor.readOnly') }}</div>
        <div class="fe-empty-detail">{{ metadata?.mime || item.mime || t('fileEditor.unknownType') }}</div>
        <div v-if="fileSizeText" class="fe-empty-detail">{{ fileSizeText }}</div>
      </div>
    </div>
  </aside>
</template>

<style scoped>
.file-editor {
  height: 100%;
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
  background: var(--bg);
  border-left: 1px solid var(--border);
  border-right: 1px solid var(--border);
  min-width: 0;
  position: relative;
}

.file-editor.is-left {
  border-left: none;
}

.file-editor.resizing {
  transition: none;
}

.fe-resize-handle {
  position: absolute;
  left: 0;
  top: 0;
  bottom: 0;
  width: 4px;
  cursor: col-resize;
  z-index: 10;
  transition: background 0.15s;
}

.file-editor.is-left .fe-resize-handle {
  left: auto;
  right: 0;
}

.fe-resize-handle:hover,
.file-editor.resizing .fe-resize-handle {
  background: var(--accent);
}

.fe-header {
  min-height: 42px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 6px 10px 6px 12px;
  border-bottom: 1px solid var(--border);
  background: var(--bg-deep);
}

.fe-title {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.fe-name {
  color: var(--text);
  font-size: 13px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.fe-path {
  color: var(--overlay);
  font-size: 11px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.fe-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.fe-btn,
.fe-icon-btn {
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  border-radius: 4px;
  cursor: pointer;
}

.fe-btn {
  height: 26px;
  padding: 0 10px;
  font-size: 12px;
}

.fe-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.fe-icon-btn {
  width: 26px;
  height: 26px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.fe-btn:hover:not(:disabled),
.fe-icon-btn:hover {
  border-color: var(--accent);
}

.fe-status {
  height: 24px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 0 12px;
  border-bottom: 1px solid var(--border);
  color: var(--subtext);
  font-size: 11px;
  background: var(--surface);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.fe-status-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

.fe-status-size {
  flex-shrink: 0;
  color: var(--overlay);
  font-variant-numeric: tabular-nums;
}

.fe-status.dirty {
  color: var(--accent);
}

.fe-status.error {
  color: var(--error);
}

.fe-body {
  flex: 1;
  min-height: 0;
  overflow: hidden;
}

.fe-text-editor {
  height: 100%;
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  background: var(--bg);
}

.fe-text-editor.show-line-numbers {
  grid-template-columns: var(--line-number-width) minmax(0, 1fr);
}

.fe-line-numbers {
  height: 100%;
  overflow: hidden;
  padding: 12px 8px 12px 0;
  box-sizing: border-box;
  border-right: 1px solid var(--border);
  background: var(--bg-deep);
  color: var(--overlay);
  font-family: var(--font-mono);
  font-size: 13px;
  line-height: 1.55;
  text-align: right;
  user-select: none;
}

.fe-line-number {
  height: 1.55em;
}

.fe-textarea {
  width: 100%;
  height: 100%;
  display: block;
  resize: none;
  border: none;
  outline: none;
  padding: 12px;
  box-sizing: border-box;
  background: var(--bg);
  color: var(--text);
  font-family: var(--font-mono);
  font-size: 13px;
  line-height: 1.55;
  tab-size: 2;
}

.fe-image-wrap {
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: auto;
  padding: 12px;
  box-sizing: border-box;
}

.fe-image-wrap img {
  max-width: 100%;
  max-height: 100%;
  object-fit: contain;
}

.fe-empty {
  height: 100%;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 20px;
  text-align: center;
  color: var(--subtext);
  box-sizing: border-box;
}

.fe-empty-title {
  color: var(--text);
  font-size: 13px;
  font-weight: 600;
}

.fe-empty-detail {
  max-width: 100%;
  color: var(--overlay);
  font-size: 12px;
  overflow-wrap: anywhere;
}
</style>
