/**
 * 路由冒烟：用假原生 MT5 网关 + 真实 Store/Identity，验证同源接口、身份与下单路径。
 */
import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { startFakeGateway } from './fake-gateway.js'
import { TerminalClient } from '../host/terminal.js'
import { NativeGateway } from '../host/native.js'
import { Store } from '../host/store.js'
import { Identity } from '../host/identity.js'
import { registerRoutes } from '../host/routes.js'

const origin = 'http://127.0.0.1:56162'
const httpPort = 18893
const wsPort = 18894
const apiPort = 18895
const dir = mkdtempSync(path.join(tmpdir(), 'dshtrade-routes-'))
const fake = startFakeGateway({ httpPort, wsPort, origin })
await fake.start()

const store = new Store(path.join(dir, 'routes.db'))
const identity = new Identity(store)
const terminal = new TerminalClient({ url: `ws://127.0.0.1:${wsPort}/ws`, origin, symbol: 'XAUUSD', tf: '1m', store })
const native = new NativeGateway({ httpUrl: `http://127.0.0.1:${httpPort}`, wsUrl: `ws://127.0.0.1:${wsPort}/ws`, origin, autoStart: false })
terminal.start()
await waitFor(() => terminal.snapshot().phase === 'pairing')

let handler = null
const ctx = {
  webServer: {
    getOrigin: () => origin,
    register(route) { handler = route.handler; return () => {} },
  },
  effect(fn) { const dispose = fn(); return dispose },
}
registerRoutes(ctx, { store, terminal, native, identity, log: () => {} })
assert.ok(handler, '注册了同源路由')

const server = createServer((req, res) => handler(req, res))
await new Promise((resolve) => server.listen(apiPort, '127.0.0.1', resolve))

const servers = await request('GET', '/dshtrade/api/servers')
assert.equal(servers.ok, true)
assert.equal(servers.servers.length, 1)

const login = await request('POST', '/dshtrade/api/login', { serverId: servers.servers[0].id, login: '5001', password: 'secret' })
assert.equal(login.ok, true)
assert.equal(login.token, undefined, '浏览器响应不含登录令牌')
await waitFor(() => terminal.snapshot().phase === 'connected')
await waitFor(() => terminal.snapshot().account)

const state = await request('GET', '/dshtrade/api/state')
assert.equal(state.ok, true)
assert.ok(state.identity.friend_code.startsWith('TP-'), '返回好友码')
assert.equal(state.counts.commands, 0)
assert.equal(state.terminal.phase, 'connected')
assert.equal(state.native.running, false)

const order = await request('POST', '/dshtrade/api/command', { action: 'market', side: 'buy', volume: 0.01, sl: 0, tp: 0 })
assert.equal(order.ok, true)
assert.equal(order.result.state, 'completed')
assert.equal(order.result.order, '456')

const after = await request('GET', '/dshtrade/api/state')
assert.equal(after.counts.commands, 1)

const saved = await request('POST', '/dshtrade/api/notes', { ticket: '700001', body: '等回调确认再入场', tags: ['入场时机'] })
assert.equal(saved.ok, true)
const notes = await request('GET', '/dshtrade/api/notes')
assert.ok(notes.notes.some((note) => note.body === '等回调确认再入场'))
assert.equal(notes.notes[0].ticket, '700001')

const badOrigin = await request('POST', '/dshtrade/api/command', { action: 'market', side: 'buy', volume: 0.01 }, 'http://evil.invalid')
assert.equal(badOrigin.status, 403)

const badVolume = await request('POST', '/dshtrade/api/command', { action: 'market', side: 'buy', volume: -1 })
assert.equal(badVolume.status, 400)

const disconnect = await request('POST', '/dshtrade/api/disconnect', {})
assert.equal(disconnect.ok, true)

server.close()
terminal.stop()
store.close()
await fake.close()
rmSync(dir, { recursive: true, force: true })
console.log('routes ok: state/登录/身份/下单/笔记/来源校验/参数校验/断开')

async function request(method, pathname, body, requestOrigin = origin) {
  const headers = { 'Content-Type': 'application/json' }
  if (requestOrigin) headers.Origin = requestOrigin
  const response = await fetch(`http://127.0.0.1:${apiPort}${pathname}`, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  const value = await response.json().catch(() => ({}))
  return { status: response.status, ...value }
}

async function waitFor(check, timeout = 4000) {
  const started = Date.now()
  while (Date.now() - started < timeout) {
    if (check()) return
    await new Promise((resolve) => setTimeout(resolve, 40))
  }
  throw new Error('超时：' + terminal.snapshot().phase + ' ' + terminal.snapshot().error)
}
