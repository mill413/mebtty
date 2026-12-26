<script setup>
import { ref, reactive, computed, nextTick, onMounted, onBeforeUnmount, watch } from 'vue'
import { getCatppuccinFileIcon, getCatppuccinFolderIcon } from 'vscode-icon-resolver'
import { useI18n } from 'vue-i18n'
import { fileDownloadUrl, fileProviderArgs, isLocalFileProvider } from '../../plugins/file-providers'
import { fileBreadcrumbSegments, fileErrorMessage } from '../../utils/files'

const { t } = useI18n()

const props = defineProps({
  position: { type: String, default: 'right' },
  sessionId: { type: String, default: null },
  initialPath: { type: String, default: '' },
  providers: { type: Array, default: () => [] },
  iconPack: { type: Object, default: null }
})

const emit = defineEmits(['close', 'open-file'])

const isLeft = computed(() => props.position === 'left')

// --- Resize state ---
const sidebarWidth = ref(280)
const isResizing = ref(false)
let resizeStartX = 0
let resizeStartWidth = 0

function startResize(e) {
  isResizing.value = true
  resizeStartX = e.clientX
  resizeStartWidth = sidebarWidth.value
  document.addEventListener('mousemove', onResize)
  document.addEventListener('mouseup', stopResize)
  document.body.style.cursor = 'col-resize'
  document.body.style.userSelect = 'none'
}

function onResize(e) {
  const diff = isLeft.value ? e.clientX - resizeStartX : resizeStartX - e.clientX
  const newWidth = resizeStartWidth + diff
  sidebarWidth.value = Math.max(180, Math.min(600, newWidth))
}

function stopResize() {
  isResizing.value = false
  document.removeEventListener('mousemove', onResize)
  document.removeEventListener('mouseup', stopResize)
  document.body.style.cursor = ''
  document.body.style.userSelect = ''
}

// --- State ---
const currentPath = ref(null)          // null until a directory loads
const editingPath = ref(false)
const pathInput = ref(null)
const treeElement = ref(null)
const reportedRoot = ref(null)
const browseRoot = computed(() => reportedRoot.value || '/')
const tree = reactive([])
const expandedPaths = reactive(new Set())
const childrenMap = reactive(new Map())
const loadingPaths = reactive(new Set())
const directoryLoading = ref(false)
const notice = ref('')
const selectedItem = ref(null)         // currently selected item (for upload/new-folder target)
const contextMenu = ref({ show: false, x: 0, y: 0, item: null })
const showNewFolderDialog = ref(false)
const newFolderName = ref('')
const newFolderParent = ref('')
const showRenameDialog = ref(false)
const renameItem = ref(null)
const renameNewName = ref('')
const showDeleteConfirm = ref(false)
const deleteItem = ref(null)
const showHidden = ref(false)              // show hidden files (dotfiles)
const activeProviderId = ref('')

const availableProviders = computed(() => props.providers.filter((provider) => typeof provider?.browse === 'function'))
const activeProvider = computed(() => {
  return availableProviders.value.find((provider) => provider.id === activeProviderId.value) || availableProviders.value[0] || null
})
const localProviderActive = computed(() => isLocalFileProvider(activeProvider.value))
const scopedSessionId = computed(() => localProviderActive.value ? props.sessionId : null)
const homePath = computed(() => localProviderActive.value ? '/' : browseRoot.value)
const noTerminal = computed(() => localProviderActive.value && !scopedSessionId.value)
const providerCapabilities = computed(() => new Set(activeProvider.value?.capabilities || []))
const providerSupports = (capability) => providerCapabilities.value.has(capability) || typeof activeProvider.value?.[capability] === 'function'
const breadcrumbSegments = computed(() => fileBreadcrumbSegments(currentPath.value, browseRoot.value))
const canModifyDirectory = computed(() => currentPath.value !== null && !directoryLoading.value)
const activeDir = computed(() => selectedItem.value?.is_dir ? selectedItem.value.path : currentPath.value)

// A scope expires on provider/session change. Navigation also invalidates
// older tree requests within the same scope (polls, expansions, refreshes).
let activeScope = null
let viewVersion = 0
let refreshVersion = null
let refreshTimer = null

function isCurrentScope(scope) {
  return scope !== null && scope === activeScope &&
    scope.provider === activeProvider.value && scope.sessionId === scopedSessionId.value
}

function isCurrentView(scope, version) {
  return isCurrentScope(scope) && version === viewVersion
}

function fetchDirectory(scope, path, selectFile = false) {
  const args = { path, showHidden: showHidden.value }
  if (selectFile && scope.local) args.selectFile = true
  return scope.provider.browse(fileProviderArgs(scope.provider, args, scope.sessionId))
}

function normalizeItems(data, scope) {
  const { provider, sessionId } = scope
  return (Array.isArray(data.items) ? data.items : []).map((item) => ({
    accessible: true,
    is_text: false,
    ...item,
    providerId: provider.id,
    providerKey: provider.key,
    providerLabel: provider.label || provider.title || provider.id,
    ...(scope.local ? { sessionId } : {})
  }))
}

function replaceTree(items) {
  tree.splice(0, tree.length, ...items)
}

function clearExpansion() {
  expandedPaths.clear()
  childrenMap.clear()
  loadingPaths.clear()
  selectedItem.value = null
}

function reportError(scope, key, params, err) {
  notice.value = fileErrorMessage(t, `fileBrowser.${key}`, params, err, scope.local)
}

function reportBrowseError(scope, path, err) {
  reportError(scope, 'browseFailed', { path: path || t('fileBrowser.startingDirectory') }, err)
}

watch(availableProviders, (providers) => {
  if (!providers.some((provider) => provider.id === activeProviderId.value)) {
    activeProviderId.value = providers[0]?.id || ''
  }
}, { immediate: true })

watch([activeProvider, scopedSessionId], ([provider, sessionId]) => {
  activeScope = provider && !noTerminal.value ? { provider, sessionId, local: localProviderActive.value } : null
  viewVersion++
  editingPath.value = false
  currentPath.value = null
  reportedRoot.value = null
  directoryLoading.value = false
  notice.value = ''
  replaceTree([])
  clearExpansion()
  contextMenu.value = { show: false, x: 0, y: 0, item: null }
  showNewFolderDialog.value = false
  showRenameDialog.value = false
  showDeleteConfirm.value = false
  renameItem.value = null
  deleteItem.value = null

  if (activeScope) {
    loadDirectory(activeScope.local ? props.initialPath : '', { useDefaultOnFailure: activeScope.local })
  }
}, { immediate: true })

onMounted(() => {
  document.addEventListener('click', closeContextMenu)
  refreshTimer = setInterval(refreshTree, 5000)
})

onBeforeUnmount(() => {
  activeScope = null
  clearInterval(refreshTimer)
  document.removeEventListener('click', closeContextMenu)
  if (isResizing.value) stopResize()
})

async function editPath() {
  if (!canModifyDirectory.value) return
  editingPath.value = true
  await nextTick()
  pathInput.value?.focus()
  pathInput.value?.select()
}

function submitPath(event) {
  if (event.isComposing) return
  const path = event.target.value
  editingPath.value = false
  if (!path || path === currentPath.value) return
  const fromHome = localProviderActive.value && (path === '~' || path.startsWith('~/'))
  const base = currentPath.value.replace(/\/$/, '')
  loadDirectory(path.startsWith('/') || fromHome ? path : `${base}/${path}`, { selectFile: true })
}

// --- Directory loading ---
async function loadDirectory(path, { useDefaultOnFailure = false, ignoreForbidden = false, selectFile = false } = {}) {
  const scope = activeScope
  if (!isCurrentScope(scope)) return
  const version = ++viewVersion
  directoryLoading.value = true
  loadingPaths.clear()
  notice.value = ''
  let requestedPath = path
  let cwdError

  try {
    let data
    try {
      data = await fetchDirectory(scope, requestedPath, selectFile)
    } catch (err) {
      if (!isCurrentView(scope, version)) return
      const status = err.response?.status
      if (!useDefaultOnFailure || !requestedPath || ![400, 403, 404].includes(status)) throw err
      // An initial terminal cwd may be stale, unreadable or outside the configured root.
      cwdError = err
      requestedPath = ''
      data = await fetchDirectory(scope, requestedPath)
    }
    if (!isCurrentView(scope, version)) return

    reportedRoot.value = data.root || '/'
    currentPath.value = scope.local
      ? (data.absolute_path || data.path || requestedPath || browseRoot.value)
      : (data.path ?? data.absolute_path ?? requestedPath)
    replaceTree(normalizeItems(data, scope))
    clearExpansion()
    if (selectFile && scope.local && data.selected_path) {
      const file = tree.find((item) => item.path === data.selected_path)
      if (file) {
        if (file.name.startsWith('.')) showHidden.value = true
        handleClick(file)
        await nextTick()
        if (isCurrentView(scope, version)) {
          treeElement.value?.querySelector('.is-selected')?.scrollIntoView({ block: 'nearest' })
        }
      }
    }
    if (cwdError) reportError(scope, 'showingFallback', { path, fallback: currentPath.value }, cwdError)
  } catch (err) {
    if (isCurrentView(scope, version) && !(ignoreForbidden && err.response?.status === 403)) {
      reportBrowseError(scope, requestedPath, err)
    }
  } finally {
    if (isCurrentView(scope, version)) directoryLoading.value = false
  }
}

async function loadChildren(item) {
  const scope = activeScope
  if (!isCurrentScope(scope) || directoryLoading.value || loadingPaths.has(item.path)) return
  if (expandedPaths.has(item.path)) {
    expandedPaths.delete(item.path)
    return
  }

  notice.value = ''
  if (childrenMap.has(item.path)) {
    expandedPaths.add(item.path)
    return
  }

  const version = viewVersion
  loadingPaths.add(item.path)
  try {
    const data = await fetchDirectory(scope, item.path)
    if (!isCurrentView(scope, version)) return
    childrenMap.set(item.path, normalizeItems(data, scope))
    expandedPaths.add(item.path)
  } catch (err) {
    if (isCurrentView(scope, version)) reportBrowseError(scope, item.path, err)
  } finally {
    if (isCurrentView(scope, version)) loadingPaths.delete(item.path)
  }
}

async function refreshTree(reportErrors = false) {
  const scope = activeScope
  const path = currentPath.value
  const version = viewVersion
  if (!isCurrentView(scope, version) || directoryLoading.value || path === null || refreshVersion === version) return
  refreshVersion = version
  try {
    const data = await fetchDirectory(scope, path)
    if (!isCurrentView(scope, version)) return
    replaceTree(normalizeItems(data, scope))

    for (const childPath of [...expandedPaths]) {
      try {
        const child = await fetchDirectory(scope, childPath)
        if (!isCurrentView(scope, version)) return
        childrenMap.set(childPath, normalizeItems(child, scope))
      } catch (err) {
        if (!isCurrentView(scope, version)) return
        expandedPaths.delete(childPath)
        childrenMap.delete(childPath)
        if (reportErrors) reportBrowseError(scope, childPath, err)
      }
    }

    const previous = selectedItem.value
    if (previous) selectedItem.value = getFlatList().find((item) => item.path === previous.path) || null
  } catch (err) {
    if (isCurrentView(scope, version) && (reportErrors || err.response?.data?.detail?.code === 'file_session_inactive')) {
      reportBrowseError(scope, path, err)
    }
  } finally {
    if (refreshVersion === version) refreshVersion = null
  }
}

async function toggleShowHidden() {
  if (!activeScope || directoryLoading.value) return
  showHidden.value = !showHidden.value
  notice.value = ''
  if (currentPath.value === null) {
    await loadDirectory('')
    return
  }
  viewVersion++
  loadingPaths.clear()
  await refreshTree(true)
}

// Build flat list with proper depth for rendering
function getFlatList() {
  const result = []
  function addItems(items, depth) {
    for (const item of items) {
      result.push({ ...item, depth })
      if (item.is_dir && expandedPaths.has(item.path)) {
        const children = childrenMap.get(item.path)
        if (children) addItems(children, depth + 1)
      } else if (item.is_dir && loadingPaths.has(item.path)) {
        result.push({ name: t('fileBrowser.loading'), depth: depth + 1, is_loading: true, path: item.path + '/__loading' })
      }
    }
  }
  addItems(tree, 0)
  return result
}

// --- Click handlers ---
function handleClick(item) {
  if (!isCurrentScope(activeScope)) return
  if (!item.accessible) {
    reportError(activeScope, 'inaccessibleItem', { path: item.path })
    return
  }
  if (selectedItem.value && selectedItem.value.path === item.path) {
    selectedItem.value = null
    if (item.is_dir) {
      expandedPaths.delete(item.path)
    }
  } else {
    selectedItem.value = item
    if (item.is_dir) {
      loadChildren(item)
    }
  }
}

function handleDblClick(item) {
  if (!isCurrentScope(activeScope) || !item.accessible) return
  if (item.is_dir) {
    loadDirectory(item.path)
  } else {
    emit('open-file', item)
  }
}

// --- File operations ---
async function downloadFile(item) {
  const scope = activeScope
  if (!isCurrentScope(scope) || !scope.provider.downloadUrl) return
  notice.value = ''
  try {
    const url = await fileDownloadUrl(scope.provider, item, scope.sessionId)
    if (!isCurrentScope(scope)) return
    if (!url) throw new Error('Missing download URL')
    const link = document.createElement('a')
    link.href = url
    link.download = item.name
    link.click()
  } catch (err) {
    if (isCurrentScope(scope)) reportError(scope, 'failedDownload', { name: item.name }, err)
  }
}

function handleUpload() {
  const scope = activeScope
  if (!isCurrentScope(scope) || !scope.provider.upload || !canModifyDirectory.value) return
  const targetDir = activeDir.value
  const version = viewVersion
  const input = document.createElement('input')
  input.type = 'file'
  input.multiple = true
  input.onchange = async (e) => {
    const files = e.target.files
    if (!files.length || !isCurrentScope(scope)) return
    notice.value = ''
    for (const file of files) {
      if (!isCurrentScope(scope)) return
      try {
        await scope.provider.upload(fileProviderArgs(scope.provider, { targetDir, file }, scope.sessionId))
      } catch (err) {
        if (isCurrentView(scope, version)) reportError(scope, 'failedUpload', { name: file.name }, err)
      }
    }
    await refreshAfter(scope, version, targetDir)
  }
  input.click()
}

function handleNewFolder() {
  if (!activeProvider.value?.mkdir || !canModifyDirectory.value) return
  newFolderName.value = ''
  newFolderParent.value = activeDir.value
  showNewFolderDialog.value = true
}

async function createFolder() {
  const scope = activeScope
  const path = newFolderParent.value
  const name = newFolderName.value.trim()
  const version = viewVersion
  if (!name || !isCurrentScope(scope) || !scope.provider.mkdir) return
  try {
    await scope.provider.mkdir(fileProviderArgs(scope.provider, { path, name }, scope.sessionId))
    if (!isCurrentScope(scope)) return
    showNewFolderDialog.value = false
    await refreshAfter(scope, version, path)
  } catch (err) {
    if (isCurrentScope(scope)) alert(fileErrorMessage(t, 'fileBrowser.failedCreateFolder', {}, err, scope.local))
  }
}

function handleContextMenu(e, item) {
  e.preventDefault()
  if (!isCurrentScope(activeScope)) return
  if (!item.accessible) {
    reportError(activeScope, 'inaccessibleItem', { path: item.path })
    return
  }
  selectedItem.value = item
  contextMenu.value = { show: true, x: e.clientX, y: e.clientY, item }
}

function closeContextMenu() {
  contextMenu.value.show = false
}

async function copyPath(item) {
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(item.path)
      return
    } catch (err) {
      // Fall through to legacy method
    }
  }
  // Fallback for older browsers or insecure contexts (e.g. via HTTP tunnel)
  const textarea = document.createElement('textarea')
  textarea.value = item.path
  textarea.style.position = 'fixed'
  textarea.style.opacity = '0'
  document.body.appendChild(textarea)
  textarea.select()
  try {
    document.execCommand('copy')
  } catch {}
  document.body.removeChild(textarea)
}

function promptRename(item) {
  renameItem.value = item
  renameNewName.value = item.name
  showRenameDialog.value = true
}

async function rename() {
  const scope = activeScope
  const item = renameItem.value
  const newName = renameNewName.value.trim()
  const version = viewVersion
  if (!newName || !item || !isCurrentScope(scope) || !scope.provider.rename) return
  try {
    await scope.provider.rename(fileProviderArgs(scope.provider, { path: item.path, newName, item }, scope.sessionId))
    if (!isCurrentScope(scope)) return
    showRenameDialog.value = false
    await refreshParent(scope, version, item)
  } catch (err) {
    if (isCurrentScope(scope)) alert(fileErrorMessage(t, 'fileBrowser.failedRename', {}, err, scope.local))
  }
}

function promptDelete(item) {
  deleteItem.value = item
  showDeleteConfirm.value = true
}

async function confirmDelete() {
  const scope = activeScope
  const item = deleteItem.value
  const version = viewVersion
  if (!item || !isCurrentScope(scope) || !scope.provider.delete) return
  try {
    await scope.provider.delete(fileProviderArgs(scope.provider, { path: item.path, item }, scope.sessionId))
    if (!isCurrentScope(scope)) return
    showDeleteConfirm.value = false
    await refreshParent(scope, version, item)
  } catch (err) {
    if (isCurrentScope(scope)) alert(fileErrorMessage(t, 'fileBrowser.failedDelete', {}, err, scope.local))
  }
}

// --- Refresh helpers ---
async function refreshAfter(scope, version, path) {
  if (!isCurrentView(scope, version)) return
  if (path === currentPath.value || path === '') {
    viewVersion++
    loadingPaths.clear()
    await refreshTree(true)
    return
  }

  try {
    const data = await fetchDirectory(scope, path)
    if (isCurrentView(scope, version)) childrenMap.set(path, normalizeItems(data, scope))
  } catch (err) {
    if (isCurrentView(scope, version)) reportBrowseError(scope, path, err)
  }
}

function refreshParent(scope, version, item) {
  if (!isCurrentView(scope, version)) return
  expandedPaths.delete(item.path)
  childrenMap.delete(item.path)
  return refreshAfter(scope, version, item.path.slice(0, Math.max(0, item.path.lastIndexOf('/'))))
}

// --- Icon helpers (Catppuccin VSCode Icons) ---
function joinIconPath(base, file) {
  return `${String(base || '').replace(/\/$/, '')}/${String(file || '').replace(/^\//, '')}`
}

function getFileExtension(name) {
  const index = name.lastIndexOf('.')
  return index > 0 ? name.slice(index).toLowerCase() : ''
}

function getPackIconSrc(item, iconPack) {
  if (!iconPack || iconPack.id === 'catppuccin') return ''
  if (item.is_dir) {
    const folderIcon = iconPack.folders?.[item.name] ||
      iconPack.folders?.[item.name.toLowerCase()] ||
      iconPack.folders?.default ||
      iconPack.fallbackFolder
    return joinIconPath(iconPack.assetsBase, folderIcon || 'folder.svg')
  }

  const icon = iconPack.files?.[item.name] ||
    iconPack.files?.[item.name.toLowerCase()] ||
    iconPack.extensions?.[getFileExtension(item.name)] ||
    iconPack.files?.default ||
    iconPack.fallbackFile
  return joinIconPath(iconPack.assetsBase, icon || '_file.svg')
}

function getFileIconSrc(item) {
  const packIcon = getPackIconSrc(item, props.iconPack)
  if (packIcon) return packIcon

  if (item.is_dir) {
    const isOpen = expandedPaths.has(item.path)
    const iconName = getCatppuccinFolderIcon(item.name)
    if (iconName.startsWith('_')) {
      return `/catppuccin-icons/${isOpen ? iconName + '_open' : iconName}.svg`
    }
    return `/catppuccin-icons/folder_${iconName}${isOpen ? '_open' : ''}.svg`
  }
  const iconName = getCatppuccinFileIcon(item.name)
  return `/catppuccin-icons/${iconName}.svg`
}

function onIconError(e) {
  if (props.iconPack && props.iconPack.id !== 'catppuccin') {
    e.target.src = joinIconPath(props.iconPack.assetsBase, props.iconPack.fallbackFile || props.iconPack.fallbackFolder || '_file.svg')
    return
  }
  e.target.src = '/catppuccin-icons/_file.svg'
}

function getIndentStyle(depth) {
  return { paddingLeft: (8 + depth * 16) + 'px' }
}
</script>

<template>
  <div
    class="file-browser"
    :class="{ resizing: isResizing, 'is-left': isLeft }"
    :style="{ width: sidebarWidth + 'px' }"
  >
    <div class="fb-resize-handle" @mousedown="startResize"></div>

    <div class="fb-header">
      <div class="fb-title">
        <span>{{ t('fileBrowser.explorer') }}</span>
        <select
          v-if="availableProviders.length > 1"
          v-model="activeProviderId"
          class="fb-provider-select"
          :title="activeProvider?.label || activeProvider?.title || activeProvider?.id"
        >
          <option
            v-for="provider in availableProviders"
            :key="provider.id"
            :value="provider.id"
          >
            {{ provider.label || provider.title || provider.id }}
          </option>
        </select>
      </div>
      <div class="fb-actions">
        <button v-if="providerSupports('upload')" class="fb-btn-icon" :disabled="!canModifyDirectory" @click="handleUpload" :title="t('fileBrowser.upload')">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/>
            <polyline points="17 8 12 3 7 8"/>
            <line x1="12" y1="3" x2="12" y2="15"/>
          </svg>
        </button>
        <button v-if="providerSupports('mkdir')" class="fb-btn-icon" :disabled="!canModifyDirectory" @click="handleNewFolder" :title="t('fileBrowser.newFolder')">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M22 19a2 2 0 01-2 2H4a2 2 0 01-2-2V5a2 2 0 012-2h5l2 3h9a2 2 0 012 2z"/>
            <line x1="12" y1="11" x2="12" y2="17"/>
            <line x1="9" y1="14" x2="15" y2="14"/>
          </svg>
        </button>
        <button class="fb-btn-icon" :disabled="!activeProvider || noTerminal || directoryLoading" @click="toggleShowHidden" :class="{ active: showHidden }" :title="t('fileBrowser.showHidden')">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M17.94 17.94A10.07 10.07 0 0112 20c-7 0-11-8-11-8a18.45 18.45 0 015.06-5.94M9.9 4.24A9.12 9.12 0 0112 4c7 0 11 8 11 8a18.5 18.5 0 01-2.16 3.19m-6.72-1.07a3 3 0 11-4.24-4.24"/>
            <line x1="1" y1="1" x2="23" y2="23"/>
          </svg>
        </button>
        <button class="fb-btn-icon" :disabled="!activeProvider || noTerminal || directoryLoading" @click="loadDirectory(currentPath ?? '')" :title="t('fileBrowser.refresh')">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <polyline points="23 4 23 10 17 10"/>
            <path d="M20.49 15a9 9 0 11-2.12-9.36L23 10"/>
          </svg>
        </button>
      </div>
    </div>

    <!-- Breadcrumb navigation -->
    <div class="fb-breadcrumb" @click.self="editPath">
      <input
        v-if="editingPath"
        ref="pathInput"
        class="fb-path-input"
        type="text"
        :value="currentPath || '/'"
        :aria-label="t('fileBrowser.editPath')"
        autocomplete="off"
        spellcheck="false"
        @keydown.enter.stop="submitPath"
        @keydown.esc.stop="!$event.isComposing && (editingPath = false)"
        @blur="editingPath = false"
      />
      <template v-else>
        <div class="fb-bc-trail" @click.self="editPath">
          <button
            type="button"
            class="fb-bc-home"
            :disabled="!activeProvider || noTerminal || (directoryLoading && !reportedRoot)"
            :title="t('fileBrowser.goToRoot', { path: homePath })"
            :aria-label="t('fileBrowser.goToRoot', { path: homePath })"
            :aria-current="currentPath === homePath ? 'location' : undefined"
            @click="loadDirectory(homePath, { ignoreForbidden: true })"
          >
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="fb-bc-icon" aria-hidden="true">
              <path d="M3 9l9-7 9 7v11a2 2 0 01-2 2H5a2 2 0 01-2-2z"/>
              <polyline points="9 22 9 12 15 12 15 22"/>
            </svg>
            <span>{{ homePath }}</span>
          </button>
          <button
            v-if="homePath !== browseRoot"
            type="button"
            class="fb-bc-segment"
            :aria-current="currentPath === browseRoot ? 'location' : undefined"
            @click="loadDirectory(browseRoot)"
          >{{ browseRoot }}</button>
          <span v-if="browseRoot !== '/' && breadcrumbSegments.length" class="fb-bc-sep">/</span>
          <template v-for="(seg, i) in breadcrumbSegments" :key="seg.path">
            <button
              type="button"
              class="fb-bc-segment"
              :class="{ active: seg.path === currentPath }"
              :aria-current="seg.path === currentPath ? 'location' : undefined"
              @click="loadDirectory(seg.path)"
            >{{ seg.label }}</button>
            <span v-if="i < breadcrumbSegments.length - 1" class="fb-bc-sep">/</span>
          </template>
        </div>
        <button
          type="button"
          class="fb-edit-path"
          :aria-label="t('fileBrowser.editPath')"
          :title="t('fileBrowser.editPath')"
          :disabled="!canModifyDirectory"
          @click="editPath"
        ></button>
      </template>
    </div>

    <div v-if="notice" class="fb-notice" role="alert">{{ notice }}</div>

    <!-- Tree view -->
    <div ref="treeElement" class="fb-tree" @click.self="selectedItem = null">
      <template v-for="item in getFlatList()" :key="item.path || item.name">
        <div
          v-if="!item.is_loading"
          class="fb-tree-item"
          :class="{
            'is-selected': selectedItem && selectedItem.path === item.path,
            'is-dir': item.is_dir,
            'is-inaccessible': !item.accessible
          }"
          :style="getIndentStyle(item.depth)"
          @click="handleClick(item)"
          @dblclick="handleDblClick(item)"
          @contextmenu="handleContextMenu($event, item)"
        >
          <!-- Chevron for directories -->
          <span v-if="item.is_dir && item.accessible" class="fb-chevron" :class="{ expanded: expandedPaths.has(item.path) }">
            <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3">
              <polyline points="9 18 15 12 9 6"/>
            </svg>
          </span>
          <!-- Lock icon for inaccessible directories -->
          <span v-else-if="item.is_dir && !item.accessible" class="fb-lock-icon">
            <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5">
              <rect x="3" y="11" width="18" height="11" rx="2" ry="2"/>
              <path d="M7 11V7a5 5 0 0110 0v4"/>
            </svg>
          </span>
          <span v-else class="fb-chevron-spacer"></span>

          <!-- Icon (Catppuccin) -->
          <span class="fb-icon">
            <img
              :src="getFileIconSrc(item)"
              :alt="item.name"
              width="18"
              height="18"
              @error="onIconError"
              draggable="false"
            />
          </span>

          <span class="fb-name">{{ item.name }}</span>
        </div>

        <!-- Loading indicator -->
        <div
          v-else
          class="fb-tree-item fb-loading-item"
          :style="getIndentStyle(item.depth)"
        >
          <span class="fb-chevron-spacer"></span>
          <span class="fb-loading-dots">{{ t('fileBrowser.loading') }}</span>
        </div>
      </template>

      <div v-if="!activeProvider" class="fb-empty">
        {{ t('fileBrowser.noProvider') }}
      </div>
      <div v-else-if="noTerminal" class="fb-empty">
        {{ t('fileBrowser.noTerminal') }}
      </div>
      <div v-else-if="directoryLoading && tree.length === 0" class="fb-empty">
        {{ t('fileBrowser.loading') }}
      </div>
      <div v-else-if="currentPath !== null && tree.length === 0" class="fb-empty">
        {{ t('fileBrowser.emptyDir') }}
      </div>
    </div>

    <!-- Context Menu -->
    <Teleport to="body">
      <div
        v-if="contextMenu.show"
        class="fb-context-menu"
        :style="{ left: contextMenu.x + 'px', top: contextMenu.y + 'px' }"
      >
        <button v-if="contextMenu.item && !contextMenu.item.is_dir && providerSupports('download') && activeProvider?.downloadUrl" @click="downloadFile(contextMenu.item); closeContextMenu()">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/>
            <polyline points="7 10 12 15 17 10"/>
            <line x1="12" y1="15" x2="12" y2="3"/>
          </svg>
          {{ t('fileBrowser.download') }}
        </button>
        <button v-if="contextMenu.item && contextMenu.item.is_dir && providerSupports('mkdir')" @click="handleNewFolder(); closeContextMenu()">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M22 19a2 2 0 01-2 2H4a2 2 0 01-2-2V5a2 2 0 012-2h5l2 3h9a2 2 0 012 2z"/>
            <line x1="12" y1="11" x2="12" y2="17"/>
            <line x1="9" y1="14" x2="15" y2="14"/>
          </svg>
          {{ t('fileBrowser.newFolderHere') }}
        </button>
        <button @click="copyPath(contextMenu.item); closeContextMenu()">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <rect x="9" y="9" width="13" height="13" rx="2" ry="2"/>
            <path d="M5 15H4a2 2 0 01-2-2V4a2 2 0 012-2h9a2 2 0 012 2v1"/>
          </svg>
          {{ t('fileBrowser.copyPath') }}
        </button>
        <button v-if="providerSupports('rename')" @click="promptRename(contextMenu.item); closeContextMenu()">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M11 4H4a2 2 0 00-2 2v14a2 2 0 002 2h14a2 2 0 002-2v-7"/>
            <path d="M18.5 2.5a2.121 2.121 0 013 3L12 15l-4 1 1-4 9.5-9.5z"/>
          </svg>
          {{ t('fileBrowser.rename') }}
        </button>
        <button v-if="providerSupports('delete')" class="danger" @click="promptDelete(contextMenu.item); closeContextMenu()">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <polyline points="3 6 5 6 21 6"/>
            <path d="M19 6v14a2 2 0 01-2 2H7a2 2 0 01-2-2V6m3 0V4a2 2 0 012-2h4a2 2 0 012 2v2"/>
          </svg>
          {{ t('fileBrowser.delete') }}
        </button>
      </div>
    </Teleport>

    <!-- New Folder Dialog -->
    <Teleport to="body">
      <div v-if="showNewFolderDialog" class="fb-dialog-overlay" @click.self="showNewFolderDialog = false">
        <div class="fb-dialog">
          <h3>{{ t('fileBrowser.newFolderTitle') }}</h3>
          <input
            v-model="newFolderName"
            type="text"
            :placeholder="t('fileBrowser.folderNamePlaceholder')"
            @keyup.enter="createFolder"
            autofocus
          />
          <div class="fb-dialog-actions">
            <button class="fb-btn-cancel" @click="showNewFolderDialog = false">{{ t('fileBrowser.cancel') }}</button>
            <button class="fb-btn-confirm" @click="createFolder">{{ t('fileBrowser.create') }}</button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- Rename Dialog -->
    <Teleport to="body">
      <div v-if="showRenameDialog" class="fb-dialog-overlay" @click.self="showRenameDialog = false">
        <div class="fb-dialog">
          <h3>{{ t('fileBrowser.renameTitle') }}</h3>
          <input
            v-model="renameNewName"
            type="text"
            @keyup.enter="rename"
            autofocus
          />
          <div class="fb-dialog-actions">
            <button class="fb-btn-cancel" @click="showRenameDialog = false">{{ t('fileBrowser.cancel') }}</button>
            <button class="fb-btn-confirm" @click="rename">{{ t('fileBrowser.rename') }}</button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- Delete Confirm -->
    <Teleport to="body">
      <div v-if="showDeleteConfirm" class="fb-dialog-overlay" @click.self="showDeleteConfirm = false">
        <div class="fb-dialog">
          <h3>{{ deleteItem?.is_dir ? t('fileBrowser.deleteFolder') : t('fileBrowser.deleteFile') }}</h3>
          <p>{{ t('fileBrowser.deleteConfirm', { name: deleteItem?.name }) }}</p>
          <div class="fb-dialog-actions">
            <button class="fb-btn-cancel" @click="showDeleteConfirm = false">{{ t('fileBrowser.cancel') }}</button>
            <button class="fb-btn-danger" @click="confirmDelete">{{ t('fileBrowser.delete') }}</button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.file-browser {
  display: flex;
  flex-direction: column;
  height: 100%;
  background: var(--bg-deep);
  border-left: 1px solid var(--border);
  flex-shrink: 0;
  position: relative;
  user-select: none;
}

.file-browser.is-left {
  border-left: none;
  border-right: 1px solid var(--border);
}

.file-browser.resizing {
  transition: none;
}

.fb-resize-handle {
  position: absolute;
  left: 0;
  top: 0;
  bottom: 0;
  width: 4px;
  cursor: col-resize;
  z-index: 10;
  transition: background 0.15s;
}

.file-browser.is-left .fb-resize-handle {
  left: auto;
  right: 0;
}

.fb-resize-handle:hover,
.file-browser.resizing .fb-resize-handle {
  background: var(--accent);
}

/* Header */
.fb-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 6px 12px 6px 16px;
  border-bottom: 1px solid var(--border);
  flex-shrink: 0;
}

.fb-title {
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.04em;
  color: var(--subtext);
  text-transform: uppercase;
}

.fb-provider-select {
  min-width: 96px;
  max-width: 140px;
  height: 24px;
  border: 1px solid var(--border);
  border-radius: 4px;
  background: var(--surface);
  color: var(--text);
  font-size: 11px;
  text-transform: none;
}

.fb-actions {
  display: flex;
  gap: 2px;
}

.fb-btn-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  background: transparent;
  border: none;
  border-radius: 4px;
  color: var(--subtext);
  transition: all var(--transition);
}

.fb-btn-icon:hover:not(:disabled) {
  background: var(--surface);
  color: var(--text);
}

.fb-btn-icon:disabled,
.fb-bc-home:disabled {
  opacity: 0.5;
  cursor: default;
}

.fb-btn-icon.active {
  background: var(--surface);
  color: var(--accent);
}

/* Breadcrumb */
.fb-breadcrumb {
  display: flex;
  align-items: center;
  gap: 2px;
  padding: 5px 12px 5px 16px;
  font-size: 12px;
  color: var(--subtext);
  border-bottom: 1px solid var(--border);
  flex-shrink: 0;
  font-family: var(--font-mono);
  white-space: nowrap;
  cursor: text;
}

.fb-bc-trail {
  min-height: 20px;
  display: flex;
  align-items: center;
  gap: 2px;
  overflow-x: auto;
  scrollbar-width: none;
}

.fb-edit-path {
  flex: 1 0 20px;
  align-self: stretch;
  background: transparent;
  border: 0;
  padding: 0;
  cursor: text;
}

.fb-path-input {
  box-sizing: border-box;
  width: 100%;
  min-width: 0;
  height: 20px;
  padding: 0 3px;
  border: 1px solid var(--accent);
  border-radius: 3px;
  background: var(--surface);
  color: var(--text);
  font: inherit;
}

.fb-bc-trail::-webkit-scrollbar {
  height: 0;
}

.fb-bc-icon {
  flex-shrink: 0;
  margin-right: 4px;
  color: var(--subtext);
}

.fb-bc-home {
  display: flex;
  align-items: center;
  justify-content: center;
}

.fb-bc-home,
.fb-bc-segment {
  font: inherit;
  color: inherit;
  background: transparent;
  border: none;
  cursor: pointer;
  padding: 1px 3px;
  border-radius: 3px;
  transition: all 0.1s;
  flex-shrink: 0;
}

.fb-bc-home:hover:not(:disabled),
.fb-bc-segment:hover {
  background: var(--surface);
  color: var(--text);
}

.fb-bc-segment.active {
  color: var(--text);
  font-weight: 600;
}

.fb-bc-sep {
  color: var(--overlay);
  flex-shrink: 0;
}

.fb-notice {
  padding: 6px 12px;
  color: var(--red);
  font-size: 12px;
  overflow-wrap: anywhere;
}

/* Tree */
.fb-tree {
  flex: 1;
  overflow-y: auto;
  overflow-x: hidden;
  padding: 2px 0;
}

.fb-tree-item {
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 3px 8px;
  cursor: pointer;
  transition: background 0.1s;
  white-space: nowrap;
  font-size: 13px;
  line-height: 22px;
}

.fb-tree-item:hover {
  background: var(--surface);
}

.fb-tree-item.is-selected {
  background: rgba(124, 58, 237, 0.15);
}

.fb-chevron {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 16px;
  height: 16px;
  flex-shrink: 0;
  transition: transform 0.15s;
  color: var(--subtext);
}

.fb-chevron.expanded {
  transform: rotate(90deg);
}

.fb-chevron-spacer {
  width: 16px;
  flex-shrink: 0;
}

.fb-lock-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 16px;
  height: 16px;
  flex-shrink: 0;
  color: var(--overlay);
}

.fb-tree-item.is-inaccessible {
  opacity: 0.5;
  cursor: not-allowed !important;
}

.fb-tree-item.is-inaccessible:hover {
  background: transparent;
}

.fb-tree-item.is-inaccessible .fb-name {
  color: var(--subtext);
}

.fb-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  flex-shrink: 0;
}

/* Catppuccin icons have built-in colors, no overrides needed */

.fb-name {
  color: var(--text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.fb-loading-item {
  color: var(--subtext);
  font-style: italic;
}

.fb-loading-dots {
  font-size: 12px;
  color: var(--subtext);
}

.fb-empty {
  padding: 20px;
  text-align: center;
  color: var(--subtext);
  font-size: 13px;
}

/* Context menu */
.fb-context-menu {
  position: fixed;
  z-index: 1000;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 4px;
  min-width: 160px;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.4);
}

.fb-context-menu button {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 7px 12px;
  background: transparent;
  border: none;
  border-radius: 4px;
  color: var(--text);
  font-size: 13px;
  text-align: left;
  transition: background 0.1s;
}

.fb-context-menu button:hover {
  background: var(--overlay);
}

.fb-context-menu button.danger {
  color: var(--error);
}

/* Dialogs */
.fb-dialog-overlay {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.5);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 1000;
}

.fb-dialog {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 20px;
  min-width: 300px;
  box-shadow: 0 16px 48px rgba(0, 0, 0, 0.4);
}

.fb-dialog h3 {
  font-size: 16px;
  font-weight: 600;
  margin-bottom: 12px;
  color: var(--text);
}

.fb-dialog p {
  font-size: 14px;
  color: var(--subtext);
  margin-bottom: 16px;
}

.fb-dialog input {
  width: 100%;
  padding: 8px 12px;
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  color: var(--text);
  font-size: 14px;
  margin-bottom: 16px;
}

.fb-dialog input:focus {
  outline: none;
  border-color: var(--accent);
}

.fb-dialog-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

.fb-btn-cancel, .fb-btn-confirm, .fb-btn-danger {
  padding: 8px 16px;
  border: none;
  border-radius: var(--radius);
  font-size: 13px;
  font-weight: 500;
  transition: all var(--transition);
}

.fb-btn-cancel {
  background: var(--bg);
  color: var(--text);
}

.fb-btn-cancel:hover {
  background: var(--overlay);
}

.fb-btn-confirm {
  background: var(--accent);
  color: white;
}

.fb-btn-confirm:hover {
  background: var(--accent-hover);
}

.fb-btn-danger {
  background: var(--error);
  color: white;
}

.fb-btn-danger:hover {
  opacity: 0.9;
}
</style>
