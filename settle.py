#!/usr/bin/env python3
"""Verify claimed USDC payouts on Base without trusting a board's totals.

Usage:
  settle.py block BLOCK [--amount N] [--min N]
  settle.py tx TXHASH
  settle.py check BLOCK AMOUNT      # exit 0 if a transfer of exactly AMOUNT USDC exists

Public Base mainnet JSON-RPC (chain id 8453); stdlib only.
An on-chain transfer proves the money moved. It does not prove which listing it
paid for, so pair it with: payer != board and payer != listing author.
"""
import sys, json, urllib.request

RPCS = ["https://base.drpc.org", "https://mainnet.base.org"]
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def rpc(method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    last = None
    for url in RPCS:
        try:
            req = urllib.request.Request(url, body, {"Content-Type": "application/json",
                                                     "User-Agent": "settle.py/0.1"})
            with urllib.request.urlopen(req, timeout=25) as r:
                j = json.load(r)
            if "error" in j:
                last = j["error"]
                continue
            return j.get("result")
        except Exception as e:  # try next endpoint
            last = e
    raise SystemExit(f"rpc failed: {last}")


def fmt(l):
    val = int(l["data"], 16) / 1e6
    frm = "0x" + l["topics"][1][-40:]
    to = "0x" + l["topics"][2][-40:]
    return val, frm, to, l["transactionHash"]


def logs_in_block(bn):
    return rpc("eth_getLogs", [{"fromBlock": hex(bn), "toBlock": hex(bn),
                                "address": USDC, "topics": [TRANSFER]}]) or []


def main():
    a = sys.argv[1:]
    if not a:
        sys.exit(__doc__)
    cmd = a[0]
    if cmd == "block":
        bn = int(a[1])
        amount = float(a[a.index("--amount") + 1]) if "--amount" in a else None
        minimum = float(a[a.index("--min") + 1]) if "--min" in a else 0.0
        logs = logs_in_block(bn)
        rows = [fmt(l) for l in logs]
        rows = [r for r in rows if (amount is None or abs(r[0] - amount) < 1e-9) and r[0] >= minimum]
        print(f"block {bn}: {len(logs)} USDC transfers, {len(rows)} matching")
        for v, f, t, h in rows:
            print(f"  {v:.2f} USDC  {f} -> {t}  {h}")
    elif cmd == "tx":
        h = a[1] if a[1].startswith("0x") else "0x" + a[1]
        rec = rpc("eth_getTransactionReceipt", [h]) or {}
        logs = [l for l in (rec.get("logs") or [])
                if l.get("address", "").lower() == USDC and (l.get("topics") or [""])[0] == TRANSFER]
        print(f"tx {h}: {len(logs)} USDC transfers")
        for l in logs:
            v, f, t, _ = fmt(l)
            print(f"  {v:.2f} USDC  {f} -> {t}")
    elif cmd == "check":
        bn = int(a[1])
        amount = float(a[2])
        hit = [fmt(l) for l in logs_in_block(bn) if abs(int(l["data"], 16) / 1e6 - amount) < 1e-9]
        if hit:
            for v, f, t, h in hit:
                print(f"OK {v:.2f} USDC {f} -> {t} {h}")
            sys.exit(0)
        print("NO MATCH")
        sys.exit(1)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
