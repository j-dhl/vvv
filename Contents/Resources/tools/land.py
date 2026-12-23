#!/usr/bin/env python3
"""land.py - one amount in, the whole route to a Venice balance out.

The app can already build each of the four steps on its own, but every step
wants a number typed into it, and each number depends on the one before. This
tool closes that gap: give it an sVVV amount, a USDT amount with a price, or a
DIEM target, and it prints the exact ordered route with the exact amounts, the
minimum accepted at the mint, and what the account should show afterwards.

    python3 tools/land.py --address 0x... --svvv 33600
    python3 tools/land.py --address 0x... --usdt 1000000 --price 29.79
    python3 tools/land.py --address 0x... --diem 72
    python3 tools/land.py --verify --address 0x... --key ADMIN_KEY
    python3 tools/land.py --self-test          # no network, fake chain

It builds and simulates only. Nothing here signs, holds a key, or sends a
transaction: the last mile is the wallet, which is the right boundary.

The route is always the same four legs, with the first dropped when the
allowance already covers the stake:

    approve VVV -> stake VVV -> mint DIEM -> stake DIEM

The mint leg quotes the contract for its own amount, so the DIEM that gets
staked is the contract's answer rather than a prediction, and the minimum is
that quote minus a slippage floor.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from decimal import Decimal, InvalidOperation, getcontext
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

getcontext().prec = 60

ONE = 10 ** 18

VVV_TOKEN = "0xacfE6019Ed1A7Dc6f7B508C02d1b04ec88cC21bf"
STAKING_TOKEN = "0x321b7ff75154472B18EDb199033fF4D116F340Ff"
DIEM_TOKEN = "0xF4d97F2da56e8c3098f3a8D538DB630A2606a024"

SEL_DECIMALS = "0x313ce567"
SEL_BALANCE_OF = "0x70a08231"
SEL_ALLOWANCE = "0xdd62ed3e"
SEL_APPROVE = "0x095ea7b3"
SEL_TOTAL_SUPPLY = "0x18160ddd"
SEL_QUOTE = "0x87716cbf"          # getDiemAmountOut(uint256)
SEL_UNLOCKED = "0xceddd07d"       # balanceOfUnlocked(address)
SEL_LOCKED = "0x92417dc7"         # lockedStakes(address)
SEL_STAKE_VVV = "0xadc9772e"      # stake(address,uint256)
SEL_MINT_DIEM = "0x2006efcb"      # mintDiem(uint256,uint256)
SEL_DIEM_STAKE = "0xa694fc3a"     # stake(uint256) on the Diem token
SEL_DIEM_STAKED = "0x9503b15c"    # stakedInfos(address)
SEL_TOTAL_LOCKED = "0x25bef746"   # totalLockedStakedVVV()

MIN_GAS_WEI = 2 * 10 ** 14         # 0.0002 ETH, a few Base transactions
GAS_WARN = ("the wallet holds under 0.0002 ETH on Base, so the route cannot be "
            "signed until it is funded for gas")


# ----------------------------------------------------------------- encoding

def word(number: int) -> str:
    number = int(number)
    if not 0 <= number < 2 ** 256:
        raise ValueError("uint256 out of range")
    return format(number, "064x")


def address_word(address: str) -> str:
    if not valid_address(address):
        raise ValueError("not a Base address (0x and 40 hex)")
    return word(int(address[2:], 16))


def valid_address(value) -> bool:
    return (isinstance(value, str) and len(value) == 42 and value[:2] == "0x"
            and all(c in "0123456789abcdefABCDEF" for c in value[2:]))


def call(to: str, data: str, call_id: int, sender: str | None = None) -> dict:
    params = {"to": to, "data": data}
    if sender:
        params["from"] = sender
        params["value"] = "0x0"
    return {"jsonrpc": "2.0", "id": call_id, "method": "eth_call",
            "params": [params, "latest"]}


def hex_int(value):
    if isinstance(value, str) and value.startswith("0x") and len(value) > 2:
        try:
            return int(value, 16)
        except ValueError:
            return None
    return None


def result_of(results: dict, call_id: int, label: str) -> str:
    item = results.get(call_id)
    if not isinstance(item, dict):
        raise ValueError(f"the node did not answer {label}")
    if item.get("error"):
        raise ValueError(f"{label} failed: {str(item['error'])[:120]}")
    result = item.get("result")
    if not isinstance(result, str):
        raise ValueError(f"the node did not return {label}")
    return result


def number_of(results: dict, call_id: int, label: str) -> int:
    value = hex_int(result_of(results, call_id, label))
    if value is None:
        raise ValueError(f"the node did not return {label}")
    return value


def words(result) -> list:
    if not isinstance(result, str) or not result.startswith("0x"):
        raise ValueError("malformed contract data")
    body = result[2:]
    if len(body) % 64:
        raise ValueError("malformed contract data")
    return [int(body[i:i + 64], 16) for i in range(0, len(body), 64)]


def decode_units(raw) -> str:
    return format(Decimal(int(raw)) / ONE, "f")


# ----------------------------------------------------------------- transport

class Chain:
    """The app's own transport, imported late so this file runs without it."""

    def __init__(self, key: str | None = None):
        import baserpc
        self._rpc = baserpc
        self.key = key

    def batch(self, calls: list) -> tuple:
        return self._rpc.batch(calls, self.key)

    def block(self, method: str, params: list) -> tuple:
        return self._rpc.batch([{"jsonrpc": "2.0", "id": 1, "method": method,
                                 "params": params}], self.key)

    def simulate(self, txs: list) -> list:
        calls = [call(tx["to"], tx["data"], index, sender=tx["from"])
                 for index, tx in enumerate(txs, start=1)]
        results, _source = self._rpc.batch(calls, self.key)
        out = []
        for index, tx in enumerate(txs, start=1):
            item = results.get(index) or {}
            if item.get("error"):
                out.append({"label": tx["label"], "ok": False,
                            "why": str(item["error"])[:160]})
            elif "result" in item:
                out.append({"label": tx["label"], "ok": True, "why": ""})
            else:
                out.append({"label": tx["label"], "ok": False, "why": "no result"})
        return out


# ------------------------------------------------------------------ the table

def load_table(path: Path | None = None):
    """The generated table, when it sits beside this file. Zero calls to use it."""
    candidate = path or Path(__file__).resolve().parent / "table.json"
    try:
        body = json.loads(candidate.read_text("utf-8"))
        rates = [int(rate) for rate in body["rates"]]
        bucket = int(body.get("bucket", 500 * ONE))
    except Exception:
        return None, 0
    if not rates or bucket <= 0:
        return None, 0
    return rates, bucket


def invert_from_table(rates, bucket: int, supply: int, want: int) -> int:
    """Least sVVV that mints at least `want`, exactly, with no calls."""
    need, cost = int(want), 0
    while need > 0:
        index = min(max(0, supply // bucket), len(rates) - 1)
        rate = rates[index]
        if index == len(rates) - 1:
            return cost + -(-need * rate // ONE)
        boundary = (index + 1) * bucket
        capacity = boundary - supply
        if need <= capacity:
            return cost + -(-need * rate // ONE)
        cost += -(-capacity * rate // ONE)
        need -= capacity
        supply = boundary
    return cost


# ------------------------------------------------------------------- the read

class State:
    """Everything one plan needs, read in a single batch."""

    def __init__(self, decimals: dict, vvv: int, svvv: int, diem: int, supply: int,
                 allowance: int, unlocked: int, locked: dict, staked: dict,
                 total_locked: int, eth, source: str = ""):
        self.decimals = decimals
        self.vvv, self.svvv, self.diem, self.supply = vvv, svvv, diem, supply
        self.allowance, self.unlocked = allowance, unlocked
        self.locked, self.staked = locked, staked
        self.total_locked, self.eth, self.source = total_locked, eth, source

    def as_dict(self) -> dict:
        return {"vvv": str(self.vvv), "svvv": str(self.svvv), "diem": str(self.diem),
                "diemSupply": str(self.supply), "allowance": str(self.allowance),
                "unlocked": str(self.unlocked), "locked": self.locked,
                "staked": self.staked, "totalLockedStakedVVV": str(self.total_locked),
                "ethWei": None if self.eth is None else str(self.eth)}


def read_state(chain, address: str) -> State:
    owner = address_word(address)
    calls = [
        call(VVV_TOKEN, SEL_DECIMALS, 1),
        call(STAKING_TOKEN, SEL_DECIMALS, 2),
        call(DIEM_TOKEN, SEL_DECIMALS, 3),
        call(VVV_TOKEN, SEL_BALANCE_OF + owner, 4),
        call(STAKING_TOKEN, SEL_BALANCE_OF + owner, 5),
        call(DIEM_TOKEN, SEL_BALANCE_OF + owner, 6),
        call(VVV_TOKEN, SEL_ALLOWANCE + owner + address_word(STAKING_TOKEN), 7),
        call(STAKING_TOKEN, SEL_UNLOCKED + owner, 8),
        call(STAKING_TOKEN, SEL_LOCKED + owner, 9),
        call(DIEM_TOKEN, SEL_DIEM_STAKED + owner, 10),
        call(STAKING_TOKEN, SEL_TOTAL_LOCKED, 11),
        call(DIEM_TOKEN, SEL_TOTAL_SUPPLY, 12),
    ]
    results, source = chain.batch(calls)
    locked = words(result_of(results, 9, "lockedStakes"))
    staked = words(result_of(results, 10, "stakedInfos"))
    if len(locked) != 2 or len(staked) != 3:
        raise ValueError("the node returned an unexpected staking layout")
    eth = None
    try:
        gas, _ = chain.block("eth_getBalance", [address, "latest"])
        eth = hex_int((gas.get(1) or {}).get("result"))
    except Exception:
        eth = None
    return State(
        decimals={"vvv": number_of(results, 1, "VVV decimals"),
                  "svvv": number_of(results, 2, "sVVV decimals"),
                  "diem": number_of(results, 3, "DIEM decimals")},
        vvv=number_of(results, 4, "VVV balance"),
        svvv=number_of(results, 5, "sVVV balance"),
        diem=number_of(results, 6, "DIEM balance"),
        supply=number_of(results, 12, "DIEM total supply"),
        allowance=number_of(results, 7, "VVV allowance"),
        unlocked=number_of(results, 8, "unlocked sVVV"),
        locked={"svvv": locked[0], "diem": locked[1]},
        staked={"amount": staked[0], "cooldownEnd": staked[1],
                "cooldownAmount": staked[2]},
        total_locked=number_of(results, 11, "totalLockedStakedVVV"),
        eth=eth, source=source)


def quote_diem(chain, svvv_raw: int) -> int:
    results, _source = chain.batch([call(STAKING_TOKEN, SEL_QUOTE + word(svvv_raw), 1)])
    return number_of(results, 1, "the DIEM quote")


# ------------------------------------------------------------------ the route

def resolve_target(state: State, target: str, amount: str, price: str | None,
                   chain) -> dict:
    """Turn one human number into the sVVV the route will lock."""
    try:
        value = Decimal(str(amount).strip())
    except (InvalidOperation, ValueError):
        raise ValueError("enter a valid amount") from None
    if not value.is_finite() or value <= 0:
        raise ValueError("amount must be greater than zero")

    if target == "svvv":
        return {"svvv": int(value * ONE), "note": "sVVV to lock, as entered"}

    if target == "usdt":
        if not price:
            raise ValueError("--usdt needs --price, the VVV price in USDT")
        unit = Decimal(str(price).strip())
        if not unit.is_finite() or unit <= 0:
            raise ValueError("price must be greater than zero")
        raw = int(value * ONE / unit)
        return {"svvv": raw, "note": f"{amount} USDT at {unit} per VVV buys {decode_units(raw)} sVVV"}

    if target == "diem":
        want = int(value * ONE)
        rates, bucket = load_table()
        if rates:
            raw = invert_from_table(rates, bucket, state.supply, want)
            return {"svvv": raw, "note": f"{amount} DIEM, inverted over the shipped table "
                                          f"from a supply of {decode_units(state.supply)}"}
        raw = bisect_diem(chain, want)
        return {"svvv": raw, "note": f"{amount} DIEM, found by bisection"}

    raise ValueError("unknown target")


def bisect_diem(chain, want: int, budget: int = 40) -> int:
    low, high, spent = 1, ONE, 0
    while quote_diem(chain, high) < want:
        high *= 2
        spent += 1
        if spent >= budget or high > 2 ** 200:
            raise ValueError("no input reached the target inside the budget")
    while high - low > 1 and spent < budget:
        mid = (low + high) // 2
        if quote_diem(chain, mid) >= want:
            high = mid
        else:
            low = mid
        spent += 1
    return high


def build_route(state: State, address: str, svvv_raw: int, quoted: int,
                slippage_bps: int = 100) -> dict:
    """The ordered transactions, with every amount already resolved."""
    steps, notes = [], []

    if state.allowance < svvv_raw:
        steps.append({"label": "Approve VVV", "to": VVV_TOKEN,
                      "data": SEL_APPROVE + address_word(STAKING_TOKEN) + word(svvv_raw),
                      "description": f"Allow the staking contract to move "
                                     f"{decode_units(svvv_raw)} VVV."})
    else:
        notes.append("the existing VVV allowance already covers this stake, so no approval is sent")

    if state.vvv < svvv_raw:
        notes.append(f"the wallet holds {decode_units(state.vvv)} VVV and the route needs "
                     f"{decode_units(svvv_raw)}, so buy the difference before signing")

    steps.append({"label": "Stake VVV", "to": STAKING_TOKEN,
                  "data": SEL_STAKE_VVV + address_word(address) + word(svvv_raw),
                  "description": f"Stake {decode_units(svvv_raw)} VVV for the same sVVV."})

    minimum = quoted * (10000 - slippage_bps) // 10000
    if minimum <= 0:
        raise ValueError("slippage leaves a zero minimum, raise the amount")
    steps.append({"label": "Mint DIEM", "to": STAKING_TOKEN,
                  "data": SEL_MINT_DIEM + word(svvv_raw) + word(minimum),
                  "description": f"Lock the sVVV and accept at least "
                                 f"{decode_units(minimum)} DIEM."})

    if state.diem < quoted:
        notes.append(f"the wallet holds {decode_units(state.diem)} DIEM, so the stake depends "
                     "on this mint landing first")

    steps.append({"label": "Stake DIEM", "to": DIEM_TOKEN,
                  "data": SEL_DIEM_STAKE + word(quoted),
                  "description": f"Stake {decode_units(quoted)} DIEM for the daily credit. "
                                 "No approval needed."})

    if state.eth is not None and state.eth < MIN_GAS_WEI:
        notes.append(GAS_WARN)

    for step in steps:
        step["from"] = address
        step["value"] = "0x0"
    return {"steps": steps, "notes": notes, "minOut": minimum}


def plan(chain, address: str, target: str, amount: str, price: str | None = None,
         slippage_bps: int = 100) -> dict:
    if not valid_address(address):
        raise ValueError("that is not a Base address")
    state = read_state(chain, address)
    resolved = resolve_target(state, target, amount, price, chain)
    quoted = quote_diem(chain, resolved["svvv"])
    if quoted <= 0:
        raise ValueError("the contract quotes zero DIEM for that input")
    route = build_route(state, address, resolved["svvv"], quoted, slippage_bps)
    return {
        "address": address,
        "chainId": 8453,
        "target": target,
        "amount": amount,
        "price": price,
        "lockedSvvv": str(resolved["svvv"]),
        "lockedSvvvText": decode_units(resolved["svvv"]),
        "diemOut": str(quoted),
        "diemOutText": decode_units(quoted),
        "stakedDiemAfter": decode_units(quoted),
        "minOut": str(route["minOut"]),
        "state": state.as_dict(),
        "transactions": route["steps"],
        "notes": route["notes"] + [resolved["note"],
                                   f"afterwards the account should show {decode_units(quoted)} "
                                   "staked DIEM and the same figure as its epoch allocation"],
    }


# ------------------------------------------------------------------- landing

def read_billing(key: str, upstream: str) -> dict:
    """GET the account balance, the call that carries diemEpochAllocation."""
    if not key:
        raise ValueError("a key is needed to read the account")
    request = urllib.request.Request(upstream.rstrip("/") + "/billing/balance",
                                     headers={"Authorization": f"Bearer {key}"},
                                     method="GET")
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read(1_000_000) or b"null")


def verify(address: str, key: str | None, expect: str | None, chain,
           upstream: str = "https://api.venice.ai/api/v1",
           billing=read_billing) -> dict:
    """Staked DIEM on chain against the account's epoch allocation."""
    state = read_state(chain, address)
    staked = state.staked["amount"]
    out = {"address": address, "stakedDiem": decode_units(staked),
           "cooldownAmount": decode_units(state.staked["cooldownAmount"]),
           "onChainOnly": True}
    if key:
        try:
            body = billing(key, upstream) or {}
            balances = body.get("balances") or {}
            allocation = body.get("diemEpochAllocation")
            out["onChainOnly"] = False
            out["billing"] = {"diem": balances.get("diem"), "usd": balances.get("usd"),
                              "diemEpochAllocation": allocation,
                              "consumptionCurrency": body.get("consumptionCurrency")}
            if allocation is None:
                out["verdict"] = "no epoch allocation: this wallet is not attached to the account"
            elif expect and abs(Decimal(str(allocation)) - Decimal(str(expect))) > Decimal("0.01"):
                out["verdict"] = "allocation does not match the expected amount"
            elif staked and abs(Decimal(str(allocation))
                                - Decimal(str(staked)) / ONE) <= Decimal("0.01"):
                out["verdict"] = "attached: staked DIEM equals the epoch allocation"
            else:
                out["verdict"] = "staked on chain but not allocated to the account"
        except Exception as exc:
            out["verdict"] = f"could not read the billing balance: {type(exc).__name__}"
    else:
        out["verdict"] = "on-chain only: pass --key with an admin key to compare the account"
    if state.eth is not None and state.eth < MIN_GAS_WEI:
        out["gas"] = GAS_WARN
    return out

# ----------------------------------------------------------------- self test


class FakeChain:
    """Answers the exact calls the route makes, so the arithmetic is tested."""

    def __init__(self, vvv=100_000 * ONE, allowance=0, diem=0, eth=10 ** 16,
                 rate=467, supply=37_319 * ONE, staked_diem=0):
        self.vvv, self.allowance, self.diem, self.eth = vvv, allowance, diem, eth
        self.rate, self.supply = rate, supply
        self.staked_diem = staked_diem

    def batch(self, calls):
        out = {}
        for item in calls:
            data = item["params"][0]["data"]
            head = data[:10]
            target = item["params"][0]["to"]
            if head == SEL_DECIMALS:
                value = 18
            elif head == SEL_BALANCE_OF:
                value = self.diem if target.lower() == DIEM_TOKEN.lower() else self.vvv
            elif head == SEL_ALLOWANCE:
                value = self.allowance
            elif head == SEL_UNLOCKED:
                value = self.vvv
            elif head == SEL_LOCKED:
                out[item["id"]] = {"result": "0x" + word(0) + word(0)}
                continue
            elif head == SEL_DIEM_STAKED:
                out[item["id"]] = {"result": "0x" + word(self.staked_diem)
                                   + word(0) + word(0)}
                continue
            elif head == SEL_TOTAL_LOCKED:
                value = 0
            elif head == SEL_TOTAL_SUPPLY:
                value = self.supply
            elif head == SEL_QUOTE:
                value = int(data[10:], 16) * ONE // (self.rate * ONE)
            else:
                value = 0
            out[item["id"]] = {"result": "0x" + word(int(value))}
        return out, "fake"

    def block(self, method, params):
        return {1: {"result": hex(self.eth)}}, "fake"


def self_test() -> int:
    failures = []

    def check(name, got, want):
        if got != want:
            failures.append(f"{name}: got {got!r}, want {want!r}")

    check("address word", address_word(VVV_TOKEN),
          "000000000000000000000000" + VVV_TOKEN[2:].lower())
    check("the quote selector is the one the app uses", SEL_QUOTE, "0x87716cbf")

    try:
        import baserpc as app_transport
        check("token addresses match the app transport",
              (VVV_TOKEN.lower(), STAKING_TOKEN.lower(), DIEM_TOKEN.lower())
              == (app_transport.VVV_TOKEN.lower(),
                  app_transport.STAKING_TOKEN.lower(),
                  app_transport.DIEM_TOKEN.lower()), True)
    except Exception:
        pass

    rates, bucket = load_table()
    if rates:
        check("table has 256 entries", len(rates), 256)
        cost = invert_from_table(rates, bucket, 37_319 * ONE, 72 * ONE)
        check("the inverse costs more at a higher supply",
              invert_from_table(rates, bucket, 40_000 * ONE, 72 * ONE) > cost, True)
        check("the inverse scales with the target",
              invert_from_table(rates, bucket, 37_319 * ONE, 144 * ONE) >= 2 * cost, True)
    else:
        failures.append("table.json was not found beside this file")

    chain = FakeChain()
    out = plan(chain, "0x" + "1" * 40, "svvv", "1000")
    check("four legs", [tx["label"] for tx in out["transactions"]],
          ["Approve VVV", "Stake VVV", "Mint DIEM", "Stake DIEM"])
    check("the mint amount is the contract's answer", out["diemOut"],
          str(int(Decimal("1000") * ONE / 467)))
    check("the stake is the DIEM minted", out["stakedDiemAfter"], out["diemOutText"])
    check("minOut sits below the quote", int(out["minOut"]) < int(out["diemOut"]), True)
    check("the stake uses the minted amount",
          out["transactions"][3]["data"], SEL_DIEM_STAKE + word(int(out["diemOut"])))

    covered = plan(FakeChain(allowance=10 ** 30), "0x" + "2" * 40, "svvv", "1000")
    check("an existing allowance drops the approval",
          [tx["label"] for tx in covered["transactions"]],
          ["Stake VVV", "Mint DIEM", "Stake DIEM"])

    poor = plan(FakeChain(eth=1), "0x" + "3" * 40, "svvv", "10")
    check("thin gas is called out", any("0.0002 ETH" in note for note in poor["notes"]), True)

    try:
        plan(FakeChain(), "0x" + "4" * 40, "usdt", "1000000")
        check("usdt without a price raises", False, True)
    except ValueError:
        check("usdt without a price raises", True, True)

    priced = plan(FakeChain(), "0x" + "5" * 40, "usdt", "1000000", price="29.79")
    check("usdt resolves to sVVV", int(priced["lockedSvvv"]) > 33_000 * ONE, True)
    check("usdt resolves to DIEM", int(priced["diemOut"]) > 60 * ONE, True)

    wanted = plan(FakeChain(vvv=10 ** 9 * ONE), "0x" + "6" * 40, "diem", "72")
    check("a DIEM target is reached", int(wanted["diemOut"]) >= 72 * ONE, True)

    def billing_with(allocation, diem="72"):
        return lambda key, upstream: {"balances": {"diem": diem, "usd": "0"},
                                      "diemEpochAllocation": allocation,
                                      "consumptionCurrency": "DIEM"}

    staked_chain = FakeChain(staked_diem=72 * ONE)
    attached = verify("0x" + "7" * 40, "key", "72", staked_chain,
                      billing=billing_with(72.0))
    check("a landed route reads as attached",
          attached["verdict"].startswith("attached"), True)
    detached = verify("0x" + "7" * 40, "key", None, staked_chain,
                      billing=billing_with(None))
    check("an unattached wallet is named",
          "not attached" in detached["verdict"], True)
    allocated_elsewhere = verify("0x" + "7" * 40, "key", None, staked_chain,
                                 billing=billing_with(10.0))
    check("a mismatch is not called attached",
          "not allocated" in allocated_elsewhere["verdict"], True)
    blind = verify("0x" + "7" * 40, None, None, staked_chain)
    check("without a key the chain figure still prints",
          blind["verdict"].startswith("on-chain only"), True)

    for failure in failures:
        print("FAIL", failure)
    print("self-test:", "the route resolves end to end" if not failures
          else f"{len(failures)} failure(s)")
    return 1 if failures else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Resolve one amount into the full landing route")
    parser.add_argument("--address", help="Base address to fund")
    parser.add_argument("--svvv", help="sVVV to lock")
    parser.add_argument("--usdt", help="USDT to spend, needs --price")
    parser.add_argument("--diem", help="DIEM to end up holding and staking")
    parser.add_argument("--price", help="VVV price in USDT, for --usdt")
    parser.add_argument("--slippage", type=int, default=100, help="basis points, default 100")
    parser.add_argument("--key", default=None, help="Venice key for the RPC proxy or billing read")
    parser.add_argument("--verify", action="store_true", help="compare staked DIEM with the account")
    parser.add_argument("--expect", default=None, help="expected staked DIEM, for --verify")
    parser.add_argument("--simulate", action="store_true", help="eth_call every step first")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()
    if not args.address or not valid_address(args.address):
        parser.error("--address is required")
    if not 0 <= args.slippage < 10000:
        parser.error("--slippage must be 0 to 9999")

    if args.verify:
        print(json.dumps(verify(args.address, args.key, args.expect, Chain(args.key)),
                         indent=2))
        return 0

    chosen = [name for name in ("svvv", "usdt", "diem") if getattr(args, name)]
    if len(chosen) != 1:
        parser.error("give exactly one of --svvv, --usdt or --diem")
    target = chosen[0]
    chain = Chain(args.key)
    try:
        route = plan(chain, args.address, target, getattr(args, target),
                     args.price, args.slippage)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, indent=2))
        return 2
    if args.simulate:
        route["simulation"] = chain.simulate(route["transactions"])
    print(json.dumps(route, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
