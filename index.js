/**
 * 同频（dshTrade）Host 插件。
 *
 * 本机优先：原生 MT5 网关（18910 登录 + 18765 WebSocket）直连券商，
 * 数据只留在本地 SQLite。没有云端账号，也没有上传。
 * 旧站 Tongpin 不在这个进程里，也不被引用。
 */
import path from 'node:path'
import { Store } from './host/store.js'
import { TerminalClient } from './host/terminal.js'
import { NativeGateway } from './host/native.js'
import { Identity } from './host/identity.js'
import { Im } from './host/im.js'
import { registerRoutes } from './host/routes.js'

export const inject = ['webServer']

export function apply(ctx, config = {}) {
  const log = (...args) => console.log('[dshtrade]', ...args)
  const home = process.env.DSH_PROFILE_DIR || process.env.DSH_HOME || process.cwd()
  const dataDir = String(config.dataDir || path.join(home, 'dshtrade'))
  const origin = String(config.nativeOrigin || config.eaOrigin || '').trim() || pageOrigin(ctx)
  const wsUrl = String(config.wsUrl || config.eaUrl || 'ws://127.0.0.1:18765/ws')
  const httpUrl = String(config.nativeHttpUrl || 'http://127.0.0.1:18910')
  const store = new Store(path.join(dataDir, 'dshtrade.db'))
  const identity = new Identity(store)
  const im = new Im({ identity, store, relayUrl: String(config.relayUrl || ''), log })
  const native = new NativeGateway({
    httpUrl,
    wsUrl,
    origin,
    python: String(config.nativePython || ''),
    autoStart: config.nativeAutoStart !== false,
    enableTrading: config.enableTrading !== false,
    dataDir,
    log,
  })
  const terminal = new TerminalClient({
    url: wsUrl,
    origin,
    symbol: String(config.symbol || 'XAUUSD'),
    tf: String(config.tf || '1m'),
    store,
    log,
  })

  ctx.effect(() => {
    let disposed = false
    native.start().catch((error) => log('native start failed', String(error?.message || error))).finally(() => {
      if (!disposed) terminal.start()
    })
    im.start()
    return () => {
      disposed = true
      terminal.stop()
      void native.stop()
      im.stop()
      store.close()
    }
  })

  registerRoutes(ctx, { store, terminal, native, identity, im, log })
  log('ready', { dataDir, friendCode: identity.friendCode, relay: Boolean(config.relayUrl), nativeHttp: httpUrl, ws: wsUrl })
}

function pageOrigin(ctx) {
  try { return ctx.webServer.getOrigin() } catch { return '' }
}
