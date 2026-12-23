#!/usr/bin/env python3
"""probe.py - the four open questions from the contract map, answered live.

The map ended with four things that could not be settled by reading code:
whether getDiemAmountOut is monotone, whether StakingV2 already has an inverse
quote, how rewardDebt relates to totalLockedStakedVVV, and what each call
actually costs in credits. This tool answers them against a real node, and it
answers them in batches, because every call is billed.

    python3 probe.py --address 0x...            # all four probes
    python3 probe.py --address 0x... --target 500
    python3 probe.py --self-test                # no network, fixture node

Nothing here signs, sends, or holds a key. Every probe is a read or an eth_call
from the owner address. --budget caps the number of quote calls the bisection
may spend, so a runaway search cannot bill forever.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from decimal import Decimal
from pathlib import Path

sys.dont_write_bytecode = True  # leave no __pycache__ inside the bundle
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import baserpc  # noqa: E402  (the app's own transport, found next to tools/)

ONE = 10 ** 18

# ------------------------------------------------------------------- keccak

_M = (1 << 64) - 1
_RC = [
    0x0000000000000001, 0x0000000000008082, 0x800000000000808a, 0x8000000080008000,
    0x000000000000808b, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008a, 0x0000000000000088, 0x0000000080008009, 0x000000008000000a,
    0x000000008000808b, 0x800000000000008b, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800a, 0x800000008000000a,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008]
_ROT = [[0, 36, 3, 41, 18], [1, 44, 10, 45, 2], [62, 6, 43, 15, 61],
        [28, 55, 25, 21, 56], [27, 20, 39, 8, 14]]


def _rol(value: int, shift: int) -> int:
    shift %= 64
    return value if not shift else ((value << shift) | (value >> (64 - shift))) & _M


def _keccak_f(state: list) -> list:
    for rnd in range(24):
        c = [state[x][0] ^ state[x][1] ^ state[x][2] ^ state[x][3] ^ state[x][4]
             for x in range(5)]
        d = [c[(x - 1) % 5] ^ _rol(c[(x + 1) % 5], 1) for x in range(5)]
        for x in range(5):
            for y in range(5):
                state[x][y] ^= d[x]
        b = [[0] * 5 for _ in range(5)]
        for x in range(5):
            for y in range(5):
                b[y][(2 * x + 3 * y) % 5] = _rol(state[x][y], _ROT[x][y])
        for x in range(5):
            for y in range(5):
                state[x][y] = b[x][y] ^ ((~b[(x + 1) % 5][y]) & b[(x + 2) % 5][y])
        state[0][0] ^= _RC[rnd]
    return state


def keccak256(data: bytes) -> bytes:
    """Pure keccak, so a candidate signature can be hashed without a dependency."""
    rate = 136
    state = [[0] * 5 for _ in range(5)]
    body = bytearray(data)
    pad = rate - (len(body) % rate)
    body += b"\x81" if pad == 1 else b"\x01" + b"\x00" * (pad - 2) + b"\x80"
    for start in range(0, len(body), rate):
        block = body[start:start + rate]
        for lane in range(rate // 8):
            state[lane % 5][lane // 5] ^= int.from_bytes(block[lane * 8:lane * 8 + 8], "little")
        _keccak_f(state)
    out = bytearray()
    for lane in range(4):
        out += state[lane % 5][lane // 5].to_bytes(8, "little")
    return bytes(out)


def selector(signature: str) -> str:
    return "0x" + keccak256(signature.encode()).hex()[:8]

# --------------------------------------------------------------------- node


class Node:
    """One client, with a running count, because calls are billed."""

    def __init__(self, key=None, upstream=baserpc.DEFAULT_UPSTREAM,
                 public_rpc=None, address=None):
        self.key = key
        self.upstream = upstream
        self.public_rpc = public_rpc
        self.address = address
        self.calls = 0
        self.requests = 0
        self.credits = 0
        self.cost_usd = 0.0
        self.sources = set()

    def batch(self, calls: list) -> dict:
        results, source = baserpc.batch(calls, self.key, self.upstream, self.public_rpc)
        self.calls += len(calls)
        self.requests += 1
        self.sources.add(source)
        return results

    def quote(self, svvv_raw: int) -> int:
        call = baserpc.call(baserpc.STAKING_TOKEN,
                            baserpc.SELECTOR_DIEM_QUOTE + baserpc.word(svvv_raw), 1)
        results = self.batch([call])
        return baserpc.int_of(results, 1, "a DIEM quote")

    def quotes(self, sizes: list) -> dict:
        calls = [baserpc.call(baserpc.STAKING_TOKEN,
                              baserpc.SELECTOR_DIEM_QUOTE + baserpc.word(raw), index)
                 for index, raw in enumerate(sizes, start=1)]
        results = self.batch(calls)
        return {raw: baserpc.int_of(results, index, "a DIEM quote")
                for index, raw in enumerate(sizes, start=1)}

    def meter(self) -> dict:
        """One raw call, so the credit headers can be read and summed."""
        if not self.key:
            return {"note": "no Venice key: the public node reports no credit headers"}
        url = baserpc.target_url(self.upstream)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_chainId",
                           "params": []}).encode()
        raw, headers = raw_post(url, {"Authorization": f"Bearer {self.key}",
                                      "Content-Type": "application/json"}, body)
        self.requests += 1
        self.calls += 1
        credits = headers.get("x-venice-rpc-credits")
        cost = headers.get("x-venice-rpc-cost-usd")
        self.credits += int(credits) if str(credits or "").isdigit() else 0
        try:
            self.cost_usd += float(cost or 0)
        except (TypeError, ValueError):
            pass
        return {"bytes": len(raw), "x-venice-rpc-credits": credits,
                "x-venice-rpc-cost-usd": cost}


def raw_post(url: str, headers: dict, body: bytes, timeout: int = 25):
    """Separated so the self-test can answer it without a socket."""
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers={**headers, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(), {key.lower(): value for key, value in response.headers.items()}

# -------------------------------------------------------------------- probes

SIZES = [1, 10, 100, 1000, 10 ** 4, 10 ** 5, 10 ** 6, 10 ** 7]


def probe_curve(node: Node) -> dict:
    """Is the quote monotone, and does it step? Eight quotes, one request."""
    sizes = [size * ONE for size in SIZES]
    out = node.quotes(sizes)
    rows = []
    for raw in sizes:
        diem = out[raw]
        rows.append({"svvv": str(Decimal(raw) / ONE), "diemRaw": str(diem),
                     "diem": str(Decimal(diem) / ONE),
                     "svvvPerDiem": (str(Decimal(raw) / diem) if diem else None)})
    broken = []
    for left, right in zip(sizes, sizes[1:]):
        if out[right] < out[left]:
            broken.append([str(Decimal(left) / ONE), str(Decimal(right) / ONE)])
    steps = []
    for (a, b), (c, d) in zip(zip(sizes, sizes[1:]), zip(sizes[1:], sizes[2:])):
        first = Decimal(out[b] - out[a]) / (b - a)
        second = Decimal(out[d] - out[c]) / (d - c)
        if first and abs(second - first) / first > Decimal("0.002"):
            steps.append({"between": [str(Decimal(b) / ONE), str(Decimal(c) / ONE)],
                          "marginalDiemPerSvvv": [str(first), str(second)]})
    verdict = ("decreasing: the quote falls as input rises" if broken
               else "non-decreasing" if len({out[raw] for raw in sizes}) < len(sizes)
               else "strictly increasing")
    return {"rows": rows, "verdict": verdict, "broken": broken, "steps": steps,
            "note": "a step here is the 500 DIEM rate table moving bucket, "
                    "not a broken quote"}


DUST = [1, 1000, 10 ** 6, 10 ** 12]


def probe_dust(node: Node) -> dict:
    """Does a sub-nano input mint anything? Rounding direction is the whole risk.

    A quote that rounds up would let dust mint real credit for nothing, so this
    is the cheapest possible check on the ghost-mint question: four reads, all
    far below one sVVV, none of them able to move a token.
    """
    out = node.quotes(DUST)
    rows = {str(wei): str(out[wei]) for wei in DUST}
    paying = {wei: diem for wei, diem in out.items() if diem > 0}
    return {"wei_in": rows,
            "verdict": ("dust mints credit: the quote rounds up" if paying
                        else "dust mints nothing: the quote rounds down"),
            "paying": {str(wei): str(diem) for wei, diem in paying.items()},
            "note": "any non-zero value here is a rounding direction, not a market"}


def probe_bisect(node: Node, target_raw: int, budget: int = 24) -> dict:
    """The smallest sVVV whose quote reaches a target DIEM.

    The quote steps at bucket boundaries, so there is no single answer: this
    returns the cheapest input that still reaches the target, which is the one
    a user wants to sign. Every search is capped, because every quote is billed.
    """
    spent = [0]

    def quote(raw: int):
        if spent[0] >= budget:
            return None
        spent[0] += 1
        return node.quote(raw)

    low, high = 1, ONE
    out_low, out_high = quote(low), quote(high)
    if out_low is None or out_high is None:
        raise RuntimeError(f"a bracket needs 2 quotes, the budget allows {budget}")
    while out_high < target_raw:
        low, out_low = high, out_high
        high *= 4
        out_high = quote(high)
        if out_high is None:
            raise RuntimeError(f"no input reached the target inside {budget} quotes")
    tolerance = max(1, target_raw // 10 ** 6)
    best = (high, out_high)
    while spent[0] < budget and high - low > 1:
        mid = (low + high) // 2
        out_mid = quote(mid)
        if out_mid is None:
            break
        if out_mid >= target_raw:
            best = (mid, out_mid)
            high = mid
        else:
            low = mid
        if abs(best[1] - target_raw) <= tolerance:
            break
    return {"targetDiem": str(Decimal(target_raw) / ONE),
            "svvvRaw": str(best[0]), "svvv": str(Decimal(best[0]) / ONE),
            "diemRaw": str(best[1]), "diem": str(Decimal(best[1]) / ONE),
            "overTargetBy": str(best[1] - target_raw),
            "withinTolerance": abs(best[1] - target_raw) <= tolerance,
            "quotesSpent": spent[0], "budget": budget}

CANDIDATES = [
    # The verified implementation source settles the arity: getDiemAmountOut
    # takes the sVVV to lock and returns DIEM out, and the table is exposed as
    # two public fixed arrays. These are confirmations now, not guesses; the
    # inverse signatures stay so a deployment that adds one is still caught.
    "getDiemAmountOut(uint256)", "diemSupply(uint256)", "diemMintRates(uint256)",
    "getSvvvAmountIn(uint256)", "getVvvAmountIn(uint256)", "getDiemAmountIn(uint256)",
    "getSvvvForDiem(uint256)", "previewMint(uint256)", "quoteMint(uint256)",
    "diemAmountIn(uint256)", "mintCost(uint256)", "getMintRate()", "mintRate()",
    "currentMintRate()", "diemMintRate()", "getDiemRate()", "diemRate()",
    "getDiemMintRate()", "mintRates(uint256)", "diemMintRates(uint256)",
    "rateTable(uint256)", "getRates()", "diemRates(uint256)",
    "targetDiemSupply()", "diemTargetSupply()",
]


def probe_inverse(node: Node) -> dict:
    """Does StakingV2 already answer the reverse question? Probe, do not assume."""
    calls, keys = [], []
    for signature in CANDIDATES:
        data = selector(signature)
        if signature.endswith("(uint256)"):
            data += baserpc.word(ONE)
        calls.append({"jsonrpc": "2.0", "id": len(calls) + 1, "method": "eth_call",
                      "params": [{"to": baserpc.STAKING_TOKEN, "data": data}, "latest"]})
        keys.append(signature)
    results = node.batch(calls)
    found, rejected = {}, {}
    for index, signature in enumerate(keys, start=1):
        item = results.get(index) or {}
        if item.get("error"):
            rejected[signature] = str(item["error"].get("message") if isinstance(
                item["error"], dict) else item["error"])[:80]
            continue
        result = item.get("result")
        if not isinstance(result, str) or result in ("0x", ""):
            rejected[signature] = "empty return"
            continue
        found[signature] = {"selector": selector(signature), "return": result[:80],
                            "value": baserpc.hex_int(result)}
    return {"found": found, "rejected": rejected,
            "note": "a function that exists but reverts on this argument is still "
                    "in the surface: narrow the argument before calling it absent"}


def probe_emissions(node: Node) -> dict:
    """rewardDebt next to the protocol total, which is the only share denominator."""
    owner = baserpc.address_word(node.address)
    calls = [
        baserpc.call(baserpc.STAKING_TOKEN, baserpc.SELECTOR_STAKES + owner, 1),
        baserpc.call(baserpc.STAKING_TOKEN, baserpc.SELECTOR_LOCKED_STAKES + owner, 2),
        baserpc.call(baserpc.STAKING_TOKEN, baserpc.SELECTOR_TOTAL_LOCKED, 3),
        baserpc.call(baserpc.STAKING_TOKEN, baserpc.SELECTOR_UNLOCKED + owner, 4),
        baserpc.call(baserpc.STAKING_TOKEN, baserpc.SELECTOR_BALANCE_OF + owner, 5),
    ]
    results = node.batch(calls)
    stakes = baserpc.words(baserpc.result_of(results, 1))
    locked = baserpc.words(baserpc.result_of(results, 2))
    total = baserpc.int_of(results, 3, "the protocol total")
    unlocked = baserpc.int_of(results, 4, "unlocked sVVV")
    balance = baserpc.int_of(results, 5, "the sVVV balance")
    reward_debt = stakes[0] if len(stakes) == 3 else None
    share = (Decimal(balance) / total) if total else None
    per_share = (Decimal(reward_debt) / Decimal(balance)) if reward_debt and balance else None
    return {
        "rewardDebtRaw": None if reward_debt is None else str(reward_debt),
        "rewardDebt": None if reward_debt is None else str(Decimal(reward_debt) / ONE),
        "rewardDebtOverBalance": None if per_share is None else str(per_share),
        "cooldownEnd": stakes[1] if len(stakes) == 3 else None,
        "cooldownAmount": None if len(stakes) != 3 else str(stakes[2]),
        "lockedSvvv": None if len(locked) != 2 else str(locked[0]),
        "lockedDiem": None if len(locked) != 2 else str(locked[1]),
        "totalLockedStakedVVV": str(Decimal(total) / ONE),
        "yourSvvv": str(Decimal(balance) / ONE),
        "shareOfProtocol": None if share is None else str(share),
        "note": "rewardDebt is a per-share accumulator in most staking designs; "
                "if rewardDebtOverBalance is not near a round rate, it is a "
                "denominator, not a balance, and must be scaled by total first",
    }

# ----------------------------------------------------------------- self test


def self_test() -> int:
    """A node that answers from a table, so every probe runs with no network."""
    failures = []

    def check(name, got, want):
        if got != want:
            failures.append(f"{name}: got {got!r}, want {want!r}")

    check("keccak decimals", selector("decimals()"), "0x313ce567")
    check("keccak balanceOf", selector("balanceOf(address)"), "0x70a08231")
    check("keccak quote", selector("getDiemAmountOut(uint256)"), "0x87716cbf")
    check("keccak mint", selector("mintDiem(uint256,uint256)"), "0x2006efcb")

    def fake_post(url, headers, body, timeout=25):
        calls = json.loads(body)
        out = []
        for item in calls:
            data = item["params"][0].get("data", "")
            thing = data[:10]
            if thing == baserpc.SELECTOR_DIEM_QUOTE:
                raw = int(data[10:], 16)
                # Two buckets: 0.5 DIEM per sVVV up to 1000, then 0.25, and
                # anything under one sVVV is not worth a wei of DIEM.
                value = 0 if raw < ONE else (min(raw, 1000 * ONE) // 2
                                             + max(0, raw - 1000 * ONE) // 4)
                out.append({"jsonrpc": "2.0", "id": item["id"], "result": "0x" + baserpc.word(value)})
            elif thing == selector("getMintRate()"):
                out.append({"jsonrpc": "2.0", "id": item["id"], "result": "0x" + baserpc.word(2 * ONE)})
            elif thing == selector("previewMint(uint256)"):
                out.append({"jsonrpc": "2.0", "id": item["id"],
                            "error": {"code": 3, "message": "execution reverted"}})
            elif thing == baserpc.SELECTOR_TOTAL_LOCKED:
                out.append({"jsonrpc": "2.0", "id": item["id"], "result": "0x" + baserpc.word(4000 * ONE)})
            elif thing in (baserpc.SELECTOR_STAKES,):
                out.append({"jsonrpc": "2.0", "id": item["id"],
                            "result": "0x" + baserpc.word(ONE // 2) + baserpc.word(0) + baserpc.word(0)})
            elif thing == baserpc.SELECTOR_LOCKED_STAKES:
                out.append({"jsonrpc": "2.0", "id": item["id"],
                            "result": "0x" + baserpc.word(200 * ONE) + baserpc.word(100 * ONE)})
            elif thing in (baserpc.SELECTOR_UNLOCKED, baserpc.SELECTOR_BALANCE_OF):
                out.append({"jsonrpc": "2.0", "id": item["id"], "result": "0x" + baserpc.word(400 * ONE)})
            else:
                out.append({"jsonrpc": "2.0", "id": item["id"], "result": "0x"})
        return json.dumps(out).encode()

    real_post, real_raw = baserpc.post, globals()["raw_post"]
    baserpc.post = fake_post
    globals()["raw_post"] = lambda url, headers, body, timeout=25: (
        b'{"jsonrpc":"2.0","id":1,"result":"0x2105"}',
        {"x-venice-rpc-credits": "20", "x-venice-rpc-cost-usd": "0.0000140"})
    try:
        node = Node(key="test", address="0x" + "1" * 40)
        curve = probe_curve(node)
        dust = probe_dust(node)
        check("dust mints nothing", dust["verdict"].startswith("dust mints nothing"), True)
        check("curve verdict", curve["verdict"], "strictly increasing")
        check("curve step count", len(curve["steps"]), 1)
        bisect = probe_bisect(node, 300 * ONE, budget=40)
        check("bisect reaches the target", int(bisect["diemRaw"]) >= 300 * ONE, True)
        check("bisect reports tolerance", bisect["withinTolerance"], True)
        check("bisect caps its spend", bisect["quotesSpent"] <= 40, True)
        inverse = probe_inverse(node)
        check("inverse finds the rate getter", "getMintRate()" in inverse["found"], True)
        check("inverse records the revert", inverse["rejected"].get("previewMint(uint256)"),
              "execution reverted")
        emissions = probe_emissions(node)
        check("emissions share", emissions["shareOfProtocol"], "0.1")
        meter = node.meter()
        check("meter credits", meter["x-venice-rpc-credits"], "20")
        check("meter node total", node.credits, 20)
    finally:
        baserpc.post, globals()["raw_post"] = real_post, real_raw

    for failure in failures:
        print("FAIL", failure)
    print("self-test:", "all probes behave" if not failures else f"{len(failures)} failure(s)")
    return 1 if failures else 0

# ---------------------------------------------------------------------- main


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Answer the map's open questions")
    parser.add_argument("--address", help="owner address to read positions for")
    parser.add_argument("--key", default=None, help="Venice API key for the RPC proxy")
    parser.add_argument("--target", type=str, default=None, help="DIEM amount to solve for")
    parser.add_argument("--budget", type=int, default=24, help="max quote calls for the search")
    parser.add_argument("--json", dest="dump", default=None, help="write the results here")
    parser.add_argument("--self-test", action="store_true", help="run the fixture node, no network")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()
    if not args.address or not baserpc.valid_address(args.address):
        parser.error("--address must be a Base address")

    node = Node(key=args.key, address=args.address)
    report = {"address": args.address, "at": int(time_now()), "probes": {}}
    report["probes"]["curve"] = probe_curve(node)
    report["probes"]["dust"] = probe_dust(node)
    report["probes"]["inverse"] = probe_inverse(node)
    report["probes"]["emissions"] = probe_emissions(node)
    report["probes"]["meter"] = node.meter()
    if args.target:
        report["probes"]["bisect"] = probe_bisect(node, int(Decimal(args.target) * ONE), args.budget)
    report["spend"] = {"requests": node.requests, "calls": node.calls,
                       "creditsMeasured": node.credits, "usdMeasured": round(node.cost_usd, 8),
                       "creditsEstimated": node.calls * 20, "sources": sorted(node.sources)}
    if args.dump:
        with open(args.dump, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2)
    print(json.dumps(report, indent=2))
    return 0


def time_now() -> float:
    import time
    return time.time()


if __name__ == "__main__":
    sys.exit(main())
