/**
 * 原生 MT5 网关（native_gateway.py）的进程与 HTTP 客户端。
 *
 * 网关同时提供 18910 登录/会话 API 和 18765 tongpin-local.v1 WebSocket。
 * 本模块负责：
 *  - 插件启动时检查网关是否已运行，没有则自动拉起（可配置关闭）；
 *  - 代理 /api/servers、/api/connect、/api/disconnect；
 *  - 把登录会话令牌只保留在 Host 内存里，绝不返回给浏览器或写进日志。
 */
import { spawn } from 'node:child_process'
import { existsSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')

export class NativeGateway {
  constructor({
    httpUrl = 'http://127.0.0.1:18910',
    wsUrl = 'ws://127.0.0.1:18765/ws',
    origin = '',
    python = '',
    autoStart = true,
    enableTrading = false,
    dataDir = '',
    log = () => {},
  }) {
    this.httpUrl = String(httpUrl).replace(/\/+$/, '')
    this.wsUrl = String(wsUrl)
    this.origin = String(origin || '').trim()
    this.python = String(python || '').trim() || (process.platform === 'win32' ? 'python' : 'python3')
    this.autoStart = autoStart !== false
    this.enableTrading = enableTrading === true
    this.dataDir = String(dataDir || '')
    this.log = log
    this.started = false
    this.running = false
    this.error = ''
    this.token = ''
    this.child = null
    this.stopping = false
    this.stderrTail = []
    this.starting = null
  }

  view() {
    return {
      httpUrl: this.httpUrl,
      wsUrl: this.wsUrl,
      running: this.running,
      autoStart: this.autoStart,
      enableTrading: this.enableTrading,
      error: this.error,
    }
  }

  async request(pathname, { method = 'GET', body, token, timeoutMs = 10000 } = {}) {
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), timeoutMs)
    try {
      const headers = { Accept: 'application/json' }
      if (body !== undefined) headers['Content-Type'] = 'application/json'
      if (token) headers.Authorization = 'Bearer ' + token
      const response = await fetch(this.httpUrl + pathname, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: controller.signal,
      })
      let data = {}
      try { data = await response.json() } catch {}
      if (!response.ok || data.ok === false) {
        throw Object.assign(new Error(String(data.error || '本机原生 MT5 网关请求失败（' + response.status + '）')), { status: response.status })
      }
      return data
    } catch (error) {
      if (error && error.name === 'AbortError') throw new Error('本机原生 MT5 网关请求超时')
      throw error
    } finally {
      clearTimeout(timer)
    }
  }

  async health() {
    try {
      const data = await this.request('/api/health', { timeoutMs: 1500 })
      return data && data.ok === true
    } catch {
      return false
    }
  }

  async start() {
    if (this.started) return this.starting
    this.started = true
    this.stopping = false
    this.starting = this.boot()
    return this.starting
  }

  async boot() {
    if (await this.health()) {
      this.running = true
      this.error = ''
      return
    }
    if (!this.autoStart) {
      this.running = false
      this.error = '原生 MT5 网关未运行；请手动启动 native_gateway.py 或打开自动启动。'
      return
    }
    await this.spawnGateway()
  }

  async spawnGateway() {
    const script = path.join(ROOT, 'native_mt5', 'native_gateway.py')
    if (!existsSync(script)) {
      this.running = false
      this.error = '缺少 native_mt5/native_gateway.py，无法启动原生 MT5 网关。'
      return
    }
    const loginPort = Number(new URL(this.httpUrl).port || 80)
    const wsPort = Number(new URL(this.wsUrl).port || 80)
    const args = [
      script,
      '--login-port', String(loginPort),
      '--ws-port', String(wsPort),
    ]
    if (this.origin) args.push('--allowed-origin', this.origin)
    if (this.enableTrading) args.push('--enable-trading')
    if (this.dataDir) args.push('--state-dir', path.join(this.dataDir, 'native_mt5'))
    this.stderrTail = []
    let child
    try {
      child = spawn(this.python, args, {
        cwd: path.join(ROOT, 'native_mt5'),
        env: { ...process.env, PYTHONUNBUFFERED: '1' },
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
      })
    } catch (error) {
      this.running = false
      this.error = '无法启动原生 MT5 网关：' + String(error?.message || error)
      return
    }
    this.child = child
    const collect = (chunk) => {
      const text = String(chunk || '')
      for (const line of text.split(/\r?\n/)) {
        const trimmed = line.trim()
        if (!trimmed) continue
        this.stderrTail.push(trimmed.slice(0, 300))
        if (this.stderrTail.length > 8) this.stderrTail.shift()
        this.log('native', trimmed.slice(0, 300))
      }
    }
    child.stdout?.on('data', collect)
    child.stderr?.on('data', collect)
    child.on('error', (error) => {
      this.running = false
      this.error = '无法启动原生 MT5 网关：' + String(error?.message || error).slice(0, 200)
      this.log('native spawn error', this.error)
    })
    child.on('exit', (code, signal) => {
      if (this.child === child) this.child = null
      this.running = false
      if (!this.stopping) {
        const tail = this.stderrTail.filter(Boolean).slice(-3).join('；')
        this.error = '原生 MT5 网关已退出（' + (signal || code) + '）' + (tail ? '：' + tail : '')
        this.log('native exited', code, signal)
      }
    })
    const deadline = Date.now() + 15000
    while (Date.now() < deadline) {
      if (this.stopping) return
      if (await this.health()) {
        this.running = true
        this.error = ''
        return
      }
      if (child.exitCode !== null || child.killed) break
      await new Promise((resolve) => setTimeout(resolve, 200))
    }
    if (!this.running) {
      const tail = this.stderrTail.filter(Boolean).slice(-3).join('；')
      this.error = this.error || ('原生 MT5 网关启动超时' + (tail ? '：' + tail : ''))
    }
  }

  async servers() {
    const data = await this.request('/api/servers')
    return Array.isArray(data.servers) ? data.servers : []
  }

  async connect({ serverId, login, password }) {
    const id = String(serverId || '').trim()
    const account = String(login || '').trim()
    if (!id) throw new Error('请选择券商服务器')
    if (!/^\d{2,20}$/.test(account)) throw new Error('请输入 MT5 数字登录号')
    if (typeof password !== 'string' || !password) throw new Error('请输入券商密码')
    const data = await this.request('/api/connect', {
      method: 'POST',
      body: { serverId: id, login: account, password },
      timeoutMs: 60000,
    })
    if (typeof data.token !== 'string' || !data.token) throw new Error('本机原生 MT5 网关没有返回登录会话')
    this.token = data.token
    return data
  }

  /** 用当前登录会话取一次 18910 /api/state，供排错与刷新后恢复。 */
  async session() {
    if (!this.token) return null
    const data = await this.request('/api/state', { token: this.token })
    return data.session || null
  }

  async disconnect() {
    const token = this.token
    this.token = ''
    if (!token) return
    try {
      await this.request('/api/disconnect', { method: 'POST', body: {}, token, timeoutMs: 5000 })
    } catch (error) {
      this.log('native disconnect failed', String(error?.message || error))
    }
  }

  async stop() {
    this.stopping = true
    this.started = false
    this.starting = null
    this.running = false
    await this.disconnect()
    const child = this.child
    this.child = null
    if (child) {
      try { child.kill() } catch {}
    }
  }
}
