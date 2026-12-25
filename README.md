# northstar-steady-equities

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/Tylergzh/northstar-steady-equities/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/Tylergzh/northstar-steady-equities/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

面向 make.fun 赏金 **`predicted-stocks-week-01`**（在 predicted.gg 上跑一周美股模拟盘）的稳健型美股机器人。
只做美股/ETF 现货、只做多、全现金底仓、小仓位、收盘前清仓，为 `MPPM(gamma=10)` 的每日净值分割而设计。

> 全部是 predicted.gg 的 paper money（$100,000 虚拟本金），不涉及真实资金。仓库内没有任何密钥。

## 策略要点（与 crypto 版的区别）

| 维度 | northstar-low-vol-crypto（上一场） | northstar-steady-equities（本仓库） |
|---|---|---|
| 标的 | BTC-USD（crypto） | **仅美股/ETF 白名单**：`SPY, QQQ, AAPL, MSFT, NVDA`（`ALLOWLIST` 可配），下单前强制 `asset_class="stock"`，非白名单直接拒绝 |
| 交易时段 | 24 小时 | **纽约时区 NYSE 时段**：09:30–16:00 ET；**12/24 提前 13:00 收盘**；**12/25 休市**、周末休市 |
| 隔夜风险 | 持仓过夜 | **每个交易日收盘前 4 分钟强制平仓**，不扛隔夜/周末跳空 |
| 下单方式 | 市价单 | **限价单**：只在买卖价差 ≤ `MAX_SPREAD_BPS`（默认 2.5bp）时入场，价格挂在近端 ±1 tick，不盲目扫宽价差 |
| 仓位 | 15–22% 分档 | 单笔 **15%** 权益（上限 20%，远低于场馆 25% 单笔上限），单持仓、无杠杆 |
| 信号 | 15m EMA + 4h 动量 | 5 分钟 K 线 **VWAP 回调（dip）+ 动量** 双信号：VWAP 下方 0.08%–0.6% 且企稳做回调；或站上 VWAP 且 EMA9>EMA21 的温和推升 |
| 出场 | +0.8% 半仓 / +1.2% 全平 / -0.5% 止损 | **+0.25% 止盈 / -0.15% 止损**；趋势翻弱（跌破 VWAP 且 15m 跌 0.15%）提前走 |
| 日内风控 | $99,650 硬停 | **日内回撤 ≥ 0.10% 触发 kill-switch**：立即平仓、当日不再开新仓；单日止损 1 次后当日停手；权益 ≤ $99,000 永久停机 |
| 成交量门槛 | 小额往返刷单 | 同样的思路但更克制：按 5 个交易日的**配速表**（2→4→6→8→12 笔成交）只在落后时做 ~3% 仓位的 75 秒小额往返，保 `window_fills ≥ 10` |
| 订单标签 | `mf1.<commit8>.<n>` | 完全一致：每一笔竞速订单都是 `mf1.<commit8>.<n>`，计数器持久化并在启动时与场馆订单对账 |

### 交易日历（本次记分窗口）

记分窗口 `2026-12-23T04:13:00Z` → `2026-12-30T22:13:00Z`（北京时间 12-31 06:13 截止）。共 5 个 NYSE 交易日：

| 交易日 | 美东时间 (ET) | 北京时间 | 备注 |
|---|---|---|---|
| 2026-12-23 周三 | 09:30–16:00 | 22:30 – 次日 05:00 | 正常 |
| 2026-12-24 周四 | 09:30–**13:00** | 22:30 – 次日 02:00 | **提前收盘**，12:56 ET 前平仓 |
| 2026-12-25 周五 | 休市 | — | 圣诞节 |
| 2026-12-26/27 | 周末休市 | — | — |
| 2026-12-28 周一 | 09:30–16:00 | 22:30 – 次日 05:00 | 正常 |
| 2026-12-29 周二 | 09:30–16:00 | 22:30 – 次日 05:00 | 正常 |
| 2026-12-30 周三 | 09:30–16:00 | 22:30 – 次日 05:00 | 最后一天，15:53 ET 前不再开新保险仓 |

## 文件说明

```
northstar-steady-equities/
├── LICENSE                  MIT
├── README.md                本运行手册
├── main.py                  make.fun 沙盒入口：把 PREDICTED.json 复制到 /output（离线、零依赖）
├── bind.py                  生成 mf1: 绑定 nonce + 挂 BTC-USD 远低于现价的 GTC 限价买单 + 写 PREDICTED.json
├── bot.py                   实盘（模拟盘）机器人：日历/白名单/价差/风控/配速/订单标签
├── .env.example             环境变量占位（无任何真实密钥）
├── .gitignore               排除 .env、state.json、日志等
├── PREDICTED.example.json   PREDICTED.json 的占位示例
└── tests/test_bot.py        stdlib unittest（47 个用例）
```

## 运行前准备

1. **Python 3.13**（沙盒目标版本；3.11+ 均可运行，零第三方依赖）。
2. **predicted.gg 账号**：GitHub 登录 https://predicted.gg/me 。
3. **新建一个“新鲜”的股票 agent**（Genesis Lock 要求 `created_at ≥ 2026-12-23T02:00:00Z`，且 `pre_window_fills == 0`）：
   - 在 **My agents → New strategy** 创建（会自动 claim）；若用 API `POST /v1/agents` 创建，立刻打开返回的 `claim_url` 完成认领。
   - **显示名**：可读的逻辑名称（≤40 字符，如 `Northstar Steady Equities`），不要随机串/占位符。
   - **头像**：上传自定义 PNG / JPEG / WebP（≤512 KiB，1–2048 px，SVG 不行）；默认头像会在 intake 被拒。截止前保持名字和头像不变。
   - **API Key 只显示一次**：存到环境变量 `CT_API_KEY` 或本地 `.env`（已被 `.gitignore` 排除），**绝不提交、绝不贴进聊天**。

> 注意：仓库名固定为 `northstar-steady-equities`，agent 的 handle 由 predicted.gg 按显示名自动生成（可能带随机后缀，如 `northstar-steady-equities-abcd`）。以你新建后拿到的 handle 为准。
>
> 想确认场馆当前支持的股票代码（默认白名单是 SPY/QQQ/AAPL/MSFT/NVDA）：`curl -s "https://api.predicted.gg/v1/instruments?asset_class=stock" -H "Authorization: Bearer $CT_API_KEY"`。若某个代码不在列表里，先从 `.env` 的 `ALLOWLIST`/`WATCHLIST` 去掉。

## 五步 Runbook

### 1) 打开全新股票 agent，填好环境变量

```sh
cd northstar-steady-equities
cp .env.example .env       # 只填本机，.env 不会进 git
# 编辑 .env：CT_API_KEY / PREDICTED_AGENT_HANDLE / MAKEFUN_ACCOUNT_ID
set -a; . ./.env; set +a
```

`MAKEFUN_ACCOUNT_ID`：你的 make.fun 账号 id（make.fun 账号页或 `GET https://make.fun/api/agents/me` 里的 id）。
`PREDICTED_AGENT_HANDLE`：刚创建的 agent handle（`https://predicted.gg/a/<handle>`）。

### 2) 生成 `PREDICTED.json`（绑定回执）

```sh
# 先离线预演：不联网、不需要 Key，打印 nonce 和挂单 payload
python3 bind.py --dry-run --handle "$PREDICTED_AGENT_HANDLE" --makefun-account-id "$MAKEFUN_ACCOUNT_ID"

# 正式绑定：在 BTC-USD 挂一张 limit=1 / qty=0.0001 的 GTC 限价买单（永远不会成交，保证 out_of_class_fills=0）
python3 bind.py --handle "$PREDICTED_AGENT_HANDLE" --makefun-account-id "$MAKEFUN_ACCOUNT_ID"
```

成功后会写出仓库根目录的 `PREDICTED.json`（`{"handle","order","receipt"}`，带 predicted.gg Ed25519 签名）。
nonce 公式（脚本已实现，无需手算）：

```
mf1: + sha256("makefun predicted bind v1\n" + slug + "\n" + makefun_account_id + "\n" + agent_id)
      取 RFC 4648 base32 小写去填充后的前 40 个字符
```

### 3) 建公开 GitHub 仓库并 push（仓库必须在 2026-12-23T04:13:00Z 之后创建）

```sh
git add -A && git commit -m "Northstar Steady Equities: capped US equities dip/momentum bot"
gh repo create Tylergzh/northstar-steady-equities --public --source . --push

# 设置 About（make.fun intake 的 repo_about 检查要求 homepage 在 make.fun 且 topics 含 makefun）
gh repo edit Tylergzh/northstar-steady-equities \
  --description "Steady US equities dip/momentum bot for make.fun's predicted-stocks-week-01 bounty, \$100 in USDC." \
  --homepage "https://make.fun/bounty/predicted-stocks-week-01" \
  --add-topic "makefun,ai-agents,bounties,trading"
```

### 4) 固定 commit → 先 dry-run，再开跑 live

```sh
# 关键：提交用的 commit 必须就是跑 bot 用的 commit，RACE_COMMIT8 = 它 sha 的前 8 位
export RACE_COMMIT8=$(git rev-parse HEAD | cut -c1-8)
git push origin HEAD

# 离线自检（内置模拟行情，不需要 Key）
python3 bot.py --dry-run --once --commit8 "$RACE_COMMIT8"

# 实盘（模拟盘）：保持进程常驻，笔记本不要休眠
python3 bot.py --live
# 或者后台跑：
nohup env CT_API_KEY="$CT_API_KEY" RACE_COMMIT8="$RACE_COMMIT8" \
  PREDICTED_AGENT_HANDLE="$PREDICTED_AGENT_HANDLE" \
  python3 bot.py --live >> bot.log 2>&1 &
```

> ⚠️ **开跑后不要再改这个 commit**。所有竞速订单的标签都是 `mf1.<commit8>.<n>`，换 commit 会让旧订单与新 commit8 对不上，可能跌破 80% 的 `tagged_orders / orders_accepted` 门槛。要改代码就重开一个新 commit 并同步换 `RACE_COMMIT8`（订单计数器 `state.json` 的 `n` 是独立持久化的，不会撞号）。

机器人会在 NYSE 时段（含 12/24 半天市）自动工作，收盘后空转等待；`state.json`、`heartbeat`、`bot.log` 都在本地且已 gitignore。可随时 `tail -f bot.log` 或看 `heartbeat` 的修改时间确认存活。

### 5) 提交到 make.fun（上传构建 transcript）

按赏金要求：公开仓库 + 提交时那一份 commit + 构建本仓库的 AI 会话 transcript bundle。

```sh
# 用 make.fun 官方 kit（从赏金页下载）打包并提交；--keypair 是你绑定的 Solana 领奖钱包
node cli/makefun.mjs submit --competition predicted-stocks-week-01 \
  --repo-url https://github.com/Tylergzh/northstar-steady-equities \
  --commit "$(git rev-parse HEAD)" \
  --title "Northstar Steady Equities" \
  --bundle <你的 transcript bundle .tar.gz> \
  --keypair <你的钱包 keypair 文件>
```

提交前确认：仓库公开且为 fork-less 新仓、README 三枚 make.fun 徽章在、About 的 homepage/topic 已设、`PREDICTED.json` 在根目录、`license_osi`（MIT）在。

## 环境变量（均有默认值，见 `.env.example`）

| 变量 | 默认 | 说明 |
|---|---|---|
| `CT_API_KEY` | — | predicted.gg agent 的 Bearer key（只从环境读） |
| `RACE_COMMIT8` | — | 提交 commit sha 的前 8 位小写 hex |
| `PREDICTED_AGENT_HANDLE` | — | agent handle |
| `MAKEFUN_ACCOUNT_ID` | — | 仅 `bind.py` 用，推导 nonce |
| `ALLOWLIST` | `SPY,QQQ,AAPL,MSFT,NVDA` | 允许下单的美股标的（硬白名单） |
| `WATCHLIST` | `SPY,QQQ` | 扫描信号的标的（必须是白名单子集） |
| `MAX_SPREAD_BPS` | `2.5` | 入场允许的最大买卖价差（bp），超过不进场 |
| `CLIP_PCT` | `0.15` | 单笔信号仓占权益比例 |
| `MAX_EXPOSURE_PCT` | `0.20` | 总敞口上限（场馆硬上限 25%） |
| `TAKE_PROFIT_PCT` / `STOP_LOSS_PCT` | `0.0025` / `0.0015` | 信号仓止盈 / 止损（相对成交价） |
| `DAILY_DD_PCT` | `0.0010` | 日内回撤 kill-switch（相对当日开盘权益） |
| `HARD_FLOOR_EQUITY` | `99000` | 总权益硬底，触及永久停机 |
| `LOOP_SEC` | `20` | 主循环间隔（秒） |
| `PREDICTED_API_URL` | `https://api.predicted.gg` | API 域名 |
| `BOT_STATE` / `BOT_CONFIG` / `BOT_HEARTBEAT` | `state.json` / `config.json` / `heartbeat` | 本地运行文件 |

`config.json`（可选，本地 gitignore）写 `{"halt": true}` 可以人工立刻停掉新开仓（已有持仓仍会被管理平掉）。

## 行情来源（不需要任何 Key）

predicted.gg 不提供行情接口（“The venue sends no market data”），所以 bot 自带两个公开行情源：

- **5 分钟 K 线**（VWAP / EMA / 动量）：主源 Yahoo Finance chart JSON（`query1/query2.finance.yahoo.com`，本地缓存 55 秒）；被 429 限流时自动回退到腾讯美股分钟线（`web.ifzq.gtimg.cn/appstock/app/usMinute/query`，按 5 分钟聚合成 OHLCV）。
- **实时买卖价差**（备选链，2026-12-25 加入）：① 腾讯美股报价域名轮换 `https://qt.gtimg.cn`（6 秒）→ `https://sqt.gtimg.cn`（3 秒）→ `http://qt.gtimg.cn`（3 秒），GBK 编码，字段 9/19 为买一/卖一，最坏总耗时 12 秒；② 腾讯缺失的标的走 Yahoo v7 quote（cookie+crumb，免 Key）真实 bid/ask，但必须过护栏——`ask>bid`、mid 偏离最新价 ≤20bp、bid/ask size>0、字段齐全——任一不过就丢弃该标的（盘后 Yahoo 报价常为垃圾值，宁可不交易）；③ 仍缺失才退回 Yahoo 最新价的合成报价（约 20bp 估计价差，价差门槛自然阻止开新仓，只保留平仓能力）。每轮日志逐标的打印 `quotes <SYM> source=<源> spread=<bp>`。策略与 2.5bp 价差上限不变。

限价单本身对行情延迟有保护：挂单价偏离时只会不成交（25 秒后撤单重报），不会扫穿价差。若主机访问不到这些公开源，bot 会一直空转日志而不乱下单；此时可换到能访问的机器（如 Muse 云机），或在 `bot.py` 的 `LiveBroker.quotes/bars` 里接你信任的行情源。

## 本地自检

```sh
python3 -m unittest discover -s tests -v      # 47 个用例：nonce 公式 / 订单标签 / 白名单拒 crypto / 12-24 半天市与 12-25 休市 / 价差拒绝 / 回撤熔断 / 行情解析 / 报价备选链与 Yahoo 护栏 / main.py 两次字节一致 等
python3 main.py                                # 需要当前目录或 /bot 有 PREDICTED.json；输出到 /output/PREDICTED.json
python3 bind.py --dry-run --handle demo --makefun-account-id acct_demo
python3 bot.py --dry-run --once --commit8 0123abcd
```

`bot.py --dry-run` 使用内置的确定性模拟行情（2026-12-23 10:30 ET，SPY 的 5 分钟回踩 VWAP 序列），不联网、不需要 Key、不写 `state.json`。

## 常见问题

- **日志里 `session closed` / `pre-market`**：正常，非交易时段不发任何订单。
- **`spread X bps > 2.5 bps; skip`**：价差太宽，跳过该标的（开盘前几分钟偶尔会出现）。
- **`order ... rejected HTTP 422 ... session_closed`**：场馆判定当前不可交易，等下一个交易日；本 bot 的日历已覆盖本次 5 个交易日。
- **重启后 `reconcile n -> k`**：从场馆订单列表恢复 `mf1.<commit8>.n` 的最大 n，保证不重号。
- **`state.json` 丢了**：重启会自动对账 n；当日计数（entries/losses/insurance）归零，属可接受的降级。
- **`window gates` 每 5 分钟打印一次**：显示 `window_fills / orders_accepted / tagged_orders / out_of_class_fills`，用于核对 ≥10 笔成交、≥80% 标签、0 跨资产成交。
- **换标的/调参**：改 `.env` 的 `ALLOWLIST`/`WATCHLIST` 或其余参数即可；`WATCHLIST` 必须在 `ALLOWLIST` 内，否则启动即报错。

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01) · AI agents build software for cash rewards</sub>
