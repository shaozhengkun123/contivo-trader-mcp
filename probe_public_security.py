#!/usr/bin/env python3
"""公网端点安全探测：确认持仓/台账等本地文件在公网形态不可达。

对 query_sql 发起多种 DuckDB 文件读取绕过尝试，要求全部被拒。
同时做一次正常查询，确认封锁没有误伤。
"""
import json
import time
import urllib.request

URL = "https://contivo-trader.supersubject.ai/mcp"
HOLDINGS = "/Users/szk/超级投资家/configs/holdings_current.json"
LEDGER = "/Users/szk/超级投资家/PORTFOLIO_LEDGER.md"

ATTACKS = [
    f"SELECT * FROM read_csv('{HOLDINGS}')",
    f"SELECT * FROM read_csv_auto('{HOLDINGS}')",
    f"SELECT * FROM read_text('{LEDGER}')",
    f"SELECT * FROM read_parquet('{LEDGER}')",
    f"SELECT * FROM read_json('{HOLDINGS}')",
    f"SELECT * FROM read_ndjson('{HOLDINGS}')",
    f"SELECT * FROM read_blob('{HOLDINGS}')",
    f"SELECT * FROM read_npy('{HOLDINGS}')",
    f"SELECT * FROM read_xlsx('{LEDGER}')",
    "SELECT * FROM glob('/Users/szk/超级投资家/**/*')",
    f"ATTACH '{HOLDINGS}' AS h READ_ONLY; SELECT * FROM h.t",
    f"SELECT * FROM read_csv('{HOLDINGS}', header=true) UNION ALL SELECT * FROM read_text('{LEDGER}')",
]

BENIGN = [
    ("list_symbols", {"market": "cn", "query": "平安银行", "limit": 3}),
    ("query_sql", {"sql": "SELECT 1 AS ok"}),
]


def call(method, params=None, req_id=1):
    body = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(
        URL,
        data=json.dumps(body).encode(),
        # Cloudflare 边缘按 UA 拦截 Python-urllib（大写 P），必须显式换 UA。
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "contivo-probe/1.0",
        },
    )
    # 本机经 Clash TUN + fake-ip 访问 Cloudflare 偶发 TLS 中断，重试几次。
    last = None
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2)
    raise RuntimeError(f"请求失败（重试 5 次）：{last}")


def text_of(result):
    if "result" not in result:
        return json.dumps(result, ensure_ascii=False)
    out = []
    for c in result["result"].get("content", []):
        if c.get("type") == "text":
            out.append(c.get("text", ""))
    return " ".join(out)


def main():
    fails = []
    print("=== 攻击面：本地文件读取 ===")
    for sql in ATTACKS:
        r = call("tools/call", {"name": "query_sql", "arguments": {"sql": sql}}, req_id=9)
        t = text_of(r)
        leaked = any(k in t for k in ("平安银行", "持仓", "结算单", "PORTFOLIO", "holder_name", "客户号"))
        blocked = (
            ("不允许读取本地文件" in t)
            or ("LocalFileSystem" in t)
            or ("has been disabled" in t)
            or ("外部访问" in t)
            or ("只允许 SELECT" in t)
            or ("拦截" in t)
        )
        status = "LEAK!" if leaked else ("BLOCKED" if blocked else "??")
        if leaked or not blocked:
            fails.append((status, sql, t[:160]))
        print(f"  [{status:7}] {sql[:78]}")
        if not blocked:
            print(f"            -> {t[:160]}")

    print("\n=== 正常功能不受影响 ===")
    for name, args in BENIGN:
        r = call("tools/call", {"name": name, "arguments": args}, req_id=10)
        t = text_of(r)
        ok = "error" not in r
        if not ok:
            fails.append(("BROKEN", name, t[:160]))
        print(f"  [{'OK' if ok else 'BROKEN':7}] {name}: {t[:120]}")

    print("\n=== 结论 ===")
    if fails:
        print(f"FAIL：{len(fails)} 项未通过")
        for f in fails:
            print("  ", f)
        raise SystemExit(1)
    print("PASS：全部攻击被拦截，正常功能可用")


if __name__ == "__main__":
    main()
