import api from './api'

export class TerminalWebSocket {
  constructor(sessionId, terminal, { onConnect, onDisconnect, onExit, onCwdChange, onStatusChange, transformInput } = {}) {
    this.sessionId = sessionId
    this.terminal = terminal
    this.offset = 0
    this.replaying = false
    this.ws = null
    this.heartbeatInterval = null
    this.heartbeatTimeout = null
    this.reconnectTimer = null
    this.reconnectAttempts = 0
    this.inputDisposables = []
    this.connected = false
    this.intentionalClose = false
    this.serverClosed = false
    this.onExit = onExit
    this.onConnect = onConnect
    this.onDisconnect = onDisconnect
    this.onCwdChange = onCwdChange
    this.onStatusChange = onStatusChange
    this.transformInput = transformInput
  }

  connect() {
    this.intentionalClose = false
    this.serverClosed = false
    this.openSocket()
  }

  async openSocket() {
    let ticket
    try {
      const { data } = await api.post(`/api/sessions/${this.sessionId}/ws-ticket`)
      ticket = data.ticket
    } catch (error) {
      if (this.intentionalClose) return
      this.connected = false
      if ([403, 404].includes(error?.response?.status)) {
        this.onExit?.('deleted')
        return
      }
      this.terminal.write('\r\n\x1b[31m[Unable to authorize terminal connection]\x1b[0m\r\n')
      if (error?.response?.status !== 401) {
        this.scheduleReconnect()
      }
      return
    }

    if (this.intentionalClose) return
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    const wsUrl = `${protocol}//${window.location.host}/api/terminal/ws/${this.sessionId}?ticket=${encodeURIComponent(ticket)}&offset=${this.offset}`
    const ws = new WebSocket(wsUrl)
    this.ws = ws
    let replayEnd = 0
    ws.binaryType = 'arraybuffer'

    ws.onopen = () => {
      if (this.ws !== ws) return
      this.connected = true
      this.reconnectAttempts = 0
      this.clearReconnectTimer()
      this.startHeartbeat()
      this.setupTerminalInput()
      this.onConnect?.()
    }

    ws.onmessage = (event) => {
      if (this.ws !== ws) return
      const data = new Uint8Array(event.data)
      if (data.length < 5) return

      const opcode = data[0]
      const length = new DataView(data.buffer, 1, 4).getUint32(0, false)
      const payload = data.slice(5, 5 + length)

      switch (opcode) {
        case 0x09: { // REPLAY: absolute byte range retained by the PTY
          const { offset, end } = JSON.parse(new TextDecoder().decode(payload))
          if (offset !== this.offset) this.terminal.reset()
          this.offset = offset
          replayEnd = end
          this.replaying = offset < end
          break
        }
        case 0x02: { // OUTPUT
          const replay = this.offset < replayEnd
          this.offset += payload.length
          if (replay && this.offset >= replayEnd) {
            // xterm processes writes asynchronously. Historical terminal
            // queries must not inject their responses into a live shell.
            this.terminal.write(payload, () => {
              if (this.ws === ws) this.replaying = false
            })
          } else {
            this.terminal.write(payload)
          }
          break
        }
        case 0x04: // HEARTBEAT response
          this.clearHeartbeatTimeout()
          break
        case 0x05: // CLOSE
          this.terminal.write('\r\n[Session closed by server]\r\n')
          this.connected = false
          this.serverClosed = true
          this.onDisconnect?.()
          this.onExit?.(new TextDecoder().decode(payload))
          break
        case 0x06: // ERROR
          this.terminal.write(`\r\n\x1b[31m[Error] ${new TextDecoder().decode(payload)}\x1b[0m\r\n`)
          break
        case 0x07: // CWD
          this.onCwdChange?.(new TextDecoder().decode(payload))
          break
        case 0x08: // STATUS
          try {
            this.onStatusChange?.(JSON.parse(new TextDecoder().decode(payload)))
          } catch {
            // Ignore malformed status payloads.
          }
          break
      }
    }

    ws.onclose = (event) => {
      if (this.ws !== ws) return
      const wasConnected = this.connected
      this.connected = false
      this.stopHeartbeat()
      if (wasConnected) this.onDisconnect?.()
      if (this.intentionalClose || this.serverClosed) return
      if (event.code === 4001) this.onExit?.('deleted')
      else this.scheduleReconnect()
    }
  }

  setupTerminalInput() {
    if (this.inputDisposables.length) return
    // xterm fires onData synchronously while answering a terminal query.
    // Inspect the query, since a cursor report and a modified F3 key can
    // produce identical bytes. Returning false keeps xterm's default handler.
    const parser = this.terminal.parser
    let replying = false
    const observeQuery = () => {
      replying = true
      queueMicrotask(() => { replying = false })
      return false
    }
    const queries = [
      { final: 'n' }, { prefix: '?', final: 'n' },
      { final: 'c' }, { prefix: '>', final: 'c' }, { final: 't' },
      { intermediates: '$', final: 'p' }, { prefix: '?', intermediates: '$', final: 'p' }
    ]
    this.inputDisposables = [
      ...queries.map((id) => parser.registerCsiHandler(id, observeQuery)),
      ...[4, 10, 11, 12].map((id) => parser.registerOscHandler(id, observeQuery)),
      parser.registerDcsHandler({ intermediates: '$', final: 'q' }, observeQuery),
      this.terminal.onData((data) => {
        if (replying) {
          if (!this.replaying) this.sendPacket(0x0a, new TextEncoder().encode(data))
          return
        }
        this.sendData(this.transformInput?.(data) ?? data)
      })
    ]
  }

  sendResize(cols, rows) {
    const payload = new Uint8Array(4)
    new DataView(payload.buffer).setUint16(0, cols, false)
    new DataView(payload.buffer).setUint16(2, rows, false)
    this.sendPacket(0x03, payload)
  }

  sendPacket(opcode, payload) {
    if (this.ws?.readyState !== WebSocket.OPEN) return
    const packet = new Uint8Array(5 + payload.length)
    packet[0] = opcode
    new DataView(packet.buffer, 1, 4).setUint32(0, payload.length, false)
    packet.set(payload, 5)
    this.ws.send(packet)
  }

  sendData(text) {
    if (text) this.sendPacket(0x01, new TextEncoder().encode(text))
  }

  startHeartbeat() {
    this.stopHeartbeat()
    this.heartbeatInterval = setInterval(() => {
      this.sendHeartbeat()
    }, 15000)
    this.sendHeartbeat()
  }

  sendHeartbeat() {
    if (this.ws?.readyState !== WebSocket.OPEN) return
    if (this.heartbeatTimeout) {
      this.reconnectNow()
      return
    }

    this.sendPacket(0x04, new Uint8Array(0))
    this.heartbeatTimeout = setTimeout(() => {
      this.heartbeatTimeout = null
      this.reconnectNow()
    }, 10000)
  }

  stopHeartbeat() {
    if (this.heartbeatInterval) {
      clearInterval(this.heartbeatInterval)
      this.heartbeatInterval = null
    }
    this.clearHeartbeatTimeout()
  }

  clearHeartbeatTimeout() {
    if (this.heartbeatTimeout) {
      clearTimeout(this.heartbeatTimeout)
      this.heartbeatTimeout = null
    }
  }

  clearReconnectTimer() {
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }
  }

  reconnectNow() {
    if (this.intentionalClose) return
    const wasConnected = this.connected
    this.connected = false
    this.stopHeartbeat()
    if (wasConnected) this.onDisconnect?.()
    try {
      this.ws?.close()
    } catch {}
    this.ws = null
    this.scheduleReconnect(0)
  }

  scheduleReconnect(delay = null) {
    if (this.intentionalClose || this.reconnectTimer) return

    const reconnectDelay = delay ?? Math.min(1000 * 2 ** this.reconnectAttempts, 10000)
    this.reconnectAttempts += 1

    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null
      // A transport retry may only attach to the original live PTY.
      if (!this.intentionalClose && !this.serverClosed) this.openSocket()
    }, reconnectDelay)
  }

  disconnect() {
    this.intentionalClose = true
    this.clearReconnectTimer()
    this.stopHeartbeat()
    for (const disposable of this.inputDisposables) disposable.dispose()
    this.inputDisposables = []
    this.sendPacket(0x05, new Uint8Array(0))
    this.ws?.close()
    this.ws = null
    this.connected = false
  }
}
