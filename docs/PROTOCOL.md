# dshTrade 本机协议

本文档记录插件自己新增的契约。本机券商通道使用原生 MT5 网关的 `tongpin-local.v1`（实现见 `native_mt5/`，协议以 `native_mt5` 与同频前端 `web/chart-src/src/localTerminal.ts` 为准），这里只写插件包装层。

## 1. 同源 HTTP

浏览器只访问 DSH 自身地址下的 `/dshtrade/api/*`，不跨域、不带 Cookie。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/dshtrade/api/state` | 本机终端相位、身份、账户、持仓、挂单、tick、原生网关状态、本地库计数；不含 K 线正文 |
| GET | `/dshtrade/api/health` | 存活、相位与网关状态 |
| GET | `/dshtrade/api/servers` | 转发原生网关 `/api/servers`（券商服务器列表） |
| GET | `/dshtrade/api/trades?from&to&symbol&limit` | 本地成交，按平仓时间倒序 |
| GET | `/dshtrade/api/bars?symbol&tf&from&to&limit` | 本地已收盘 K 线 |
| GET | `/dshtrade/api/notes?limit` | 本地笔记 |
| GET | `/dshtrade/api/commands?limit` | 本机指令记录 |
| GET | `/dshtrade/api/history` | 当前历史同步进度（原生网关暂不支持成交历史，返回空闲/错误态） |
| POST | `/dshtrade/api/history` | `{from?,to?,limit?}`；原生网关当前返回 `HISTORY_UNAVAILABLE`，界面会禁用该按钮 |
| POST | `/dshtrade/api/login` | `{serverId,login,password}`，Host 调用 18910 `/api/connect`，成功后用返回令牌完成 18765 配对 |
| POST | `/dshtrade/api/disconnect` | 断开本机券商连接并撤销 18765 授权 |
| POST | `/dshtrade/api/bars` | `{tf,limit}`，向原生网关请求历史 K 线 |
| POST | `/dshtrade/api/notes` | `{id?,ticket,body,tags}`，写入本地笔记 |
| POST | `/dshtrade/api/command` | 市价/平仓/撤单/改单，见第 3 节 |

写接口校验 `Origin` 与 `Sec-Fetch-Site`；`Origin` 必须等于 `ctx.webServer.getOrigin()`。

登录接口的响应不包含登录令牌、密码或配对码；令牌只存在 Host 内存。

### state 形状

```json
{
  "ok": true,
  "terminal": {
    "phase": "connected",
    "error": "",
    "identity": {"account_id":"5001","server":"Broker-Demo","epoch":"...","demo":true,"read_only":true,"trade_enabled":false,"capabilities":[]},
    "account": {"balance":0,"equity":0,"margin":0,"free_margin":0,"profit":0,"currency":"USD"},
    "positions": [], "orders": [], "tick": null, "bars": {"1m": 500},
    "updated": 0
  },
  "native": {"httpUrl":"http://127.0.0.1:18910","wsUrl":"ws://127.0.0.1:18765/ws","running":true,"autoStart":true,"enableTrading":true,"error":""},
  "counts": {"trades":0,"bars":0,"notes":0,"messages":0},
  "identity": {"friend_code":"TP-XXXX-XXXX-XXXX-XXXX","fingerprint":"...","public_key":"..."}
}
```

## 2. 原生 MT5 网关连接

- 18910 HTTP API：`/api/health`、`/api/servers`、`/api/connect`、`/api/state`、`/api/disconnect`。
- 18765 WebSocket：`ws://127.0.0.1:18765/ws`，子协议 `tongpin-local.v1`。
- 握手必须带 `Origin`，值取插件配置 `nativeOrigin`（缺省为 DSH 页面地址）；自动启动网关时会把该来源传给 `--allowed-origin`。
- 流程：`POST /dshtrade/api/login` → 18910 `/api/connect` 返回登录会话令牌 → Host 用该令牌向 18765 发送 `{"type":"pair","token":"..."}` → 网关返回 `paired` 并推送 `snapshot`。不需要 8 位配对码。
- 网关默认只读；插件显式传 `--enable-trading`（`enableTrading`，默认开启）后才声明交易能力，仍由网关按账户模式、journal 健康度最终校验。
- 登录令牌与配对令牌只存在 Host 内存，不落库、不进日志。

## 3. 交易命令

`POST /dshtrade/api/command` 只放行协议允许的字段：

| action | 字段 |
|---|---|
| `market` | `side=buy/sell`、`volume>0`、可选 `sl`、`tp`、`deviation`、`symbol` |
| `close` | `position_ticket`、`volume`（0 = 全平） |
| `cancel` | `order_ticket` |
| `modify` | `ticket`、`sl`、`tp` |

Host 在发送前检查：原生终端已连接、`trade_enabled`、`capabilities` 包含该动作。网关仍会做它自己的最终校验。

- 每次确认生成一个 `command_id`，**只发送一次**；超时或断线返回 `state:"uncertain"`，不自动重发。
- 结果写入本地 `commands` 表，返回给界面。
- `expires_at_ms` 为当前时间 +10 秒，网关拒绝过期指令。

## 4. 中继与 IM

中继是独立项目（`relay/server.js`），只转发密文。

### 4.1 登记

本机首次使用中继时登记两把公钥：

```json
POST /v1/register
{"code":"TP-XXXX-XXXX-XXXX-XXXX","ed25519":"<SPKI DER base64>","x25519":"<SPKI DER base64>","sig":"<base64url>"}
```

`sig` 是 `dshtrade-register-v1\n<code>\n<ed25519>\n<x25519>` 的 Ed25519 签名；中继验签后返回一次性 Bearer 令牌。`GET /v1/keys?code=...` 供发件人取公钥。

### 4.2 信封

```json
{
  "v": 1, "id": "<uuid>", "from": "TP-...", "to": "TP-...",
  "sent": 0, "ttl": 604800, "nonce": "<base64>", "box": "<base64>", "sig": "<base64url>"
}
```

- `box` = AES-256-GCM(X25519 共享密钥, JSON 正文)，正文形如 `{"kind":"text|card","text":"...","card":{...},"at":0}`。
- `sig` 是 `v\nid\nfrom\nto\nsent\nttl\nnonce\nbox` 的签名，中继入库前验证。
- `POST /v1/send` 需 Bearer；`POST /v1/inbox` 取件；`POST /v1/ack` 删除。TTL 到期自动清理。
- 中继不保存正文，也不保存公钥之外的任何个人资料。

### 4.3 复盘卡片

`kind:"card"` 的 `card` 由发件人本地生成，至少包含 `symbol`、`tf`、`note` 与当时窗口的 K 线摘要。收件人用本地画布渲染，不需要访问发件人的券商数据。卡片仍受同一信封加密与 TTL 约束。
