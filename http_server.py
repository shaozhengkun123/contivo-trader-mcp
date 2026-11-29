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

HTTP 端点：POST/GET /mcp（MCP 协议）、GET /（探活）、GET /server.json（注册表元数据）。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path("/Users/szk/超级投资家")
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tools" / "mcp_invest"))

from server import TOOLS, TOOL_BY_NAME, handle, source_label  # noqa: E402

PROTOCOL = "2024-11-05"

# MCP 注册表格式的服务元数据：目录平台按这个文件抓名称与接入方式。
# 同一份文件在公开仓库根目录与本目录各放一份，改动要同步。
SERVER_MANIFEST = json.loads(Path(__file__).with_name("server.json").read_text("utf-8"))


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

# SSE 通道（GET /mcp）的连接上限与存活时长。公网开放后若不限并发，
# 单个客户端开满长连接就能占死线程池。存活时长不宜过长：客户端握手完并不需要
# 服务端一直挂着，早点释放才能保证正常客户端不被误拒。
# 上限必须小于监听 backlog（见 main() 里的 request_queue_size），
# 否则超限的连接在进不到应用层之前就被内核 reset，客户端拿到的是连接重置
# 而不是明确的 429。
SSE_MAX_CONNS = int(os.environ.get("CONTIVO_TRADER_SSE_MAX", "32"))
SSE_MAX_SECONDS = int(os.environ.get("CONTIVO_TRADER_SSE_SECONDS", "30"))
SSE_PING_SECONDS = 10

_sse_open = 0
_sse_lock = threading.Lock()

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
        try:
            ua = (self.headers.get("User-Agent") or "-")[:48]
        except Exception:  # noqa: BLE001
            ua = "-"
        sys.stderr.write("%s - %s [%s]\n" % (self.address_string(), fmt % args, ua))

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

    def do_HEAD(self):
        # 规范允许用 HEAD 做探活；原来没实现会回 501。
        if self.path.startswith("/mcp"):
            self.send_response(200)
            for k, v in CORS_HEADERS.items():
                self.send_header(k, v)
            self.end_headers()
            return
        self.send_response(405)
        self.end_headers()

    def _sse_stream(self):
        """GET /mcp：streamable-http 的服务端推送通道。

        本服务是无状态的（notification 走 POST 并回 202），本身不需要主动推送，
        但部分 MCP 客户端与托管代理会先 GET 探活、要求一条长期存在的
        text/event-stream；回 405 会让它们判定源站不支持 streamable-http。
        这里保持连接并周期性发心跳注释，并发数受限，避免公网开放时线程被挂死。
        """
        global _sse_open
        with _sse_lock:
            if _sse_open >= SSE_MAX_CONNS:
                self._json(429, {"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32000, "message": "SSE 连接数已达上限，请稍后再试"}})
                return
            _sse_open += 1
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            for k, v in CORS_HEADERS.items():
                self.send_header(k, v)
            self.end_headers()
            self.close_connection = True
            deadline = time.monotonic() + SSE_MAX_SECONDS
            while time.monotonic() < deadline:
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                time.sleep(SSE_PING_SECONDS)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with _sse_lock:
                _sse_open -= 1

    def do_GET(self):
        if self.path.startswith("/mcp"):
            self._sse_stream()
            return
        if self.path in ("/", "/health"):
            self._json(200, {
                "service": "contivo-trader",
                "status": "ok",
                "tools": len(TOOLS),
                "source": source_label() if os.environ.get("CONTIVO_TRADER_EAGER") else "lazy",
            })
            return
        if self.path == "/server.json":
            self._json(200, SERVER_MANIFEST)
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


class _Server(ThreadingHTTPServer):
    # backlog 必须在实例化前定好：HTTPServer.__init__ 里就会 listen()，
    # 构造完再改 request_queue_size 不生效（默认只有 5）。backlog 太小的话，
    # 突发并发连接在进到应用层之前就被内核 reset，客户端拿到的是连接重置而不是 429。
    request_queue_size = 64


def main() -> None:
    host = os.environ.get("CONTIVO_TRADER_HOST", "127.0.0.1")
    port = int(os.environ.get("CONTIVO_TRADER_PORT", "8756"))
    _harden_connection()
    srv = _Server((host, port), Handler)
    srv.daemon_threads = True
    sys.stderr.write(f"[contivo-trader] http listening on {host}:{port} "
                     f"({len(TOOLS)} tools)\n")
    sys.stderr.flush()
    srv.serve_forever()


if __name__ == "__main__":
    main()
