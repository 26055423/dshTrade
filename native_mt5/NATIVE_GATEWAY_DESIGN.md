# 原生 MT5 本机网关（tongpin-local.v1）实现级设计

> **实现更新（2026-12-22）**：交易台现在内置券商登录表单——图表来源通过 CORS 调本机 18910 `/api/connect`，拿到的登录会话令牌直接作为 18765 `pair` 的 `token`，登录成功自动连接，不需要 18910 页面或 8 位配对码。8 位配对码和独立 18910 页面只保留为备用/排错入口。后文若描述“登录页显示配对码再输入”的流程，属于该备用路径。

状态：架构设计稿（本文件是唯一交付物；本次不改任何代码、不连真实券商、不发单）。
范围：`bridge/native_mt5/`（Python 模块、`tests/`、`web/`、`README.md`）。
不在范围：`web/chart-src/**`、`app_server.py`、主服务模块、`bridge/` 其它目录、运行中的 18910/18900 进程、git 提交。

## 架构基线（2026-12-22 更新）

- **运行时唯一链路是原生 MT5 TCP（`bridge/native_mt5`）：18910 登录页配对 + 18765 WS。**
  EA 路线（SyncTrade/SyncNote）已经退役，不再接入本系统；其源码由 lead 作为技术储备移入备用目录
  （本次未执行移动，见下）。EA 不是本网关的运行依赖、不是后续功能的实现基线，也不需要与本网关
  同时运行。
- 本设计不再以 EA 源码为设计输入。协议唯一权威是 `web/chart-src/src/localTerminal.ts` 的实际解析；
  `bridge/LOCAL_PROTOCOL.md`、`bridge/SyncTrade_README.md` 只作为历史 `tongpin-local` 契约的只读
  参考。后文凡写“EA 行为/EA 语义/EA 兼容”，都指**旧协议兼容决策**，不是要求复刻/继续开发 EA 产品，
  也不表示运行时还存在 EA。即使旧 EA 文件已移走，本设计仍完整成立。
- 当前前端会解析的字段比旧文档更宽（也包含 `hedging`/`netting_manage`/`quota_unrestricted`/`features`/
  `symbol_spec`/`quote_sessions`/`clock_sample` 等），一律以 `localTerminal.ts` 为准。
- 本次任务只允许写本设计文件；EA 源码的物理归档属于 lead 的独立运维动作，不在本文件的写入范围内，
  也不是本网关启动/运行的前提。

---

## 0. 给实现者的结论摘要

### 0.1 必须同时满足的 5 个事实

1. **18910 与 18765 必须同进程共享同一个原生会话。** 现有 18910 进程里的 `BrokerSession` 和 `MT5Session`
   对象无法被另一个进程的 18765 安全复用：它没有 IPC 接口，也不应该把密码/会话密钥交给第二个进程。
   因此新进程 `native_gateway.py` 同时启动 18910 HTTP 登录页和 18765 WS；现运行中的旧 18910 必须在
   正式上线时由 lead 停止后替换，不能在本次任务中重启或抢占。自动化测试不得绑定 18910/18900/18765。
2. **MT5Session 只能有一个线程碰 socket。** 现有 `MT5Session.request`/`wait_for`/`trade`/
   `wait_trade_result`/`history_bars` 是阻塞且“读走所有消息”的，`BrokerSession._pump` 的 reader 线程
   与任何新的 request/发送并发都会抢消息、抢加密流和序号。不能用“加一把大锁”解决，必须改成单 actor
   线程拥有 socket，其它线程通过队列和 Future 调用它。详见 §2。
3. **前端实际发出的 `command_id` 每次都是新的 UUID。** `OrderTicket`/`localSubmit` 的
   `idempotencyKey` 没有进入 WS 报文（只在本页内存里用）。服务端只能对“同一个 command_id 的重发”
   做幂等；跨刷新/跨页的“再点一次”会被前端当成一条新指令。这是不能改前端的已知缺口，必须在文档和
   验收里明确，不能声称端到端幂等已由服务端单独保证。详见 §1.4、§6.12。
4. **首版只广播 `features: ["symbols","select_symbol"]`，不广播 `history`。** 初始的 7 周期 `bars`
   （不带 `from_server`/`to_server`）不依赖 `history` 功能位；前端在 `paired` 后无条件按 7 周期串行请求。
   `history` 功能位同时控制“成交历史同步、区间 bars、向左翻页、7 天回填、区间同步”。在没有实现原生
   成交历史（command 101/105）之前，不能只把它当作“允许 bars range”的开关。range bars 仍要实现并
   离线测试，但先不对外宣告。详见 §4.8、§5.6。
5. **原生账户的“模拟/实盘、对冲/净额、币种、equity/margin”目前没有全部解码。** `mt5native.parse_sync`
   只解出了 login/balance/credit/blocked/leverage/trade_flags/account_read_only。不得猜偏移或猜值；
   首版用显式配置/`native_profile.json` 的已知账户信息作为回退，并把这些字段列入 lead 的只读校准项。
   未确认账户模式时一律只读，不开放交易。详见 §8。

### 0.2 关键决定（实现按此执行）

| 决定 | 内容 |
|---|---|
| 入口 | 新 `native_gateway.py` 是唯一生产入口；它创建共享 `NativeSessionManager`，启动 18910 HTTP 与 18765 WS。`native_web.py` 保留登录页实现并可由其 `main()` 委托给 gateway，避免出现“只开 18910、没有共享会话”的第二种运行态。 |
| WS 实现 | 用标准库实现最小 RFC 6455 服务端（`native_ws.py`），不新增依赖；只接受一个活动连接。若实现者选择 `websockets`，必须只把依赖写入 `bridge/native_mt5/requirements.txt`，且不改变本设计的线程/消息语义。 |
| 原生 I/O | `native_session.py` 一个 actor 线程 + 请求 Future + 推送队列。`BrokerSession._pump` 删除。 |
| 配对 | 8 位码在 18910 登录后显示；在图表页输入；校验通过后**自动**下发 token（无第二个本地点击）。原因：当前图表弹窗在 `pair_pending` 时固定提示“请回 MT5 图表允许”，没有 MT5 图表可用；不改图表 UI 的前提下自动配对才是无歧义流程。手工“允许”模式只作为后续可选配置，且需要额外 UI/文案确认。 |
| 交易开关 | 交易默认关闭（进程启动只读），显式 `--enable-trading` 且账户模式/日志健康后才开放；测试永远不触发真实发送。最终目标能力齐全，但默认安全。 |
| 日志/幂等 | 交易命令用持久 journal（不含密码、token、配对码、可还原账户明文）记录 intent/结果；启动时把 intent/submitted 恢复为 uncertain；任何情况下不自动重发。 |
| 前端 | 只允许改 18910 登录页 `web/index.html`、`web/app.js`（以及必要的 `web/app.css`）显示配对码/有效期/状态；不改 `web/chart-src`。 |
| 凭据 | 新网关不读取 `.env`，不导入 `native_trade.read_env`，不落盘任何密码/token/配对码。命令 journal 与行情缓存不是凭据。 |

### 0.3 待确认事项（不阻塞先做只读部分）

1. 是否接受“输入正确配对码即配对”，还是必须增加 18910 页的二次允许按钮（后者前端 `MT5Connection`
   文案会误导，需要另开前端/文案任务）。
2. 是否要求真正的跨点击/跨刷新交易幂等。当前前端未把 `idempotencyKey` 发给服务端；如需，必须改
   `web/chart-src`（本次禁止），服务端只能按 `command_id` 去重。
3. 是否支持挂单改价/改 SL/TP。当前图表没有该 command；现有 `modify` 仅指“持仓 SL/TP 修改”。
4. 是否要在近期开放 `history` 功能位（需要原生成交历史 command 101/105、分页、账户绑定与对账）。
5. 原生账户的 `demo`/`hedging`/`account_currency`/`equity` 等是补协议解码还是先用配置；
   还需要确认 owner 的 magic/自有仓位范围策略。
6. 是否允许在 18910 登录页外（直接持源码/脚本）调用 18765；这仍受 8 位码、Origin、单连接约束。

---

## 1. 现状分析与必须的重构

### 1.1 原生会话

- `native_web.BrokerSession`（当前 18910 的会话对象）构造时做一次同步 `MT5Session.login()`，清除
  `_password`，然后启动 `_pump` reader 线程，循环 `next_message(0.5)`，对 command 55 非 subtype 35
  调用 `apply_update`；空闲 25s 发 `ping()`。`/api/state` 只在 `_state_lock` 下拷贝
  `session.state`。这个过程没有任何并发 request/trade 能力。
- `mt5native.MT5Session`：
  - `next_message()`/`_accept_frame()` 以单一 deque 消费消息，以及按 sequence 做分片重组。
  - `request()` 发送后 `wait_for()` 一直读到匹配 command+sequence；`wait_for()` 会消费并丢弃
    command 50/51 行情推送，只顺手处理 command 55 状态。
  - `wait_trade_result()` 也只处理 command 55（35 结果或 33/31/19 更新），不会把行情交给订阅者。
  - `_take_sequence()`、`self.tx.encrypt()`、`self.sock.sendall()`、`self.next_sequence` 都没有锁；
    两个线程同时 `send_trade`/`subscribe`/`request` 会使加密流状态和 wire sequence 交错。
  - `history_bars()` 同步循环 command 102 月份请求；在 actor 里调用会卡住所有推送。
- 因此“旧 reader 线程 + 新请求线程”会抢同一条 TCP 连接。**结论：必须让一个 actor 线程独占
  socket、序列号、cipher、读队列与写操作；其它模块只提交任务。**

### 1.2 `native_trade.py` 与复用点

- 纯记录构造/校验逻辑目前内联在 CLI 的 `cmd_market`/`cmd_close`/`cmd_modify`/`cmd_pending`/
  `cmd_modify_order`/`cmd_cancel`。这些函数使用 `build_trade_record`、`volume_units_from_lots`、
  `fill_policy_for`。网关必须复用同一套记录构造，而不是调用 CLI 子进程或复制偏移。
- `native_trade.py` 依赖 `dotenv` 读 `.env`；**新网关模块不得导入/调用它的 `read_env()`**。把纯构造
  函数移到 `native_orders.py`，CLI 只保留薄的命令行层。CLI 的真实下单能力和 `.env` 行为保持不变，
  与网关无关。

### 1.3 18910 页面现状

- 登录成功后 `web/app.js` 每 2 秒 `GET /api/state`，显示账户/持仓/挂单；页面没有配对信息。登录
  token 只在 JS 内存，刷新/断开即失效；后端 20 分钟空闲关闭会话（`IDLE_SECONDS`）。
- 18910 HTTP 的 POST 已检查 Origin，GET 通过 Bearer token 访问；静态页/CSP 已存在。
- 兼容策略：保留 `session.snapshot()` 的原有字段（`connected/error/serverId/label/server/address/account/
  positions/orders/symbols/updated_at`），只新增 `pairing` 对象；不要破坏旧页面的渲染。
- 认证：`/api/state` 的 Bearer token 与 18765 的 `token` 是两套秘密，生命周期和用途不同，不能互用。

### 1.4 前端实际行为（影响设计的硬事实）

- `LocalTerminal` 固定连接 `ws://127.0.0.1:18765/ws`，子协议 `tongpin-local.v1`；`window.isSecureContext`
  必须为真。它不发送 WebSocket 握手后的额外认证；收到 `hello` 才进入 `pairing`。
- `pairLocalMT5()` 在 `MT5Connection` 里先调用同源 `POST /api/mt5/device/resolve`（主服务
  `device_pairing.resolve`）再连接本机 WS。主服务对未知配对码返回 `kind:"unknown"`，随后才走
  `localTerminal` 本地配对；**因此图表配对流程依赖已登录的网站会话和可用的 18900 主服务**。
  若要在未登录的本地站点上配对，现有前端不会走到 WS，这需要前端/主服务另改（本次禁止）。
- `MT5Connection` 在 `pairLocalMT5` 成功后（`confirming` 或 `connected`）写死的提示是
  “请回 MT5 图表允许本次连接”。自动配对可以让页面直接进入 `connected`，避开这条误导文案。
- `localTerminal.receive()` 对 `hello` 和 `paired` 调用 `identity()`，其中 `read_only` 缺省按
  `true`（`message.read_only !== false`）。因此 `paired` 必须在交易开启时显式 `read_only:false`，所有
  能力字段也必须出现；`snapshot` 处理对缺省字段更宽容，但应全量发送。
- `snapshot` 只有 `message.symbol` 等于当前已选 symbol（且 `tick.symbol` 也匹配）时才被接受；
  `symbol_selected` 后前端立刻清空 `bars`/`tick`/`symbol_spec` 并发 `snapshot`。服务端不能在切换过程中
  发旧 symbol 的 snapshot/tick/bar。
- `command()` 在 `phase !== connected`、`read_only`、账户未授权或 `capabilities` 不含 action 时拒绝；
  `canManage = hedging || netting_manage || unrestricted`。
- `OrderTicket` 的 `idempotencyKey` 只传给 `localSubmit.waitFor()`，`localSubmit` 调用
  `localTerminal.command()` 时没有把它作为字段发出。`command_id` 由 `localTerminal.command()` 新生成
  UUID。**前端只会阻止“本页 `commands` 列表中仍有 unresolved 状态”的再次下单**；刷新后该列表清空，
  用户重新点单就是新的 command_id。服务端 journal 能按 command_id 幂等，不能自动识别“同参数的新
  command_id”。若要强制跨刷新阻断，需要在服务端额外阻塞，但前端没有列出旧未决指令的界面，体验会
  卡死；本设计不默认采用，作为待确认项。
- 前端会把 `bars` 响应与当前 live bars 合并；live 行覆盖历史同时间行（`localTerminal.ts` 的
  `merged.set(row[0], row)`）。因此**不能把未用历史 OHLC 初始化的当前 bar 推给前端**，否则会把历史
  当前蜡烛的 high/low/open 覆盖成从本连接开始的不完整数据。
- `history` 功能位被 `requestHistoryPage`、`loadOlderBars`、`requestReviewBars`、
  `localHistorySync`、`backfillBars`、`localRangeSync` 共用；详见 §4.8。

### 1.5 需要改动/新增的文件一览

| 文件 | 动作 | 负责人（建议） |
|---|---|---|
| `mt5native.py` | 加单线程非阻塞发送入口；兼容性扩展账户字段；可选只读校准字段；保留 CLI 路径 | 会话 owner |
| `native_session.py` | 新增：共享会话 manager、actor、请求关联、事件/状态发布 | 会话 owner |
| `native_web.py` | 重构为 HTTP handler + 共享 manager 注入；退出自有 `BrokerSession`/reader；`/api/state` 增 `pairing`；`main()` 委托 gateway | 会话 owner + 登录页 owner |
| `web/index.html`, `web/app.js`, `web/app.css` | 登录页显示配对码/有效期/配对状态（最小） | 登录页 owner |
| `native_history.py` | 新增：M1 月拉取、7 周期聚合、缓存、range/初始 bars、live bar 构建 | 历史 owner |
| `native_orders.py` | 新增：记录构造、体积/价格校验、retcode→state、journal、命令 worker | 交易 owner |
| `native_trade.py` | 重构为导入 `native_orders` 的薄 CLI，行为/测试向量不变 | 交易 owner |
| `native_ws.py` | 新增：最小 RFC 6455 服务端原语（握手、帧、分片、ping/pong/close、队列） | 协议 owner |
| `native_gateway.py` | 新增：18765 WS 连接、配对、协议分发、快照/推送、服务编排、生产入口 | 协议 owner |
| `tests/` | 新增离线测试；保留现有 `test_mt5native.py` | 各自模块 owner + 集成 owner |
| `README.md` | 更新运行方式、端口、配对、限制；不写任何凭据 | 集成 owner |
| `.gitignore` | 仅当 `state/` 放在仓库内时加入；不要提交 journal/缓存 | 集成 owner |
| `requirements.txt` | 本设计不新增依赖；若换用 `websockets` 才加，并说明离线测试 | 集成 owner |

禁止改动（至少在本次实现）：`web/chart-src/**`、`app_server.py`、主服务模块、当前运行的
18910/18900 进程、`bridge/LOCAL_PROTOCOL.md`/`bridge/SyncTrade_README.md`（把差异写进本文件和 README）。

---

## 2. 会话并发与共享设计

### 2.1 目标

- 18910 登录页（显示账户、持仓、挂单、配对码）与 18765 网关共享**同一个** `MT5Session`。
- 同时支持：command 102 历史请求、command 50/51 行情订阅、command 55 状态推送、command 108 交易、
  ping、账户快照；请求之间按 sequence 关联，互不吞消息。
- 18910 的 HTTP 线程永远不直接读写 `MT5Session.sock`。
- 原生断线、WS 断线、账户替换、空闲超时对双方有确定的一致行为。

### 2.2 线程模型（唯一写入者）

```
┌──────────────────────── one native gateway process ────────────────────────┐
│                                                                            │
│  ThreadingHTTPServer 127.0.0.1:18910                                     │
│    /api/connect /api/state /api/disconnect  ── snapshot copy / manager ──┐ │
│                                                                         │ │
│  18765 WS accept thread                                                  │ │
│    └─ WS reader thread (1 active connection)                             │ │
│         ├─ parse/auth/dispatch (never blocks on native history/trade)    │ │
│         └─ command/history jobs → workers                                │ │
│    └─ WS writer thread (only writer; coalesces tick/bar, budget)         │ │
│                                                                         │ │
│  NativeSessionManager ── owns one active NativeSession                   │ │
│    └─ NativeSession                                                      │ │
│         ├─ state_lock / snapshot copy                                   │ │
│         ├─ pending_requests: (command, sequence) -> Future              │ │
│         ├─ outbox: request/trade/subscribe/ping                         │ │
│         └─ actor thread ─────────────── only MT5Session/socket owner ─────┘ │
│               ├─ next_message(timeout) → reassembled Message              │
│               └─ dispatch: 50/51 quotes, 55 updates/results, 102 reply    │
│                                                                           │
│  HistoryService worker thread ── session.request(102, ...) (queued)       │
│  OrderService event-loop thread ── journal + session.send_trade (queued)  │
│  Idle sweeper thread ── closes session after last_used > IDLE_SECONDS     │
└───────────────────────────────────────────────────────────────────────────┘
```

`MT5Session` 的方法仍然只被 actor 线程调用（发送和读取都在 actor 循环内）。除了 actor，任何代码都不
得调用 `next_message`、`request`、`wait_for`、`send_trade`、`wait_trade_result`、`subscribe`、`ping`、
`close`（最后一项由 manager 通过停止/关闭 socket 协调）。为了防错，可在 `NativeSession` 未启动或
已停止时拒绝入队，测试中用线程 id 断言。

### 2.3 actor 循环（伪代码）

```
while not stop:
    drain(outbox)                  # request/trade/subscribe/ping；全部在本线程加密/发送
    msg = mt5.next_message(0.05)  # 只在本线程调用；返回完整重组后的消息
    if msg is None:
        if no_inbound_since > 25s: enqueue_ping()
        continue
    no_inbound_since = now()
    switch msg.command:
        50, 51: decode_quotes(msg.payload, msg.command)
                → per-symbol latest bid/ask/time
                → state.tick[selected_symbol]
                → history.on_quote(...)   # 纯内存、必须非阻塞
                → bump quote/bar dirty version
        55 if subtype 35: parse_trade_results(msg.payload)
                → trade_result_observer(results)  # OrderService 队列
        55 otherwise: with state_lock: apply_update(msg.payload)
                      → bump state version; update account/symbol metadata
        102: pending[(102, msg.sequence)] resolve(msg.payload)
        PING/其它: ignore/记录（不打印原始 payload、不打印账户）
```

- 发送：`request(command, payload)` 先登记 `pending[(command, seq)] = Future`，确保在同一 actor 线程
  里发帧之前登记（读取发生在之后，不会丢失先到的响应）；命令 102 响应才能被准确匹配。
- `history` 分片可能很大：`MT5Session.next_message()` 已经重组，actor 只把 bytes 交给 history worker
  解码，不在 actor 中做 `decode_bar_history`/聚合。
- command 55 的 subtype 35 可能有多个 TradeResult：全部解析后交给 OrderService；不能只等某一个
  request_id 而把别的结果丢掉。
- 发送 command 108 前 OrderService 已登记 `request_id -> command`（见 §6.6）；TradeResult 不按
  sequence 关联而按 echo 的 request_id 关联。
- 25s 无入站时 actor 调 `mt5.ping()`（与旧 `_pump` 相同）。收到服务端 PING 只读不处理；不要因为
  PING 错误地调用 `apply_update`。

### 2.4 请求关联与等待

- `NativeSession.request(command, payload, timeout) -> bytes`（供 HistoryService 使用）：
  1. 检查 session 存活；构造 Future；分配请求 id（不是 MT5 sequence，而是本地内部 id）。
  2. 入队；actor 用 `MT5Session.send_request(command, payload)` 发送并返回 sequence；actor 把
     `(command, sequence)` 与 Future 绑定。
  3. 入站消息匹配后 `set_result(payload)`；超时由调用方 `future.result(timeout)` 抛出
     `RequestTimeout`，并从 pending 表移除。晚到的响应丢弃（不能误配给别的请求）。
- **不要把 `MT5Session.request` 当作“发送以后等”的通用实现用于网关**：它内部 `wait_for` 会吞行情。
  建议在 `mt5native.py` 增加：
  ```python
  def send_request(self, command: int, payload: bytes) -> int:
      """只发送，不等待；返回本次使用的 wire sequence。调用方保证单线程 socket 所有权。"""
  ```
  并保留现有 `request()`/`history_bars()` 仅供 CLI。actor 使用 `send_request`。发送 task 的真实发送
  需要 `sendall`；若发送失败，Future/OrderService 必须得到错误并走“结果未知”路径。
- 交易结果：`NativeSession.send_trade(record, timeout=...)` 入队，actor 调
  `MT5Session.send_trade(record)`；发送错误抛给 OrderService，由后者把命令记 uncertain。对同一个
  request_id 的后续 55/35 结果再次交给 OrderService，允许 submitted→completed/rejected 的晚到更新。
- 订阅/取消订阅：`NativeSession.subscribe([symbol_id])` 入队，actor 调 `mt5.subscribe` 发送 command 105；
  不需要等待响应。切换 symbol 时只保留目标 symbol 的行情消费（即使服务端保留旧订阅，也按 id 过滤）。
- 订阅期间 command 51 快照可能返回多个 symbol 的报价；只更新当前 symbol 的 tick/bar。其他 symbol 的
  报价丢弃或只更新内部缓存，不能发给前端。

### 2.5 锁与所有权（避免死锁）

| 锁/队列 | 保护对象 | 持有者约束 |
|---|---|---|
| `manager._lock` | `current_session`、登录页 token、会话替换/断开 | 不在持有期间调用 actor/socket 等待；connect 可阻塞登录，但页面请求会顺序进入 |
| `session._state_lock` | `MT5Session.state` 的读写、`apply_update`、snapshot 拷贝 | 只在内存中短暂持有；不得在 actor 中等待 WS/HTTP 锁 |
| `session._pending_lock` | pending Futures 表 | 只在 actor 解析响应或调用方超时清理时短暂持有 |
| `session._outbox` | 发送队列 | `queue.Queue`，无外部锁 |
| `pairing._lock` | 配对码、token、活动连接、attempts | 校验/签发时短暂持有；不得调用 actor |
| `history._cache_lock` | 月缓存、tf 缓存、live bar builders | actor 的 `on_quote` 也会取；因此 `on_quote` 内绝不等待 IO/网络/其他锁，只做纯内存更新 |
| `journal._lock` | journal 文件/索引 | 只有 OrderService 线程写；读取 command_status 的线程短暂取；fsync 在 OrderService 线程完成，不占 actor |
| WS 连接 outbox/写锁 | 该连接的发送队列 | 只有 writer 线程写 socket；reader/worker 只入队 |

**锁顺序约定**：任何线程不得在持有 `state_lock` 时等待 actor Future；不得在 actor 中获取
`manager._lock`/`pairing._lock`/`journal._lock` 的写锁；actor 只做非阻塞的 observer 回调。发现需要
跨模块回调时一律改用无界/有界内存队列，由独立 worker 处理。

### 2.6 状态与推送发布

- actor 是 `MT5Session.state` 的唯一写者（登录后不再由其它线程写）。`apply_update` 只在 actor 内调用。
- `NativeSession.snapshot()` 在 `_state_lock` 下做浅拷贝/逐行转换，不碰 socket；18910 `/api/state` 和
  WS 的 `snapshot` 都从它构造。不要在快照构造时做等待。
- 发布用“版本号 + 最新值”而非 actor 内发网络：
  - `state_version`、`quote_version`（按 symbol）、`live_bar_version[tf]`、`tick_version`。
  - WS 自己的 publisher 循环（约 50–100ms）检查版本并构造/入队 `tick`/`bar`/`snapshot`；writer 负责
    节流合并和预算。
  - `snapshot` 1 秒节拍（旧协议约定）以及 `apply_update`/TradeResult/select_symbol 后的强制推送。
  - command_result、bars、symbols、symbol_selected、error 等一次性消息由对应 worker 直接
    `connection.send_json()` 入队，不等待 actor。
- 这样 actor 不会被慢 WS 客户端拖住；慢客户端只能丢弃 coalesced tick/bar，不能丢 command_result。

### 2.7 登录/替换/断线/空闲

- `NativeSessionManager.connect(server_id, login, password)`：
  1. 校验映射、纯数字账号、密码非空/长度（沿用现有校验）；在 `manager._lock` 内处理替换。
  2. 关闭旧 session（会清配对、撤销 WS 并关闭 18765 连接）；若旧连接关闭较慢，确保旧 actor 停止
     后再建立新连接（或至少旧 socket 已关闭，防止同一账号两套活跃 actor 同时操作）。
  3. 创建 `MT5Session`，同步 `login()`（包含 sync），成功后立刻清空 `_password`（可一并清空不再需要
     的 derived digest，但必须保留本次连接需要的 session/trade keys）；设置 `instance_id`/`epoch`
     （见 §7）。
  4. 创建 actor、启动线程、建立 18910 会话 token；返回原有快照形状。密码只在此处使用一次。
  5. 新 session 创建事件通知 gateway：撤销旧 WS 配对（`revoked` + close）、产生新配对码、建立新的
     HistoryService/OrderService。旧 WS 不能在新账户下继续使用。
- 登录失败：不留下半启动的 actor；旧 session 已被关闭（与现有“新登录替换旧会话”行为一致）；页面
  显示错误。登录期间 18910 可能短暂阻塞，可接受。
- **原生连接断线/EOF/发送错误**：
  1. actor 标记 `dead`，保存错误文本（不得包含密码/token/原始帧）；通知所有 pending Future 失败；
  2. 通知 OrderService：所有 awaited intent/submitted 命令转 `uncertain` 并落 journal；不能重发；
  3. 通知 gateway：向已配对 WS 发 `revoked`/`account_changed` 后关闭连接；18910 `/api/state` 显示
     `connected:false` 和错误；
  4. manager 清掉 session 的配对码/配对状态；不自动重连（密码已清空）。用户必须重新在 18910 登录。
- **18765 WS 连接关闭（包括刷新页面、标签关闭、`localTerminal.disconnect()`）**：
  - 只撤销本 WS 的 token/配对，不关闭原生会话；18910 登录页仍然连接原生会话并可看到新配对码；
  - 取消该连接未完成的 bars/history 任务；**已经在 broker 侧进入的 trade intent 不可以因为 WS 断线
    而被撤销或重发**；OrderService 继续跟踪 TradeResult 并写 journal，只是不再把结果发给已关闭连接；
  - 下次连接必须在新配对码下重新配对，不从旧 token 恢复。
- **18910 `POST /api/disconnect`、空闲淘汰、新登录**：关闭原生 session，撤销配对，关闭 WS，清空
  18910 token；页面回到登录。不能只清 18910 token 而让 18765 继续交易。
- **空闲**：`last_used` 由 `/api/state` 校验、WS 已认证请求（前端已连接时每 3 秒发 `ping`）刷新。
  超过 `IDLE_SECONDS`（现有 20 分钟）无活动则关闭原生会话。未配对的 WS 不会发 ping，因此 18910 页面
  关掉后未配对连接会随空闲被清理；已配对但浏览器挂起的连接同样会在 20 分钟后被清理。
- **18910 页面刷新**：登录 token 只在页面内存，刷新后必须重新登录；重新登录会替换原生 session
  并使图表已配对连接失效。这是现有 token 生命周期与“新登录替换旧 session”的必然结果，文档需写明。

### 2.8 对现有文件的具体重构点

`mt5native.py`：
1. 增加 `send_request(command, payload) -> int`（只发送）；保留现有公开 API 兼容 CLI。
2. 可增加 `close_transport()`/shutdown 辅助（manager 从另一线程停止 actor 时先 `socket.shutdown`，
   再 join actor）；actor 自己处理 `OSError`/`ConnectionError`。不要在多线程里调用 `close` 后继续
   使用 cipher。
3. `parse_sync`/`_account_from_record`/`apply_update` 若增加账户字段，必须保证 command 55 kind 19 更新
  不会把配置元数据或新字段抹掉（当前 kind 19 用 `_account_from_record` 重建 account）。建议：
  额外的账户元数据（demo/hedging/currency）与 mutable account 快照分离，或让 `_account_from_record`
   也产出相同完整字段。
4. 可选性能/正确性修复：`__enter__` 当前返回 `self.login_id()` 会出错；与网关无关，可顺手修正并加测试。
5. **不要**在网关路径调用现有 `request`/`wait_for`/`trade`/`wait_trade_result`/`history_bars` 或
   `_pump`；它们是单线程 CLI 实现，保留兼容即可。

`native_web.py`：
1. 删除/停用 `BrokerSession` 内的 `_pump` 线程；把 `BrokerManager` 的职责迁到
   `NativeSessionManager`，`Handler.manager` 改为新 manager；`snapshot()` 兼容原字段。
2. Handler 接收一个可选 `pairing_view`（或 gateway 对象）：`/api/state`、`/api/connect` 的 session
   增加 `pairing`；其它接口不变。避免 `native_web` 拥有第二套原生会话。
3. `main()` 只作为兼容入口，委托 `native_gateway` 启动 18910+18765；若只启动 HTTP 必须明确标注
   “无 18765 共享会话”，不要在生产文档推荐。
4. 账号枚举、服务器映射、错误翻译、CSP、静态文件逻辑保留；`log_message` 继续不记请求详情。

`web/` 登录页：
1. `index.html` 在账户卡片增加配对区（仅登录后显示）；`app.js` 从 `session.pairing` 渲染 code、
   expires_in/expires_at、状态；`app.css` 增加少量样式。使用既有 CSS 变量，不写死颜色。
2. 不显示 token；配对码与 token 不在同一接口/变量中混用；不要放进 localStorage/sessionStorage。
3. 最小改动即可，不要做“自动配对/自动打开 18765”等前端逻辑。

---

## 3. 模块职责与接口（可实施契约）

> 所有新模块 4 空格缩进；只用 Python 标准库 + 现有依赖。错误对象优先携带稳定的 `code` 字符串，
> WS 层负责转换为 `{"type":"error", ...}` / `command_result`。不要把异常 `str()` 直接包含密码/token。

### 3.1 `native_session.py`（会话复用模块）

职责：服务器映射/账号登录、单活动原生会话、actor、state 快照、状态版本、会话生命周期事件、登录页
token、空闲淘汰。**不**负责 WS 帧、配对码、订单/journal、bars 聚合（由相应模块负责）。

```python
class SessionClosed(Exception): ...
class RequestTimeout(Exception): ...

@dataclass(frozen=True)
class ServerConfig:
    id: str; label: str; server: str; host: str; port: int; profile: str
    # 可选账户元数据（见 §8）：
    default_symbol: str | None
    account_mode: str | None        # "demo" | "real" | None
    margin_mode: str | None         # "hedging" | "netting" | None
    account_currency: str | None

class NativeSession:
    def start(self) -> None
    def close(self, reason: str = "") -> None
    def is_alive(self) -> bool

    def snapshot(self) -> "SessionSnapshot"       # 线程安全、无 socket I/O
    def symbols_page(self, offset: int, limit: int) -> tuple[list[dict], int, bool]
    def find_symbol(self, name: str) -> dict | None
    def set_symbol(self, name: str) -> dict        # 校验存在，更新 selected，subscribe；返回 symbol info
    def current_tick(self) -> dict | None          # 当前 symbol 的 tick（UTC time/time_msc）
    def get_tick(self) -> dict | None              # 兼容别名

    def request(self, command: int, payload: bytes, timeout: float = 30.0) -> bytes
    def send_trade(self, record: bytes, timeout: float = 5.0) -> None
    def subscribe(self, symbol_ids: list[int]) -> None

    def set_quote_observer(self, callback) -> None       # callback(symbol_name, bid, ask, broker_time_ms)
    def set_trade_result_observer(self, callback) -> None # callback(list[dict])，必须非阻塞
    def set_close_observer(self, callback) -> None        # 原生断线/关闭回调，非阻塞

class NativeSessionManager:
    def __init__(self, servers: dict[str, ServerConfig], *,
                 instance_id: str | None = None,
                 clock=time.time,
                 idle_seconds: int = 1200)
    def add_listener(self, listener) -> None             # on_session_created/on_session_closed
    def connect(self, server_id: str, login: str, password: str) -> tuple[str, "SessionSnapshot"]
    def state(self, login_token: str) -> NativeSession   # KeyError/ValueError 表示 401
    def disconnect(self, login_token: str) -> None
    def current(self) -> NativeSession | None
    def touch(self, login_token: str | None = None) -> None
    def close(self) -> None
```

- `SessionSnapshot` 至少含：`connected/error/serverId/label/server/address/account`（login 字符串、
  balance/credit/leverage/read_only 等既有字段及可解码的 equity/margin/free_margin/profit/currency）、
  `server_timezone_minutes`、`positions`、`orders`、`symbols`（计数或列表，视调用方）、
  `selected_symbol`、`symbol_spec`、`quote_sessions`、`updated_at`、`instance_id`、`epoch`。18910 的
  旧字段必须保持。
- `state()`/`disconnect()` 的 token 是 18910 登录 token，不是 18765 配对 token。两者不得互用。
- `connect()` 在返回前完成同步登录并启动 actor；失败抛 `ValueError`（输入）/`MT5ProtocolError`
  （协议/网络），不创建半成品。
- 账户元数据来源优先级：原生协议已解码值 > 匹配当前登录的 profile/服务器配置 > None（只读）。
- 事件/版本回调都是非阻塞；actor 捕获 observer 异常，记录健康状态，不得因行情/历史回调崩溃整条会话。

### 3.2 `native_history.py`

职责：command 102 M1 月度拉取（经 `NativeSession.request`）、按券商墙钟聚合 7 周期、内存缓存、
初始/区间 `bars` 应答、当前 bar 聚合（quote 驱动）、范围/错误校验。不直接持有 socket，不读写 journal。

```python
class HistoryError(Exception):
    code: str       # BARS_REQUEST/BARS_RANGE/BARS_BUSY/SYMBOL_CHANGED/HISTORY_UNAVAILABLE ...
    message: str

@dataclass(frozen=True)
class BarsRequest:
    request_id: str
    symbol: str
    tf: str
    limit: int
    from_server: int | None
    to_server: int | None

@dataclass(frozen=True)
class BarsResult:
    request_id: str
    symbol: str
    tf: str
    bars: list[list]             # 初始：时间为 UTC 秒；range：时间为 broker 服务器秒
    range: tuple[int, int] | None
    confirmed_empty: bool

class HistoryService:
    def __init__(self, session: NativeSession, *, clock=time.time,
                 max_live_bars: int = 3000, initial_deadline_sec: float = 8.0)
    def start(self) -> None
    def close(self) -> None
    def set_symbol(self, symbol: str) -> None
    def submit_bars(self, req: BarsRequest) -> concurrent.futures.Future[BarsResult]
        # 校验/忙碌错误立即抛 HistoryError；异步错误通过 Future 抛 HistoryError
    def cancel_bars_for_symbol_change(self, reason: str = "SYMBOL_CHANGED") -> None
    def on_quote(self, symbol: str, bid: float | None, ask: float | None,
                 broker_time_ms: int) -> None          # actor 回调，非阻塞
    def live_bars(self) -> dict[str, "LiveBar"]        # 当前 symbol 且已 seed 的 tf
    def prefetch(self, symbol: str) -> None            # 可选预热；不改变 BARS_BUSY 语义

@dataclass(frozen=True)
class LiveBar:
    tf: str; row: list[float | int]; version: int      # row: [UTC time, o,h,l,c,volume]
```

- 一个 worker 串行执行显式 bars 请求；同时在处理的显式请求只允许一个，第二个请求立即返回
  `BARS_BUSY`（与既有前端契约一致；前端本来串行）。`prefetch` 不得造成显式请求的 `BARS_BUSY`。
- 全局/按 symbol 的缓存必须有界；不得无限保存所有月份。建议上限：每 symbol 每 tf 3000 根最近
  bars，月度 M1 原始数据只保留有限个最近月份（详见 §5.5）。缓存只存行情，不存凭据。
- 初始模式：返回最多 `limit` 根，时间为 UTC 秒；range 模式：原样返回 broker 服务器秒，并带
  `range`/`time_basis`。两种模式输出同一结构，由网关补 `identity`。
- 当前 bar 只在已用历史/当前桶数据 seed 之后才加入 `live_bars()`；详见 §5.7。

### 3.3 `native_orders.py`

职责：把前端 action/payload 规范化并构造 proven 800-byte native 交易记录；校验；journal；结果状态
机；OrderService 事件循环。不读 `.env`，不直接碰 socket，不调用 CLI。

```python
class OrderValidationError(Exception):
    code: str; message: str

def volume_units(lots, symbol: dict) -> int
def fill_policy_for(symbol: dict, trade_type: int) -> int
def canonical_fingerprint(fields: dict) -> str            # 见 §6.5
def build_market_record(...) -> bytes
def build_pending_record(...) -> bytes
def build_close_record(...) -> bytes
def build_modify_position_record(...) -> bytes
def build_modify_order_record(...) -> bytes               # CLI/未来；前端当前不可达
def build_cancel_record(...) -> bytes

def submission_state(action: str, retcode: int, fill_policy: int) -> str
    # 返回 completed/rejected/submitted/uncertain；规则见 §6.8

@dataclass
class JournalEntry:
    command_id: str; fingerprint: str; action: str; request_id: int
    state: str                 # intent/submitted/completed/rejected/uncertain
    order: str; deal: str; volume: float | None; price: float | None
    retcode: int; partial: bool; error: str
    created_ms: int; updated_ms: int

class CommandJournal:
    def __init__(self, path: Path, account_key: str, max_entries: int = 10000)
    def open(self) -> None      # 独占锁、重放、非法行/容量错误抛错；intent/submitted→uncertain
    def close(self) -> None
    def find(self, command_id: str) -> JournalEntry | None
    def has_unresolved(self) -> bool
    def append_intent(self, entry: JournalEntry) -> None
    def append_state(self, entry: JournalEntry) -> None
    @property
    def healthy(self) -> bool

class OrderService:
    def __init__(self, session: NativeSession, journal: CommandJournal, *,
                 trading_enabled: bool, clock=time.time,
                 result_timeout_sec: float = 30.0, min_interval_ms: int = 500)
    def start(self) -> None
    def close(self) -> None
    def set_sender(self, current_connection, pairing_service) -> None
    def submit(self, command: dict, origin) -> None   # 入队；校验/幂等/发送在 worker
    def status(self, command_id: str, origin) -> None
    def has_unresolved(self) -> bool
    def on_trade_result(self, results: list[dict]) -> None  # actor 队列入口，非阻塞
```

- `OrderService` 是事件循环线程，不阻塞等待 120s 的 broker 结果：发送后登记 awaited；结果到达或
  超时后再处理。这样 `command_status`/新命令/快照可以继续服务。
- 校验/幂等/发送都在 OrderService worker 中完成，但 **`select_symbol` 的 COMMAND_UNRESOLVED 检查**
  只读 journal 内存索引（`has_unresolved`），不需要等 worker。
- `submit` 前由 gateway 读取当前连接身份；结果只发送给 origin 仍为“当前已配对连接”且 epoch 未变的
  连接。旧连接关闭/新登录后只写 journal，不能向新连接伪造旧结果（新连接可主动 query）。
- journal 协议与恢复规则见 §6.5/§6.10；结果是 `command_result` 的字段，不存 identity/账户明文。

### 3.4 `native_ws.py`（标准库最小 RFC 6455）

职责：仅 127.0.0.1 的 WS 握手/帧/控制帧/分片/文本消息；不含业务协议。推荐独立模块以便离线测帧。

```python
class WSError(Exception):
    def __init__(self, code: int, message: str)
def accept_websocket(sock, *, expected_host: str, allowed_origins: set[str],
                     subprotocol: str = "tongpin-local.v1", timeout: float = 5.0) -> None
# 校验：GET /ws、Host 精确匹配、Origin 精确在集合、Sec-WebSocket-Key、Version 13、
#       Sec-WebSocket-Protocol 含 tongpin-local.v1；不协商扩展（permessage-deflate 忽略）。
# 失败抛 WSError/关闭连接，不能进入业务循环。
class WSConnection:
    def read_text(self, max_bytes: int = 32768) -> str   # 客户端→服务端完整文本
    def queue_text(self, text: str) -> None              # 服务端→客户端，writer 线程发送
    def close(self, code: int = 1000, reason: str = "") -> None
    def start_writer(self) -> None
    # 由调用方实现 reader 线程并调用 read_text；writer 独占 socket 写。
```

- 必须支持：客户端掩码、126/127 长度、分片文本重组、ping→pong、close 握手、UTF-8 校验、拒绝二进制、
  拒绝大于 32 KiB 的完整客户端消息；每帧协议错误断开。
- 输出队列上限 512 KiB（按 UTF-8 字节计），慢客户端断开；tick/bar 可以先丢/合并（§2.6）。
- 不实现扩展压缩；浏览器未协商压缩时不会发送压缩帧。握手 5s 超时；无客户端流量 90s 断开
  （按 `LOCAL_PROTOCOL.md`，但 90s 对未配对连接也适用；18910 的配对码本身是 120s）。
- 可以替换为 `websockets` 依赖，但必须遵守：单 active connection、Origin/Host/subprotocol、32 KiB 输入、
  512 KiB 输出、文本/分片/ping/close、非 JSON 断开等；推荐先做标准库版本以便离线帧测试。

### 3.5 `native_gateway.py`

职责：组合 manager + 18765 服务 + 配对 + 协议 dispatch + 快照/推送 + 历史/订单 worker 接线；
生产进程入口（同时起 18910 登录页）。

```python
class GatewayOptions:
    login_port: int = 18910
    ws_port: int = 18765
    allowed_origins: set[str] = {"https://sync-trade.top",
                                 "http://127.0.0.1:18900", "http://localhost:18900"}
    enable_trading: bool = False
    pair_confirm: bool = False      # 仅预留；首版不启用
    state_dir: Path | None = None
    initial_history_prefetch: bool = True

class PairingService:
    # 8 位码/120s/5 次；自动配对或 pair_pending（可选）；token 只存在内存
    def on_session_created(self, session: NativeSession) -> None
    def on_session_closed(self) -> None
    def summary(self) -> dict | None        # 给 18910；不含 token
    def pair(self, connection, code: str) -> "PairContext"
    def validate(self, connection, message: dict) -> "AuthContext"
    def on_connection_closed(self, connection) -> None
    def revoke(self, reason: str = "") -> None

class Gateway:
    def __init__(self, options: GatewayOptions)
    def start(self) -> None                 # 绑定端口/线程；失败回滚已启动部分
    def stop(self) -> None
    def pairing_summary(self) -> dict | None
    def policy(self) -> dict                # identity 布尔/原因/capabilities 的统一计算
```

- 启动顺序：加载 servers -> manager -> gateway/services/pairing -> 18910 HTTP -> 18765 WS。任一步失败
  要关闭已启动部分。默认只读；`enable_trading=True` 还要求账户元数据/日志健康（`policy()`）。
- WS accept：只允许一个活动连接；第二个连接（旧协议 `LocalOpened` 语义）在握手后以 1008 关闭/或直接
  拒绝握手，不发送第二个 hello。实现需固定一种并测试；建议在握手阶段拒绝（503）以避免两个会话。
- 连接线程：reader 负责握手后的 `hello`、读消息、`pair`/auth/dispatch；writer 独占写。pairing 错误
  的处理：发送对应 `error`；对认证/epoch 失败关闭；对数据错误保持连接。所有错误走统一函数，保证
  不把 token/code/密码打进日志。
- 一次性响应的生成者：
  - `hello/paired/pair_pending/error/snapshot/symbols/symbol_selected/tick/bar/pong`：gateway。
  - `bars`（7 周期初始/range）：HistoryService 的 Future 回调 → gateway 填 identity → writer。
  - `command_result`：OrderService → gateway 当前连接。
  - `history`（成交历史）：首版不支持，按 §4.8 返回 error；功能位不宣告。
- 订阅/推送生命周期：paired 后立即 snapshot；每 1s snapshot；tick/bar 按节流；状态更新/交易结果提高
  快照优先级。select_symbol 成功：先 `symbol_selected`，后 snapshot；bar 历史队列由前端自行重启。
- `Gateway.policy()` 是唯一的身份/能力计算点，供 `hello` 之外的 `paired/snapshot/command_result/
  symbol_selected` 复用；不要在多个模块重复写 `read_only`/`capabilities` 判断。

### 3.6 `native_web.py` 与 `web/`

- `native_web.Handler` 的职责：静态登录页、`/api/servers`、`/api/connect`、`/api/state`、
  `/api/disconnect`、`/api/health`；不再创建自己的原生连接/reader。`Handler.manager` 由 gateway 注入。
- `/api/state` 返回 `session` 增加 `pairing`（仅在 Bearer 登录 token 校验通过后）：
  ```json
  {"active": true, "code": "01234567", "expires_at_ms": 0, "expires_in_sec": 120,
   "attempts_remaining": 5, "state": "waiting|paired|locked|none",
   "paired": false, "connection_id": null}
  ```
  不含配对 token、18910 登录 token、密码。`connection_id` 宜为不透明短值或不返回；不要把 token 放进来。
- `/api/connect` 成功后同样附加 `pairing`，页面可立即渲染；`/api/disconnect` / 会话替换后清除。
- `web/app.js`：渲染 code（等宽、大字号）、有效秒数、锁定/等待/已配对状态；每秒更新倒计时；
  poll 仍为 2s（或倒计时到 0 触发一次 refresh）；使用 `textContent`，不拼 HTML。`index.html` 加一个
  `pairingCard`（默认 hidden，随账户卡片显示）；`app.css` 用现有 `--` 令牌。
- 不新增“在登录页直接打开 18765”的逻辑；不把 token 放 URL/localStorage。不要更改已有的登录/账户
  刷新字段。
- `native_web.main()`：建议只负责解析 `--port` 并调用 `native_gateway.run()`（lazy import 避免循环），
  使现有用户输入 `python native_web.py --port 18910` 时也得到共享 18765；如果保留独立的 HTTP-only
  调试模式，必须在 CLI 中明确标注不共享，且不要写入正式 README。

### 3.7 `mt5native.py` 与 `native_trade.py` 的最终职责

- `mt5native.py` 继续是所有协议帧/加密/解析/记录构造函数的底层库，供 CLI、session actor、orders、
  history 复用；不包含线程管理/策略。
- `native_trade.py` 继续是本地调试 CLI；它的命令仍读取 `.env`，与网关无共享进程/凭据。按 §6 拆出
  record builder 后调用 `native_orders`，保持现有六类 CLI 记录的 SHA-256 测试不变。
- 价格/手数窗口：`native_trade` 的 `volume_units_from_lots` 的错误处理是 `SystemExit`；`native_orders`
  要提供不退出进程的版本，CLI 薄层再把 `OrderValidationError` 转成退出/打印。不要直接调用会
  `SystemExit` 的函数。

---

## 4. 协议映射（以 `localTerminal.ts` 真正解析的字段为准）

### 4.1 编码与鉴权约定

- 客户端消息必须是扁平 JSON 对象、唯一键、原始类型值；未知字段拒绝；不合法 JSON/嵌套/数组/重复键
  按协议错误处理。服务端响应可嵌套。
- `account_id`、ticket、order、deal 全部是**十进制字符串**；`command_id` 是 8–64 位 ASCII 字母/
  数字/`-`/`_`；`epoch`/token/instance 是随机字符串。
- 除 `hello`/`pair` 外，所有请求都平铺 `token`、`account_id`、`server`、`epoch`。任何鉴权失败返回
  `AUTH_REQUIRED`；本设计建议随后关闭连接（前端会保留 error 文案），以免无效 token 的连接长期占用
  单连接名额。
- 消息大小：客户端 32 KiB 上限；WS 输出队列 512 KiB；单条 WS 消息不得超过 1 MiB（前端 `onmessage`
  会丢弃大于 1 MiB 的 text）。`bars` 响应应保持在此上限内。
- 时间：`server_time_ms` / `expires_at_ms` 是 **UTC** Unix 毫秒；`tick.time`/`bar_time`/K 线时间：
  - 初始/实时消息（`tick`、`bar`、初始 `bars`）用 **UTC 秒**；
  - range `bars` 用 **broker 服务器墙钟秒**，客户端会减 `state.server_offset_sec`；响应必须带
    `range` 与 `time_basis:"broker_server"`。
- `server_offset_sec` 是当前 broker 墙钟相对 UTC 的偏移（如 +3h = 10800）；`server_time_ms` 不是
  broker 墙钟，而是 UTC 当前时间（用于前端 `clockOffsetMs` 与 `clock_sample`）。

### 4.2 客户端 → 服务端请求字段

| 请求 | 前端实际字段（除 auth 外） | 说明 |
|---|---|---|
| `pair` | `code` | 仅 `{type,code}`；不能带 token/auth |
| `snapshot` | 无额外字段 | 前端在 `paired` 后立即发，也在 `select_symbol` 后发 |
| `ping` | 可选 `request_id`（本地前端不发） | 前端每 3s 在 connected 时发 |
| `bars` 初始 | `request_id`, `symbol`, `tf`, `limit` | `limit` 前端固定 500；无 `from_server/to_server` |
| `bars` range | `request_id`, `symbol`, `tf`, `limit`, `from_server`, `to_server` | 复盘/翻页；limit 2000；`history` 功能位当前阻断 |
| `command` | `command_id`, `action`, `expires_at_ms`, 以及下方 action 字段 | 见 §6.2 |
| `command_status` | `command_id` | 查询状态，不发送 |
| `symbols` | `request_id`, `offset`, `limit` | limit 前端 200 |
| `select_symbol` | `request_id`, `symbol` | 精确券商代码 |
| `history` | `request_id`, `from`, `to`, `cursor`, `limit` | 首版不支持；features 不含 history |
| `disconnect` | 无 | 前端不发；协议兼容，可撤销当前连接 |
| `subscribe` | 无 | 前端不用；可按 snapshot 处理 |
| `pair_pending` | — | 仅服务端→客户端，手动模式 |

注意：`localTerminal.command()` 生成新 `command_id`；`OrderTicket` 的 idempotency key 不在报文里
（§1.4）。

### 4.3 服务端 → 客户端响应字段

#### `hello`（握手后立即自动发送）

```json
{"type":"hello","protocol":"tongpin-local","version":1,
 "ea_version":"native-mt5/<version>","instance_id":"<process-id>",
 "pairing_required":true,"product":"SyncTrade",
 "features":["symbols","select_symbol"]}
```

- `localTerminal` 检查 `protocol`/`version`；`identity(hello)` 还会读取 `product`、`features`、
  `ea_version`、`instance_id`，其它字段模板缺省。`hello` 不得包含账户/服务器/epoch/配对码/token。
- 建议另外带 `server_time_ms`（UTC ms）可选，前端任何消息都会更新时钟偏移；不替代 `paired`/
  `snapshot` 的身份字段。EA 的 `hello` 不带账户身份；保持这点。
- `features` 是全局功能位；首版只有 `symbols`、`select_symbol`。`history` 的取舍见 §4.8。

#### `pair` / `pair_pending` / `paired`

- 默认（自动配对）：`pair` 校验成功后直接发：
  ```json
  {"type":"paired","token":"<64 hex>","symbol":"<exact symbol>",
   "product":"SyncTrade","features":["symbols","select_symbol"],
   "instance_id":"...", "account_id":"<login string>", "server":"...", "epoch":"...",
   "demo":false, "hedging":true, "netting_manage":false,
   "unrestricted":false, "quota_unrestricted":true, "real_no_caps":true,
   "block_reason":"", "real_trading":true, "read_only":false, "trade_enabled":true,
   "capabilities":["market","pending","limit","stop","close","cancel","modify"],
   "server_offset_sec":10800, "account_key":"<sha256 hex>",
   "ea_version":"native-mt5/<version>"}
  ```
  字段值以 `Gateway.policy()` 为准；这里只是形状示例。`token` 必须非空；`account_id` 等是字符串。
- 随后立即推送 `snapshot`（EA 也这样做）；前端自己还会再发一次 `snapshot`，重复 snapshot 是幂等的。
- 可选手动模式：校验成功后发
  ```json
  {"type":"pair_pending","message":"Confirm this pairing on the 18910 page"}
  ```
  18910 页面显示 allow/reject；最多 60s 且不超过配对码 TTL；允许后发 `paired`，拒绝发
  `error`（`PAIR_REJECTED`）。**首版默认不启用**；启用需要改 18920 页 UI 且接受图表弹窗里的
  “MT5 图表”提示不正确（除非另改前端）。
- 错误：`PAIR_CODE`（错误）、`PAIR_LOCKED`（过期/已用/尝试满 5）、`PAIR_REVOKE_REQUIRED`（当前
  连接已有授权）、`PAIR_BUSY`（手动模式另一 pending）、`PAIR_REJECTED`。当前前端对 `PAIR_*` 的
  处理是设置 `error`，随后 `pairLocalMT5` 拒绝并关闭 socket。
- 配对码：8 位十进制，CSPRNG；TTL 120s；最多 5 次尝试（每次发送 pair 都计数，包括正确码；与 EA
  一致，达到 5 后锁定到该码过期并生成新码）；成功配对后该码失效；**WS 连接关闭后生成新码**；不能在
  已配对时接受第二次 pair。

#### `snapshot`（请求应答与每秒推送）

```json
{"type":"snapshot","symbol":"XAUUSD","quote_sessions":null,
 "symbol_spec":{"contract_size":100.0,"tick_size":0.01,
   "tick_value_profit":1.0,"tick_value_loss":1.0,
   "volume_min":0.01,"volume_max":100.0,"volume_step":0.01,
   "digits":2,"currency_profit":"USD","trade_calc_mode":0},
 "product":"SyncTrade","features":["symbols","select_symbol"],
 "instance_id":"...","account_id":"...","server":"...","epoch":"...",
 "demo":false,"hedging":true,"netting_manage":false,
 "real_no_caps":true,"unrestricted":false,"block_reason":"",
 "real_trading":true,"quota_unrestricted":true,"read_only":false,
 "trade_enabled":true,"capabilities":["market","pending","limit","stop","close","cancel","modify"],
 "server_offset_sec":10800,"account_key":"...",
 "account":{"login":"...","server":"...","balance":0,"equity":0,
   "margin":0,"free_margin":0,"profit":0,"currency":"USD","leverage":100},
 "positions":[{"ticket":"...","symbol":"XAUUSD","side":"buy","volume":0.01,
   "price_open":0,"sl":0,"tp":0,"profit":0,"magic":"0"}],
 "orders":[{"ticket":"...","symbol":"XAUUSD","type":"buy_limit","volume":0.01,
   "price":0,"sl":0,"tp":0,"magic":"0"}],
 "tick":{"symbol":"XAUUSD","bid":0,"ask":0,"time":0,"time_msc":0},
 "bars":{},"server_time_ms":0}
```

- 前端实际读取：`symbol`、`quote_sessions`、`symbol_spec`、`account`、`positions`、`orders`、`tick`、
  `server_time_ms`、`server_offset_sec`、`read_only`、`demo`、`hedging`、`netting_manage`、`unrestricted`、
  `quota_unrestricted`、`real_no_caps`、`block_reason`、`real_trading`、`capabilities`。身份字段可用于
  全局 epoch/account/server 校验；应全量发送以保持一致。`symbol` 不在当前选择时前端直接丢弃该
  snapshot；`tick.symbol` 不匹配也会丢弃。`bars` 在 snapshot 中被忽略，但 EA 发送 `{}`，可照发。
- `account.login` 是字符串；本设计建议同时给 `leverage`（前端风险预览读取），EA 的 account 对象没有
  leverage，但 native 可从 sync 解出。
- `positions`/`orders` 最多各 500 条（EA 同样封顶）；`positions.ticket` 是 position ticket 字符串；
  `orders.type` 用 `buy_limit/sell_limit/buy_stop/sell_stop/...`，前端只显示字符串。
- `tick` 无报价时可不发/发 null；前端 `message.tick || state.tick` 会保留旧值。但新 symbol 时不要
  带旧 symbol 的 tick。
- `server_time_ms` 必须 UTC；`clock_sample` 由前端由此字段与 `server_offset_sec` 计算，不是服务端
  单独字段。

#### `tick`（推送）

```json
{"type":"tick","tick":{"symbol":"XAUUSD","bid":0,"ask":0,"time":0,"time_msc":0}}
```

- 无身份字段（EA 形状）；前端只检查 `tick.symbol`/`symbol` 是否当前。
- `time` UTC 秒，`time_msc` UTC 毫秒；由原生 quote 的 broker 时间减当前 offset 得到。
- 仅在变化时推；按 `tick_push_ms`（默认 100ms，可配 50–1000）节流；慢客户端时丢弃/合并，不能
  丢 command_result。

#### `bar`（推送）

```json
{"type":"bar","symbol":"XAUUSD","tf":"1m","bar_time":0,
 "open":0,"high":0,"low":0,"close":0,"volume":0}
```

- 前端读取 `bar_time/open/high/low/close` 与 `tick_volume ?? volume`；时间和 OHLC 必须 UTC 秒。
  首版采用 EA 的字段名 `volume`（不是 `tick_volume`），也可同时带 `tick_volume`，但不要只带
  前端不认识的字段。
- `tf` 必须是 `1m/5m/15m/1h/30m/4h/1d`。
- 只推已 seed 的当前 bar；每个 tf 独立节流（默认 100ms，可配）；慢客户端时按 EA 类似策略降频/让给
  tick，不能丢 command_result。详见 §5.7。

#### `bars`（请求/响应，两种模式）

初始请求：
```json
{"type":"bars","request_id":"<uuid>","symbol":"XAUUSD","tf":"1m","limit":500,
 "token":"...","account_id":"...","server":"...","epoch":"..."}
```
初始响应（无 `range`）：
```json
{"type":"bars","request_id":"<uuid>","symbol":"XAUUSD","tf":"1m",
 "bars":[[1700000000,1.0,1.1,0.9,1.05,123], ...],
 "product":"SyncTrade","features":["symbols","select_symbol"],
 "instance_id":"...","account_id":"...","server":"...","epoch":"...",
 "demo":false,"hedging":true,"netting_manage":false,
 "real_no_caps":true,"unrestricted":false,"block_reason":"",
 "real_trading":true,"quota_unrestricted":true,"read_only":false,
 "trade_enabled":true,"capabilities":["market","pending","limit","stop","close","cancel","modify"],
 "server_offset_sec":10800}
```
- 时间为 UTC 秒，已减 offset。
- `limit` 1..500（EA 缺省 300，但前端总显式传 500）；返回最多 limit 根，按时间升序；bar 数量少于
  limit 是合法的（历史不足/市场休市），不要伪造。
- `request_id` 原样返回；错误也要带 `request_id`。

range 请求额外带 `from_server`,`to_server`（broker 秒）：
```json
{"type":"bars","request_id":"...","symbol":"XAUUSD","tf":"1d","limit":2000,
 "from_server":1700000000,"to_server":1705000000, ...auth}
```
range 响应必须额外带：
```json
{"range":{"from_server":1700000000,"to_server":1705000000},
 "time_basis":"broker_server",
 "confirmed_empty":false}
```
- 时间为 broker 服务器秒（不随 `server_offset_sec` 转换）；`range` 必须原样等于请求（不是对齐后的
  `aligned_from`）。前端范围校验用 `range` 精确比较。
- 校验（与 EA 一致）：`from >=1`、`to >= from`、`from/to` 为整数 broker 秒、`to <= 32535215999`、
  `(to-from)/period + 1 <= 2000`、`limit` 1..2000；初始 `symbol` 必须等于当前选择，range 可指定
  账户中其它已知 symbol（当前前端用当前 symbol）。`BARS_REQUEST`/`BARS_RANGE`/`BARS_BUSY`/
  `HISTORY_UNAVAILABLE` 错误码；文本保留 EA 的两条关键消息：
  `"MT5 history is not ready for this range"` 与
  `"MT5 history starts later than the requested range"`（前端 `loadOlderBars` 只对这些文本重试）。
- 若某模式下 bar 数超过 limit/2000 或范围不足，返回明确错误，不要截断冒充完整；初始模式前端不检查
  完整性，仍应尽量返回可用根数而不是伪造。

#### `symbols`

```json
{"type":"symbols","request_id":"...","symbols":[
  {"symbol":"XAUUSD","description":"...","path":"...","selected":true,
   "trade_mode":0,"digits":2,"volume_min":0.01,"volume_max":100,
   "volume_step":0.01}
 ],"next_offset":200,"has_more":false}
```
- 前端读取 `symbol`, `description`, `path`, `trade_mode`, `digits`, `volume_min/max/step`；实际类型
  `MarketSymbol` 没有 `selected` 但多字段会被忽略。`description` 缺失时前端用 symbol 名回退；原生
  没解析 description/path 时不要编造（可留空字符串）。
- `offset>=0`、整数；`limit` 1..200；`offset<=total`；越界/无效报 `SYMBOLS_REQUEST`；返回
  `has_more`，若 true 则 `next_offset` 必须 > offset。EA 的 symbols 响应不带 identity；本设计照做
  以免无谓触发全局 session 校验（当前前端只按 request_id 匹配）。
- `has_bars` 可以省略（前端显示“待同步行情”仅当明确 `false`）；本地网关不掌握服务器轨道，不要伪造。

#### `select_symbol` 与 `symbol_selected`

请求：`{"type":"select_symbol","request_id":"...","symbol":"XAUUSD", ...auth}`。
- 校验：精确 symbol 存在（原生账户品种列表）；`command` journal 无 unresolved（全部 completed 或
  rejected 才可切换，`COMMAND_UNRESOLVED`）；不允许与正在运行的 bars 任务同时成功；切换时取消
  旧 bars，旧请求收到 `error{code:"SYMBOL_CHANGED", request_id:<old>}`。
- 成功后先发：
```json
{"type":"symbol_selected","request_id":"...","symbol":"XAUUSD",
 "quote_sessions":null,"instance_id":"...","account_id":"...","server":"...",
 "epoch":"...","demo":false,"hedging":true,"netting_manage":false,
 "real_no_caps":true,"unrestricted":false,"block_reason":"",
 "real_trading":true,"quota_unrestricted":true,"read_only":false,
 "trade_enabled":true,"capabilities":[...],"server_offset_sec":10800,
 "product":"SyncTrade","features":["symbols","select_symbol"],"account_key":"..."}
```
再发新 symbol 的 `snapshot`；前端随后清空 bars/tick/symbol_spec、重发 snapshot 并重新串行请求 7 周期。
- 切换后立即 `subscribe` 新 symbol；旧 tick/bar 任务停止。若 symbol 不存在，`SYMBOL_UNAVAILABLE`；
  请求字段不合法 `SYMBOL_REQUEST`。
- 前端对 `select_symbol` 的 `EA_REJECTED` 不会断线；其它错误会断开并提示重新连接核对品种。

#### `history`（成交/复盘历史）— 首版不支持

- 前端解析形状（`NoteHistoryPage`）为：`type:"history"`, `request_id`, `account_id`, `account_key`,
  `server`, `epoch`, `range:{from_server,to_server}`, `deals`, `next_cursor`, `has_more`,
  `through_server`, `time_basis:"broker_server"`, `server_offset_sec`；请求字段为 `request_id, from, to,
  cursor, limit`，from/to 是 broker 秒，limit 1..100，窗口最长 3660 天。`localTerminal` 只在
  `features.includes("history")` 时发送。
- 原生 MT5 的成交历史 command 101/105 在当前 `mt5native.py` **没有实现**；不能伪造 deals、不能把
  空数组冒充完整。首版 `features` 不含 `history`；若客户端仍发（异常/手工），返回
  `error{code:"HISTORY_UNAVAILABLE", error:"Native deal history is not implemented", request_id}`。
- 若以后开放，必须另外实现：账户/ticket 绑定、command 101/105 分页游标、去重、`from/to` 窗口限制、
  `account_key` 与 `server_offset_sec`，并通过 offline fixture 与 lead 只读真实验证；并同步评估把
  `history` 功能位拆成“bars range”和“deals”两个能力（当前前端只有一个位，需要前端改动，属待确认）。

#### `command` 与 `command_result`

- 请求字段见 §6.2；`command_result` 形状严格按 EA：
```json
{"type":"command_result","command_id":"<uuid>","state":"completed",
 "ok":true,"retcode":10009,"order":"<string>","deal":"<string>",
 "price":0,"volume":0.01,"partial":false,"error":"",
 "server_time_ms":0,"instance_id":"...","account_id":"...","server":"...",
 "epoch":"...","demo":false,"hedging":true,"netting_manage":false,
 "real_no_caps":true,"unrestricted":false,"block_reason":"",
 "real_trading":true,"quota_unrestricted":true,"read_only":false,
 "trade_enabled":true,"capabilities":[...],"server_offset_sec":10800,
 "product":"SyncTrade","features":["symbols","select_symbol"],"account_key":"..."}
```
- 前端只更新本页 `commands` 里已存在的 `command_id`（并校验该 command 的 account/server 与当前
  一致）；`state` 只接受 `completed/rejected/submitted/received/uncertain/not_found`，其它落
  `uncertain`。`ok` 前端不直接用（`localSubmit` 用 state 和 error）。`order/deal`/`ticket` 用
  字符串；`volume` 是 lots。
- `command_status` 成功响应也是上述 `command_result`；未知 id 返回 `state:"not_found"`，`ok:false`，
  `error` 文案建议 `"No durable intent found; do not automatically resubmit"`（EA 原文）。
- 不要把命令校验错误发成无 command_id 的 `error`（前端不知道该更新哪条 command，会在 15s 后落
  uncertain）。对格式合法但语义拒绝的命令，使用 `command_result` state=rejected；对 command_id 格式
  错误/未知字段按 EA：格式错误的 id 可发 `error{code:"COMMAND_ID"}`，未知字段发 `command_result`
  rejected（EA 行为）；实现保持这一区分。

#### `ping` / `pong`

- 请求 `{"type":"ping", ...auth}`（可选 `request_id`）；响应
  `{"type":"pong","request_id":"<optional>","server_time_ms":<UTC ms>}`。前端用 `pong` 计算 latency，
  任何消息的 `server_time_ms` 更新 `clockOffsetMs`。可在 `hello`/`pair` 之后的非认证阶段拒绝 ping；
  已配对阶段接受。
- 每 3s 前端 ping；每 1s snapshot 也足以维持其 15s 无消息检测。恢复/断开逻辑不变。

#### `error`

```json
{"type":"error","code":"AUTH_REQUIRED","error":"human readable","request_id":""}
```

- 常见 code：`JSON`/`TYPE`/`FIELDS`、`AUTH_REQUIRED`、`PAIR_CODE`/`PAIR_LOCKED`/`PAIR_REVOKE_REQUIRED`、
  `BARS_REQUEST`/`BARS_RANGE`/`BARS_BUSY`/`HISTORY_UNAVAILABLE`/`SYMBOL_CHANGED`、`SYMBOLS_REQUEST`/
  `SYMBOL_REQUEST`/`SYMBOL_UNAVAILABLE`/`COMMAND_UNRESOLVED`、`COMMAND_ID`、`HISTORY_REQUEST`/
  `HISTORY_BUSY`/`HISTORY_EXPORT`。
- 前端对 `error` 的处理：若有匹配的 bars/read/symbolRead request_id 则只影响该请求；否则设置全局
  `error`；`AUTH_REQUIRED` 时特别处理。错误消息不要含 token/code/账户明文/密码；`request_id` 原样
  回带（可能为空）。
- 发现非法帧/非 JSON/超过 32 KiB/socket 异常：按协议断开，不能把原始内容回显给前端日志/服务端日志。

#### 其他前端可识别消息

- `account_changed` / `revoked`：前端收到即 `disconnect()` 并提示重新配对/核查。本设计在原生会话
  替换、账户/epoch 失效、用户从 18910 断开时，先发 `revoked` 再关闭已配对连接。老页面断开前会把
  非终态命令标不确定；不会自动重发。
- `subscribe`：前端不用；若收到，等效 `snapshot`。
- `disconnect`：前端不用；服务端撤销当前连接配对（不关闭原生会话；如果希望 18910 会话也结束，
  只有 18910 `POST /api/disconnect` 才关闭）。

### 4.4 身份字段来源

| 字段 | 来源 / 规则 |
|---|---|
| `protocol` / `version` | 常量 `tongpin-local` / `1` |
| `pairing_required` | 常量 `true`（hello） |
| `product` | 常量 `"SyncTrade"`（保持现有 UI 标签；不是 EA） |
| `ea_version` | 网关版本字符串，如 `native-mt5/<pkg version>`；非真实 EA 版本，UI 会原样显示 |
| `features` | 网关功能位；首版 `["symbols","select_symbol"]`（见 §4.8） |
| `instance_id` | 网关进程启动时 CSPRNG 生成的 32-hex（进程级，重启变化；重连不变） |
| `epoch` | 每次原生登录成功生成的 32-hex；登录/账户替换变化；会话存续期间不变 |
| `account_id` | 原生 sync/更新的 `account.login`，转为字符串；不打印/落盘明文 |
| `server` | `native_servers.json` 的服务器名；登录时已用 auth tag 0 校验过身份 |
| `symbol` | 当前选中 symbol；初始见 §8；`select_symbol` 更新 |
| `read_only` | native `account_read_only`（trade_flags bit 8）OR 交易策略关闭 OR margin mode 未知 OR journal 不健康 OR 账户信息不稳定 |
| `trade_enabled` | `not read_only`（前端不读取，但按协议发送） |
| `demo` | 原生账户 trade mode（待校准）或配置的账户模式；未知按 `false`（更保守的实盘 UI）；不得凭 server 名猜 |
| `hedging` | 原生账户 margin mode（待校准）或 `margin_mode` 配置；未知时 `false` 且只读 |
| `netting_manage` | 配置（默认 false）；只对 netting 账户有意义；设置 true 需要明确授权/验证 |
| `real_trading` | `not demo and trade_enabled`（与 EA `LocalReal() && LocalCanTrade()` 对应） |
| `unrestricted` | false（原生网关没有 EA `InpUnrestricted`） |
| `quota_unrestricted` | true（对齐 SyncTrade 1.106 固定 `LOCAL_NO_QUOTAS`；并不代表可以跳过日志/券商校验） |
| `real_no_caps` | 交易开启时 true（没有本地额度）；它是标签，不是许可本身 |
| `block_reason` | 见 §4.5；只读时前端用其显示原因 |
| `capabilities` | 见 §6.11；交易关闭/账户模式未知时为空 |
| `server_offset_sec` | native sync `server_timezone_minutes*60`；缺失时用配置，仍未知则禁用历史/range 转换 |
| `server_time_ms` | 网关当前 UTC 毫秒（`int(time.time()*1000)`），不是 broker 墙钟 |
| `clock_sample` | 前端从 snapshot 的 `server_time_ms` + `server_offset_sec` 派生；不单独发送 |
| `symbol_spec` | 当前 symbol 的 native symbol info（tick_size/contract_size/tick_value/volume_min/max/step/digits/currency；`tick_value_loss`/`tick_value_profit` 见 §8 的假设） |
| `quote_sessions` | 原生 symbol 会话数据解码（待验证）；未知填 `null`；不要编造 |
| `account_key` | `sha256(server + "\n" + account_id)` 的 hex；EA 也发，前端当前不解析；可用于后续历史绑定，不是登录凭据 |
| `account` 对象 | login/server/balance/credit/leverage（已有）、equity/margin/free_margin/profit/currency（需新增解码或省略） |
| `positions`/`orders` | native state（sync + command 55 推送）；按 §4.3 映射，最多 500 |
| `history_ready` | 前端在 7 个初始 bars 响应/错误队列耗尽后自行设置；服务端不发送 |

`snapshot`/`paired`/`command_result`/`symbol_selected`/`bars` 的 identity 应一致；消息中一旦带
`epoch/account_id/server`，前端全局校验会检查其匹配。缓存命令结果时要用**当前** epoch/identity 重新
包装，不能用旧 epoch。

### 4.5 `block_reason` 与 capabilities 的关系

- `block_reason` 取值映射（与前端 `localTradeAccess` 的文案键对应）：`journal`（journal 写不了/
  损坏/容量满/锁冲突）、`account`（账户信息未稳定/未登录）、`margin_mode`（账户保证金模式未知或
  不支持）、`allow_trading`（进程只读/未启用交易）、`real_not_allowed`（如实盘配置禁止时）、
  `caps`（旧额度限制，原生默认不用）。未知一律偏向只读。
- 前端 `localTradeAccess`：`accountAllowed = demo || real_trading || unrestricted || quota_unrestricted`，
  `canManage = hedging || netting_manage || unrestricted`；本设计 `quota_unrestricted=true` 时账户
  类型门槛不挡，但 `read_only`/`block_reason` 仍会锁交易。`close`/`modify` 还要求 `canManage`；
  `unrestricted` 保持 false，netting 管理必须显式 `netting_manage`。
- 交易开关关闭时：`read_only=true`、`trade_enabled=false`、`capabilities=[]`、`block_reason` 按原因
  填写（通常是 `allow_trading` 或 `journal`）。只读时仍提供快照/行情/历史/symbols，不提供 command。
- 若 `account_read_only` 为真：同样只读，block_reason 可为 `allow_trading` 或 `caps`（按现有文案），
  不能仅因为配对了就开放交易。

### 4.6 顺序与去重

- 所有 55 状态推送和 50/51 行情必须在 actor 中按接收顺序处理；trade result observer 也按顺序入队。
- `snapshot` 是替换语义，可重复；`tick`/`bar` 可丢（合并）；`bars`/`symbols`/`symbol_selected`/
  `command_result` 是不可丢的一次性消息（按 request_id/command_id 匹配）。
- 前端可能并发多个命令？本页 `command()` 在存在 unresolved 时阻断；但服务端仍按 command_id 幂等，
  命令 worker 顺序处理，不能依赖前端只发一条。
- `bars` 请求一次只允许一个显式任务；前端本来串行。

### 4.7 与旧协议实现的已知行为差异（仅作兼容参考；EA 已退役）

旧 EA 不是本系统的运行组件。本表只帮助实现/验收时理解“前端所依赖的旧协议行为”与原生网关的差别；
不要求为了复刻旧 EA 产品而实现其全部策略。

| 行为 | 旧 SyncTrade 实现（历史参考） | 原生网关设计 |
|---|---|---|
| 配对批准 | pair→pair_pending→MT5 图表点击 Allow | 默认正确码即发 token（自动）；可选手工模式待定 |
| 实时 bar 源 | MT5 原生当前 K 线（原始 OHLC） | command 50/51 报价聚合，且必须用历史 seed；是近似显示 |
| 历史源 | MT5 券商 7 周期原生历史 | 只能从 M1（command 102 subtype 9）聚合；D1/H4 成本高 |
| 成交历史 | 完整 command 101/105 + 对账 | 未实现；`history` 功能位关闭 |
| 成交结果精确对账 | MT5 历史订单/成交查询 | 只能靠同 request_id 的后续 command 55/35；无原生历史查询，存在缺口 |
| 账户模式 | MQL AccountInfo 直接读取 | 当前未解码；配置回退或只读 |
| magic/归属 | 默认只管理 InpMagic | 未设置 magic、未按 magic 过滤；当前仅按当前 symbol 范围/状态里的 ticket 管理（见 §6.12） |
| 单活动连接 | 是（拒绝额外升级连接） | 是 |

### 4.8 `history` 功能位与不宣告的原因

- 前端使用 `features.includes("history")` 的位置（已核对）：
  - `requestHistoryPage`（成交历史同步）、`loadOlderBars`（左翻页 range bars）、
    `requestReviewBars`（复盘 range bars）；
  - `localHistorySync`（自动成交历史续传）、`backfillBars`（近 7 天自动回填）、
    `localRangeSync`（区间同步入口）。
- 如果现在宣告 `history`，即使只实现 range bars，前端也会在 `history_ready` 后自动启动回填任务，并
  在开启自动续传时请求成交历史；我们还没有原生 command 101/105，这会显示错误或产生误导。初始
  7 周期 `bars` 不受该功能位限制，所以**首版只宣告 symbols/select_symbol**。
- 服务端仍实现并测试 range `bars`（本设计的 §5），但暂不通过 feature 暴露。要开放 `history` 需要：
  1. 原生成交历史（101/105）与分页/账户绑定/对账；且
  2. 评估 D1 range 的 M1 聚合成本与超时；或把前端拆成独立的 bars-range 位（需要前端改动，待确认）。
- 这是功能位策略，不是修改前端；但如果 lead 要求“现在就能左翻页/自动回填”，则必须另做决定。

---

## 5. 历史 K 线（M1 → 7 周期）

### 5.1 数据来源

- 只有 command 102 subtype 9 的 **M1** 历史请求当前已实现并被真实验证过（`bar_month_request`、
  `decode_bar_history`、`history_bars`）。请求按日历月向前翻页，时间与价格保持 broker 服务器
  墙钟；`decode_bar_history` 按时间升序且同时间戳保留后解码值。
- **不做**：假设 command 102 支持 M1 以外周期、从 MT5 终端/EA 读历史、把 D1/H4 当成可直接取。
  如果未来只读校准发现原生有直接周期请求，可作为优化；当前设计以 M1 聚合为唯一来源。
- 历史只包含 broker 实际返回的 M1；不要为缺失的周末/节假日/断档造 bar。D1/H4 没有 M1 的日期
  就没有该周期 bar。

### 5.2 聚合规则（时间与 OHLC）

1. 原生 M1 bar 时间 `Tb` 是 broker 墙钟秒（UTC 秒 + 当前 `server_offset_sec`）。
2. 周期 `tf` 的固定秒数 `p`：1m=60，5m=300，15m=900，30m=1800，1h=3600，4h=14400，1d=86400。
   **在 broker 墙钟上分桶**：`bucket_broker = floor(Tb / p) * p`（对 4h/D1 也是 broker 的本地 00:00/04:00
   边界；不是 UTC 边界）。这保证 D1/H4 与券商日/时段对齐。
3. 聚合：每个 bucket 的 open=首根 M1 open，high=max，low=min，close=末根 close，volume（=tick_volume）
   求和，spread 取首根、real_volume 求和（若使用）。按 `bucket_broker` 升序，去重覆盖。
4. **输出模式**：
   - 初始/实时 bar：`t_out = bucket_broker - server_offset_sec`（UTC 秒），给前端直接显示；
   - range bars：`t_out = bucket_broker`（broker 服务器秒），并带 `time_basis:"broker_server"`。
5. `server_offset_sec` 是当前观测偏移（`server_timezone_minutes*60`）。**历史夏令时**：用当前 offset
   换算所有旧 bar 在 DST 切换前后会有 1 小时级别误差；native sync 只给当前时区分钟，不提供历史
   DST 表。前端 range 模式同样用当前 `state.server_offset_sec` 减，因此 UI 一致地受此限制。文档
   和手动验证必须明说“历史偏移未证实的时段不能声称已校准 UTC”；不得编造历史 offset。
6. M1 时间本身已包含 broker 的墙钟；不要对 M1 再做“按 UTC 聚合”。D1/H4 不得用 UTC 日/4 小时
   重切；否则与券商日线不一致。

### 5.3 command 102 请求与翻转

- 请求 `bar_month_request(symbol, year, month, day)`，日期来自 broker 墙钟的一页 `before`；响应解码
  后按返回的 `oldest` 继续向前翻月，直到覆盖请求范围或没有更早数据。实现时把现有 `history_bars`
  的分页循环抽成可复用的 `fetch_month(session, symbol, year, month, day, ...)`；网关使用
  `NativeSession.request`（异步 Future），CLI 继续用旧的同步方法或同一 helper 的同步适配器。
- 每页/每月解码的 M1 同时用于所有 7 个 tf，**禁止每个 tf 重新拉同一月份**。每页记录实际返回时间
  范围；如果服务端返回跨月内容，按实际时间归并，不按请求月份盲信。
- 请求属于只读原生 command；不需要配对 token？需要网关已登录原生会话；不存在单独的 history token。
- 优先级：交易命令附近（EA 在 command/command_status 后把 history defer 1s）应暂停/降级历史抓取，
  避免阻塞交易回报；异步 actor 保证发送/接收仍可推进。实现可设一个 `history_defer_until`。

### 5.4 初始 7 周期、D1/H4 成本与首屏预算（重要）

前端在 `paired` 后按队列顺序请求：`1m, 5m, 15m, 1h, 30m, 4h, 1d`（`tfKeys` 顺序），每个
`bars` 请求 `limit=500`，有约 10s 的 `pendingHistory` 超时，之后才发下一个周期。

- 每月 M1 约 20–23 个交易日 × 1440 ≈ 29k–33k 根（取决于品种交易时段/节假日）。
- 初始 **D1 500 根**需要约 500 个交易日 ≈ 100 个交易周 ≈ **23–24 个日历月**（约 23–24 次月份请求、
  约 65万–72万根 M1 解码）；H4 500 根需要约 500×4 小时有效交易时段 ≈ **4 个月**（约 4–5 次请求、
  约 12万根 M1）；M1/M5/M15/M30/H1 多数落在当前月/前一月。
- 不做跨周期共享缓存时，7 个周期合计可能接近 30 次以上月份请求；必须共享。即便如此，冷启动到
  D1 的第 23–24 个月份仍可能要超过前端 10s 窗口。**首版接受冷启动 D1/H4 可能少于 500 根**（返回
  实际已取到的可用根数，另加一个前端不解析的 `partial:true` 诊断字段），并记录日志/文档；不得伪造
  500 根。后续若 lead 要求严格 500，需评估原生直接周期请求（只读校准）或更激进的后台预热/磁盘
  缓存；不要用阻塞 30s 换“完整”。
- 首屏数据量：每根 bar 的 JSON 约 50–75 字节；每 tf 500 根约 30KB，7 个周期合计约 200–250KB，
  每个响应单条 <1MiB；前端串行，服务端输出队列压力可控。range 2000 根单条约 120–160KB。
- 建议 `initial_deadline_sec` 比前端 10s 略小（如 8s）；到期返回已算出的根数（若一根都没有返回
  `HISTORY_UNAVAILABLE`，让前端显示 warning 并继续下一周期）。这是避免前端超时后浪费后续结果的
  唯一方式。D1 可能得到部分根数；UI 不会自动重试，下次配对/刷新可继续利用内存/预热缓存。
- 可选的预热：在原生登录成功或配对时，后台为当前 symbol 预取覆盖 7 周期（尤其 D1）的月份。它会在
  用户打开图表前开始填充缓存；需要注意带宽和交易优先，必须在交易命令时让位。是否默认开启作为
  配置项，至少提供开关。预热不能改变 `BARS_BUSY` 语义（内部预取不算显式 bars job）。

### 5.5 缓存策略

- 按 `(symbol, broker_year_month)` 缓存 M1 页，**只有有限个最近月份**保留原始数据；每取到一页就：
  1. 累积/更新该 symbol 的 7 个 tf 派生缓存（每个 tf 最多 3000 根，和前端上限一致）；
  2. 把当前周期/当前 bar 的 seed 状态更新；
  3. 丢弃超过预算的旧原始月份（可在 range 需要时重取）。
- 为 D1/H4 的初始 500 根，需要跨 23+ 个月的 M1，但不需要同时把所有 70 万根保存在内存：边取边聚合；
  只保留最近 2 个月左右原始 M1 用于 M1/短周期请求与实时 seed。派生 tf 缓存（3000 根/周期）足以
  支撑图表；不够时再取月份。
- 缓存是内存的、随原生会话/进程生命周期；不写账户或 token。是否后续加“非凭据的行情磁盘缓存”是
  性能项，不属于首版必需；若加，需独立配置/清理策略并与凭据严格隔离。
- 缓存 key 与 invalidate：
  - symbol 改变：每个 symbol 独立缓存，不清其它 symbol；当前 live builder 切新 symbol；
  - 账户/epoch 变化：整个原生会话重建，缓存只能保留与账户无关的行情数据（建议直接清空，避免
    symbol 集不同/不同券商品种混用）；
  - 新的 command 55 symbol info（kind 7）数字精度/规格更新：失效该 symbol 派生缓存并重新聚合
    seed，防止 digits 变化导致价格错误。
- 上限：每 symbol 7×3000 根、月缓存有界、单次 range 最大 200/2000 根。显式 bars 作业与预取共享
  同一 worker，不并发多个 command 102（避免潜在 broker 限制与流塞满）。

### 5.6 range 模式（实现但先不暴露）

- 严格按 EA 语义校验：`from_server/to_server` 必须同时存在/为整数 broker 秒、`from>=1`、
  `to>=from`、`(to-from)/period+1<=2000`、`limit 1..2000`（缺省 2000）；初始模式 `limit 1..500`
  （缺省 300）且 `symbol` 必须等于当前选择。
- `aligned_from = from_server - from_server % period`（整数，broker 秒）；取 `[aligned_from, to_server]`
  的聚合 bars。响应 `range` 仍是**原始** `from_server/to_server`；`time_basis:"broker_server"`。
- 取数月份范围由 `aligned_from` 到 `to_server` 决定；D1 的大窗口可能需要很多月份。若显式 range 的
  月份数超过可接受上限（建议可配 36 个月）或无法在超时前完成，返回
  `HISTORY_UNAVAILABLE`（`"MT5 history is not ready for this range"` 或
  `"Requested range exceeds limit; split it into smaller windows"`）；不得静默截断。前端
  `loadOlderBars` 只对两条特定文本继续向前探测。
- 当确认完整窗口内确实没有 M1/目标 bar 时（已取完窗口月份且无数据），可带
  `confirmed_empty:true`；否则不得标空冒充确认。原生聚合判断“MT5 历史起点更晚”并不像 EA 直接
  `CopyRates` 那么确定，文案需保守：无法确定是历史缺失/未加载时用 `"MT5 history is not ready for
  this range"`；能确定请求范围早于最早可得月份时用 `"MT5 history starts later than the requested
  range"`。
- range 请求可指定非当前 symbol；但首版不宣告 history，正常 UI 走不到；测试直接调用 service。
  `select_symbol` 与正在运行的显式 bars 冲突时发 `SYMBOL_CHANGED` 给旧请求（不返回旧 symbol 数据）。

### 5.7 实时 tick/bar

- **来源**：实时 tick 来自原生 command 50/51 订阅；实时 bar 由这些 quote 事件聚合得到，**不靠轮询
  command 102**。原生行情是 bid/ask（以及可能的 last/volume）而非逐笔成交流；因此：
  - tick 的 `bid/ask` 直接来自 `quote_prices`；`time/time_msc` 由 quote 的 broker 时间减 offset；
  - live-bar 的价格使用 **bid**（缺失时 fallback ask；没有 last 时不要编造）；MT5 历史 bar 在
    broker 数据中可能是 bid 口径，但无法在当前协议层证明一致，**实时 bar 是近似显示**；
  - tick_volume 用事件计数/近似增量；不是券商逐笔成交量，文档和 UI 语义要清楚。历史 bar 的
    `tick_volume` 来自 M1 数据，是真实的 broker 字段；两者当前蜡烛在合并时可能跳变，这是限制。
- **seed 约束**：每个 tf 的 live builder 在首次推送前必须已由历史（或从当前桶开始起算的完整 M1）
  初始化当前 bar；没有 seed 时只更新内部状态/不推 `bar`。当该 tf 的初始 `bars` 响应到达时，用
  该响应的最后一根（若属于当前桶）seed；否则用能覆盖当前桶的历史聚合 seed。避免前端把未 seed 的
  不完整 bar 覆盖历史（见 §1.4）。
- 更新逻辑：quote 时间 `Tb` → 各 tf 的 `bucket_broker`；若同一桶，按 bid 更新 high/low/close（open
  用 seed 的 open，新桶时用首个价格），volume 增量；若新桶，先结束旧 bar，再开新 bar（open=首 tick），
  只有已 seed 的 tf 才推。每个 tf 独立节流（默认 100ms，可配）；值无变化不推。
- 节流/背压：tick 默认 100ms、bar 默认 100ms（可配 50–1000）；WS 输出积压大时先跳过 tick/bar，
  再考虑关闭；不可丢 command_result。订阅的行情 event 时间若来自很久以前（如 command 51 历史
  快照），不要据此凭空生成当前 bar；以当前桶/seed 为准。
- 选 symbol：切换时停止旧 symbol 的 tick/bar 推送、重置 live builder 到未 seed 状态、清空当前订阅
  （或订阅新 id 并过滤旧 id）；初始 7 周期 bars 完成后开始按 tf 推送。旧 symbol 的 bar 绝不能
  在切换后发给前端。
- 历史/实时可能不一致：收盘后的历史 K 线以 broker M1 聚合为准；实时显示可能因报价源、成交量近似、
  省略 seed/掉线等出现偏差。不得把实时 bar 写回云端或冒充权威历史；本设计只作显示/交易票参考价
  （下单仍以桥接命令的 live quote 做校验）。

### 5.8 历史错误语义

| code | 触发 | 前端行为 |
|---|---|---|
| `BARS_REQUEST` | tf/symbol/request_id/limit 不合法 | 初始队列显示 warning 并继续下一 tf（bootstrap 错误） |
| `BARS_RANGE` | range 字段/范围槽超限等 | 调用方 reject（range） |
| `BARS_BUSY` | 已有显式 bars 任务 | 同上；前端按错误处理 |
| `HISTORY_UNAVAILABLE` | 没有可用历史/超时/聚合不足 | bootstrap 按文本给提示并继续；range 的 loadOlderBars 仅两条特定文本重试 |
| `SYMBOL_CHANGED` | 切换 symbol 取消旧 bars | 旧请求被丢弃，前端重试新 symbol |
| `HISTORY_*`（未来） | 成交历史未实现或 busy | 只在本设计未宣告 `history` 时不会由前端发起 |

失败时保留已取得的缓存（可用于后续）；不把部分结果谎报为完整；延迟错误也要带正确 request_id。

---

## 6. 订单：从前端字段到原生交易、幂等与结果

### 6.1 原生 trade 记录基础

所有动作最终调用 `mt5native.build_trade_record(**fields)` 构造 800 字节 record，`MT5Session.send_trade`
做 TLV85 HMAC 签名/压缩发送。字段与 `native_trade.py` 已验证路径一致，偏移不能改。`request_id` 是
正 32 位整数；`volume_units` 是 1e-8 lot（0.01 lot = 1,000,000）；`price/sl/tp` 是 broker 价格；
`fill_policy` 与 `trade_type` 见下。`order_type` 0=buy/1=sell；pending 的 2–7 为 limit/stop/stop-limit。

### 6.2 前端实际 command 字段（从代码提取）

`localTerminal.command(action, payload)` 总是附加：`type:"command"`、`command_id`（UUID，前端生成）、
`action`、`expires_at_ms: floor(Date.now() + clockOffsetMs + 10000)`，以及
`token/account_id/server/epoch`。它**不发送** `OrderTicket` 的 idempotency key、magic、comment。

- `market`（`localSubmit.submitMarketOrder`，`OrderTicket` 生成）：
  `{"symbol":"XAUUSD","side":"buy|sell","volume":0.01,"price":0,"sl":1.0,"tp":1.1,"deviation":20}`
  （`sl/tp` 未开启时是 0；price 对 market 恒为 0）。
- `limit`：同 market 但 `price` 为非零委托价。
- `stop`：同 limit（前端只有 STOP，没有 STOP_LIMIT）。
- `close`（`LocalTradePanel`）：`{"position_ticket":"<ticket string>","volume":0}`；UI 只发全平
  （volume=0）；部分平仓字段存在但 UI 未暴露。
- `cancel`：`{"order_ticket":"<ticket string>"}`。
- `modify`：`{"ticket":"<position ticket string>","sl":number,"tp":number}`；两者均显式发送，0 表示清除；
  这是持仓 SL/TP 修改，**不是挂单改价**。
- 没有任何前端的 `received`/`modify_order` 动作；前端 `LocalTradePanel` 的按钮只按
  capabilities `close/cancel/modify` 显示，`OrderTicket` 按 capabilities `market/limit/stop` 显示。

### 6.3 动作 → native 映射

| 前端 action | native 构造 | 字段 |
|---|---|---|
| `market` | `build_market_record` | `trade_type=sym.execution_mode+1`；`order_type=0/1`；`fill_policy=fill_policy_for(sym, trade_type)`；`symbol/digits/volume_units/stop_loss/take_profit/deviation/comment`；price 0 |
| `limit` | `build_pending_record` | `trade_type=5`；`order_type=2`（buy-limit）或 3（sell-limit）；`fill_policy=2`（RETURN）；`price` 必填；SL/TP；expiration 0/GTC |
| `stop` | 同上 | `order_type=4`（buy-stop）或 5（sell-stop）；其余同上 |
| `close` | `build_close_record` | `trade_type=sym.execution_mode+1`；`order_type=1-position.kind`；`position_ticket=position.ticket`；`volume_units`（0=全平）；`fill_policy=fill_policy_for(sym, trade_type)`；symbol 取当前 state 的持仓 symbol |
| `cancel` | `build_cancel_record` | `trade_type=8`；`order_type=order.kind`；`order_ticket=order.ticket`；`fill_policy=fill_policy_for(sym,8)` |
| `modify` | `build_modify_position_record` | `trade_type=6`；`order_type=position.kind`；`position_ticket=position.ticket`；SL/TP 显式；`fill_policy=fill_policy_for(sym,6)` |

补充：
- `request_id` 不使用 `command_id` 字符串；见 §6.4。
- `stop-limit`（types 6/7）与 `modify-order`（trade_type=7）已有 CLI builder；
  `native_trade.py` 的 `modify-order` 可保留给离线/未来；前端没有字段，不开放为 capability/action。
- `deviation`：前端固定 20；写入 record 字段（整数，默认 20）并做 0..20 的校验（与 EA 一致；上限可配）。
  已验证的 `native_trade` market 记录未设置 deviation 的仍是 0，需要把这条新映射加入离线哈希测试。
- `comment`：建议统一 `comment = "tpn:" + command_id[:26]`（最多 30 个 ASCII/UTF-16 单元，字段 64 字节）；
  EA 用 "tpl:" 前缀。只用于显示/审计，不用于归属判断或对账。是否写 comment 可配置；保持与记录测试
  的已知向量差异有测试覆盖。
- `expert_id`/magic：首版保持 0（与现有 CLI 行为一致），不擅自设置未验证的 magic；风险/归属见 §6.12。
- `fill_policy_for` 采用现有 CLI 规则：pending 恒 RETURN；market/close 按 execution_mode/filling_flags。
  如果遇到原生不支持该填充策略的品种，不要换策略重试；拒绝并说明。EA 的 SetFill 逻辑可作后续校准参考，
  但修改已验证记录的行为必须先有只读/模拟验证。

### 6.4 `command_id` → `request_id`

- 外部 `command_id` 是 8–64 位 ASCII `[A-Za-z0-9_-]`（前端 UUID 合法）。内部 `request_id` 是 1..
  2,147,483,647 的正整数，写入 record[0:4] 并由 TradeResult echo。两者不能混用。
- OrderService 为每个新的 command_id 生成新的 request_id（CSPRNG/递增，检查不与 journal 中已有
  request_id 及 in-flight 冲突），在 journal 中持久化映射。重复的同一 command_id **不再生成新
  request_id，也不再发送**；直接返回缓存结果。
- 不能从 command_id 直接 hash 成 request_id（碰撞/不可追溯）；不能用 `command_id` 字符串塞入 int 字段。
- 重启/恢复后已有映射保留；不重放。新 command 的 request_id 必须避开 journal 中所有历史 id。

### 6.5 幂等 journal（持久、无凭据）

- 路径：`state_dir/commands-<account_key>.journal`（默认目录由 gateway 配置；实现时加入 `.gitignore`
  或放到仓库外；测试用临时目录）。`account_key = sha256(server + "\n" + account_id)`，不把明文
  账号作为文件名。文件/目录锁独占，第二个进程打开失败则 journal 不健康、交易关闭；不得删除或覆盖
  另一个进程的日志。
- 格式建议 JSONL（每行一个命令状态）或等价的事务格式；字段：
  `command_id, fingerprint, action, request_id, state, order, deal, volume, price, retcode, partial, error,
  created_ms, updated_ms`。**不写 token、密码、配对码、原始 WS 报文、完整账户/服务器明文**。结果中的
  account identity 在发 WS 时用当前会话重新包装（EA 的缓存结果也这样干）；不得在 journal 中存旧 token。
- 指纹：与 EA 一致的规范字符串 + SHA-256，用来区分“同 command_id 同参数重放”和“同 ID 不同参数冲突”。
  EA 的字段为：
  `action|side|symbol|volume(8位小数)|price(12位)|sl(12位)|tp(12位)|deviation(0位)|position_ticket|
   order_ticket|ticket|expires_at_ms(0位)`；注意 **expires 也进指纹**（EA 行为，重发若改过期时间会冲突）。
  JSON number 先规范化成固定精度；`side`/符号/票据按前端语义；数值参与指纹前做有限性/整数检查。
- 状态集合：`intent`（已写意图、未出结果）、`submitted`、`completed`、`rejected`、`uncertain`。
  外部 `command_result` 不接受 `intent`（映射为 uncertain 的结果文案，见 §6.10）。容量上限 10000 条
  （EA 语义）：满了拒绝新命令、不自动删除；需要人工审查。journal 写失败/损坏/锁失败 → `read_only`
  `block_reason:"journal"`，停止新交易（只读行情/历史仍可用）。**不得**删除 journal 来重试未知结果。
- 写入顺序（每个新命令）：
  1. 校验通过后生成 request_id/指纹；
  2. 追加 `intent` 并 `fsync`；失败 → 不发送，返回 rejected；
  3. 发送前再次校验 deadline/账户/权限/journal 健康（EA 也这么做）；
  4. 只发一次 `send_trade`；写回结果状态并 `fsync`；
  5. 如果结果写盘失败：保留内存结果、把 journal 标记不健康、关闭新交易；绝不重发。
- 启动恢复：读 journal；`intent`/`submitted`（以及可视为非终态的）→ `uncertain`，写入恢复说明；
  `completed`/`rejected` 保留；不改写指纹。恢复后不自动产生任何交易。服务端重启/原生断线同样不能
  绕过该规则。
- “同一 command_id 相同指纹”：返回已有结果（按当前 epoch/identity 重包装），即使其 `expires_at_ms`
  已过期也不再发送/不改状态；“不同指纹”：用 `command_result rejected` +
  `"COMMAND_ID_CONFLICT: id was used with a different payload"`（EA 实际行为；前端可在本页显示）。
  未知 id 的 `command_status` → `not_found`，不产生 intent。
- `fingerprint` 不包含 `command_id`（它是索引）但包含上述全部交易参数；不包含 token/账户（journal
  按账户文件隔离）。不同账户文件之间不共享去重域；同账户的多次登录共享（除非文件损坏/删除，删除是
  人工行为且应被禁止）。

### 6.6 发送循环与结果等待

- OrderService 事件循环处理：`submit`、`status`、TradeResult 批次、超时/间隔检查、journal 结果回写。
- 每账户同时只允许一个**尚未出首结果**的 trade send（EA 的 UI 也阻止并发未决命令；服务端事件循环
  简单串行即可）。新 submit 在已有 awaiting 时仍可校验/入队，但不要并发发两个 trade；可按顺序处理或
  在 UI 已阻断下拒绝（本设计建议：保留 EA 行为，不做额外拒绝，但串行 worker 逐条处理）。
- 发送后登记 `awaiting[request_id]` + 收到首个 TradeResult 截止时间（默认 30s）与 monotonic 预算；
  `send_trade` 抛错 → 立即 uncertain（可能已部分写入连接；不重发）。
- 收到 TradeResult：
  - 按 request_id 找 command；不在 awaiting/journal 里则忽略（或记录事件，不推断其他命令）。
  - `retcode` → state（§6.8）；写 journal 状态/order/deal/volume/price/error；
  - 发 command_result 给 origin 仍有效的连接；强制 snapshot。
  - 如果 state 是 `submitted`/`uncertain`，保持可继续接收后续同 request_id 的 TradeResult；后续若
    terminal 则更新并再次发送 command_result（同一 command_id）。“同一 command_id 的重复结果”不
    是重发指令；只是状态更新，前端允许覆盖 uncertain。
  - 若 state 已 completed/rejected，忽略同 request_id 的更晚结果（或仅记录），不得把终态改回未知。
- 结果到手前不可发送任何其他已入队 trade？可按串行顺序；如果新命令在 await 期间到达，服务端等待或
  拒绝；前端在 unresolved 时不会发。超时后 await 清除，但 journal 状态可能是 submitted（保持）或
  uncertain（无首结果）。不自动补发。
- 500ms 间隔：在真正发送（journal intent 后）前维护 `last_trade_send_monotonic`；若距上次发送
  <500ms，拒绝该命令（`command_result rejected`，error 说明等待 500ms），不发送；被拒绝不更新
  last 时间。该检查应在收到命令/排队时与发送前各做一次（避免排队绕过）。测试用假时钟。
- `expires_at_ms`：接收时以网关 UTC ms 校验 `deadline > now && deadline <= now+30000`；在 journal
  写盘后、发送前用单调已耗时再次校验（时钟回拨不能续命）；过期则不发送、记 rejected。
- 连接断线/发送失败/网关崩溃后的规则见 §6.10；**结果未知绝不自动重发**。

### 6.7 命令校验（首版实现的最小集合）

按顺序尽可能与 EA 对齐；不能通过校验的命令一律不发送，按协议返回 `command_result rejected`（或
格式级 `error`；见 §4.3）：

1. 已有 command_id 查找（重复/冲突优先于重新校验）；
2. 交易开关/只读/账户稳定/journal 健康/账户类型；capabilities 包含 action；
3. `command_id` 格式；顶层只允许 `type,token,account_id,server,epoch,command_id,action,side,symbol,
   volume,price,sl,tp,deviation,position_ticket,order_ticket,ticket,expires_at_ms`；
4. 数值字段必须有限、整数约束（deviation/expires）；volume/SL/TP/price 的 0/正约束；
5. 到期/未来 30s 校验；500ms；
6. symbol 范围：开仓的 `symbol` 必须等于当前 selected；close/cancel/modify 的目标 symbol 必须等于
   当前 selected（EA 也是只允许当前 symbol；原生按 state 中 ticket 的 symbol 检查）；不允许其它品种
   注入执行参数；
7. 价格/手数：参考 symbol 的 `volume_min/max/step`（native units 换算）、`digits`、`tick_size`、
   `point`、`stops_level`、`freeze_level`（可用时）；手数网格/最小最大；价格在 tick grid；SL/TP 与
   方向的正确侧和最小距离；pending 委托价在正确侧；pending 价格偏离中间价不超过本地阈值（若配置）；
8. 市价/挂单/平仓/修改/撤单的动作专属条件；修改必须显式提供 sl 和 tp（0 清除）；
9. 最新 quote 必须存在（bid/ask>0）；市价点差上限（可配，建议沿用 EA 的 100 points 语义，默认开启
   或明确关闭？）；没有 quote 不下单；
10. 净额账户特殊限制（见 §6.11）；只读账户/原生 `account_read_only` 一律拒绝；
11. `OpeningAllowed`：原生不设额度，但可保留“净额账户同品种已有持仓/挂单”规则；不设风险账本额度；
12. 填充策略选择；无可用填充策略则拒绝（不重试）；
13. 写 journal intent → 重检 → 发送。

价格/报价校验必须在 action 分支之前做，避免把市价单的 price 0 当成非法；EA 正是按 action 分分支。
`price` 对 market 可缺省/0；close 不应接受用户价格；cancel 不需要价格。SL/TP 对 close 不使用。
`position_ticket`/`order_ticket`/`ticket` 必须是十进制字符串；不得用数字精度丢失的 JS number 传输
（前端已使用 String）。如果持仓/挂单在 state 中已不存在：明确 rejected，不发送。state 可能滞后，
以券商最终结果为准；无可用的“发送前强制重新 sync”当前不实现（见 §6.13）。

### 6.8 retcode → 外部 state（与既有 tongpin-local 契约/前端状态语义对齐）

| retcode | 条件 | state |
|---|---|---|
| 10010 | fill_policy == RETURN | `submitted` |
| 10010 | 其它 fill_policy | `completed`（partial=true） |
| 10009 或 10025 | 任意 | `completed` |
| 10008 | 任意（但 pending 动作另判） | `submitted` |
| 10008 | action ∈ limit/stop（挂单放置成功） | `completed`（EA 特意将挂单放置完成；不等待其成交） |
| 0、10011、10012、10031 | 任意 | `uncertain` |
| 其余（10004、10006、10007、10013–10046 等） | 任意 | `rejected` |

- `partial` 字段建议 `retcode == 10010`（EA 的 CommandResult 这样写）；`ok = state in
  ("completed","submitted")`。
- `10012 TIMEOUT`/`10031 CONNECTION`/`0` 是未知而非明确拒绝；不能换 ID 重发。`10004 REQUOTE`/10006
  REJECT 等明确失败为 rejected。
- **无 TradeResult、发送异常、原生断线**：`intent`→`uncertain`，不重发。已 `submitted` 的挂单放置/
  市价单在断线恢复后不能自动重放；启动时 submitted→uncertain。
- 原生协议与 EA 的同步 `OrderSend` 差异：EA 收到一次结果后会用 MT5 历史对账；原生只能依赖后续
  command 55/35 TradeResult 的 request_id 精确匹配（无 command 101 历史时）。`submitted` 的
  成交终态可能无法自动得知；`command_status` 只能返回 journal 现有状态，不能从“没有持仓”推断
  成功/失败（EA 也明确禁止这种推断）。该缺口记入 §6.13 和 lead 验证项。

### 6.9 command_status

- 请求鉴权后按 command_id 查找当前账户 journal：
  - 命中：返回 `command_result`（当前状态 + 当前 epoch/identity/server_time_ms）；若处于 intent→
    外部用 uncertain 文案；若 submitted 可保持；不产生新的交易发送。
  - 未命中：`command_result` state=`not_found`, ok=false, error=`"No durable intent found; do not
    automatically resubmit"`；绝不据此自动重发。
- 查询不改变原命令的 fingerprint/终态；可在后续收到精确 TradeResult 时更新。 EA 会用历史订单精确
  核对后更新；原生首版不实现该历史查询，不把状态快照/票据模糊匹配当作证据。
- `command_status` 的响应在前端按现有 command 的 account/server 匹配后才会更新本页列表；一个旧
  epoch 的 journal 结果重新包装为当前 identity 返回，但前端新页面没有旧 command 列表，无法据此
  自动重发。

### 6.10 “结果未知不重发”清单

必须测试并文档化的行为：

1. WS 断开/刷新：前端的未决命令会变 uncertain 并保留在页面内存/清空；服务器不重发。重新连接必须
   重新配对；没有“恢复交易会话”。
2. 网关重启：journal 的 `intent`/`submitted` 恢复为 uncertain；不重放。启动后仅提供状态查询。
3. native 断线：等待中的 intent 转 uncertain；已发送的 submitted 不重发；没有自动重连（密码已清）。
4. 发送调用抛异常：记 uncertain（不能确定是否已到达 broker）；不生成新 request_id、不改 command_id
   重试。
5. 500ms/过期/校验拒绝：不发送，记录 rejected；不消耗/更改已成功命令。
6. `command_status` 未知：not_found；不触发任何发送。
7. 重复 command_id：相同指纹返回缓存；不同指纹 rejected（冲突）；不发送。
8. 跨刷新同参数的“人工再点”不是同一个 command_id：服务端无法去重（见 §1.4）；必须在页面提示/
   文档中说明“结果未核实时不要重新下单，先查询/在 MT5 核对”。这是前端限制，不能以服务端 journal
   悄悄实现幂等来掩盖。

### 6.11 capabilities 与账户模式

- 交易关闭/账户未知/日志不健康：`capabilities=[]`，`read_only=true`，`trade_enabled=false`。
- 对冲（hedging）且交易开启：建议
  `["market","pending","limit","stop","close","cancel","modify"]`（`pending` 是 EA 兼容标签；前端只
  用 market/limit/stop/close/cancel/modify）。可按配置关闭 pending（则不含 limit/stop/pending）。
- 净额（netting）：
  - 必学 EA 的约束：默认（`netting_manage=false`）只允许没有同品种持仓/挂单时的市价开仓，避免反向
    “开仓”实际平掉用户的净额仓；`close`/`modify` 和创建可能影响未来净持仓的挂单需要显式
    `netting_manage=true`。原生首版如果无法完整实现这些检查，就在 netting 下只给 `market` 并在
    每次市价开仓前检查 state 无同品种持仓/挂单；`netting_manage=true` 需 lead 授权并验证。
  - `netting_manage` 字段与 `canManage` 前端逻辑对应；不要设置 `unrestricted=true` 来绕过净额限制。
- `quota_unrestricted=true` 仅表示无账户类型/本地额度门槛；不表示可以跳过 journal、券商校验、
  500ms、价格/手数/止损规则。`real_trading` 只反映账户模式与交易许可，前端用它来决定实盘确认 UI。
- `capabilities` 由 `Gateway.policy()` 集中计算；不能在 command handler 与 identity 中各自维护两套。
- pending（limit/stop）的支持依赖原生 order_type 2–5 路径；stop-limit 不在前端，不加 capability。

### 6.12 归属/范围策略（首版建议，需 lead 确认）

- **首版按当前 selected symbol 限制所有交易动作**（开仓 symbol==selected；close/cancel/modify 的
  目标 symbol 必须==selected）。这来自 EA 的 `symbol!=g_symbol` 拒绝，也避免在本 UI 中误操作未选中
  品种。前端仍会在“管理持仓与挂单”中显示账户所有 symbol 的持仓/挂单；对非当前 selected symbol
  的按钮会被服务端拒绝，与 EA 行为类似。
- **首版不按 magic/自有仓位过滤**：原生交易记录沿用 CLI 的 expert_id=0；任何当前 symbol 的 ticket
  只要是 state 中的真实持仓/挂单都可以被 close/modify/cancel。这与 EA 默认
  `InpManageOwnMagicOnly=true` 不同，范围更大；风险是手动/其它策略的当前品种仓位也会被本地页面
  管理。若 lead 要求同 EA，默认应改为“只管理网关自己创建的 ticket”：需先验证 expert_id/magic 字段
  可靠写入，并在本地持久映射 ticket↔command；否则不能声称拥有归属。不要用 comment 模糊匹配
  ticket 来证明归属。
- 正确性优先：close 全平时使用 state 的当前 volume；别的设备已改过 volume/已平仓时可能得到
  broker reject 或只平掉旧数量。**不得自动重试**；不按 symbol “全平”；不根据“没有持仓”推断命令
  未执行（EA 同规则）。如要实现发送前 fresh sync/读历史，见 §6.13。
- `select_symbol` 在存在未决命令时拒绝；前端 `localTradeAccess` 也会因 unresolved 锁定按钮。首版
  接受 EA 的这一规则。切换 symbol 不撤单/不平仓。

### 6.13 原生协议缺口与对账

- 当前没有 command 101/105 的历史成交/订单状态查询；没有 MT5 `HistoryOrderSelect` 等价物。
  因此：
  - `command_status` 不能像 EA 的 `ReconcileCommand` 那样用“精确 broker order/deal 的历史状态”更新
    终态；只能依赖后续 command 55/35 的 request_id 精确结果。
  - 市价/挂单的 `10008 submitted` 后，若 broker 不再推同一 request_id 的后续 TradeResult，状态会
    停在 submitted/uncertain；前端最终显示不确定并阻止本页后续下单。用户需在 MT5 手工核对或刷新；
    服务端不会使用“没有持仓/没有挂单”推断成功/失败（正确，但可能长期未决）。
  - 状态缓存由 command 55 kind 31/33/7/19 更新；**外部设备操作是否实时推进 command 55** 尚未验证
    （README 已列出未验证项）。如果推送不及时，state 可能滞后，ticket/volume 校验可能用旧数据；
    下单仍以 broker 结果为准。需要 lead 做只读验证并评估是否增加可在原生长连接上请求的 resync
    （command 12 复用）或另一个只读会话；在这些未验证前不能宣称“下单前总是权威状态”。
- 可选改进（不阻塞首版，需单独验证）：只读校准 command 101/105 并实现精确对账；验证 live resync；
  为命令 journal 增加更细的订单票映射。任何新增历史查询都不得自动重发交易。

---

## 7. 登录页、配对、token/epoch 与 Origin

### 7.1 流程

1. 用户打开 `http://127.0.0.1:18910/`，选择 `native_servers.json` 中的服务器、输入自己 MT5 数字
   登录号和密码，POST `/api/connect`。密码只在内存用于这次原生登录，登录成功后立刻清除并替换页面
   密码输入框；不落盘、不记录、不返回。
2. 登录成功后 18910 页面显示现有账户/持仓/挂单，并新增配对区：8 位码、剩余有效秒数、状态
   （等待/已配对/锁定）。“刷新/重新连接”不自动改变当前配对码（除非码过期/连接关闭/用户重新登录）。
3. 用户打开本地交易台 `http://127.0.0.1:18900/chart/`，在“连接 MT5”对话框输入 18910 显示的 8 位
   码并点连接。前端先 `POST /api/mt5/device/resolve`（已被登录的网站 session）；未知码返回
   `kind:"unknown"` 后它打开 `ws://127.0.0.1:18765/ws`，子协议 `tongpin-local.v1`。
4. 18765 握手后立即发送 `hello`（只公共元数据）；前端进入 `pairing`，发送 `pair`。网关校验 Origin、
   Host、子协议、单连接、当前原生会话、配对码/尝试次数/有效期；成功后（默认自动）生成一次性的
   64-hex token，绑定本连接和当前 `(instance_id, epoch, account, server)`，发送 `paired`（含
   identity）后立即发送 `snapshot`。前端进入 `connected`，发送 `snapshot` 并开始 7 周期 bars 队列。
5. 配对成功后当前码标记已用并隐藏；WS 连接关闭后清除 token、生成新码；18910 页面在下一次 poll
   显示新码。图表必须用新码重新配对；旧 token 不可用。
6. 失败：错误码驱动 18910/前端显示。错误码/次数/到期行为见下。前端不会自动重试配对（`pairLocalMT5`
   每次只发一次）；失败后 socket 由前端关闭，下一次需要新握手。

### 7.2 配对码细节

- 8 位十进制数字，CSPRNG（`secrets.randbelow(100_000_000)`，zfill）；仅在当前原生会话内存存在；
  不写日志/文件。没有会话时没有可接受码。
- TTL **120 秒**；最多 **5 次 pair 尝试**（每次收到合法 pair 报文计数，包括正确码；与 EA 一致）；
  达到上限则 `PAIR_LOCKED`，到 TTL 到期后轮换。成功的码立即失效。
- 过期且无已配对连接时自动生成新码（18910 轮询或 WS pair 检查时懒生成）；已经配对时不再显示/接受
  配对码。WS 连接关闭（已配对或未配对）后，若没有其它连接，生成新码；与 EA 的 `LocalClosed` 一致。
- 错误：错误码 `PAIR_CODE`；码过期/尝试满/已用 `PAIR_LOCKED`；当前连接已有授权
  `PAIR_REVOKE_REQUIRED`；手动模式另一 pending `PAIR_BUSY`；拒绝 `PAIR_REJECTED`。不返回“码是否正确”
  以外的账户信息。禁止用 8 位码做任何生成 token 以外的用途。
- 前端图表输入的码从 18910 来；二者不同源（18910 vs 18900），网页不能跨 origin 读取。不要为了方便
  把 code 暴露在无鉴权接口/日志/URL。

### 7.3 自动配对 vs 手工批准（决定）

- **首版自动配对**：在满足以下全部条件时，正确码直接签发 token：
  1. 浏览器 Origin 在允许集合内；Host/Sec-WebSocket-Protocol 正确；当前无其它活动连接；
  2. 当前有活跃的原生登录会话、配对码未过期、尝试次数未满；
  3. 输入正确的一次性 8 位码。用户已在本机 18910 页面登录券商，并在图表页主动输入码；18910 页面
     就是本机授权界面。
- 不自动做的事情：不因为 18910 已登录就自动给任何网页 token；不接受无码连接；不在 WS 断开后自动
  恢复 token；不在新登录后沿用旧 token/epoch；不自动从云端获取 code。
- 安全边界：当前图表 `MT5Connection` 的 `pair_pending` 文案写“请回 MT5 图表允许”，没有 MT5 图表；
  自动配对避免误导并满足“不改图表 UI”。如果 lead 要求第二次本地点击，需要：18910 页面增加
  pending 允许/拒绝按钮与状态；`pair_pending`/`PAIR_REJECTED` 流程；并且必须处理图表错误文案
  （否则 UX 不正确）——这是待确认的前端/文案改动，不在本次允许范围。
- 自动配对不降低对 8 位码、Origin、单连接、epoch、token 绑定和 120s TTL 的要求。

### 7.4 Origin / Host / 握手白名单

- **WS Origin** 必须精确匹配允许集合，不做通配、不匹配前缀、不把 `Origin` 缺失当作合法：
  - 默认：`https://sync-trade.top`（与 EA 默认一致；生产网站）、
    `http://127.0.0.1:18900`、`http://localhost:18900`（目标本地交易台，`window.isSecureContext` 成立）。
  - 若站点用其它主机/端口，由 `--allowed-origin` 逐项加入；默认不允许公网 HTTP 源、LAN IP、文件
    协议、`null` origin。
  - Origin 只负责“哪个网页”，不能替代配对码/本机授权。不要 CORS 通配。
- **Host** 精确为 `127.0.0.1:<ws_port>`（默认 18765）；只绑定 IPv4 回环，不绑定 0.0.0.0/局域网。
  `localhost` 连接不作为默认（前端 URL 固定 127.0.0.1）；若允许需显式扩展 Host 白名单，但协议原文
  要求 127.0.0.1，本设计保持精确。
- **Sec-WebSocket-Protocol** 必须包含 `tongpin-local.v1` 并在响应中选它；拒绝缺失/其它子协议。
- **握手**：HTTP/1.1 GET /ws、`Upgrade: websocket`、`Connection: Upgrade`、`Sec-WebSocket-Key`、
  `Sec-WebSocket-Version: 13`、5s 超时；不协商扩展/子协议以外的能力；非 GET/错误路径拒绝。
- 18910 HTTP 的现有同源检查（POST Origin 精确为本端口）继续；CSP、Referrer-Policy、no-store 保留。
  不要把 18765 的 Origin 白名单复制成 18910 的 CORS 允许；它们独立。

### 7.5 token / epoch / 会话生命周期

| 对象 | 生成/作用域 | 失效 |
|---|---|---|
| 18910 登录 token | 每次 POST /api/connect 成功 `secrets.token_urlsafe(32)`；只给该登录页 Bearer | 新登录替换、/api/disconnect、空闲淘汰、服务器关闭；页面刷新即丢失 |
| 18765 配对 token | 每次配对成功 `secrets.token_hex(32)`（64 hex）；绑定当前 WS 连接、instance、epoch、account、server | WS 关闭/新配对/`revoked`/原生会话关闭/新登录/epoch 变化；绝不写盘/日志/URL |
| `epoch` | 每次成功原生登录的新 CSPRNG 32-hex；当前会话事件和所有已认证响应携带 | 会话关闭/新登录/原生断线；旧 epoch 认证失败 |
| `instance_id` | 网关进程启动 CSPRNG 32-hex；hello/paired/identity 携带 | 进程重启；同进程重连不变 |
| 配对码 | 当前原生会话内 CSPRNG 8 位，120s/5 次；只在 18910 鉴权后的 `/api/state` 可见 | 成功使用、TTL、WS 关闭、新登录/撤销 |
| `account_key` | `sha256(server+"\n"+account)`；identity 兼容字段 | 账户/服务器变化自动不同 |
| 密码 | 只用于登录一次；成功后清空 | 永不落盘/日志/响应；原生断线不自动重连 |
| 会话密钥/trade key | 原生连接内存中；MT5Session 持有 | 连接关闭/会话结束；不写盘/日志 |

- token 不是 epoch：token 是凭据；epoch 是账户/会话代际标记。认证要求四者一起匹配当前连接和当前
  session。旧 token 即使连同旧 epoch 提交也不能通过。
- 配对后 `account_id/server` 变化（原生不支持运行中换账户，新登录会重建会话）通过 `revoked` +
  close 处理；不能把新账户状态发给旧连接。
- 关闭原生会话/新登录/撤销时发送 `revoked`（若已配对）并关闭；页面应重新配对/登录。旧页面 JS 中
  未决命令会标 uncertain，不重发。

### 7.6 18910 页面配对信息与最小改动

- `GET /api/state` 和 `/api/connect` 的 `session` 增加 `pairing`（§3.6）。仅登录 token 通过才返回；
  不返回 token。`/api/state` 当前已有每 2s 轮询和 Bearer；不需要新 endpoint。`/api/health` 可加
  无敏感信息的状态以便运维。
- 页面显示：
  - 8 位码（等宽，大字号），剩余秒数（倒计时），状态“在图表页输入此码”；
  - 已配对时显示“图表已连接”（不显示码）；
  - 尝试耗尽/过期时显示“等待新配对码”；
  - 登录后的“断开”按钮仍会关闭原生会话并让图表断开；如果要单独撤销图表配对，当前可由图表页
    “断开本机连接”完成，首版不需要新增按钮。
- 代码层：`index.html` 只加一个可隐藏区域；`app.js` 的 `renderSession` 更新文本，用 `textContent`，
  不改现有 token 逻辑；`app.css` 只加配对码/倒计时样式（使用 CSS 变量）。不要记录 code/token。
- 配对码的 `expires_in_sec` 以服务端为准；本地倒计时每秒递减，服务端 poll 刷新；到期时触发一次
  refresh，防止显示旧码。

### 7.7 并发/抢占

- 只允许一个升级成功的 WS 连接；第二个连接拒绝/关闭，不能影响已配对连接。18910 页面轮询不是 WS，
  可同时在任意线程。
- 一次只允许一个配对码；已配对连接存在时 pair 返回 `PAIR_REVOKE_REQUIRED`（前端不会发），不签发
  第二 token。`instance_id` 不变时新连接必须重新走 code→paired；不能以相同 token 换连接。
- 18910 新登录会先撤销旧配对（即使旧连接正在交易）；不允许两个账户/两个 epoch 的 WS 同时活跃。

---

## 8. 账户模式/规格/时区等“现有解码不确定”项

### 8.1 已知事实

- `mt5native.parse_sync` 的 account 只产出 `login/balance/credit/blocked/leverage/trade_flags`；
  `account_read_only = trade_flags & 8`。`native_web` 现有页面只显示 balance/credit/leverage/read_only、
  positions/orders/symbol count。
- **尚未解码/确认**：ACCOUNT_TRADE_MODE（demo/real/contest）、ACCOUNT_MARGIN_MODE（hedging/netting/
  exchange）、ACCOUNT_CURRENCY、ACCOUNT_EQUITY/MARGIN/FREE_MARGIN/PROFIT、symbol 的 quote sessions、
  tick value loss/profit 分离字段等。不要从 server 名字、账户号、position 数量或 README 文本推断。
- `native_trade.py` 的 `cmd_bars`/`cmd_pending` 已使用 `state["server_timezone_minutes"]`；EA 的
  semantics 是 `TimeTradeServer()-TimeGMT()`。原生 sync tag 23 routing record 的 offset 是当前时区
  分钟；历史 DST 不可证明。

### 8.2 首版回退配置（必须显式，不能编造）

建议在 `native_servers.json` 每项增加可选字段（或等价的 gateway 配置；不放密码）：

```json
{
  "id": "...", "label": "...", "server": "...", "host": "...", "port": 443,
  "profile": "native_profile.json",
  "default_symbol": "XAUUSD",
  "account_mode": "real",
  "margin_mode": "hedging",
  "account_currency": "USD"
}
```

- `account_mode`: `"demo"`/`"real"`；缺省且无原生解码 → 视为 `real`（UI 更保守）；但交易开启还需要
  margin mode 已知。
- `margin_mode`: `"hedging"`/`"netting"`；**缺省且无原生解码 → 未知 → 强制只读**（block_reason
  `margin_mode`）。这是安全默认；目标账户需在验证后配置或补解码。`netting_manage` 另设，默认 false。
- `default_symbol`: 若存在且在当前账户 symbol 列表则初始选择；否则选首个可用 symbol（排除明显不可
  交易品种需谨慎；至少优先有 trade_mode 的品种）；再否则使用 `XAUUSD`（前端默认）。切换后该选择在
  当前原生会话内保持。首版不要为了默认 symbol 读 `.env`。
- `account_currency`: 缺失时不要猜；`account.currency` 可省略/None，前端风险面板显示等待/不可用。
  可用 symbol 的 profit currency 作为显示 fallback 但必须标注不是账户货币，不能用于 risk 计算。
- `tick_value_loss`/`tick_value_profit`: 当前 parse_symbol 只有 `tick_value`。首版可将两者都设为
  `tick_value`（同值）——这是一个必须写入测试/文档的假设；若两者本应不同，风险预览会不精确。
  更好的做法是只读校准 symbol info 的分离字段后再启用；在未校准前不要把 spec 标成“券商已验证”。
- `quote_sessions`: 首版填 `null`（前端 `parseQuoteSessions` 接受 null）；不伪造交易时段。若要解码，
  检查 `parse_sync` tag 7 中每 symbol 的 `for _ in range(7): r.array(40); r.array(40)` 会话区域以及
  tag 7 的其它字段，做只读 fixture 验证后再填；周索引/时区/是否跨午夜必须确认。
- `equity/margin/free_margin/profit/currency`: 需要补 account record 解码；不确定偏移前不要在代码里
  猜。前端界面可以接受缺少这些字段（显示 —）；`OrderTicket` 的 risk 输入需要 currency/tick value，
  缺少时应禁用风险定仓而不是显示错误金额。
- `server_offset_sec`: 用 sync 的 `server_timezone_minutes*60`；没有或为 None → 配置 `server_offset_sec`
  可选；仍未知则不允许 bars 时间换算（初始 bars 返回错误）且不推送 live bar，但可显示原生的无时间
  语义数据？最安全：只返回错误/只读；不要用 0 冒充 UTC。前端字段仍可给 0（前端默认）但历史请求将
  明确失败。
- `demo` 与 `hedging` 的真实来源优先级：后续补协议解码 > 当前登录匹配 `native_profile.json.account`
  ？`native_profile.json` 只有 mode/read_only，而且其登录号是固定的；只有当前 `MT5Session.login_id`
  与该 profile 的 `account.login` 匹配时才可使用，不能用 profile 的 mode 描述另一个账户。否则使用
  server 配置；再否则只读/保守默认。
- 原生 `account_read_only` 是协议事实（bit 8）；即使配置“real/hedging”，bit 为真仍只读。原生 sync
  的 `trade_flags` 若还有“允许交易”位，应在只读校准后再纳入；现有代码只用 bit 8 的地方保留。

### 8.3 手工只读校准项（lead）

在**不发任何订单**的前提下，用真实账户做只读验证（可在测试端口/测试进程，不影响 18900；正式端口
演练需 lead 安排）：

1. 抓取/解析 account record 的 trade mode、margin mode、currency、equity/margin/free_margin/profit；
   与 MT5 终端显示对照。测试 fixture 脱敏为假账号或只保留字段结构；**不得把真实账号/原始凭据提交**。
2. 验证 symbol info 的 tick_size/tick_value_loss/tick_value_profit/contract_size/volume_* 与 MT5
   终端一致；验证 `stops_level/freeze_level` 单位。
3. 验证 `quote_sessions` 的原生来源/周索引/跨午夜；确认前端 `parseQuoteSessions` 能接受。
4. 验证 command 55 kind 19/31/33/7 的推送是否包含外部终端/其他设备对持仓、挂单、账户的修改，以及
   延迟；验证当前长连接上能否安全重发 command 12（resync）或必须用其他方式刷新状态。
5. 验证 command 102 的月份边界/DST/最早可得数据/单月最大根数；测量 D1 500 根的耗时与根数；
   验证 7 个周期聚合与 MT5 终端 bar 的一致性（特别是 H4/D1 的 broker 日界、夏令时）。
6. 验证 command 50/51 的 bid/ask/last/volume 语义、订阅切换/取消语义、行情推送频率；对比实时 bar
   与 MT5 当前 K 线的 O/H/L/C。
7. 验证 current symbol 的初始填充策略/fill policy/105 subtype 9 订阅行为（只读）。
8. 验证 18910/18765 共享：账頁可见性、配对码展示、单连接、WS 关闭后新码、新登录撤销、空闲超时、
   Origin 拒绝；不要发交易。
9. 验证 18765 在 18900 页面的浏览器本地网络权限/HTTPS→loopback 行为（如使用 https 源）。
10. 验证已登录网站依赖：未登录本地站点时 `/api/mt5/device/resolve` 是否阻断配对；确认实际使用条件。

---

## 9. 分阶段实现与离线测试计划

### 9.1 阶段

**Phase 0（本设计）**：确认接口/文件权限；不改代码。

**Phase 1 — 共享会话重构（无 WS/无交易）**
- `mt5native.py` 加 `send_request`，保持旧 API/测试通过；`native_session.py` 实现 actor/manager；
- `native_web.py` 去掉 reader，改用 manager；`/api/state` 兼容；会话替换/断开/空闲；
- 离线测试：并发请求/发布、无抢占、断线、state 拷贝。现有 13 条测试保持。
- 此时 18910 只读页面仍可登录；18765 未启用。

**Phase 2 — 18765 WS + 配对 + 只读 snapshot/tick 通道**
- `native_ws.py`/`native_gateway.py`：握手/Origin/Host/subprotocol、单连接、hello、pair、paired、
  snapshot、pong、error、revoked；配对码 120s/5 次；18910 页面显示配对信息；
- 离线测试：帧/握手、配对生命周期、auth、single connection、snapshot 字段、Origin 拒绝、无 token
  泄露；仅使用 fake session/WS（不连真实券商、不绑定产品端口）。
- 此阶段无 bars/orders（前端会进入 connected 但 bars 会报 HISTORY_UNAVAILABLE/功能位未实现；可以
  先只用于开发，不交付最终）。更好：把历史作为 Phase 3 前尽快接上，或 Phase 2 用 feature/snapshot
  的最小可观测性验收。

**Phase 3 — 历史/实时与 symbols/select_symbol**
- `native_history.py`：M1 月拉取、7 周期聚合、缓存、初始/range bars、live bar seed/节流；
- gateway：bars/tick/bar/symbols/symbol_selected、features symbols/select_symbol；7 周期初始可用；
  不宣告 history；symbols/select_symbol 完整；
- 离线测试：聚合时间/OHLC/offset/DST 边界、月份分页/缓存命中、初始 500/range 校验、错误文本、
  live seed/切换/节流；协议 golden 字段对照 localTerminal 解析；
- lead 手工只读验证（§8.3/§9.3）之历史、symbols、快照。

**Phase 4 — 交易/journal（默认只读；fakes only）**
- `native_orders.py`、`native_trade.py` 重构、CommandJournal、OrderService；capabilities 与 policy；
  500ms/expiry/fingerprint/retcode/10008/10010/uncertain；command_status；
- `--enable-trading` 仅在有校验配置后启用；测试用 fake session/clock，不发送真实订单；
- 离线测试：所有动作记录 hash（复用现有向量 + 新 deviation/comment 变体）、journal 恢复、冲突、
  清理策略、无重发、timeout、断线、发送异常、状态更新、晚到结果、并发 command_status；
- lead 在模拟账户上的交易验收另开阶段/任务，本次不发任何真实订单。

**Phase 5 — 可选：history/deals、pending-order modify、netting/own-magic 策略**
- 只有在 lead 确认后再做；涉及原生 command 101/105/前端能力位拆分/新增 UI 的需求先登记，不擅自改
  前端。

### 9.2 离线测试（必须，禁止真实券商/真实下单/读取 .env）

测试入口（在 `bridge/native_mt5` 下）：
```bash
.venv/bin/python -m unittest discover -s tests -v
```
保留现有 `tests/test_mt5native.py`（13 条）；新增测试建议文件：

- `tests/fakes.py`（或各测试内）：`FakeMT5Session`、`FakeWire`、`FakeClock`、`FakeWSClient`。
  Fake 必须：
  - 只实现 NativeSession 所需接口：`next_message(timeout)`（从可控队列返回 `Message` 或 None）、
    `send_request(command,payload)->seq`、`send_trade(record)->request_id`、`subscribe`、`ping`、
    `close`、`state`、`find_symbol` 等；
  - 记录调用线程 id/参数，用于断言 socket 只被 actor 线程访问；不创建真实 socket/TCP（WS 帧测试
    可用 socketpair/内存缓冲，绝不绑定 18910/18900/18765；集成测试若需要监听则端口 0 临时端口）；
  - 注入 command 50/51/55/102 的消息；TradeResult 按 request_id 产生；可模拟断线/半关闭/慢读。
- `tests/test_native_session.py`：
  - 并发 `request(102)`、`subscribe`、`send_trade` 同时进行：没有第二个线程调用 socket；请求按
    sequence 返回，quote 推送不被吞；
  - command 55 状态推进时 snapshot 更新，无锁数据竞争；
  - actor 断线 → pending 失败、session dead、observer 收到、OrderService 等待转 uncertain（可与 orders
    联测）；
  - 两个并发 request 超时/晚到响应不误配；序列循环/异常安全；
  - manager 同时只保留一个 session；新登录旧 session 关闭/通知；idle 过期（fake clock）；
  - 密码不在 snapshot/异常文本中；登录成功后内存 `_password` 为空（测试 fake）。
- `tests/test_native_history.py`：
  - 用 broker 时间 +180 分钟的 M1 fixture 跨小时/日/月；验证 7 周期的桶边界、OHLCV、去重、升序；
  - 初始 UTC 输出、range broker 输出（不重复减 offset）；DST/非零 offset 的明确文档化行为；
  - 月份分页 mock：初始化需要 D1 时每月份只请求一次；缓存命中不重取；月份数/成本计数；
  - `limit` 1..500 初始、1..2000 range；`(to-from)/p+1>2000`、from<1、非整数、future deadline；
  - 范围不足/已知为空/未知时报错文本；`BARS_BUSY`；`SYMBOL_CHANGED` 取消；
  - live builder：未 seed 不推；seed 后同一桶更新/新桶切换/UTC 时间/volume 增量/节流；切换 symbol
    后旧数据不推；行情时间转换。
  - 初始 bars 少于 limit 时原样返回；不得补造。
- `tests/test_native_orders.py`：
  - 复用/扩展 `test_mt5native` 的记录向量：market/limit/stop/close/modify/cancel；deviation/comment 变体
    的 SHA-256 固定；`native_trade` CLI 构造仍相同；
  - 手数单位/步长/最小最大/边界；价格/止损/买卖侧校验；symbol 限制；过期/future deadline；
  - 指纹稳定（数字格式、expires 包含）；相同 command_id 相同/不同指纹；重复不生成新 request_id；
  - journal 写入/重开：intent/submitted→uncertain，completed/rejected 保留；失效行/权限/锁/容量满
    → 不健康/只读；无 token/密码/明文账户；
  - retcode→state 表全部条目，含 pending 10008 completed、market 10008 submitted、10010 RETURN/
    非 RETURN、10012/10031/0 uncertain；500ms 假时钟；timeout uncertain；迟到的 final result；
  - send 异常/断线不重发；journal intent 写失败不发送；结果写失败禁交易；
  - command_status 命中/not_found/intent 文案；`order`/`deal` 字符串化；identity 当前 epoch。
  - 不允许任何真实 trade 调用；Fake 记录只断言字节，不建立 broker 连接。
- `tests/test_native_ws.py`：
  - RFC6455 握手（正确 Origin/Host/subprotocol、错误值拒绝；不协商扩展）、掩码/长度/分片文本、
    ping/pong、close、二进制拒绝、>32KiB 拒绝、UTF-8 错误、输出队列预算/慢客户端断开；
  - Origin 默认白名单与配置扩展；Host 精确；只绑定 loopback（不 bind 产品端口）。
- `tests/test_native_gateway.py`：
  - hello/配对码 TTL（fake clock）/5 次/过期/已用/新连接/单连接；自动配对 vs 手动模式（若做）；
    token 绑定连接/epoch，错误 auth；WS 关闭/18910 disconnect/新登录撤销流程；
  - 18910 `/api/state`（用真实 ThreadingHTTPServer 绑定 127.0.0.1:0 或直接调用 handler）返回 pairing
    且永不含 token；`/api/connect` 失败/成功形状；Origin 检查；不读 .env；
  - 协议 golden：用 fake session + 真实 gateway + 测试 WS client，走 hello→pair→paired→snapshot→
    bars/symbols/tick/bar→command（fake order service）→command_result；用本地 `localTerminal.ts`
    的字段清单断言必需字段/类型/时间模式；
  - 慢客户端/积压、select_symbol 取消 bars、`SYMBOL_CHANGED`；`history` 请求被明确拒绝且 features 不含；
  - 日志捕获：无 password/token/code/真实账户；异常字符串脱敏。
- 兼容性/回归：
  - 继续运行 `tests/test_mt5native.py`；CLI 构造哈希不变；root `python tests/run.py` 不受影响（本目录
    测试不在 root 自动发现范围，文档说明单独运行）。
  - 禁止新增测试读取 `.env`/`native_profile.json` 真实账号值或写真实凭据；fixture 用假账号/脱敏数据。
  - 禁止测试绑定 18910/18900/18765；若必须测试 HTTP/WS，用 `port=0` + `127.0.0.1`，并在 finally
    关闭。

### 9.3 lead 手工只读验证（只读真实券商；不产生任何网关订单）

在自动测试通过、lead 安排切换时间后：

1. **运行前置**：不要直接重启现有 18910/18900。先在隔离/测试端口/测试配置验证（或确认旧 18910 可
   停时再切换）。新进程同时绑定 18910+18765；18900 主服务保持不动。确认没有旧 18910 占用端口。
2. 18910 登录真实账户（密码只输入本机页面），确认账户卡片正常、配对码/倒计时显示、日志/文件没有
   密码/token/code/明文账户落盘（按项目策略；至少不得有凭据）；刷新页面会要求重新登录并撤销图表。
3. 18900 图表页输入码；确认 hello/paired/snapshot、自动进入 connected、无“回 MT5 图表”误导；浏览器
   控制台/网络没有协议 URL/Origin 错误；确认 18900 页面未改。
4. 只读检查：账户字段、持仓/挂单、tick 推送、7 周期初始 bars、切换 symbol（symbols 分页/select）、
   历史缺失/超时/部分根数的行为；确认 `history` 未宣告、没有成交同步/回填自动启动。
5. 历史质量：随机抽 M1/M5/M15/M30/H1/H4/D1 与 MT5 终端对照（时间/OHLC/日界/时区）；测量 D1 500
   的月份请求数与耗时；确认首次冷启动可能少于 500 根且 UI 合理；确认没有伪造/重复/倒序 bar。
6. 外部修改推送（可选、只读地验证状态）：在模拟账户用 MT5 终端手动改一笔 SL/TP 或挂单，观察
   长连接是否即时收到 command 55；若没有，记录延迟并评估 live resync 需求。不要通过网关发单。
7. account/symbol/quote 规格：验证 margin mode/demo/currency/equity/tick values/quote sessions 的原生
   解码或配置回退；确认未解码字段不会被猜成“已授权交易”。
8. 安全：错误 Origin/额外连接/错误码/重放 token/旧 epoch/无码连接均被拒绝；断线/新登录/18910 断开
   都撤销；不自动重连/不重发。确认 8 位码日志不出现；确认网页/接口不返回 token 给 18910 页。
9. 浏览器兼容：Chrome/Edge 本地网络访问许可（若经 https 源）；`http://127.0.0.1:18900` 的 secure
   context；页面关闭/刷新行为。
10. 交易验收（**另开任务**，本阶段不做）：只在模拟账户、明确授权后进行 1 条最小手动单/挂单/平仓/
    改单/撤单的逐项验收，验证 500ms/过期/重复 ID/断线 unknown 不重发/重启恢复；不得把这一步混入
    纯只读验证。

### 9.4 无法由本设计自动验证的事项

- 原生 command 55 推送的长期可靠性和外部设备修改的即时性（§6.13）。
- 原生 command 102 的真实历史起点/DST/月份边界/性能及 500 D1 的可行性。
- 账户模式/margin mode/币种/权益字段的原生布局。
- 真实券商对 fill_policy/deviation/comment/expert_id 的接受度与 TradeResult 后续序列语义。
- 18910+18765 同进程切换对运行中服务的停机影响与运维切换窗口。
- 浏览器及网站的登录/`device/resolve` 依赖。
这些都需要 lead 按 §9.3 做真实只读验证/另行授权，不应由离线测试声称覆盖。

---

## 10. 待确认/前端改动清单（不得擅自改 `web/chart-src`）

| 项 | 现状/影响 | 需要的改动 | 处理 |
|---|---|---|---|
| 二次本机配对确认 | 当前图表无允许按钮；文案写“回 MT5 图表” | 18910 页新增允许按钮 + 前端提示文案/状态 | 首版不启用；待确认 |
| 真正跨重试幂等 | `idempotencyKey` 只在本页，未通过 WS 发送；command_id 每次新 UUID | 前端把 key 发给服务端/重复使用 command_id，或服务端强制阻断未决（无 UI 展示旧命令） | 记录为已知限制；待 lead 决策/前端任务 |
| 挂单改价/改保护位 | 前端无 action/按钮；现有 `modify` 只改持仓 SL/TP | 前端增加 action/UI；服务端已有 CLI builder | 待确认；本次不开放 |
| 挂单 STOP_LIMIT | 前端只有 limit/stop；原生支持类型 6/7 | 前端增加类型 | 待确认；本次不开放 |
| `history` 独立于 deals | 一个 `history` 功能位同时控制 bars range/翻页/回填/成交历史 | 拆分功能位或实现原生 deals 历史 | 待确认；本次不宣告 |
| 未登录本地站点配对 | 图表先调主服务 `device/resolve`，需登录；无网络/未登录会失败 | 前端/主服务改动 | 记录前提；不改 |
| 18910 页二次登录会中断图表 | 刷新/重新登录等于替换原生会话，旧 WS 撤销 | 若要无中断管理需新的“重新附着/会话 cookie”机制 | 记录行为；不改 chart |
| 配对码与云端 SyncNote 码碰撞 | resolve 命中云端 pending 码会走 SyncNote 分支（概率极低） | 前端/主服务识别策略 | 记录；不改 |
| 账户模式/hedging 来源 | 当前 native decode 不足 | 补协议字段或配置 | 配置回退 + 只读校准；待确认 |
| 归属/magic 范围 | 当前计划管理当前 symbol 的所有 ticket，未按 EA magic 过滤 | 若要求同 EA，需要验证 expert_id + 归属映射 | 待确认；首版不声称 own-only |
| 交易默认开关 | 设计建议默认只读，显式启用 | 若产品要求登录即可交易，改为明确默认并重新评估风险 | 待 lead 确认 |

---

## 附录 A. 关键消息的最小顺序

```
浏览器 18765                                  原生 actor/broker
   │ TCP/WS upgrade (Origin/Host/subprotocol)      │
   │<── hello                                     │
   │── pair {code} ────────────────────────────────>│ 校验码/次数/TTL/单连接
   │<── paired {token, identity, symbol}            │
   │<── snapshot (immediate)                        │
   │── snapshot (request; auth) ───────────────────>│ (build from state)
   │<── snapshot + tick* + bar*                     │
   │── bars {1m,limit 500} ────────────────────────>│ (history worker; no actor block)
   │<── bars [UTC]                                  │
   │... 7 周期串行 ...                             │
   │── symbols / select_symbol ────────────────────>│ (validate/command unresolved)
   │<── symbols ... / symbol_selected + snapshot    │
   │── ping (every 3s) ────────────────────────────>│
   │<── pong                                        │
   │── command {market/...} ───────────────────────>│ OrderService (journal→send once)
   │<── command_result {completed/rejected/...}     │
   │── command_status ─────────────────────────────>│ journal lookup only
   │<── command_result                              │
   │<── revoked + WS close                          │ 新登录/断线/显式断开
```

## 附录 B. 不可违反的实现清单

- [ ] 没有任何线程（除 actor）调用 `MT5Session.next_message` 或直接读写其 socket。
- [ ] 18910 的 HTTP 线程只读快照，不请求 broker；18910 与 18765 使用同一 `NativeSessionManager`。
- [ ] `hello`/`hello`后的首次配对不泄露账户/token；`paired` 必须带 `token` 和完整 identity。
- [ ] `snapshot` 的 `symbol`/`tick.symbol` 与前端当前 symbol 一致；切换时不发旧 symbol 数据。
- [ ] 初始 bars 时间 UTC；range bars 时间 broker；range 带原样 range/time_basis；初始不带 range。
- [ ] 所有 bars/symbols/select/bars 错误带正确 `request_id`；错误文本不包含凭据。
- [ ] 交易错误以 `command_result rejected` 返回；`received/submitted` 不是成交。
- [ ] journal 在 `send_trade` 前 fsync；`intent/submitted` 不重发；任何 unknown/断线不自动补发。
- [ ] 同 command_id 同指纹重放只回缓存；不同指纹返回冲突；同 command_id 不生成新 request_id。
- [ ] 每个 command 只调用一次原生发送；500ms 间隔；过期/未来 30s 校验发送前后各一次。
- [ ] 交易关闭/账户/模式未知/journal 不健康 → `read_only=true`、`capabilities=[]`，前端锁单。
- [ ] 18910 登录页只显示配对码/有效期/状态；不返回 token/密码；不写日志/存储。
- [ ] 单活动 WS 连接；Origin/Host/subprotocol 严格；不自动恢复 token/epoch。
- [ ] 新网关不读 `.env`、不打印真实账号/密码/token/code、不发真实单；测试 offline。
- [ ] 不以任何方式修改 `web/chart-src`、`app_server.py`、运行中的 18910/18900 进程。
