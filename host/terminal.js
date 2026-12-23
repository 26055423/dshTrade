/**
 * 本机原生 MT5 网关 WebSocket 客户端。
 *
 * 连接本机网关的回环 WebSocket（ws://127.0.0.1:18765/ws，子协议 tongpin-local.v1），
 * 自己实现 RFC6455 握手与帧，因为浏览器之外的原生 WebSocket 不能设置 Origin，
 * 而原生网关要求 Origin 精确匹配。所有数据只在本机进程里流转。
 */
import { createHash, randomBytes, randomUUID } from 'node:crypto'
import { connect as netConnect } from 'node:net'

const PROTOCOL = 'tongpin-local.v1'
const TRADE_TFS = new Set(['1m', '5m', '15m', '30m', '1h', '4h', '1d'])
const TOKEN_RE = /^[A-Za-z0-9_-]{32,128}$/

export class TerminalClient {
  constructor({ url, origin, symbol = 'XAUUSD', tf = '1m', store = null, log = () => {} }) {
    this.url = new URL(url)
    this.origin = origin
    this.symbol = symbol
    this.tf = TRADE_TFS.has(tf) ? tf : '1m'
    this.store = store
    this.log = log
    this.loginToken = ''
    this.state = {
      phase: 'disconnected',
      error: '',
      identity: null,
      account: null,
      positions: [],
      orders: [],
      tick: null,
      forming: {},
      bars: {},
      serverTimeMs: 0,
      updated: 0,
      revision: 0,
      history: { active: false, from: 0, to: 0, pages: 0, deals: 0, trades: 0, through: 0, hasMore: false, error: '' },
    }
    this.listeners = new Set()
    this.socket = null
    this.buffer = Buffer.alloc(0)
    this.fragments = []
    this.socketOpen = false
    this.stopping = false
    this.token = ''
    this.lastMessage = 0
    this.timer = null
    this.retry = null
    this.historyJob = null
    this.historyTimer = null
    this.pending = new Map()
  }

  subscribe(fn) {
    this.listeners.add(fn)
    return () => this.listeners.delete(fn)
  }

  snapshot() {
    return this.state
  }

  patch(patch) {
    this.state = { ...this.state, ...patch, updated: Date.now(), revision: this.state.revision + 1 }
    for (const fn of this.listeners) {
      try { fn(this.state) } catch (error) { this.log('listener failed', error) }
    }
  }

  start() {
    this.stopping = false
    this.connect()
  }

  stop() {
    this.stopping = true
    clearTimeout(this.retry)
    this.retry = null
    this.loginToken = ''
    this.destroy()
    this.patch({ phase: 'disconnected' })
  }

  /** 主动断开本机券商会话：撤销 WS 授权并关闭连接，随后重连等待重新登录。 */
  disconnectFromBroker() {
    this.loginToken = ''
    try {
      if (this.socketOpen && this.state.phase === 'connected') this.send({ type: 'disconnect' })
    } catch {}
    this.destroy()
    this.token = ''
    this.patch({ phase: 'disconnected', error: '', identity: null, account: null, positions: [], orders: [], tick: null })
    if (!this.stopping) {
      clearTimeout(this.retry)
      this.retry = setTimeout(() => this.connect(), 300)
    }
  }

  connect() {
    if (this.stopping) return
    if (this.timer) { clearInterval(this.timer); this.timer = null }
    this.destroy()
    this.patch({ phase: 'connecting', error: '' })
    const key = randomBytes(16).toString('base64')
    this.handshakeKey = key
    const socket = netConnect({ host: this.url.hostname, port: Number(this.url.port || 80) })
    this.socket = socket
    this.buffer = Buffer.alloc(0)
    this.socketOpen = false
    socket.setNoDelay(true)
    socket.on('connect', () => {
      const lines = [
        `GET ${this.url.pathname || '/ws'} HTTP/1.1`,
        `Host: ${this.url.host}`,
        'Upgrade: websocket',
        'Connection: Upgrade',
        `Sec-WebSocket-Key: ${key}`,
        'Sec-WebSocket-Version: 13',
        `Sec-WebSocket-Protocol: ${PROTOCOL}`,
        `Origin: ${this.origin}`,
        '',
        '',
      ]
      socket.write(lines.join('\r\n'))
    })
    socket.on('data', (chunk) => this.receive(chunk))
    socket.on('error', (error) => {
      if (this.socket !== socket) return
      this.fail('未能连接本机原生 MT5 网关：' + (error.code || error.message))
    })
    socket.on('close', () => {
      if (this.socket !== socket) return
      this.destroy()
      if (this.stopping) return
      const wasConnected = this.state.phase === 'connected'
      this.patch({
        phase: 'disconnected',
        // 没进入 connected 就被关掉，最常见的原因是网关只保留一条连接，别的页面已经占着。
        error: wasConnected
          ? '本机原生 MT5 连接已断开，交易已停用；重新连接后请核对未完成指令。'
          : (this.state.error || '本机原生 MT5 网关在握手后立即关闭了连接：它同一时刻只接受一条连接，请先断开已连着的页面（如旧站的 sync-trade.top 交易台），再重试。'),
        identity: null, account: null, positions: [], orders: [],
      })
      this.token = ''
      this.retry = setTimeout(() => this.connect(), 8000)
    })
  }

  fail(message) {
    if (this.stopping) return
    this.destroy()
    this.patch({ phase: 'error', error: message })
    if (!this.stopping) this.retry = setTimeout(() => this.connect(), 8000)
  }

  destroy() {
    clearInterval(this.timer)
    this.timer = null
    clearTimeout(this.historyTimer)
    this.historyTimer = null
    if (this.historyJob) {
      this.historyJob = null
      this.patch({ history: { ...this.state.history, active: false, hasMore: false, error: '连接已结束，历史同步中断；重新连接后可再点同步。' } })
    }
    this.failPending('连接已结束，指令结果未知；不会自动重发。')
    const socket = this.socket
    this.socket = null
    this.socketOpen = false
    if (socket) {
      try { socket.destroy() } catch {}
    }
  }

  receive(chunk) {
    this.buffer = this.buffer.length ? Buffer.concat([this.buffer, chunk]) : chunk
    if (!this.socketOpen) {
      const end = this.buffer.indexOf('\r\n\r\n')
      if (end < 0) return
      const head = this.buffer.subarray(0, end).toString('utf8')
      this.buffer = this.buffer.subarray(end + 4)
      const status = head.split('\r\n', 1)[0] || ''
      if (!/^HTTP\/1\.1 101/.test(status)) {
        this.fail('原生 MT5 网关拒绝了本机连接（请确认 --allowed-origin 包含当前 DSH 地址）：' + status)
        return
      }
      this.socketOpen = true
      this.lastMessage = Date.now()
      this.timer = setInterval(() => this.heartbeat(), 3000)
    }
    this.parseFrames()
  }

  heartbeat() {
    if (!this.socketOpen) return
    if (Date.now() - this.lastMessage > 15000) {
      this.fail('原生 MT5 网关长时间无响应，已停止连接；请重新连接并核对指令结果。')
      return
    }
    if (this.state.phase === 'pairing' || this.state.phase === 'confirming') return
    // 原生网关的 ping 也要求携带 auth 字段；不认证会被判 AUTH_REQUIRED 并断开。
    try { this.send({ type: 'ping' }) } catch {}
  }

  parseFrames() {
    while (this.buffer.length >= 2) {
      const b0 = this.buffer[0]
      const b1 = this.buffer[1]
      const fin = (b0 & 0x80) !== 0
      const opcode = b0 & 0x0f
      const masked = (b1 & 0x80) !== 0
      let length = b1 & 0x7f
      let offset = 2
      if (length === 126) {
        if (this.buffer.length < 4) return
        length = this.buffer.readUInt16BE(2)
        offset = 4
      } else if (length === 127) {
        if (this.buffer.length < 10) return
        const big = this.buffer.readBigUInt64BE(2)
        if (big > 32n * 1024n * 1024n) { this.fail('原生 MT5 网关返回的数据过大'); return }
        length = Number(big)
        offset = 10
      }
      let maskKey = null
      if (masked) {
        if (this.buffer.length < offset + 4) return
        maskKey = this.buffer.subarray(offset, offset + 4)
        offset += 4
      }
      if (this.buffer.length < offset + length) return
      let payload = this.buffer.subarray(offset, offset + length)
      this.buffer = this.buffer.subarray(offset + length)
      if (maskKey) {
        const copy = Buffer.from(payload)
        for (let i = 0; i < copy.length; i += 1) copy[i] ^= maskKey[i % 4]
        payload = copy
      }
      this.onFrame(fin, opcode, payload)
    }
  }

  onFrame(fin, opcode, payload) {
    if (opcode === 0x8) {
      this.destroy()
      return
    }
    if (opcode === 0x9) {
      this.frame(0xa, payload)
      return
    }
    if (opcode === 0xa) return
    if (opcode === 0x1) {
      this.fragments = [payload]
      this.fragOpcode = 1
    } else if (opcode === 0x0) {
      this.fragments.push(payload)
    } else {
      return
    }
    if (!fin) return
    const text = Buffer.concat(this.fragments).toString('utf8')
    this.fragments = []
    if (text.length > 1024 * 1024) return
    this.lastMessage = Date.now()
    let message
    try { message = JSON.parse(text) } catch { this.patch({ error: '原生 MT5 网关返回了无法识别的数据。' }); return }
    this.onMessage(message)
  }

  onMessage(message) {
    const type = message && message.type
    if (type === 'hello') {
      if (this.loginToken) {
        try {
          this.send({ type: 'pair', token: this.loginToken }, false)
          this.patch({ phase: 'confirming', error: '' })
        } catch (error) {
          this.patch({ phase: 'pairing', error: '' })
        }
      } else {
        this.patch({ phase: 'pairing', error: '' })
      }
      return
    }
    if (type === 'pair_pending') {
      this.patch({ phase: 'confirming', error: '' })
      return
    }
    if (type === 'paired') {
      this.token = String(message.token || '')
      const identity = identityOf(message)
      this.patch({ phase: 'connected', error: '', identity })
      this.send({ type: 'snapshot' })
      this.requestBars(this.tf)
      return
    }
    if (type === 'snapshot' || type === 'trade') {
      const identity = identityOf(message)
      const patch = { serverTimeMs: Number(message.server_time_ms || 0) }
      if (identity) patch.identity = identity
      if (message.account) patch.account = message.account
      if (Array.isArray(message.positions)) patch.positions = message.positions
      if (Array.isArray(message.orders)) patch.orders = message.orders
      if (message.tick) patch.tick = message.tick
      this.patch(patch)
      return
    }
    if (type === 'tick' && message.tick) {
      this.patch({ tick: message.tick })
      return
    }
    if (type === 'bar' && message.tf) {
      const forming = { ...this.state.forming, [message.tf]: message }
      this.patch({ forming })
      return
    }
    if (type === 'bars' && Array.isArray(message.bars)) {
      const tf = String(message.tf || '')
      if (!TRADE_TFS.has(tf)) return
      const rows = message.bars
      const bars = { ...this.state.bars, [tf]: rows }
      this.patch({ bars })
      try { this.store?.putBars(String(message.symbol || this.symbol), tf, rows) } catch (error) { this.log('store bars failed', error) }
      return
    }
    if (type === 'history') {
      this.onHistory(message)
      return
    }
    if (type === 'command_result') {
      const id = String(message.command_id || '')
      const entry = this.pending.get(id)
      if (entry) {
        clearTimeout(entry.timer)
        this.pending.delete(id)
        try { this.store?.logCommand({ id, action: entry.action, payload: entry.payload, state: String(message.state || '') }) } catch {}
        entry.resolve(message)
      }
      return
    }
    if (type === 'error') {
      const code = String(message.code || '')
      // 券商历史导出与 K 线共用一个作业槽；忙的时候等一会儿重发同一页，不丢进度。
      if (code === 'HISTORY_BUSY' && this.historyJob) {
        this.scheduleHistoryPage(400)
        return
      }
      if (this.historyJob && /HISTORY_/.test(code)) {
        this.finishHistory(String(message.error || code))
        return
      }
      this.patch({ error: String(message.error || message.code || '原生 MT5 网关返回错误') })
    }
  }

  /**
   * 向 EA 要一段券商历史。分页是 EA 驱动的：每页回 has_more / next_cursor，
   * 这里一路取到没有下一页为止，原始 deal 落库后再重建「已平仓交易」。
   */
  requestHistory({ from, to, limit = 100 } = {}) {
    if (!this.socketOpen || !this.state.identity) throw new Error('本机原生 MT5 未连接，无法同步历史')
    if (this.historyJob) throw new Error('历史同步已在进行中')
    const nowSec = Math.floor((Number(this.state.serverTimeMs) || Date.now()) / 1000)
    const fromSec = Math.trunc(Number(from) || nowSec - 90 * 86400)
    const toSec = Math.trunc(Number(to) || nowSec + 86400)
    if (!(fromSec >= 1) || toSec < fromSec) throw new Error('历史区间不正确')
    this.historyJob = { from: fromSec, to: toSec, cursor: '', limit: Math.max(1, Math.min(100, Math.trunc(limit) || 100)), pages: 0, deals: 0, trades: 0, requestId: '' }
    this.patch({ history: { ...this.state.history, active: true, from: fromSec, to: toSec, pages: 0, deals: 0, trades: 0, through: 0, hasMore: true, error: '' } })
    this.sendHistoryPage()
    return { from: fromSec, to: toSec }
  }

  sendHistoryPage() {
    const job = this.historyJob
    if (!job || this.stopping) return
    if (job.pages >= 500) { this.finishHistory('历史页数过多，已停止；再次同步会从最后一页继续。'); return }
    job.requestId = 'h' + randomBytes(6).toString('hex')
    this.send({ type: 'history', request_id: job.requestId, from: job.from, to: job.to, cursor: job.cursor, limit: job.limit })
  }

  scheduleHistoryPage(delay) {
    clearTimeout(this.historyTimer)
    this.historyTimer = setTimeout(() => {
      this.historyTimer = null
      this.sendHistoryPage()
    }, delay)
  }

  onHistory(message) {
    const job = this.historyJob
    if (!job || String(message.request_id || '') !== job.requestId) return
    const deals = Array.isArray(message.deals) ? message.deals : []
    let stored = 0
    try { stored = this.store ? this.store.putDeals(deals) : 0 } catch (error) { this.log('store deals failed', error) }
    let trades = 0
    try { trades = this.store ? this.store.rebuildTrades(String(this.state.identity && this.state.identity.account_id || '')) : 0 } catch (error) { this.log('rebuild trades failed', error) }
    job.pages += 1
    job.deals += stored
    job.trades = trades
    job.cursor = String(message.next_cursor || '')
    const hasMore = message.has_more === true && Boolean(job.cursor)
    const errors = Array.isArray(message.errors) ? message.errors : []
    const error = errors.length ? String(errors[0] && (errors[0].error || errors[0].code) || errors[0]) : ''
    this.patch({
      history: {
        active: hasMore && !error, from: job.from, to: job.to, pages: job.pages, deals: job.deals,
        trades, through: Number(message.through_server || 0), hasMore: hasMore && !error, error,
      },
    })
    if (error) { this.finishHistory(error); return }
    if (hasMore) { this.scheduleHistoryPage(40); return }
    this.finishHistory('')
  }

  finishHistory(error) {
    clearTimeout(this.historyTimer)
    this.historyTimer = null
    const job = this.historyJob
    this.historyJob = null
    this.patch({
      history: {
        ...this.state.history,
        active: false,
        pages: job ? job.pages : this.state.history.pages,
        deals: job ? job.deals : this.state.history.deals,
        trades: job ? job.trades : this.state.history.trades,
        hasMore: false,
        error,
      },
    })
  }

  /** 用 18910 登录会话令牌自动配对；WS 尚未就绪时先记下，收到 hello 后自动发送。 */
  pairWithToken(token) {
    const value = String(token || '')
    if (!TOKEN_RE.test(value)) throw new Error('券商登录会话无效，请在交易台重新登录券商')
    if (this.state.phase === 'connected') return
    this.loginToken = value
    if (this.state.phase === 'pairing' || this.state.phase === 'confirming') {
      this.send({ type: 'pair', token: value }, false)
      this.patch({ phase: 'confirming', error: '' })
    }
  }

  requestBars(tf, limit = 500) {
    if (!TRADE_TFS.has(tf)) return
    this.send({ type: 'bars', symbol: this.symbol, tf, limit, request_id: randomBytes(8).toString('hex') })
  }

  /**
   * 发送交易命令。返回值永远是「结果」而不是异常：超时或断线一律是 uncertain。
   * 调用方不得自动重发；重试必须复用同一个 command_id（由用户再次确认）。
   */
  command(payload, timeoutMs = 8000) {
    if (!this.socketOpen || !this.state.identity || !this.token) {
      return Promise.resolve({ command_id: String(payload?.command_id || ''), action: payload?.action, state: 'rejected', ok: false, error: '请先登录券商并连接原生 MT5' })
    }
    const id = String(payload.command_id || randomUUID())
    const action = String(payload.action || '')
    const message = { type: 'command', command_id: id, action, expires_at_ms: Date.now() + 10000 }
    for (const key of ['symbol', 'side', 'volume', 'sl', 'tp', 'deviation', 'position_ticket', 'order_ticket', 'ticket']) {
      if (payload[key] !== undefined) message[key] = payload[key]
    }
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        this.pending.delete(id)
        try { this.store?.logCommand({ id, action, payload, state: 'uncertain' }) } catch {}
        resolve({ command_id: id, action, state: 'uncertain', ok: false, error: '原生 MT5 未在时限内返回结果，执行状态未知；不会自动重发。' })
      }, timeoutMs)
      this.pending.set(id, { resolve, timer, action, payload })
      try {
        this.send(message)
      } catch (error) {
        clearTimeout(timer)
        this.pending.delete(id)
        resolve({ command_id: id, action, state: 'uncertain', ok: false, error: String(error?.message || error) })
      }
    })
  }

  failPending(error) {
    for (const [id, entry] of this.pending) {
      clearTimeout(entry.timer)
      try { this.store?.logCommand({ id, action: entry.action, payload: entry.payload, state: 'uncertain' }) } catch {}
      entry.resolve({ command_id: id, action: entry.action, state: 'uncertain', ok: false, error })
    }
    this.pending.clear()
  }

  auth() {
    const id = this.state.identity
    if (!id || !this.token) throw new Error('请先登录券商并连接原生 MT5')
    return { token: this.token, account_id: id.account_id, server: id.server, epoch: id.epoch }
  }

  send(message, authenticate = true) {
    if (!this.socketOpen || !this.socket) throw new Error('本机原生 MT5 网关未连接')
    const body = authenticate ? { ...message, ...this.auth() } : message
    this.frame(0x1, Buffer.from(JSON.stringify(body)))
  }

  frame(opcode, payload) {
    if (!this.socket) return
    const length = payload.length
    let header
    if (length < 126) {
      header = Buffer.from([0x80 | opcode, 0x80 | length])
    } else if (length < 65536) {
      header = Buffer.alloc(4)
      header[0] = 0x80 | opcode
      header[1] = 0x80 | 126
      header.writeUInt16BE(length, 2)
    } else {
      header = Buffer.alloc(10)
      header[0] = 0x80 | opcode
      header[1] = 0x80 | 127
      header.writeBigUInt64BE(BigInt(length), 2)
    }
    const mask = randomBytes(4)
    const masked = Buffer.alloc(length)
    for (let i = 0; i < length; i += 1) masked[i] = payload[i] ^ mask[i % 4]
    this.socket.write(Buffer.concat([header, mask, masked]))
  }
}

function identityOf(message) {
  const accountId = message.account_id ?? message.account?.login
  if (accountId === undefined || accountId === null) return null
  return {
    instance_id: String(message.instance_id || ''),
    account_id: String(accountId),
    server: String(message.server || message.account?.server || ''),
    epoch: String(message.epoch || ''),
    symbol: String(message.symbol || ''),
    demo: message.demo === true,
    read_only: message.read_only !== false,
    trade_enabled: message.trade_enabled === true,
    capabilities: Array.isArray(message.capabilities) ? message.capabilities : [],
    features: Array.isArray(message.features) ? message.features : [],
  }
}

export function keyFingerprint(text) {
  return createHash('sha256').update(text).digest('hex').slice(0, 16)
}
