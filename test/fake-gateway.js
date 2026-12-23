/**
 * 假原生 MT5 网关：同时提供 18910 风格的 HTTP 登录 API 与 18765 风格的 WebSocket，
 * 只用于离线测试，不连接任何券商，不参与打包。
 */
import { createServer } from 'node:http'
import { createHash } from 'node:crypto'

const GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'

export function startFakeGateway({ httpPort = 18891, wsPort = 18892, origin = 'http://127.0.0.1:56162', login = '5001', password = 'secret' } = {}) {
  const token = 'a'.repeat(64)
  const identity = {
    instance_id: 'fake-instance', account_id: login, server: 'Broker-Demo', epoch: 'epoch-1',
    symbol: 'XAUUSD', demo: true, read_only: false, trade_enabled: true,
    capabilities: ['market', 'close', 'cancel', 'modify'],
  }
  const session = {
    connected: true, server: 'Broker-Demo', serverId: 'easy-trading-online', label: 'Easy Trading Online Ltd',
    account: { login, server: 'Broker-Demo', balance: 10000, equity: 10012.5, margin: 0, free_margin: 10012.5, profit: 12.5, currency: 'USD' },
    positions: [{ ticket: '700001', symbol: 'XAUUSD', side: 'buy', volume: 0.01, price_open: 2400, sl: 0, tp: 0, profit: 12.5, magic: 0 }],
    orders: [],
    selected_symbol: 'XAUUSD', updated_at: 1700000000,
    pairing: { active: true, code: '12345678', state: 'waiting', paired: false },
  }

  const http = createServer(async (req, res) => {
    const json = (status, value) => {
      const body = Buffer.from(JSON.stringify(value))
      res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Content-Length': body.length })
      res.end(body)
    }
    const url = new URL(req.url || '/', 'http://127.0.0.1')
    if (req.method === 'GET' && url.pathname === '/api/health') return json(200, { ok: true, service: 'native-mt5-login', gateway: true })
    if (req.method === 'GET' && url.pathname === '/api/servers') {
      return json(200, { ok: true, servers: [{ id: 'easy-trading-online', label: 'Easy Trading Online Ltd', server: 'Broker-Demo', address: '127.0.0.1:1' }] })
    }
    if (req.method === 'POST' && url.pathname === '/api/connect') {
      let raw = ''
      for await (const chunk of req) raw += chunk
      let body = {}
      try { body = JSON.parse(raw) } catch {}
      if (String(body.login || '') !== login || String(body.password || '') !== password) {
        return json(400, { ok: false, error: '账号或密码不正确' })
      }
      return json(200, { ok: true, token, session })
    }
    if (req.method === 'GET' && url.pathname === '/api/state') {
      const header = String(req.headers.authorization || '')
      if (header !== 'Bearer ' + token) return json(401, { ok: false, error: 'unauthorized' })
      return json(200, { ok: true, session })
    }
    if (req.method === 'POST' && url.pathname === '/api/disconnect') {
      const header = String(req.headers.authorization || '')
      if (header !== 'Bearer ' + token) return json(401, { ok: false, error: 'unauthorized' })
      return json(200, { ok: true })
    }
    return json(404, { ok: false, error: 'not found' })
  })

  const sockets = new Set()
  const ws = createServer((req, res) => {
    res.writeHead(426, { 'Content-Type': 'text/plain' })
    res.end('upgrade required')
  })
  ws.on('upgrade', (req, socket) => {
    sockets.add(socket)
    socket.on('close', () => sockets.delete(socket))
    if (req.headers.origin !== origin) {
      socket.end('HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n')
      return
    }
    const key = req.headers['sec-websocket-key'] || ''
    const accept = createHash('sha1').update(key + GUID).digest('base64')
    socket.write([
      'HTTP/1.1 101 Switching Protocols', 'Upgrade: websocket', 'Connection: Upgrade',
      `Sec-WebSocket-Accept: ${accept}`, 'Sec-WebSocket-Protocol: tongpin-local.v1', '', '',
    ].join('\r\n'))
    let paired = false
    send(socket, { type: 'hello', protocol: 'tongpin-local', version: 1, ea_version: 'fake-native', instance_id: identity.instance_id, pairing_required: true })
    readFrames(socket, (text) => {
      let message
      try { message = JSON.parse(text) } catch { return }
      if (message.type === 'pair') {
        if (message.token !== token) {
          send(socket, { type: 'error', code: 'PAIR_TOKEN', error: '本机券商登录会话无效' })
          return
        }
        paired = true
        send(socket, { type: 'paired', token: token, ...identity })
        send(socket, { type: 'snapshot', ...identity, account: session.account, positions: session.positions, orders: [], tick: { symbol: 'XAUUSD', bid: 2412.4, ask: 2412.7, time: 1700000000, time_msc: 1700000000000 }, bars: {}, server_time_ms: 1700000000000 })
        return
      }
      if (!paired) {
        send(socket, { type: 'error', code: 'AUTH_REQUIRED', error: '请先登录券商' })
        return
      }
      if (message.type === 'snapshot' || message.type === 'subscribe') {
        send(socket, { type: 'snapshot', ...identity, account: session.account, positions: session.positions, orders: [], tick: { symbol: 'XAUUSD', bid: 2412.4, ask: 2412.7, time: 1700000000, time_msc: 1700000000000 }, bars: {}, server_time_ms: 1700000000000 })
        return
      }
      if (message.type === 'bars') {
        const base = 1700000000
        const rows = []
        for (let i = 0; i < 3; i += 1) rows.push([base + i * 60, 2400 + i, 2405 + i, 2398 + i, 2403 + i, 10 + i])
        send(socket, { type: 'bars', request_id: message.request_id, symbol: message.symbol, tf: message.tf, bars: rows, ...identity })
        return
      }
      if (message.type === 'ping') send(socket, { type: 'pong', server_time_ms: Date.now() })
      if (message.type === 'command') {
        send(socket, {
          type: 'command_result', command_id: message.command_id, state: 'completed', ok: true, retcode: 10009,
          order: '456', deal: '789', price: 2412.7, volume: message.volume || 0, partial: false, error: '',
          server_time_ms: Date.now(), ...identity,
        })
      }
      if (message.type === 'disconnect') { socket.end() }
    })
  })

  const listen = (server, port) => new Promise((resolve) => server.listen(port, '127.0.0.1', resolve))
  const close = (server) => new Promise((resolve) => server.close(resolve))
  return {
    httpPort, wsPort,
    start: async () => { await listen(http, httpPort); await listen(ws, wsPort) },
    close: async () => {
      for (const socket of sockets) { try { socket.destroy() } catch {} }
      sockets.clear()
      await close(ws)
      await close(http)
    },
  }
}

function send(socket, value) {
  const payload = Buffer.from(JSON.stringify(value))
  let header
  if (payload.length < 126) {
    header = Buffer.from([0x81, payload.length])
  } else if (payload.length < 65536) {
    header = Buffer.alloc(4)
    header[0] = 0x81; header[1] = 126; header.writeUInt16BE(payload.length, 2)
  } else {
    header = Buffer.alloc(10)
    header[0] = 0x81; header[1] = 127; header.writeBigUInt64BE(BigInt(payload.length), 2)
  }
  try { socket.write(Buffer.concat([header, payload])) } catch {}
}

function readFrames(socket, onText) {
  let buffer = Buffer.alloc(0)
  socket.on('data', (chunk) => {
    buffer = buffer.length ? Buffer.concat([buffer, chunk]) : chunk
    while (buffer.length >= 2) {
      const b0 = buffer[0]
      const b1 = buffer[1]
      const opcode = b0 & 0x0f
      const masked = (b1 & 0x80) !== 0
      let length = b1 & 0x7f
      let offset = 2
      if (length === 126) {
        if (buffer.length < 4) return
        length = buffer.readUInt16BE(2)
        offset = 4
      } else if (length === 127) {
        if (buffer.length < 10) return
        length = Number(buffer.readBigUInt64BE(2))
        offset = 10
      }
      let mask = null
      if (masked) {
        if (buffer.length < offset + 4) return
        mask = buffer.subarray(offset, offset + 4)
        offset += 4
      }
      if (buffer.length < offset + length) return
      let payload = buffer.subarray(offset, offset + length)
      buffer = buffer.subarray(offset + length)
      if (mask) {
        const copy = Buffer.from(payload)
        for (let i = 0; i < copy.length; i += 1) copy[i] ^= mask[i % 4]
        payload = copy
      }
      if (opcode === 0x8) { socket.end(); return }
      if (opcode === 0x9) continue
      if (opcode === 0x1) onText(payload.toString('utf8'))
    }
  })
  socket.on('error', () => {})
}
