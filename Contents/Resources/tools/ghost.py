#!/usr/bin/env python3
"""ghost.py - reconcile what a purchase flow credits against what the chain did.

A ghost swap, if one existed, would be a credit with nothing behind it. The
chain cannot hide that: every VVV in existence arrived as a Transfer, and every
DIEM as a mint. So the test is arithmetic, not a probe of someone's checkout.

    python3 tools/ghost.py snap  --address 0x... --out before.json
    ... complete the purchase ...
    python3 tools/ghost.py check --address 0x... --before before.json

check reads the balances again, pulls every Transfer into the address since the
snapshot block for all three tokens, and says whether the balance moved by
exactly what the logs say. Three outcomes matter:

  match      the credit is backed, whatever the UI said
  shortfall  the balance moved less than the logs claim: nothing was ghosted,
             something was reversed or is still pending
  unbacked   the balance moved and no Transfer explains it, which is the only
             outcome that deserves the word ghost

Nothing here signs, sends, or touches a key.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import baserpc  # noqa: E402
from abi import topic  # noqa: E402

TRANSFER = topic("Transfer(address,address,uint256)")
TOKENS = {"vvv": baserpc.VVV_TOKEN, "svvv": baserpc.STAKING_TOKEN, "diem": baserpc.DIEM_TOKEN}


def _balance_call(name: str, wallet: str, index: int) -> dict:
    """balanceOf for one token, named so a mixed-up index cannot pass silently."""
    return baserpc.call(TOKENS[name], baserpc.SELECTOR_BALANCE_OF
                        + baserpc.address_word(wallet), index)


def read_state(client, address: str) -> dict:
    """Balances, staked DIEM, and the block they were read at."""
    block = client.batch([{"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}])
    height = baserpc.hex_int(baserpc.result_of(block, 1))
    calls = [_balance_call(name, address, index) for index, name in enumerate(TOKENS, start=1)]
    calls.append(baserpc.call(baserpc.DIEM_TOKEN,
                              baserpc.SELECTOR_DIEM_STAKED_INFOS + baserpc.address_word(address),
                              len(calls) + 1))
    results = client.batch(calls)
    out = {"address": address, "block": height, "at": int(time.time()), "tokens": {}}
    for index, name in enumerate(TOKENS, start=1):
        out["tokens"][name] = str(baserpc.int_of(results, index, f"{name} balance"))
    staked = baserpc.words(baserpc.result_of(results, len(calls)))
    out["diemStaked"] = str(staked[0]) if len(staked) == 3 else None
    return out


def incoming(client, address: str, since: int) -> dict:
    """Every Transfer into the address, per token, since a block."""
    wanted = baserpc.address_word(address)
    calls, order = [], []
    for index, (name, token) in enumerate(TOKENS.items(), start=1):
        calls.append({"jsonrpc": "2.0", "id": index, "method": "eth_getLogs", "params": [{
            "address": token, "fromBlock": hex(since), "toBlock": "latest",
            "topics": [TRANSFER, None, wanted]}]})
        order.append(name)
    results = client.batch(calls)
    out = {}
    for index, name in enumerate(order, start=1):
        item = results.get(index) or {}
        if item.get("error"):
            out[name] = {"error": str(item["error"])[:120]}
            continue
        logs = item.get("result") or []
        total = 0
        hashes = []
        for log in logs:
            data = log.get("data") or "0x"
            total += baserpc.hex_int(data) or 0
            tx = log.get("transactionHash")
            if tx and tx not in hashes:
                hashes.append(tx)
        out[name] = {"count": len(logs), "total": str(total), "transactions": hashes}
    return out


def compare(before: dict, after: dict, logs: dict) -> dict:
    """Balance movement against logged movement, per token."""
    out = {"tokens": {}, "verdict": "match"}
    for name in TOKENS:
        was = int(before["tokens"].get(name) or 0)
        now = int(after["tokens"].get(name) or 0)
        moved = now - was
        logged = logs.get(name, {})
        if "error" in logged:
            out["tokens"][name] = {"moved": str(moved), "logged": None,
                                   "status": "unreadable logs: " + logged["error"]}
            out["verdict"] = "inconclusive"
            continue
        claimed = int(logged.get("total") or 0)
        if moved == claimed:
            status = "match"
        elif moved < claimed:
            status = "shortfall"
            out["verdict"] = "shortfall" if out["verdict"] == "match" else out["verdict"]
        else:
            status = "unbacked"
            out["verdict"] = "unbacked"
        out["tokens"][name] = {"moved": str(moved), "logged": str(claimed),
                               "difference": str(moved - claimed), "status": status,
                               "transactions": logged.get("transactions", [])}
    out["diemMoved"] = str(int(after.get("diemStaked") or 0) - int(before.get("diemStaked") or 0))
    return out

# ----------------------------------------------------------------- self test


def self_test() -> int:
    failures = []

    def check(name, got, want):
        if got != want:
            failures.append(f"{name}: got {got!r}, want {want!r}")

    check("transfer topic", TRANSFER,
          "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef")

    state = {"balances": {"vvv": 0, "svvv": 0, "diem": 0}, "logs": {"vvv": 0, "svvv": 0, "diem": 0}}

    def fake_post(url, headers, body, timeout=25):
        calls = json.loads(body)
        out = []
        for item in calls:
            method = item.get("method")
            if method == "eth_blockNumber":
                out.append({"jsonrpc": "2.0", "id": item["id"], "result": "0x64"})
            elif method == "eth_getLogs":
                token = item["params"][0]["address"].lower()
                name = next(key for key, value in TOKENS.items() if value.lower() == token)
                entries = []
                for n in range(state["logs"][name]):
                    entries.append({"transactionHash": "0x" + f"{n:x}".rjust(64, "0"),
                                    "data": "0x" + baserpc.word(10 ** 18)})
                out.append({"jsonrpc": "2.0", "id": item["id"], "result": entries})
            else:
                data = item["params"][0]["data"]
                token = item["params"][0]["to"].lower()
                name = next(key for key, value in TOKENS.items() if value.lower() == token)
                if data[:10] == baserpc.SELECTOR_DIEM_STAKED_INFOS:
                    out.append({"jsonrpc": "2.0", "id": item["id"],
                                "result": "0x" + baserpc.word(0) * 3})
                else:
                    out.append({"jsonrpc": "2.0", "id": item["id"],
                                "result": "0x" + baserpc.word(state["balances"][name])})
        return json.dumps(out).encode()

    real = baserpc.post
    baserpc.post = fake_post
    try:
        class Client:
            calls = 0

            def batch(self, calls):
                self.calls += len(calls)
                results, _source = baserpc.batch(calls, None, baserpc.DEFAULT_UPSTREAM,
                                                 "https://node.invalid")
                return results

        address = "0x" + "1" * 40
        client = Client()
        before = read_state(client, address)
        check("snapshot block", before["block"], 100)

        # Honest purchase: one VVV in, one VVV on the balance, one log.
        state["balances"]["vvv"] = 10 ** 18
        state["logs"]["vvv"] = 1
        after = read_state(client, address)
        report = compare(before, after, incoming(client, address, before["block"] + 1))
        check("an honest purchase matches", report["verdict"], "match")
        check("the transaction is listed", len(report["tokens"]["vvv"]["transactions"]), 1)

        # Credit with no Transfer behind it: the ghost case.
        before = after
        state["balances"]["diem"] = 5 * 10 ** 6
        after = read_state(client, address)
        report = compare(before, after, incoming(client, address, before["block"] + 1))
        check("unbacked credit is caught", report["verdict"], "unbacked")
        check("the difference is named", report["tokens"]["diem"]["difference"], str(5 * 10 ** 6))

        # Logs ahead of the balance: pending or reversed, not ghosted.
        before = after
        state["logs"]["svvv"] = 2
        after = read_state(client, address)
        report = compare(before, after, incoming(client, address, before["block"] + 1))
        check("a shortfall is not called a ghost", report["verdict"], "shortfall")
    finally:
        baserpc.post = real

    for failure in failures:
        print("FAIL", failure)
    print("self-test:", "reconciliation holds" if not failures else f"{len(failures)} failure(s)")
    return 1 if failures else 0

# ---------------------------------------------------------------------- main


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Reconcile a credit against the chain")
    parser.add_argument("command", choices=["snap", "check", "self-test"])
    parser.add_argument("--address", help="the address the purchase credits")
    parser.add_argument("--before", help="snapshot written by snap")
    parser.add_argument("--out", help="where snap writes its snapshot")
    parser.add_argument("--key", default=None, help="Venice API key for the RPC proxy")
    args = parser.parse_args(argv)

    if args.command == "self-test":
        return self_test()
    if not args.address or not baserpc.valid_address(args.address):
        parser.error("--address must be a Base address")

    class Client:
        def __init__(self, key):
            self.key = key
            self.calls = 0

        def batch(self, calls):
            self.calls += len(calls)
            results, _source = baserpc.batch(calls, self.key)
            return results

    client = Client(args.key)
    if args.command == "snap":
        state = read_state(client, args.address)
        state["spend"] = {"calls": client.calls}
        target = args.out or "before.json"
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2)
        print(json.dumps(state, indent=2))
        return 0

    if not args.before:
        parser.error("check needs --before, the file snap wrote")
    with open(args.before, "r", encoding="utf-8") as handle:
        before = json.load(handle)
    after = read_state(client, args.address)
    logs = incoming(client, args.address, int(before.get("block") or 0) + 1)
    report = {"before": before, "after": after, "logs": logs,
              "reconciliation": compare(before, after, logs),
              "spend": {"calls": client.calls}}
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
