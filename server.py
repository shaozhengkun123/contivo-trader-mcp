#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Contivo 交易员 · 投资数据库 MCP 核心（stdio，只读）。

把《超级投资家》的本地 DuckDB 仓暴露成 MCP 工具，让本机任何 AI 客户端
（Claude Code / Codex / Kimi Code / MiniMax Code）能直接查行情、估值、因子、
数据集目录和数据治理状态。公网 HTTP 版见同目录 http_server.py（复用这里的
工具实现与 handle()，只换传输层）。

形态边界：
- 主库 278GiB、快照 4.3T，公网托管既不现实也不该做 —— 公网形态是本机
  常驻 HTTP 服务 + 隧道，只读快照，不搬数据；
- 库里有真实持仓（configs/holdings_current.json）与期货结算单
  （PORTFOLIO_LEDGER.md，含第三方姓名/客户号/结算金额），公网形态下不可达。

所以本服务：
1. **只读快照**，不直连主库 —— 遵守 AGENTS.md「研究会话禁止直连主库」，
   同时避开写者持锁时只读连接被拒的问题；每次响应都会带上快照时间，
   让调用方知道数据截止点。
2. **不提供持仓/台账类工具**，持仓与结算单不在可读范围内。
3. **只读查询**走 DuckDB read_only 连接，并对自由 SQL 做语句白名单与行数截断。
   公网 HTTP 版另在引擎层关闭外部文件访问（enable_external_access=false）。

依赖：只用标准库 + 已在 .venv 里的 duckdb，不新增任何包。
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

REPO = Path("/Users/szk/超级投资家")
SRC = REPO / "src"
sys.path.insert(0, str(SRC))

from db.connect import open_for_read  # noqa: E402  （项目自己的连接层）

# ---------------------------------------------------------------- 连接

_CON = None
_SOURCE = None


def con():
    """惰性打开只读快照连接（进程内复用）。"""
    global _CON, _SOURCE
    if _CON is None:
        _CON, _SOURCE = open_for_read(prefer_main=False, verbose=False)
    return _CON


def source_label() -> str:
    if _SOURCE is None:
        con()
    return _SOURCE


def _run(sql: str, params: list | None = None):
    return con().execute(sql, params or []).fetchdf()


def _fmt(df, limit: int = 200) -> str:
    if df is None or len(df) == 0:
        return "（无数据）"
    if len(df) > limit:
        df = df.head(limit)
    return df.to_string(index=False, max_colwidth=60)


# ---------------------------------------------------------------- 工具实现


def t_data_status(args: dict) -> str:
    """数据新鲜度、治理状态与已知问题。"""
    c = con()
    snap = source_label()
    lines = [f"数据源：{snap}", ""]

    for schema, table in (
        ("cn", "daily"), ("cn", "daily_basic"), ("hk", "daily"),
        ("us", "daily"), ("fut", "daily"), ("idx", "weight"),
    ):
        try:
            r = c.execute(
                f"SELECT max(trade_date) FROM {schema}.{table}"
            ).fetchone()
            lines.append(f"- {schema}.{table} 最新日期：{r[0]}")
        except Exception as e:  # 表可能不存在
            lines.append(f"- {schema}.{table} 读取失败：{str(e)[:60]}")

    for schema, table in (("factors", "values"), ("spot", "sunsirs_basis_daily")):
        try:
            r = c.execute(
                f"SELECT max(trade_date) FROM {schema}.{table}"
            ).fetchone()
            lines.append(f"- {schema}.{table} 最新日期：{r[0]}")
        except Exception as e:
            lines.append(f"- {schema}.{table} 读取失败：{str(e)[:60]}")

    lines.append("")
    lines.append("数据集目录状态分布（meta.dataset_catalog）：")
    lines.append(_fmt(_run(
        "SELECT status, count(*) AS n FROM meta.dataset_catalog GROUP BY 1 "
        "ORDER BY n DESC")))

    lines.append("")
    lines.append("分层分布：")
    lines.append(_fmt(_run(
        "SELECT layer, count(*) AS n FROM meta.dataset_catalog GROUP BY 1 "
        "ORDER BY n DESC")))

    try:
        q = _run(
            "SELECT check_name, status, severity, updated_at FROM meta.data_quality "
            "WHERE severity IN ('high','critical') ORDER BY updated_at DESC LIMIT 20")
        lines.append("")
        lines.append("高危质量检查项（最近 20 条）：")
        lines.append(_fmt(q))
    except Exception as e:
        lines.append(f"\n质量检查读取失败：{str(e)[:80]}")

    status_file = REPO / "DATA_VALIDATION_STATUS.md"
    if status_file.exists():
        head = status_file.read_text(encoding="utf-8")[:600]
        lines.append("")
        lines.append("DATA_VALIDATION_STATUS.md 摘要：")
        lines.append(head)

    return "\n".join(lines)


def t_list_datasets(args: dict) -> str:
    """按关键词/层/schema 查数据集目录（不硬编码表名）。"""
    q = args.get("query", "")
    layer = args.get("layer", "")
    schema = args.get("schema", "")
    status = args.get("status", "")
    limit = int(args.get("limit", 40))

    sql = "SELECT dataset_id, layer, schema_name, table_name, pit_safe, status, source FROM meta.dataset_catalog WHERE 1=1"
    params: list = []
    if q:
        sql += " AND (dataset_id ILIKE ? OR source ILIKE ?)"
        params += [f"%{q}%", f"%{q}%"]
    if layer:
        sql += " AND layer = ?"
        params.append(layer)
    if schema:
        sql += " AND schema_name = ?"
        params.append(schema)
    if status:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY dataset_id LIMIT ?"
    params.append(limit)
    df = _run(sql, params)
    return _fmt(df, limit) if df is not None else "（无数据）"


def t_dataset_detail(args: dict) -> str:
    """单个数据集的登记信息、覆盖区间与可用性标记。"""
    did = args.get("dataset_id", "").strip()
    if not did:
        return "dataset_id 不能为空"
    df = _run(
        "SELECT * FROM meta.dataset_catalog WHERE dataset_id = ?", [did])
    if df is None or len(df) == 0:
        return f"未找到数据集：{did}"
    out = ["【登记信息】", _fmt(df, 5)]
    try:
        schema = df["schema_name"].iloc[0]
        table = df["table_name"].iloc[0]
        inv = _run(
            "SELECT object_name, row_count, column_count, date_col, date_min, date_max "
            "FROM meta.asset_inventory WHERE schema_name = ? AND object_name = ?",
            [schema, table])
        out.append("")
        out.append("【资产清单】")
        out.append(_fmt(inv, 5))
    except Exception as e:
        out.append(f"\n资产清单读取失败：{str(e)[:80]}")
    return "\n".join(out)


def _price_table(market: str) -> tuple[str, str]:
    return {
        "cn": ("cn", "daily"), "hk": ("hk", "daily"),
        "us": ("us", "daily"), "fut": ("fut", "daily"),
    }.get(market, ("cn", "daily"))


def t_get_prices(args: dict) -> str:
    """日线行情（开高低收、成交量额、涨跌幅）。"""
    market = args.get("market", "cn").lower()
    codes = args.get("codes") or []
    if isinstance(codes, str):
        codes = [c.strip() for c in codes.split(",") if c.strip()]
    start = str(args.get("start", ""))[:10]
    end = str(args.get("end", ""))[:10]
    limit = int(args.get("limit", 200))
    if not codes:
        return "codes 不能为空（ts_code 列表，如 000001.SZ）"
    schema, table = _price_table(market)
    ph = ", ".join("?" for _ in codes)
    sql = (f"SELECT * FROM {schema}.{table} WHERE ts_code IN ({ph})")
    params: list = list(codes)
    if start:
        sql += " AND trade_date >= ?"
        params.append(start)
    if end:
        sql += " AND trade_date <= ?"
        params.append(end)
    sql += " ORDER BY ts_code, trade_date LIMIT ?"
    params.append(limit)
    return f"（{source_label()}）\n" + _fmt(_run(sql, params), limit)


def t_get_valuation(args: dict) -> str:
    """估值截面：PE/PB/PS/股息率/换手率/市值。"""
    date = str(args.get("date", ""))[:10]
    codes = args.get("codes") or []
    if isinstance(codes, str):
        codes = [c.strip() for c in codes.split(",") if c.strip()]
    limit = int(args.get("limit", 100))
    sql = "SELECT * FROM cn.daily_basic WHERE 1=1"
    params: list = []
    if date:
        sql += " AND trade_date = ?"
        params.append(date)
    if codes:
        ph = ", ".join("?" for _ in codes)
        sql += f" AND ts_code IN ({ph})"
        params += list(codes)
    sql += " ORDER BY ts_code LIMIT ?"
    params.append(limit)
    return f"（{source_label()}）\n" + _fmt(_run(sql, params), limit)


def t_list_symbols(args: dict) -> str:
    """标的清单（A股/港股/美股/ETF/期货）。"""
    market = args.get("market", "cn").lower()
    q = str(args.get("query", "")).strip()
    limit = int(args.get("limit", 50))
    spec = {
        "cn": ("cn", "stock_basic", "ts_code, symbol, name, industry, market, exchange, list_status, list_date"),
        "hk": ("hk", "stock_basic", "ts_code, symbol, name, list_status, list_date"),
        "us": ("us", "stock_basic", "ts_code, symbol, name, exchange, list_status"),
        "etf": ("cn", "etf_basic", "ts_code, csname, extname, index_name, list_status, exchange"),
        "fut": ("fut", "daily", "ts_code, max(trade_date) as last_date"),
    }.get(market)
    if not spec:
        return f"未知 market：{market}（可用：cn / hk / us / etf / fut）"
    schema, table, cols = spec
    sql = f"SELECT {cols} FROM {schema}.{table}"
    params: list = []
    if q:
        sql = f"SELECT {cols} FROM {schema}.{table} WHERE ts_code ILIKE ? OR name ILIKE ?"
        params = [f"%{q}%", f"%{q}%"]
    if market == "fut":
        sql = ("SELECT ts_code, max(trade_date) AS last_date, count(*) AS n "
               "FROM fut.daily WHERE ts_code ILIKE ? GROUP BY 1 ORDER BY 1"
               if q else
               "SELECT ts_code, max(trade_date) AS last_date, count(*) AS n "
               "FROM fut.daily GROUP BY 1 ORDER BY 1")
    sql += " LIMIT ?"
    params.append(limit)
    return f"（{source_label()}）\n" + _fmt(_run(sql, params), limit)


def t_get_factor(args: dict) -> str:
    """因子值 + 因子元信息（IC、样本区间）。"""
    name = str(args.get("factor_name", "")).strip()
    codes = args.get("codes") or []
    if isinstance(codes, str):
        codes = [c.strip() for c in codes.split(",") if c.strip()]
    start = str(args.get("start", ""))[:10]
    end = str(args.get("end", ""))[:10]
    limit = int(args.get("limit", 200))
    if not name:
        meta = _run("SELECT * FROM factors.metadata ORDER BY factor_name LIMIT 60")
        return "【因子清单】\n" + _fmt(meta, 60)
    out = []
    try:
        m = _run("SELECT * FROM factors.metadata WHERE factor_name = ?", [name])
        out.append("【因子元信息】")
        out.append(_fmt(m, 5))
    except Exception as e:
        out.append(f"因子元信息读取失败：{str(e)[:80]}")
    sql = "SELECT * FROM factors.values WHERE factor_name = ?"
    params: list = [name]
    if codes:
        ph = ", ".join("?" for _ in codes)
        sql += f" AND ts_code IN ({ph})"
        params += list(codes)
    if start:
        sql += " AND trade_date >= ?"
        params.append(start)
    if end:
        sql += " AND trade_date <= ?"
        params.append(end)
    sql += " ORDER BY trade_date DESC, ts_code LIMIT ?"
    params.append(limit)
    out.append(f"\n（{source_label()}）")
    out.append(_fmt(_run(sql, params), limit))
    return "\n".join(out)


def t_index_members(args: dict) -> str:
    """指数成分与权重（如 000300.SH 沪深300）。"""
    code = str(args.get("index_code", "")).strip()
    date = str(args.get("date", ""))[:10]
    limit = int(args.get("limit", 100))
    sql = ("SELECT index_code, con_code, trade_date, weight FROM idx.weight "
           "WHERE index_code = ?")
    params: list = [code]
    if date:
        sql += " AND trade_date = ?"
        params.append(date)
    sql += " ORDER BY trade_date DESC, weight DESC LIMIT ?"
    params.append(limit)
    return f"（{source_label()}）\n" + _fmt(_run(sql, params), limit)


# 自由 SQL 的语句白名单：只放行只读查询。
_BLOCKED = re.compile(
    r"\b(attach|detach|copy|export|import|install|load|pragma|checkpoint|vacuum|"
    r"insert|update|delete|create|drop|alter|truncate|replace|merge|grant|revoke|"
    r"set|call|prepare|execute)\b",
    re.IGNORECASE)

# DuckDB 的文件读取表函数（read_csv / read_text / read_parquet / read_json ...）
# 能绕过「只允许 SELECT」这条规则去读磁盘上的任意文件，例如真实持仓
# configs/holdings_current.json 与期货结算单 PORTFOLIO_LEDGER.md。
# 公网开放后这些一律要拦死，否则第三方结算单（含客户姓名/客户号/结算金额）
# 会被陌生人用一句 SELECT 读走。
_FILE_READ = re.compile(
    r"\b(read_csv|read_csv_auto|read_text|read_parquet|read_json|read_json_auto|"
    r"read_ndjson|read_ndjson_auto|read_blob|read_npy|read_xlsx|glob)\s*\(",
    re.IGNORECASE)


def t_query_sql(args: dict) -> str:
    """受限只读 SQL（SELECT / WITH；禁写语句与 DDL 与文件读取，自动截断行数）。"""
    sql = str(args.get("sql", "")).strip().rstrip(";")
    limit = int(args.get("limit", 100))
    if not sql:
        return "sql 不能为空"
    if not re.match(r"^\s*(select|with)\b", sql, re.IGNORECASE):
        return "查询被拦截：只允许 SELECT / WITH 开头的只读查询"
    m = _BLOCKED.search(sql)
    if m:
        return f"查询被拦截：包含不允许的关键字「{m.group(0)}」"
    m = _FILE_READ.search(sql)
    if m:
        return f"查询被拦截：不允许读取本地文件（{m.group(1)}）"
    try:
        df = _run(sql)
    except Exception as e:
        return f"查询失败：{str(e)[:300]}"
    return f"（{source_label()}）\n" + _fmt(df, limit)


# ---------------------------------------------------------------- 工具注册

TOOLS = [
    {
        "name": "data_status",
        "title": "查数据新鲜度与治理状态",
        "description": "Contivo 交易员：本地投资数据库的新鲜度与治理状态：各表最新日期、数据集目录状态分布、高危质量检查项、DATA_VALIDATION_STATUS 摘要。",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": t_data_status,
    },
    {
        "name": "list_datasets",
        "title": "检索数据集目录",
        "description": "Contivo 交易员：按关键词/层/schema/状态检索数据集目录（meta.dataset_catalog，1400+ 数据集，带 PIT 安全标记与来源）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "数据集 ID 或来源关键词"},
                "layer": {"type": "string", "description": "bronze / silver / gold / raw / meta"},
                "schema": {"type": "string", "description": "cn / hk / us / fut / idx / factors ..."},
                "status": {"type": "string", "description": "production / active / planned / watch ..."},
                "limit": {"type": "integer", "description": "返回条数，默认 40", "default": 40},
            },
        },
        "fn": t_list_datasets,
    },
    {
        "name": "dataset_detail",
        "title": "查数据集登记信息",
        "description": "Contivo 交易员：单个数据集的登记信息：来源、主键、分区、PIT 安全标记、状态、行数与日期覆盖区间。",
        "inputSchema": {
            "type": "object",
            "properties": {"dataset_id": {"type": "string", "description": "如 cn.daily / fut.daily"}},
            "required": ["dataset_id"],
        },
        "fn": t_dataset_detail,
    },
    {
        "name": "get_prices",
        "title": "取日线行情",
        "description": "Contivo 交易员：日线行情：开高低收、涨跌幅、成交量额。支持 A股(cn)、港股(hk)、美股(us)、期货(fut)。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "market": {"type": "string", "description": "cn / hk / us / fut", "default": "cn"},
                "codes": {"type": "array", "items": {"type": "string"}, "description": "ts_code 列表"},
                "start": {"type": "string", "description": "起始日期 YYYYMMDD"},
                "end": {"type": "string", "description": "结束日期 YYYYMMDD"},
                "limit": {"type": "integer", "default": 200},
            },
            "required": ["codes"],
        },
        "fn": t_get_prices,
    },
    {
        "name": "get_valuation",
        "title": "取估值截面",
        "description": "Contivo 交易员：估值截面：PE(TTM)、PB、PS、股息率、换手率、总市值/流通市值。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "交易日 YYYYMMDD"},
                "codes": {"type": "array", "items": {"type": "string"}},
                "limit": {"type": "integer", "default": 100},
            },
        },
        "fn": t_get_valuation,
    },
    {
        "name": "list_symbols",
        "title": "查标的代码与名称",
        "description": "Contivo 交易员：标的清单与检索：A股、港股、美股、ETF、期货合约（代码/名称/行业/上市状态）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "market": {"type": "string", "description": "cn / hk / us / etf / fut", "default": "cn"},
                "query": {"type": "string", "description": "代码或名称关键词"},
                "limit": {"type": "integer", "default": 50},
            },
        },
        "fn": t_list_symbols,
    },
    {
        "name": "get_factor",
        "title": "取因子值与因子元信息",
        "description": "Contivo 交易员：因子值与因子元信息（含 IC 均值/ICIR、样本区间）。不给 factor_name 时返回因子清单。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "factor_name": {"type": "string"},
                "codes": {"type": "array", "items": {"type": "string"}},
                "start": {"type": "string"},
                "end": {"type": "string"},
                "limit": {"type": "integer", "default": 200},
            },
        },
        "fn": t_get_factor,
    },
    {
        "name": "index_members",
        "title": "取指数成分与权重",
        "description": "Contivo 交易员：指数成分与权重（idx.weight），如 000300.SH 沪深300。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "index_code": {"type": "string", "description": "如 000300.SH"},
                "date": {"type": "string", "description": "交易日 YYYYMMDD"},
                "limit": {"type": "integer", "default": 100},
            },
            "required": ["index_code"],
        },
        "fn": t_index_members,
    },
    {
        "name": "query_sql",
        "title": "跑只读 SQL 取数",
        "description": "Contivo 交易员：受限只读 SQL：只允许 SELECT / WITH，拦截写语句与 DDL，行数自动截断。用于目录外的临时取数。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sql": {"type": "string", "description": "SELECT/WITH 查询"},
                "limit": {"type": "integer", "default": 100},
            },
            "required": ["sql"],
        },
        "fn": t_query_sql,
    },
]

TOOL_BY_NAME = {t["name"]: t for t in TOOLS}


# ---------------------------------------------------------------- MCP 协议

PROTOCOL = "2024-11-05"


def _tool_schema(t: dict) -> dict:
    return {
        "name": t["name"],
        "title": t["title"],
        "description": t["description"],
        "inputSchema": t["inputSchema"],
    }


def handle(msg: dict) -> dict | None:
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        version = params.get("protocolVersion") or PROTOCOL
        return {
            "jsonrpc": "2.0", "id": mid,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "contivo-trader", "version": "1.0.0"},
            },
        }

    if method in ("notifications/initialized", "notifications/cancelled"):
        return None

    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0", "id": mid,
            "result": {"tools": [_tool_schema(t) for t in TOOLS]},
        }

    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        tool = TOOL_BY_NAME.get(name)
        if not tool:
            return _err(mid, -32602, f"未知工具：{name}")
        try:
            text = tool["fn"](args)
            is_error = False
        except Exception as e:  # 工具异常要回给调用方，不能把进程打死
            text = f"工具执行失败：{type(e).__name__}: {e}"
            is_error = True
        return {
            "jsonrpc": "2.0", "id": mid,
            "result": {"content": [{"type": "text", "text": text}], "isError": is_error},
        }

    if mid is None:
        return None
    return _err(mid, -32601, f"不支持的方法：{method}")


def _err(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def main() -> None:
    # stdout 只能是 JSON-RPC；日志走 stderr。
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            print(json.dumps(_err(None, -32700, f"解析失败：{e}")),
                  file=sys.stdout, flush=True)
            continue
        resp = handle(msg)
        if resp is not None:
            print(json.dumps(resp, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
