export const LOCAL_FILE_PROVIDER_ID = 'builtin.local-files'
const LOCAL_FILE_PLUGIN_ID = 'builtin.file-browser'

export function isLocalFileProvider(provider) {
  return provider?.id === LOCAL_FILE_PROVIDER_ID &&
    (!provider.pluginId || provider.pluginId === LOCAL_FILE_PLUGIN_ID)
}

export function fileProviderArgs(provider, args, sessionId) {
  return isLocalFileProvider(provider) ? { ...args, provider, sessionId } : { ...args, provider }
}

// Keep the existing token argument for plugins, but use the authenticated API
// to get a short-lived URL for the built-in provider.
export function fileDownloadUrl(provider, item, sessionId) {
  const args = { path: item.path, item }
  if (!isLocalFileProvider(provider)) args.token = localStorage.getItem('access_token')
  return provider.downloadUrl(fileProviderArgs(provider, args, sessionId))
}

function sessionParams(sessionId) {
  if (!sessionId) throw new Error('A terminal session is required')
  return { session_id: sessionId }
}

function sessionForm(sessionId, fields) {
  const formData = new FormData()
  for (const [key, value] of Object.entries({ ...sessionParams(sessionId), ...fields })) {
    formData.append(key, value)
  }
  return formData
}

export function createLocalFileProvider(api) {
  return {
    id: LOCAL_FILE_PROVIDER_ID,
    label: 'Local Files',
    capabilities: ['browse', 'read', 'write', 'upload', 'download', 'mkdir', 'rename', 'delete'],
    async browse({ path = '', showHidden = false, selectFile = false, sessionId }) {
      const params = { ...sessionParams(sessionId), path, show_hidden: showHidden }
      if (selectFile) params.select_file = true
      const { data } = await api.get('/api/files/browse', { params })
      return data
    },
    async read({ path, sessionId }) {
      const { data } = await api.get('/api/files/read', { params: { ...sessionParams(sessionId), path } })
      return data
    },
    async write({ path, content, mtime, sessionId }) {
      const { data } = await api.put('/api/files/write', { ...sessionParams(sessionId), path, content, mtime })
      return data
    },
    async upload({ targetDir, file, sessionId }) {
      const { data } = await api.post('/api/files/upload-browse', sessionForm(sessionId, { target_dir: targetDir, file }))
      return data
    },
    async mkdir({ path, name, sessionId }) {
      const { data } = await api.post('/api/files/mkdir', sessionForm(sessionId, { path, name }))
      return data
    },
    async rename({ path, newName, sessionId }) {
      const { data } = await api.post('/api/files/rename', sessionForm(sessionId, { path, new_name: newName }))
      return data
    },
    async delete({ path, sessionId }) {
      const { data } = await api.post('/api/files/delete', sessionForm(sessionId, { path }))
      return data
    },
    async downloadUrl({ path, sessionId }) {
      const { data, request } = await api.post('/api/files/download-browse-ticket', { ...sessionParams(sessionId), path })
      // Resolve against the public API endpoint, including any reverse proxy prefix.
      return data.relative_url ? new URL(data.relative_url, request.responseURL).href : data.url
    }
  }
}
