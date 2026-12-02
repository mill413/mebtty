export function fileBreadcrumbSegments(path, root) {
  if (!path || path === root) return []

  const prefix = root.endsWith('/') ? root : `${root}/`
  const relativePath = path.startsWith(prefix) ? path.slice(prefix.length) : path
  let current = prefix
  return relativePath.split('/').filter(Boolean).map((label) => {
    const segment = { label, path: current + label }
    current = segment.path + '/'
    return segment
  })
}

export function fileErrorMessage(t, key, params, err, sessionScoped = false) {
  const detail = err?.response?.data?.detail
  if (sessionScoped) {
    if (detail?.code === 'file_session_inactive') return t('fileBrowser.sessionInactive')
    if (Array.isArray(detail) && detail.some((issue) => issue?.loc?.includes('session_id'))) {
      return t('fileBrowser.noTerminal')
    }
  }
  const message = t(key, params)
  const reason = typeof detail === 'string' ? detail : detail?.message
  return typeof reason === 'string' && reason ? `${message}: ${reason}` : message
}
