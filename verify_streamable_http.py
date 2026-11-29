#!/usr/bin/env python3
"""Contivo 交易员 · streamable-http 协议自检。

验证公网端点符合客户端（含托管代理）会走的标准路径：
  1. POST initialize  → 200 + serverInfo
  2. POST tools/list  → 9 个工具
  3. GET  /mcp        → 200 text/event-stream（服务端推送通道）
  4. HEAD /mcp        → 200（探活）
  5. 并发 SSE 超过上限 → 429（防止公网开放时被挂死线程）
"""
import http.client
import json
import socket
import ssl
import sys
import threading
from urllib.parse import urlparse

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8756"
HOST = urlparse(BASE).hostname
PORT = urlparse(BASE).port or (443 if BASE.startswith("https") else 80)
HTTPS = BASE.startswith("https")

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'OK' if ok else 'FAIL':4}] {name}{(' — ' + detail) if detail else ''}")
    if not ok:
        FAILURES.append(name)


def post(payload, timeout=30):
    conn = http.client.HTTPSConnection(HOST, PORT, timeout=timeout) if HTTPS else http.client.HTTPConnection(HOST, PORT, timeout=timeout)
    body = json.dumps(payload)
    conn.request("POST", "/mcp", body=body, headers={
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    })
    r = conn.getresponse()
    data = r.read().decode("utf-8")
    conn.close()
    return r.status, data


def main():
    print(f"=== 目标 {BASE} ===")

    st, body = post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                      "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                                 "clientInfo": {"name": "selfcheck", "version": "1.0"}}})
    ok = st == 200 and '"contivo-trader"' in body
    check("POST initialize", ok, f"status={st}")

    st, body = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    n = len(json.loads(body).get("result", {}).get("tools", [])) if st == 200 else 0
    check("POST tools/list = 9", st == 200 and n == 9, f"tools={n}")

    # GET /mcp：SSE 通道
    conn = http.client.HTTPSConnection(HOST, PORT, timeout=20) if HTTPS else http.client.HTTPConnection(HOST, PORT, timeout=20)
    conn.request("GET", "/mcp", headers={"Accept": "text/event-stream"})
    r = conn.getresponse()
    ctype = r.getheader("Content-Type") or ""
    first = r.read(16)
    conn.close()
    check("GET /mcp = 200 text/event-stream", r.status == 200 and "text/event-stream" in ctype,
          f"status={r.status} ctype={ctype}")

    # HEAD /mcp：探活
    conn = http.client.HTTPSConnection(HOST, PORT, timeout=20) if HTTPS else http.client.HTTPConnection(HOST, PORT, timeout=20)
    conn.request("HEAD", "/mcp")
    r = conn.getresponse()
    r.read()
    conn.close()
    check("HEAD /mcp = 200", r.status == 200, f"status={r.status}")

    # 并发 SSE 上限：开 12 条，第 11 条起应被拒
    # 并发 SSE：默认开 3 条（低于服务端上限），确认都能拿到 200 SSE；
    # 加 --sse-max-check 时开足条数，确认超出上限会被 429 拒绝（会短暂占满槽位）。
    want_max = "--sse-max-check" in sys.argv
    n_sse = 50 if want_max else 3
    socks = []
    ok_sse = 0
    refused = 0
    reset = 0
    ctx = ssl.create_default_context() if HTTPS else None
    try:
        for _ in range(n_sse):
            try:
                raw = socket.create_connection((HOST, PORT), timeout=10)
                s = ctx.wrap_socket(raw, server_hostname=HOST) if ctx else raw
            except OSError:
                reset += 1
                continue
            try:
                s.sendall(b"GET /mcp HTTP/1.1\r\nHost: %s\r\nAccept: text/event-stream\r\n\r\n" % HOST.encode())
            except OSError:
                reset += 1
                try:
                    s.close()
                except OSError:
                    pass
                continue
            socks.append(s)
        for s in socks:
            s.settimeout(8)
            try:
                head = s.recv(200).decode("latin-1")
                first = head.split("\r\n")[0]
                if "429" in first:
                    refused += 1
                elif "200" in first:
                    ok_sse += 1
            except (socket.timeout, OSError):
                reset += 1
    finally:
        for s in socks:
            try:
                s.close()
            except OSError:
                pass
    if want_max:
        check("SSE 并发上限生效（超出部分被 429 拒绝）", refused > 0, f"429={refused} 200={ok_sse} reset={reset}")
    else:
        check("SSE 可并发建立（未误触上限）", ok_sse == n_sse, f"200={ok_sse}/{n_sse} 429={refused} reset={reset}")

    print("\n=== 结论 ===")
    if FAILURES:
        print(f"FAIL：{len(FAILURES)} 项未通过 → {', '.join(FAILURES)}")
        raise SystemExit(1)
    print("PASS：streamable-http 协议路径全部正常")


if __name__ == "__main__":
    main()
