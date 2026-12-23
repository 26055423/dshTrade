# dshTrade

同频（Tongpin）的 DeepSeek Harness 插件：**本机优先**的本机交易台。数据默认只留在本机，不依赖云端站点。

- 直连**原生 MT5 网关**（`native_mt5/native_gateway.py`，18910 登录 API + 18765 `tongpin-local.v1` WebSocket），不走 MT5 终端、也不需要 EA / 配对码。
- 交易台内置券商登录表单（服务器、MT5 登录号、密码），登录后自动连接；密码只发往本机网关，不保存。
- 成交、已收盘 K 线、复盘笔记写入本机 SQLite；好友消息与复盘卡片走独立中继，端到端加密。
- 旧站 Tongpin 保持不动，本项目不引用它的代码或数据。

## 结构

```
index.js            Host 插件入口（Cordis）
host/terminal.js    18765 WebSocket 客户端（自带 RFC6455 握手/帧）
host/native.js      原生网关进程管理 + 18910 HTTP 登录客户端
host/store.js       本地 SQLite（node:sqlite）
host/identity.js    本机 Ed25519 + X25519 身份与好友码
host/crypto.js      端到端加密与信封签名
host/im.js          好友码添加、加密发送、中继收件
host/routes.js      同源 HTTP 路由（/dshtrade/api/*）
client.js           DSH 客户端插件：设置页、券商登录、交易台、消息
docs/PROTOCOL.md    同源路由、原生 MT5 连接与中继信封契约
docs/DETAIL.md      插件详情页
native_mt5/         原生 MT5 网关（Python，含 web/ 备用登录页与离线测试）
relay/server.js     独立薄中继（零依赖，Node 22+）
```

## 开发

```bash
node test/smoke.mjs    # 假原生网关：HTTP 登录 → 令牌配对 → 快照/K 线/下单 + 本地库
node test/routes.mjs   # 同源路由：servers/login/state/下单/来源与参数校验/断开
node test/client.mjs   # 客户端 bundle：解析与四个插槽注册
node test/relay.mjs    # 中继：注册、加密投递、解密落库、无明文
node test/plugin.mjs   # 真正调用 apply：装配、路由注册、卸载
cd native_mt5 && python -m unittest discover -s tests -q   # 原生网关 117 条离线测试
```

安装：DSH **插件 → 添加插件**（本地目录），或 `plugin_manager` 的 `install_bundle` 指向本目录。

## 配置

`cordis.patch.yml`：

```yaml
wsUrl: ws://127.0.0.1:18765/ws
nativeHttpUrl: http://127.0.0.1:18910
nativeAutoStart: true      # 网关未运行时由插件自动启动 native_gateway.py
enableTrading: true       # 显式允许网关开放交易命令（仍需券商登录）
symbol: XAUUSD
```

原生网关依赖 Python 3 与 `native_mt5/requirements.txt` 里的两个包（`pycryptodome`、`python-dotenv`）。插件会自动用系统 `python`（Windows 可配 `nativePython`）启动它，并把 `--allowed-origin` 设为 DSH 页面来源。也可以手动启动后再打开插件。

## 状态

- [x] Host 插件骨架、同源路由、本地库
- [x] 原生 MT5 网关接入：内置券商登录表单、登录后自动 18765 配对（不再需要 EA 与 8 位配对码）
- [x] 设置页：连接状态、账户、持仓、好友码
- [x] 交易台：画布 K 线、周期切换、十字光标
- [x] 市价下单与平仓（确认、超时记为未确认、不自动重发）
- [x] 中继：登记、加密投递、确认删除
- [x] IM Host：好友码、收发消息、复盘卡片载荷、本地会话
- [x] IM 界面：会话列表、气泡、好友码添加、卡片缩略图
- [x] 交易台内分享复盘卡片（当前窗口 K 线 + 附言）
- [x] 复盘笔记：本地保存、按单号关联、列表回填
- [ ] 原生历史成交（网关 command 101/105 未实现）与复盘联动
