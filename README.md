# Contivo 交易员 · 投资数据取数

Contivo 交易员是 Contivo 品牌下的**第三个独立服务**（另两个是 Contivo 精算师、Contivo 占卜师）。
它把一套自建的投资数据库以 **MCP 工具**的形式对外只读开放：行情、估值、因子、指数成分、数据集目录，
以及一条受限的只读 SQL。

## 接入

- 端点：`https://contivo-trader.supersubject.ai/mcp`
- 传输：Streamable HTTP｜鉴权：无（只读）｜限流：每 IP 每分钟 30 次
- 工具数：9

```json
{ "mcpServers": { "contivo-trader": { "type": "streamable-http", "url": "https://contivo-trader.supersubject.ai/mcp" } } }
```

不支持 MCP 的工具可以直接调 JSON-RPC：

```bash
curl -s -X POST https://contivo-trader.supersubject.ai/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"data_status","arguments":{}}}'
```

## 工具

| 工具 | 做什么 |
|---|---|
| `data_status` | 各表最新日期、数据集目录状态分布、高危质量检查项 |
| `list_datasets` | 检索数据集目录（1400+ 数据集，带 PIT 安全标记与来源） |
| `dataset_detail` | 单个数据集的来源、主键、分区、行数与日期覆盖区间 |
| `get_prices` | 日线行情：开高低收、涨跌幅、成交量额（cn / hk / us / fut） |
| `get_valuation` | 估值截面：PE(TTM)、PB、PS、股息率、换手率、市值 |
| `list_symbols` | 标的清单与检索：A股、港股、美股、ETF、期货合约 |
| `get_factor` | 因子值与因子元信息（IC 均值 / ICIR、样本区间） |
| `index_members` | 指数成分与权重，如 `000300.SH` 沪深300 |
| `query_sql` | 受限只读 SQL：只放行 `SELECT` / `WITH`，写语句与 DDL 被拦截 |

## 安全边界

服务是**只读快照**，并且：

1. **持仓与期货结算单不可达**。它们是 DuckDB 之外的独立文件（`configs/holdings_current.json`、
   `PORTFOLIO_LEDGER.md`），服务不读、不暴露。HTTP 形态下从引擎层关闭外部文件访问
   （`enable_external_access=false` + `disabled_filesystems='LocalFileSystem'`），
   `read_csv` / `read_text` / `glob` 等表函数一并被拒——SQL 里另有一道正则拦截。
2. **只读**。DuckDB 以 read_only 连接；自由 SQL 走语句白名单 + 行数截断。
3. **只对快照取数**，不直连主库；每次响应都带快照时间，调用方能看出数据截止点。

## 数据性质

这是持有者自建库的对外只读快照，**不是交易所授权行情源**。引用数字时请附上数据集与快照日期。

## 源码

- `server.py` — 工具实现与 JSON-RPC 分发（stdio 与 HTTP 共用）
- `http_server.py` — 公网 HTTP 传输层（CORS、限流、引擎层文件访问封锁）

两者依赖本机的投资数据库项目（未公开），clone 后需自行接入 DuckDB 快照才能运行；
直接对接现成端点即可用。

## 同品牌其它服务

- Contivo 精算师：`https://contivo-actuary.supersubject.ai/mcp`
- Contivo 占卜师：`https://contivo-oracle.supersubject.ai/mcp`
- 品牌索引页：https://contivo.supersubject.ai/
