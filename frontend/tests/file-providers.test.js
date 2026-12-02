import assert from 'node:assert/strict'
import test from 'node:test'
import { createLocalFileProvider, fileDownloadUrl, fileProviderArgs } from '../src/plugins/file-providers.js'
import { fileBreadcrumbSegments, fileErrorMessage } from '../src/utils/files.js'

function stubApi() {
  const calls = []
  const ticketUrl = '/api/files/download-browse?ticket=short-lived'
  const directory = { root: '/', path: '/home/shell-user', absolute_path: '/home/shell-user', parent: '/home', items: [] }
  const api = {
    get(url, config) {
      calls.push(['GET', url, config])
      return { data: directory }
    },
    put(url, body) {
      calls.push(['PUT', url, body])
      return { data: {} }
    },
    post(url, body) {
      calls.push(['POST', url, body instanceof FormData ? Object.fromEntries(body) : body])
      return { data: { url: ticketUrl } }
    }
  }
  return { api, calls, directory, ticketUrl }
}

const sessionId = 'terminal-session'

test('each built-in file request carries its terminal session in the required format', async () => {
  const { api, calls, directory, ticketUrl } = stubApi()
  const local = createLocalFileProvider(api)
  const path = '/home/shell-user/note.txt'
  const file = new Blob(['hello'], { type: 'text/plain' })

  assert.deepEqual(await local.browse({ sessionId }), directory)
  await local.browse({ path: '/', showHidden: true, sessionId })
  await local.read({ path, sessionId })
  await local.write({ path, content: 'hello', mtime: 1, sessionId })
  await local.mkdir({ path: '/', name: 'folder', sessionId })
  await local.rename({ path, newName: 'other.txt', sessionId })
  await local.delete({ path, sessionId })
  await local.upload({ targetDir: '/', file, sessionId })
  assert.equal(await fileDownloadUrl(local, { path }, sessionId), ticketUrl)

  const upload = calls[7][2].file
  assert.equal(await upload.text(), 'hello')
  assert.deepEqual(calls, [
    ['GET', '/api/files/browse', { params: { path: '', show_hidden: false, session_id: sessionId } }],
    ['GET', '/api/files/browse', { params: { path: '/', show_hidden: true, session_id: sessionId } }],
    ['GET', '/api/files/read', { params: { path, session_id: sessionId } }],
    ['PUT', '/api/files/write', { path, content: 'hello', mtime: 1, session_id: sessionId }],
    ['POST', '/api/files/mkdir', { path: '/', name: 'folder', session_id: sessionId }],
    ['POST', '/api/files/rename', { path, new_name: 'other.txt', session_id: sessionId }],
    ['POST', '/api/files/delete', { path, session_id: sessionId }],
    ['POST', '/api/files/upload-browse', { target_dir: '/', file: upload, session_id: sessionId }],
    ['POST', '/api/files/download-browse-ticket', { path, session_id: sessionId }]
  ])
})

test('preview and download links stay beside the public ticket endpoint', async () => {
  for (const prefix of ['', '/mebtty', '/apps/terminal']) {
    const base = `https://example.test${prefix}/api/files/`
    const relativeUrl = 'download-browse?token=signed.ticket'
    const provider = createLocalFileProvider({
      post: async () => ({
        data: { relative_url: relativeUrl, url: '/api/files/' + relativeUrl },
        request: { responseURL: base + 'download-browse-ticket' }
      })
    })
    const url = await fileDownloadUrl(provider, { path: '/images/drawer.png' }, sessionId)
    assert.equal(url, base + relativeUrl)
  }
})

test('built-in file requests do not fall back to an unscoped API call', async () => {
  const { api, calls } = stubApi()
  const local = createLocalFileProvider(api)
  await assert.rejects(local.browse({}), /terminal session is required/)
  await assert.rejects(local.write({ path: '/note.txt', content: '' }), /terminal session is required/)
  await assert.rejects(local.downloadUrl({ path: '/note.txt' }), /terminal session is required/)
  assert.deepEqual(calls, [])
})

test('plugin provider arguments stay compatible, including synchronous download URLs', async (t) => {
  const storage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: { getItem: (key) => key === 'access_token' ? 'legacy-token' : null }
  })
  t.after(() => {
    if (storage) Object.defineProperty(globalThis, 'localStorage', storage)
    else delete globalThis.localStorage
  })

  const item = { path: '/remote/note.txt' }
  const plugin = {
    id: 'example.remote-files',
    downloadUrl(args) {
      assert.deepEqual(args, { path: item.path, item, provider: plugin, token: 'legacy-token' })
      return '/plugin-download'
    }
  }
  assert.deepEqual(fileProviderArgs(plugin, { path: '/' }, sessionId), { path: '/', provider: plugin })
  assert.equal(fileDownloadUrl(plugin, item, sessionId), '/plugin-download')
  assert.equal(await fileDownloadUrl({ ...plugin, async downloadUrl() { return '/async-download' } }, item, sessionId), '/async-download')
})

test('breadcrumb paths start at the server-reported browse root', () => {
  assert.deepEqual(fileBreadcrumbSegments('/', '/'), [])
  assert.deepEqual(fileBreadcrumbSegments('/srv/private', '/srv/private'), [])
  assert.deepEqual(fileBreadcrumbSegments('/srv/private/a/b', '/srv/private'), [
    { label: 'a', path: '/srv/private/a' },
    { label: 'b', path: '/srv/private/a/b' }
  ])
  assert.deepEqual(fileBreadcrumbSegments('/srv/private/a', '/'), [
    { label: 'srv', path: '/srv' },
    { label: 'private', path: '/srv/private' },
    { label: 'a', path: '/srv/private/a' }
  ])
})

test('localized session errors are distinguished from permission and conflicting writes', () => {
  const translate = (key) => key
  const messageFor = (detail) => fileErrorMessage(translate, 'fileEditor.saveFailed', {}, { response: { data: { detail } } }, true)
  assert.equal(messageFor({ code: 'file_session_inactive', message: 'No live authenticated terminal session' }), 'fileBrowser.sessionInactive')
  assert.equal(messageFor([{ loc: ['body', 'session_id'] }]), 'fileBrowser.noTerminal')
  assert.equal(messageFor('Permission denied'), 'fileEditor.saveFailed: Permission denied')
  assert.equal(messageFor('File changed on disk'), 'fileEditor.saveFailed: File changed on disk')
})
