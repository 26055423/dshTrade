# 原生 MT5 客户端（不经 MT5 终端 / EA）

`bridge/native_mt5/` 是一个独立组件：自写的 MT5 原生 TCP 客户端直接连券商服务器，完成登录、同步、实时行情和交易请求。**不启动 MT5 终端，不依赖 broker-wire 运行时，不需要 EA。**

它是同频交易台 `tongpin-local.v1` 通道的生产实现：`native_gateway.py` 在同一进程里提供 18910 本机登录/会话 API 和 18765 WebSocket 网关，`native_session.py` 负责单 actor 原生会话与并发请求，`native_history.py` 用原生 M1 聚合 7 个周期，`native_orders.py` 负责下单命令和持久幂等 journal。交易台的「连接 MT5」内置券商登录表单，登录后自动连接 18765，不需要跳转到 18910 或输入配对码。旧 EA 源码与构建产物已归档到 `bridge/ea_archive/` 作为技术储备。

`bridge/` 是独立组件的例外，可以有 pip 依赖；主服务 `app_server.py` 仍然只用 Python 标准库，不能 import 本目录。

## 实测环境（目标券商服务器）

| 项目 | 值 |
|---|---|
| 券商 | Easy Trading Online Ltd |
| 服务名称（`MT5_SERVER`） | `EasyTradingOnlineLtd-Server` |
| 原生 TCP 接入地址（`MT5_NATIVE_ADDRESS`） | `47.74.38.96:443` |
| server build / client build | 5830 / 6182 |
| 账户 | 510715，对冲（hedging）模式，杠杆 100 |
| 服务器时区 | UTC+3（`server_timezone_minutes=180`） |
| 品种数 | 66 |

这个地址/服务名是 2026-12-21 实测时 MT5 终端实际连接的目标；登录时用 auth 回复的 tag 0 校验过服务名（`server_identity_verified=true`）。换账号或换服务器时要重新确认这些值，不能把它们当作通用发现结果。这里不写密码。

## 当前状态（2026-12-21 开市实盘验收）

已在真实账号上验证：

- `hello → auth → sync`：`server_identity_verified=true`、`account_identity_verified=true`、`synchronized=true`；同步 325256 字节，得到 66 个品种、5 个 access point，account/positions/orders 读模型可用。
- 实时行情：订阅后用 `decode_quotes()` 解码 command 50 / 51；例如 EURUSD 的 bid/ask 快照。
- command 55 推送：kind 19 账户、31 订单、33 持仓、7 品种的解析与 `apply_update`。
- 交易报文：market / modify / pending / cancel 四种 800 字节 record 的 SHA-256 与 Rust 参考实现逐字节一致（见 `tests/test_mt5native.py`）。
- 原生网关只读与 `--enable-trading` 策略已用真实账户验证：交易台直连登录路径（CORS → 18910 HTTP 会话令牌 → 18765 自动配对）、hello/paired/snapshot、by-symbol 历史 bars 均通过（2026-12-22，未发送真实订单）。
- `self-test-invalid-volume EURUSD` 在周日（休市）收到 `status=10018 (MARKET_CLOSED)`：签名 + 加密的 command 108 请求被服务器处理了，`volume=0` 不会成交，没有持仓/挂单残留。

2026-12-21 开市后的实盘验证（EURUSD 0.01 手、XAUUSD 0.01–0.02 手）：

- EURUSD：0.01 多 + 0.01 空市价对锁 → 重同步看到 2 笔持仓 → 改 SL/TP → 分别平仓 → 重同步清零。
- XAUUSD：六种挂单（buy/sell limit、buy/sell stop、buy/sell stop-limit）创建后都能在 sync 中读回并撤掉；改挂单价格/SL/TP（保留 stop_limit）成功。
- XAUUSD 挂单触发：buy-stop 被触发成持仓，随后 SL 被触发（成交 3650.43，SL 3650.48，5 分滑点）。TP 设置/修改被接受，但两次等待中价格没走到 TP，未观察到 TP 自动触发。
- XAUUSD 市价 0.02 手带 SL/TP 开仓 → 修改 SL/TP → `--sl 0 --tp 0` 清除 → 部分平仓 0.01 → 余量平仓，全部 `10009 DONE`。
- `--expires` 指定到期时间：180 秒被接受并自动移除；30 秒 / 60 秒返回 `10022 INVALID_EXPIRATION`。

脱敏实测与验证范围（含一次授权 XAUUSD 0.01 手买入 3644.40 → 按新仓票号平仓 3644.01、双 10009、余额差 -0.39 USD、前后空仓无挂单、此前预检中止零发单）见 [SyncTrade 实测验证报告](../../docs/SyncTrade实测验证报告.md)；报告不含账号/票号/凭据/原始日志，桌面包仍为模拟、多端仅离线。

**还没验证：** TP 自动触发（价格未到）；close-by；挂单触发后的部分成交/更多滑点样本；command 55 推送驱动的长期状态机。

**还没实现：**

- 历史成交（command 101）与逐笔历史（command 105 subtype 14）；因此网关首版只声明 `symbols/select_symbol`，不声明 `history` 功能位，也不提供原生成交历史同步。
- 断线后的自动重连与重新 `sync` 对账；当前原生连接断开后需在交易台重新登录券商。
- D1/H4 由 M1 月度历史聚合，冷启动可能只返回既有范围的一部分；历史不足时不会伪造完整根数。
- 原生逐笔 order-flow/深度热力图等能力（本次按产品要求暂不做）。

## 多端同时登录（手机 / 桌面 MT5 / 原生会话）

实测该账户可以在 MT5 终端在线时，再用本原生 Python 会话登录，**互不踢线**。协议层每个连接是独立会话：各自的 TCP 连接、加密密钥、序列号和 quote 订阅。因此我们的连接不抢占终端，终端登录也不废止我们的会话。不同券商可能有并发连接限制；这里说的是本账户 2026-12-21 实测。

但账户状态是共享的，这些影响必须处理：

- 其它设备下单/改单/平仓会出现在我们的 sync 里（实测：用户手动开的 XAUUSD BUY 0.01，ticket 44116706，在下一次 sync 中出现）。
- **尚未验证**：长连接在线时，别的设备的操作会不会立刻通过 command 55 推送过来；已确认的只是下一次 sync 能看到。需要做一次“手机改 SL，看长连接 state 是否马上变”的验证。
- positions / orders 缓存会过期：发单前、出错后、重连后都要重新 sync，以服务端结果为准。
- 竞态：我们发单/平仓时别处可能已经改了同一 ticket，服务器会返回 position not found / changed；不能盲目重试。
- hedging 账户（本账户）同品种可以同时存在多笔同向仓位，手动 + 自动会真的变 2 倍暴露；netting 账户同品种仓位会合并，更不能靠 magic 隔离。
- 当前 CLI 没设置 `expert_id`（magic），默认 0，手动单也是 0，只能靠 comment 区分。自动单应统一固定 magic + comment 前缀，只管理自己的 ticket。
- quote 订阅按连接独立：别的设备订阅了黄金，我们重连后仍需重新 `subscribe`。

设计建议：

1. **sync 是权威**：启动、重连、下单前、出错后都 sync；command 55 推送只用于及时更新缓存。
2. **只动自己的仓位**：自动单设固定 magic + comment 前缀，只 close/modify 自己的 ticket，绝不按 symbol「全平」。
3. **request_id 落账**：结果未知先 sync 对账，确认没成交/没持仓前不能自动重放。
4. **一个自动执行者**：让 native gateway 是唯一自动下单方；手机手动单视为独立手动仓。
5. **长连接 reader**：收到 command 55 就 `apply_update`，并保留定期 sync 对账。

## 依赖与安装

单独建虚拟环境，不污染主服务：

```bash
cd bridge/native_mt5
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
```

`requirements.txt` 只有两个依赖：`pycryptodome`（仅用于 session key 的 AES-128-CBC 派生）和 `python-dotenv`。

## 配置（`.env`）

| 变量 | 说明 |
|---|---|
| `MT5_LOGIN` | 账户登录号 |
| `MT5_PASSWORD` | 交易密码；只在本地使用，不要打印、不要上传 |
| `MT5_SERVER` | 券商服务器名，和 MT5 登录窗口里一致 |
| `MT5_NATIVE_ADDRESS` | 该服务器上的原生 TCP 接入地址 `host:port` |
| `MT5_SERVER_BUILD` / `MT5_CLIENT_BUILD` | 服务器 / 客户端 build；challenge 求解按 client build 算 |
| `MT5_NATIVE_PROFILE` | 含 `environment` 元数据的 profile 文件，默认 `native_profile.json` |

`native_profile.json` 里的 `environment` 不能简化成不完整的串——服务器会在 `sync` 阶段直接断开（详见原实验仓库的踩坑记录）。`.env` 已在根 `.gitignore` 中，永远不要提交；`native_profile.json` 不包含密码。

## 命令行

先看只读登录：

```bash
.venv/bin/python own_native_login.py    # 只读：登录 + sync，打印摘要
```

`native_trade.py` 的只读和行情命令：

```bash
.venv/bin/python native_trade.py account
.venv/bin/python native_trade.py symbols EUR
.venv/bin/python native_trade.py positions
.venv/bin/python native_trade.py orders
.venv/bin/python native_trade.py quote EURUSD --seconds 5
.venv/bin/python native_trade.py bars XAUUSD --minutes 30 --tail 3
```

`bars` 走原生 command 102 subtype 9：按日历月份向前翻页读取 M1，响应按位打包容器解码，时间保持券商墙钟（broker clock），供后续按 7 周期聚合/转 UTC 使用。该请求已用真实账户只读验证（只读取历史，不发送任何交易命令）。

交易命令（**真实账户操作，会直接发给券商，没有二次确认**）：

```bash
.venv/bin/python native_trade.py buy EURUSD 0.01 --sl 1.08 --tp 1.10
.venv/bin/python native_trade.py sell EURUSD 0.01
.venv/bin/python native_trade.py close 12345678
.venv/bin/python native_trade.py modify 12345678 --sl 1.085 --tp 1.095
.venv/bin/python native_trade.py pending EURUSD buy-limit 0.01 1.08
.venv/bin/python native_trade.py pending XAUUSD buy-stop-limit 0.01 3685 --stop-limit 3684 --sl 3600 --tp 3750
.venv/bin/python native_trade.py pending XAUUSD buy-limit 0.01 3600 --expires 180
.venv/bin/python native_trade.py modify-order 12345678 --price 1.075 --sl 1.07 --tp 1.09
.venv/bin/python native_trade.py cancel 12345678
```

`pending --expires N` 按服务器墙钟在 N 秒后到期（不传是 GTC）；实测 N=180 接受，N=30/60 被 `10022` 拒绝。`modify-order` 不传的字段保持原值；`modify --sl 0 --tp 0` 可以清除持仓的 SL/TP。

探测市场是否开市（`volume=0` 的签名请求，不会成交）：

```bash
.venv/bin/python native_trade.py self-test-invalid-volume EURUSD
```

休市时返回 `10018 MARKET_CLOSED`；开市时可能返回 `10014 INVALID_VOLUME`。不要把这条探测当作交易验收。

## 交易台直连登录与 18765 网关

`native_gateway.py` 是唯一生产入口，只绑定 `127.0.0.1`，同时提供 18910 本机登录/会话 API 和 18765 `tongpin-local.v1` WebSocket，**不走 MT5 终端，也不走 EA**：

```bash
cd bridge/native_mt5
python native_gateway.py --login-port 18910 --ws-port 18765 --enable-trading
# 打开 http://127.0.0.1:18900/chart/，点「连接 MT5」直接登录券商
```

推荐流程：在交易台里点「连接 MT5」，在弹窗中直接选择服务器、输入 MT5 数字登录号和券商密码。登录由浏览器直接发到本机 18910 的 `/api/connect`（仅允许站点来源的 CORS 请求），成功后交易台用该 HTTP 会话令牌自动完成 18765 WebSocket 认证，**不再需要 18910 页面或 8 位配对码**。会话令牌只保存在当前标签页的 `sessionStorage` 用于刷新后恢复，密码不写入浏览器存储、日志或本站服务器。

18910 独立登录页和旧的配对码路径仍保留作为备用/排错入口，但不再是正常连接的必经步骤。服务器名 → 真实接入 IP 的映射在 `native_servers.json`（目前是 Easy Trading Online Ltd 的实测地址），该文件的 `margin_mode`/`account_currency` 是原生协议尚未解码字段的显式配置；`account_currency` 现在会注入账户快照，供风险预览使用。

- 账号必须是 MT5 登录号（纯数字），不是昵称或邮箱。
- 密码只用于这一次挂载原生会话，不写入 `.env`、浏览器存储、日志或 HTTP 响应；登录成功后内存里的密码字段会被清空。
- 网关默认只读；只有启动时显式传入 `--enable-trading`，并且原生账户模式/保证金模式已知、journal 健康时才会开放交易命令。真实下单仍需在网页中确认。
- 网关首版声明 `features: ["symbols","select_symbol"]`；`history` 功能位暂不放开，因为原生成交历史/逐笔历史还没实现。
- `native_web.py` 仍然保留，但 `main()` 会委托给 `native_gateway.py`，避免出现只开 18910、不共享会话的第二种运行态。

## 测试

```bash
cd bridge/native_mt5
.venv/bin/python -m unittest discover -s tests -q
# 111 tests, OK
```

测试是离线的，不需要连接券商。根目录的 `python tests/run.py` 只扫描根 `tests/`，不会自动跑到这里，需要单独运行。

## 文件

| 文件 | 作用 |
|---|---|
| `mt5native.py` | 协议库：帧、密码学、challenge 求值、TLV/sync、LZO1X、行情解码、800 字节 trade record / HMAC、TradeResult 与 command 55 解析 |
| `native_trade.py` | 调试 CLI：account/symbols/positions/orders/quote，以及 buy/sell/close/modify/modify-order/pending/cancel 与休市探测 |
| `native_web.py` | 18910 本机登录/会话 API：CORS 白名单、服务器映射、登录、账户/持仓/挂单快照与备用登录页 |
| `native_gateway.py` | 生产入口：18910 + 18765 共进程，配对、快照、7 周期历史、实时行情与交易命令 |
| `native_ws.py` | 标准库实现的 RFC 6455 WebSocket 服务端 |
| `native_session.py` | 单 actor 原生会话、请求关联、quote/state 推送与账户元数据 |
| `native_history.py` | 原生 M1 历史读取、M1→7 周期聚合、UTC 转换、缓存与实时 bar |
| `native_orders.py` | 下单命令映射、持久幂等 journal、状态机与结果未知处理 |
| `native_servers.json` | 服务器映射（服务器名 → 真实 IP:端口、profile 与保证金/币种配置），不含凭据 |
| `web/` | 备用独立登录页（显示账户、持仓、挂单；主流程直接在交易台登录） |
| `own_native_login.py` | 只读登录示例 |
| `native_profile.json` | build 与 tag 127 `environment` 元数据（无密码） |
| `tests/` | 原生库、会话、历史、订单、WebSocket 共 111 条离线测试 |
| `tests/challenge_live_fixture.json` | 真实服务器 challenge 样本 |
| `rea_evidence/` | REA + Ghidra 局部反编译证据；**只是局部证据，不是完整白盒核对** |

## 来源与安全边界

- 协议细节来自对 MT5 客户端流量的观察，并用 MIT 许可的 broker-wire 1.0.0（Rust）公开实现做了交叉对照；本目录**不 import broker-wire，也不运行它**。
- `rea_evidence/` 的 Ghidra 分析只完成了 20 KB slice 的局部反编译，外层的 tag28/35 求值器尚未证明；不能把它当作完整白盒证明。
- 这是真实账户客户端：`.env`、`native_profile.json` 不要放进前端、URL、日志或云端。
- 网页协议以 `web/chart-src/src/localTerminal.ts` 的实际解析为准；18765 网关已实现 `hello/pair/paired/snapshot/tick/bar/bars/symbols/select_symbol/command/command_status/ping/pong/error`。`bridge/LOCAL_PROTOCOL.md` 只作为旧版本参考。
- 旧 EA（SyncNote/SyncTrade）已归档到 `../ea_archive/`，不再是数据或交易运行链路。

## 备注

- 本目录缩进沿用 `bridge/` 的 4 空格风格（主服务 `app_server.py` 的 1 空格约定不适用于这里）。
- 没有带过来的旧文件：`connect.py`（Web Terminal 路线，对该券商不适用）、`native_login.py` + `bin/auth_probe`（broker-wire 参考探针，仅交叉验证用）、`tools/mt5_capture_proxy.py`（抓包研究用）。
