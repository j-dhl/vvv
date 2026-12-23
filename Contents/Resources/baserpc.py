#!/usr/bin/env python3
"""
baserpc.py - the one Base JSON-RPC transport for Venice Deck.

Everything on-chain in this app is a read. chain.py and funding.py both used to
carry their own copy of the token addresses, the ABI selectors, the word encoder
and a batch client, and the two copies had drifted apart: one treated a null
result as an error and failed over to another node, the other did not. This
module is the single definition, so the two agree by construction.

Rules enforced here:
  * a well-formed JSON-RPC answer is authoritative, even when it carries a
    per-call error, so a revert reason is never lost by failing over
  * only transport problems (HTTP status, bad JSON, an envelope error with no
    call id) move on to the next node
  * responses are capped, so no node can make the app allocate without bound
  * nothing here signs, holds a key, or sends a transaction

Nodes are tried in order: Venice's own RPC proxy when a key is available, then
the public Base endpoint.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request

DEFAULT_UPSTREAM = "https://api.venice.ai/api/v1"
PUBLIC_BASE_RPC = "https://mainnet.base.org"
BASE_NETWORK = "base-mainnet"
BASE_CHAIN_ID = 8453

VVV_TOKEN = "0xacfE6019Ed1A7Dc6f7B508C02d1b04ec88cC21bf"
STAKING_TOKEN = "0x321b7ff75154472B18EDb199033fF4D116F340Ff"
DIEM_TOKEN = "0xF4d97F2da56e8c3098f3a8D538DB630A2606a024"

ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
TX_HASH_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")

# Selectors, all derived from the exact-match Sourcify ABI for StakingV2 and
# Diem, checked with keccak256 over the signatures in the comments.
SELECTOR_DECIMALS = "0x313ce567"          # decimals()
SELECTOR_BALANCE_OF = "0x70a08231"        # balanceOf(address)
SELECTOR_APPROVE = "0x095ea7b3"           # approve(address,uint256)
SELECTOR_ALLOWANCE = "0xdd62ed3e"         # allowance(address,address)
SELECTOR_DIEM_QUOTE = "0x87716cbf"        # getDiemAmountOut(uint256)
SELECTOR_UNLOCKED = "0xceddd07d"          # balanceOfUnlocked(address)
SELECTOR_STAKES = "0x16934fc4"            # stakes(address)
SELECTOR_LOCKED_STAKES = "0x92417dc7"     # lockedStakes(address)
SELECTOR_TOTAL_LOCKED = "0x25bef746"      # totalLockedStakedVVV()
SELECTOR_STAKE_VVV = "0xadc9772e"         # stake(address,uint256)
SELECTOR_INITIATE_UNSTAKE = "0xae5ac921"  # initiateUnstake(uint256)
SELECTOR_FINALIZE_UNSTAKE = "0x0ea94341"  # finalizeUnstake()
SELECTOR_BURN_DIEM = "0x4d44f110"         # burnDiem(uint256)
SELECTOR_MINT_DIEM = "0x2006efcb"         # mintDiem(uint256,uint256)
SELECTOR_DIEM_STAKE = "0xa694fc3a"        # stake(uint256), on the Diem token
SELECTOR_DIEM_UNSTAKE = "0x2def6620"      # unstake(), on the Diem token
SELECTOR_DIEM_STAKED_INFOS = "0x9503b15c"  # stakedInfos(address), on the Diem token
SELECTOR_TOTAL_SUPPLY = "0x18160ddd"      # totalSupply(), on the Diem token
SELECTOR_DIEM_SUPPLY = "0xb4f70f72"       # diemSupply(uint256), bucket top in DIEM
SELECTOR_DIEM_RATES = "0xe3a68402"        # diemMintRates(uint256), sVVV per DIEM there

TIMEOUT = 25
MAX_RESPONSE = 2 * 1024 * 1024


class RpcError(RuntimeError):
    """No node gave a usable answer, or a call came back without a result."""


# ------------------------------------------------------------------- billing

_LOCAL = threading.local()


def _header(headers, name: str):
    """One response header, from an HTTPMessage or from a plain mapping."""
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if getter is None:
        return None
    value = getter(name)
    if value is None:
        try:
            lowered = {str(key).lower(): val for key, val in dict(headers).items()}
        except (TypeError, ValueError):
            return None
        value = lowered.get(name.lower())
    return value


class Meter:
    """What the node billed, kept instead of discarded.

    The Venice RPC proxy states the price of each call in x-venice-rpc-credits
    and x-venice-rpc-cost-usd. Those headers were read and thrown away, so a
    funding plan that spends 460 credits looked free beside the inference spend
    it exists to fund. This keeps them by source, so the owner console can show
    what the app actually costs to run and a plan can report its own price.

    A public node states nothing, and that is recorded as unpriced rather than
    as zero, because "free" and "unknown" are different claims.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.since = time.time()
        self.calls = 0
        self.credits = 0
        self.priced_calls = 0
        self.cost_usd = 0.0
        self.by_source: dict = {}
        self.last: dict = {}

    def record(self, source: str, calls: int, headers=None) -> None:
        credits = _header(headers, "x-venice-rpc-credits")
        cost = _header(headers, "x-venice-rpc-cost-usd")
        try:
            credits = int(float(credits)) if credits is not None else None
        except (TypeError, ValueError):
            credits = None
        try:
            cost = float(cost) if cost is not None else None
        except (TypeError, ValueError):
            cost = None
        with self.lock:
            self.calls += calls
            row = self.by_source.setdefault(source, {"calls": 0, "credits": 0, "costUsd": 0.0})
            row["calls"] += calls
            if credits is not None:
                self.credits += credits
                row["credits"] += credits
                self.priced_calls += calls
            if cost is not None:
                self.cost_usd += cost
                row["costUsd"] = round(row["costUsd"] + cost, 8)
            self.last = {"source": source, "calls": calls, "credits": credits,
                         "costUsd": cost, "at": time.time()}

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "since": self.since,
                "calls": self.calls,
                "credits": self.credits,
                "pricedCalls": self.priced_calls,
                "costUsd": round(self.cost_usd, 6),
                "bySource": {key: dict(value) for key, value in self.by_source.items()},
                "last": dict(self.last),
            }

    def reset(self) -> None:
        with self.lock:
            self.since = time.time()
            self.calls = self.credits = self.priced_calls = 0
            self.cost_usd = 0.0
            self.by_source.clear()
            self.last = {}


METER = Meter()


def snapshot() -> dict:
    return METER.snapshot()


def diff(before: dict, after: dict) -> dict:
    """What one operation cost, from two snapshots. Unpriced stays unpriced."""
    out = {
        "calls": int(after.get("calls", 0)) - int(before.get("calls", 0)),
        "credits": int(after.get("credits", 0)) - int(before.get("credits", 0)),
        "pricedCalls": int(after.get("pricedCalls", 0)) - int(before.get("pricedCalls", 0)),
        "costUsd": round(float(after.get("costUsd", 0.0)) - float(before.get("costUsd", 0.0)), 6),
        "sources": [],
    }
    was = before.get("bySource") or {}
    now = after.get("bySource") or {}
    for source, row in now.items():
        old = was.get(source) or {"calls": 0, "credits": 0, "costUsd": 0.0}
        calls = int(row.get("calls", 0)) - int(old.get("calls", 0))
        if calls:
            out["sources"].append({"source": source, "calls": calls,
                                   "credits": int(row.get("credits", 0))
                                   - int(old.get("credits", 0))})
    return out


# ------------------------------------------------------------------ encoding

def valid_address(address) -> bool:
    return bool(address) and isinstance(address, str) and bool(ADDRESS_RE.match(address))


def valid_tx_hash(tx_hash) -> bool:
    return bool(tx_hash) and isinstance(tx_hash, str) and bool(TX_HASH_RE.match(tx_hash))


def word(number: int) -> str:
    """One ABI word. Out-of-range input is a caller bug, so it raises."""
    number = int(number)
    if not 0 <= number < 2 ** 256:
        raise ValueError("uint256 value out of range")
    return format(number, "064x")


def address_word(address: str) -> str:
    if not valid_address(address):
        raise ValueError("not a Base address (0x + 40 hex)")
    return word(int(address[2:], 16))


def call(to: str, data: str, call_id: int, sender: str | None = None) -> dict:
    """One eth_call, ready to drop into a batch."""
    params = {"to": to, "data": data}
    if sender:
        params["from"] = sender
        params["value"] = "0x0"
    return {"jsonrpc": "2.0", "id": call_id, "method": "eth_call", "params": [params, "latest"]}


# ------------------------------------------------------------------ decoding

def hex_int(value):
    """Hex quantity to int, or None when the node sent something else."""
    if isinstance(value, str) and value.startswith("0x") and len(value) > 2:
        try:
            return int(value, 16)
        except ValueError:
            return None
    return None


def result_of(results: dict, call_id):
    item = results.get(call_id)
    return item.get("result") if isinstance(item, dict) else None


def why(results: dict, call_id) -> str:
    """The node's own complaint about one call, when it gave one."""
    item = results.get(call_id)
    error = item.get("error") if isinstance(item, dict) else None
    if isinstance(error, dict):
        message = error.get("message") or error
        return ": " + str(message)[:120]
    if error:
        return ": " + str(error)[:120]
    return ""


def int_of(results: dict, call_id, label: str) -> int:
    value = hex_int(result_of(results, call_id))
    if value is None:
        raise RpcError(f"the node did not return {label}{why(results, call_id)}")
    return value


def words(result) -> list[int]:
    """Split ABI return data into 32-byte words, rejecting a ragged payload."""
    if not isinstance(result, str) or not result.startswith("0x"):
        raise RpcError("the node returned malformed contract data")
    body = result[2:]
    if len(body) % 64:
        raise RpcError("the node returned malformed contract data")
    return [int(body[index:index + 64], 16) for index in range(0, len(body), 64)]


# ------------------------------------------------------------------ transport

def target_url(upstream: str, network: str = BASE_NETWORK) -> str:
    return upstream.rstrip("/") + "/crypto/rpc/" + network


def post(url: str, headers: dict, body: bytes, timeout: int = TIMEOUT) -> bytes:
    """The only place this app talks to a chain node. Tests replace this.

    The response headers are parked on a thread local so batch() can price the
    call once it has parsed it. A stub that returns bytes leaves them unset, and
    the meter then records the call as unpriced rather than free.
    """
    request = urllib.request.Request(url, data=body, method="POST", headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        _LOCAL.headers = getattr(response, "headers", None)
        return response.read(MAX_RESPONSE + 1)


def _decode(raw: bytes):
    if len(raw) > MAX_RESPONSE:
        raise ValueError("response too large")
    return json.loads(raw or b"null")


def _collect(payload, calls: list) -> tuple[dict | None, str]:
    """Turn one node's answer into either a result map or a transport complaint."""
    if isinstance(payload, list):
        mapping = {item.get("id"): item for item in payload if isinstance(item, dict)}
        return (mapping, "") if mapping else (None, "empty batch")
    if isinstance(payload, dict):
        if "id" in payload and ("result" in payload or "error" in payload):
            return {payload.get("id", calls[0]["id"]): payload}, ""
        if payload.get("error"):
            return None, str(payload["error"])[:120]
        if "result" in payload:
            return {calls[0]["id"]: payload}, ""
    return None, "invalid JSON-RPC response"


def batch(calls: list, key: str | None, upstream: str = DEFAULT_UPSTREAM,
          public_rpc: str | None = None, timeout: int = TIMEOUT) -> tuple[dict, str]:
    """Run a batch. Returns ({id: item}, source label) or raises RpcError."""
    if not calls:
        raise RpcError("no calls to make")
    body = json.dumps(calls).encode("utf-8")
    targets = []
    if key:
        targets.append((target_url(upstream), {"Authorization": f"Bearer {key}"}, "venice-rpc"))
    targets.append((public_rpc or PUBLIC_BASE_RPC, {}, "public-base"))

    problems = []
    for url, headers, label in targets:
        _LOCAL.headers = None
        try:
            raw = post(url, {"Content-Type": "application/json",
                             "Accept": "application/json", **headers}, body, timeout)
        except urllib.error.HTTPError as exc:
            problems.append(f"{label}: HTTP {exc.code}")
            continue
        except Exception as exc:
            problems.append(f"{label}: {type(exc).__name__}")
            continue
        try:
            payload = _decode(raw)
        except ValueError:
            problems.append(f"{label}: unreadable response")
            continue
        mapping, complaint = _collect(payload, calls)
        if mapping is not None:
            billed = getattr(_LOCAL, "headers", None)
            _LOCAL.headers = None
            METER.record(label, len(calls), billed)
            return mapping, label
        problems.append(f"{label}: {complaint}")
    raise RpcError("; ".join(problems) or "no Base node answered")
