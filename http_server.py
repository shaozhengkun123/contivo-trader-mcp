#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Contivo 交易员 · 公网 HTTP MCP 服务（streamable-http）。

在本地 stdio 服务（tools/mcp_invest/server.py）之上加一层 HTTP 传输，
让任意 MCP 客户端通过 https://contivo-trader.supersubject.ai/mcp 接入。

形态说明（与 stdio 版一致，边界不变）：
1. **只读快照**，不直连主库 —— 遵守 AGENTS.md「研究会话禁止直连主库」；
   每次响应都带上快照时间，让调用方知道数据截止点。
2. **不提供持仓/台账类工具** —— 真实持仓在 configs/holdings_current.json、
   期货结算单在 PORTFOLIO_LEDGER.md，都是 DuckDB 之外的独立文件，
   本服务不读、不暴露，公网形态下也不可达。
3. **只读查询** —— DuckDB read_only 连接，自由 SQL 走语句白名单 + 行数截断。

依赖：只用标准库 + 项目 .venv 里已有的 duckdb，不新增任何包。
"""
from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path("/Users/szk/超级投资家")
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tools" / "mcp_invest"))

from server import TOOLS, TOOL_BY_NAME, handle, source_label  # noqa: E402

PROTOCOL = "2024-11-05"


def _harden_connection() -> None:
    """进程级关闭 DuckDB 的外部文件访问（公网形态的安全兜底）。

    正则拦截 SQL 里的 read_csv/read_text 是第一道防线，但字符串匹配总有
    被绕过的空间。这里再从 DuckDB 引擎层把外部访问整个关掉：
      - enable_external_access = false → 禁掉文件读取与扩展安装
      - disabled_filesystems = 'LocalFileSystem' → 连本地文件系统都不可达
    真实持仓 configs/holdings_current.json 与期货结算单 PORTFOLIO_LEDGER.md
    在 DuckDB 之外，公网形态下必须读不到。

    只在 HTTP（公网）服务里做，本地 stdio 研究服务不受影响。
    """
    import server as trader_server  # noqa: PLC0415

    # 提前建好连接并打上限制，替换掉 server.py 的惰性打开。
    con, source = trader_server.open_for_read(prefer_main=False, verbose=False)
    con.execute("SET enable_external_access = false")
    con.execute("SET disabled_filesystems = 'LocalFileSystem'")
    trader_server._CON = con
    trader_server._SOURCE = source
    sys.stderr.write(
        f"[contivo-trader] 外部文件访问已关闭（源 {source}）\n")
    sys.stderr.flush()

# ---------------------------------------------------------------- 限流
#
# 公网开放后要防止单人把本机查爆。isolate 内按 IP 计数的内存节流：
# 跨进程/跨实例不共享，只作兜底；真正的硬边界是 Cloudflare 区域限流规则。

RATE_WINDOW_S = 60
RATE_MAX_PER_MIN = int(os.environ.get("CONTIVO_TRADER_RATE_MAX", "30"))

_hits: dict[str, list[float]] = {}
_hits_lock = threading.Lock()


def rate_ok(client: str) -> bool:
    import time
    now = time.time()
    with _hits_lock:
        arr = [t for t in _hits.get(client, []) if now - t < RATE_WINDOW_S]
        if len(arr) >= RATE_MAX_PER_MIN:
            _hits[client] = arr
            return False
        arr.append(now)
        _hits[client] = arr
        # 顺手清掉过期条目，避免内存无限增长
        if len(_hits) > 5000:
            for k in list(_hits):
                if not [t for t in _hits[k] if now - t < RATE_WINDOW_S]:
                    del _hits[k]
        return True


# ---------------------------------------------------------------- HTTP

CORS_HEADERS = {
    "access-control-allow-origin": "*",
    "access-control-allow-methods": "GET, POST, OPTIONS",
    "access-control-allow-headers": "content-type, accept, authorization, mcp-session-id, mcp-protocol-version",
    "access-control-expose-headers": "mcp-session-id",
    "access-control-max-age": "86400",
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 日志走 stderr，别污染 stdout
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code: int, body: bytes, ctype: str = "application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in CORS_HEADERS.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def do_OPTIONS(self):
        self._send(204, b"", "text/plain")

    def do_GET(self):
        if self.path.startswith("/mcp"):
            # Streamable HTTP 的 GET 用于开 SSE 流；本服务是无状态单响应，不支持。
            self._json(405, {"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32600, "message": "本服务不支持 GET SSE 流，请用 POST"}})
            return
        if self.path in ("/", "/health"):
            self._json(200, {
                "service": "contivo-trader",
                "status": "ok",
                "tools": len(TOOLS),
                "source": source_label() if os.environ.get("CONTIVO_TRADER_EAGER") else "lazy",
            })
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self.path.startswith("/mcp"):
            self._json(404, {"error": "not found"})
            return

        client = self.client_address[0]
        if not rate_ok(client):
            self._json(429, {"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32000, "message": "请求过于频繁，请稍后再试"}})
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length else b""

        try:
            msg = json.loads(raw.decode("utf-8"))
        except Exception as e:
            self._json(400, {"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700, "message": f"解析失败：{e}"}})
            return

        # 单条请求；批量数组也支持（逐条处理）
        if isinstance(msg, list):
            out = [handle(m) for m in msg]
            out = [r for r in out if r is not None]
            self._json(200, out)
            return

        resp = handle(msg)
        if resp is None:
            # notification 无需响应
            self._send(202, b"", "text/plain")
            return
        self._json(200, resp)


def main() -> None:
    host = os.environ.get("CONTIVO_TRADER_HOST", "127.0.0.1")
    port = int(os.environ.get("CONTIVO_TRADER_PORT", "8756"))
    _harden_connection()
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    sys.stderr.write(f"[contivo-trader] http listening on {host}:{port} "
                     f"({len(TOOLS)} tools)\n")
    sys.stderr.flush()
    srv.serve_forever()


if __name__ == "__main__":
    main()
