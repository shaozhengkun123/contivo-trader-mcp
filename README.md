# Contivo 交易员 · 投资数据库 MCP（`contivo-trader`）

[![Listed on AllMCPs](https://allmcps.com/api/badge/contivo-trader?style=shield)](https://allmcps.com/mcp/contivo-trader)

把《超级投资家》的本地 DuckDB 仓暴露成 MCP 工具，让任何 AI 客户端直接查
行情、估值、因子、数据集目录与数据治理状态。

- 端点形态：**公网 Streamable HTTP**（`https://contivo-trader.supersubject.ai/mcp`）＋ 本地 stdio，两端工具与口径完全一致
- 机器可读元数据：`https://contivo-trader.supersubject.ai/server.json`（MCP 注册表格式，目录平台按它抓服务名与接入方式）
- 公网形态的实现：本机 launchd 常驻 HTTP 服务（127.0.0.1:8756，`http_server.py`）经 cloudflared 隧道对外；**数据不出本机**
- 依赖：只用标准库 + 项目 `.venv` 里已有的 `duckdb`，**不新增任何包**
- 源文件：`tools/mcp_invest/server.py`（工具实现与 stdio 传输）、`tools/mcp_invest/http_server.py`（公网传输层）
- 自检：`test_server.py`（stdio 协议往返 + 安全断言）、`verify_streamable_http.py`（公网协议路径 + SSE 上限）、`probe_public_security.py`（公网文件读取绕过探测）
- 公网接入参数与踩坑：`/Users/szk/坤哥的商业观察/05-系统工具/rules-mcp/接入清单.md`

## 形态：公网 + 本地双形态

2026-11-29 起公网开放（用户拍板）。公网形态**不是**把数据库搬上云：

- 主库 278 GiB、快照 4.3T 搬不进 Cloudflare Worker，所以公网形态是「服务跑在本机、数据不出本机」，由本机 HTTP 服务 + 隧道对外提供。
- 库里有真实持仓（`configs/holdings_current.json`）与期货结算单（`PORTFOLIO_LEDGER.md`，含第三方姓名、客户号、期初结存与保证金占用），两者在 DuckDB 之外。公网进程启动时在引擎层关闭外部文件访问（`enable_external_access=false` + `disabled_filesystems='LocalFileSystem'`），自由 SQL 另有正则拦截 `read_csv` / `read_text` / `glob` 等表函数；两道防护都要验。
- **不提供任何持仓/台账类工具**——服务只读行情、估值、因子、目录与状态。

## 数据读取纪律

- **只读快照，不直连主库**。遵守 `AGENTS.md`「研究会话禁止直连主库」：
  写者持锁时只读连接会被拒，因此统一读 `data_cache/snapshots/` 下最新快照。
  每个工具返回都带 `snapshot:market_YYYYMMDD_HHMMSS.duckdb` 标签，
  调用方据此知道数据截止点（快照一般落后主库几十分钟）。
- 连接层复用项目自己的 `src/db/connect.py::open_for_read()`，不另写连接逻辑。
- `query_sql` 走 DuckDB `read_only` 连接，并额外做语句白名单：
  只放行 `SELECT` / `WITH`，拦截 `attach/copy/export/install/load/pragma/
  insert/update/delete/create/drop/alter/truncate/merge/set/call` 等关键字，
  并截断返回行数与列宽。

## 工具一览

| 工具 | 作用 |
|---|---|
| `data_status` | 各表最新日期、dataset_catalog 状态/分层分布、高危质量检查项、DATA_VALIDATION_STATUS 摘要 |
| `list_datasets` | 检索 1400+ 数据集目录（按关键词/层/schema/状态），带 `pit_safe` 与来源 |
| `dataset_detail` | 单个数据集的登记信息、覆盖区间、可用性标记 |
| `get_prices` | 日线行情：A股 / 港股 / 美股 / 期货 |
| `get_valuation` | 估值截面：PE(TTM)、PB、PS、股息率、换手率、市值 |
| `list_symbols` | 标的清单与检索：A股 / 港股 / 美股 / ETF / 期货合约 |
| `get_factor` | 因子值 + 因子元信息（IC 均值、ICIR、样本区间） |
| `index_members` | 指数成分与权重（`idx.weight`） |
| `query_sql` | 受限只读 SQL，用于目录外的临时取数 |

## 挂到客户端

Codex CLI（已配好，`~/.codex/config.toml`）：

```bash
codex mcp add contivo-trader -- /Users/szk/超级投资家/.venv/bin/python \
  /Users/szk/超级投资家/tools/mcp_invest/server.py
```

Claude Code / Claude Desktop（`~/.claude.json` 或 settings）：

```json
{ "mcpServers": {
    "contivo-trader": {
      "command": "/Users/szk/超级投资家/.venv/bin/python",
      "args": ["/Users/szk/超级投资家/tools/mcp_invest/server.py"]
    }
} }
```

Kimi Code CLI（`~/.kimi-code/mcp.json`）与 MiniMax Code（`mcp-manage`）同形。

## 可复制粘贴提示词（给本机 AI 工具）

交易员是**本地 stdio 服务**，没有公网端点。把下面这段贴给本机的 AI 工具
（Claude Code / Cursor / Codex / Kimi Code / MiniMax Code），它就知道怎么用：

```
我要查本地投资数据库。请使用「Contivo 交易员」MCP（本地 stdio 服务 contivo-trader），不要凭记忆报数字。

可用工具：data_status（数据新鲜度与治理状态）、list_datasets / dataset_detail（数据集目录与明细）、get_prices（行情）、get_valuation（估值指标）、list_symbols（标的代码与名称）、get_factor（因子值）、index_members（指数成分）、query_sql（只读 SQL，只放行 SELECT/WITH，写语句与 DDL 会被拦截）。

回答纪律：
1. 报任何数字都要说明取自哪个数据集、哪个快照日期。
2. 数据是时点快照。先看 data_status 再回答，不要用过期快照冒充最新。
3. 只做取数与事实陈述，不给买卖建议、不给仓位建议。
4. 服务只读，不暴露我的持仓与期货结算单；不要试图通过 SQL 读取它们。
```

同一份提示词也放在 Contivo 品牌入口页 `https://contivo.supersubject.ai/`（三个服务各自独立成条）。

## 自检

```bash
cd /Users/szk/超级投资家 && .venv/bin/python tools/mcp_invest/test_server.py
```

覆盖：initialize 握手、工具清单完整性、`get_prices` 真取到行情、
写语句被拦截、只读 SQL 可执行、未知工具返回错误、缺参数有提示。

## 已知边界

- 因子表 `factors.values` 最新只到 20260626，比行情落后约 5 个月；
  `data_status` 会列出各表真实最新日期，用前先看。
- `dataset_catalog` 里 4 个数据集状态仍是 `planned`，不要当成已有数据引用。
- 自由 SQL 在大表（如 `cn.mins_1min` 20 亿行）上可能很慢，先用
  `meta.asset_inventory` 确认行数与日期区间再查。
