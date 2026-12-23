#!/usr/bin/env python3
"""roles.py - who can change the stack, resolved from history instead of assumed.

surface.py lists the gates. This tool answers the question the gates leave open:
which addresses actually sit behind them. There is no enumerable role set to ask
about, and no getter that lists holders, so the answer is reconstructed from the
one record the chain cannot rewrite: the events.

    RoleGranted(bytes32 role, address account, address sender)
    RoleRevoked(bytes32 role, address account, address sender)
    RoleAdminChanged(bytes32 role, bytes32 previous, bytes32 new)
    OwnershipTransferred(address previous, address new)
    Upgraded(address implementation)

Replay them in block order and the current holder set falls out: a grant adds,
a revoke removes. Then every holder is confirmed with hasRole, so history and
state have to agree before the tool says anything about who can mint.

    python3 tools/roles.py --scan
    python3 tools/roles.py --scan --from 20000000 --key ADMIN_KEY
    python3 tools/roles.py --check 0xSomeAddress
    python3 tools/roles.py --impl
    python3 tools/roles.py --self-test

Four verdicts on the minter question:

  closed      only StakingV2 holds MINTER_BURNER_ROLE on Diem, so the mint table
              is the only path to new DIEM
  open        some other address holds it and can mint DIEM with no curve and no
              supply ceiling
  no minter   nothing in the history holds it, so the curve path itself would
              revert and the map is wrong somewhere
  unresolved  the scan did not cover the whole history, or the chain disagreed
              with the log replay, so the holder set is a lower bound

Reading holders is free of consequence, and nothing here signs, sends or holds a
key. The scan costs RPC calls, so it prints the count and the credits they bill.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import baserpc  # noqa: E402
from abi import keccak256, selector, topic  # noqa: E402

DIEM = baserpc.DIEM_TOKEN
STAKING = baserpc.STAKING_TOKEN
VVV = baserpc.VVV_TOKEN

ROLE_GRANTED = topic("RoleGranted(bytes32,address,address)")
ROLE_REVOKED = topic("RoleRevoked(bytes32,address,address)")
ROLE_ADMIN_CHANGED = topic("RoleAdminChanged(bytes32,bytes32,bytes32)")
OWNERSHIP = topic("OwnershipTransferred(address,address)")
UPGRADED = topic("Upgraded(address)")

DEFAULT_ADMIN_ROLE = "0x" + "00" * 32
MINTER_BURNER_ROLE = "0x" + keccak256(b"MINTER_BURNER_ROLE").hex()

SEL_HAS_ROLE = selector("hasRole(bytes32,address)")
SEL_GET_ROLE_ADMIN = selector("getRoleAdmin(bytes32)")
SEL_OWNER = selector("owner()")

# ERC-1967 logic slot. The proxy is bare, so there is no implementation() to
# call; the slot is the only way to see which code is actually running.
EIP1967_IMPL = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"
VERIFIED_LOGIC = "0xe37A7920dbc11253ac6d031C29f592f71B348DCA"

TARGETS = (
    ("Diem", DIEM, [ROLE_GRANTED, ROLE_REVOKED, ROLE_ADMIN_CHANGED]),
    ("Staking", STAKING, [OWNERSHIP, UPGRADED]),
)

LOG_CAP = 2000          # a page this full is treated as possibly truncated
MIN_WINDOW = 250        # finest range worth asking for
MAX_WINDOW = 4_000_000  # widest range worth asking for
DEFAULT_WINDOW = 500_000
DEFAULT_MAX_CALLS = 600
CREDITS_PER_CALL = 20   # one standard Base call on the Venice RPC, in credits


# ------------------------------------------------------------------ encoding

def word(value) -> str:
    value = int(value)
    if not 0 <= value < 2 ** 256:
        raise ValueError("uint256 out of range")
    return format(value, "064x")


def bool_word(flag: bool) -> str:
    return "0x" + ("0" * 63 + "1" if flag else "0" * 64)


def address_word(address: str) -> str:
    if not isinstance(address, str) or len(address) != 42 or not address.startswith("0x"):
        raise ValueError("not an address: " + repr(address))
    return word(int(address[2:], 16))


def address_from(topic_value):
    """The low 20 bytes of a topic, or None for the zero address."""
    if not isinstance(topic_value, str) or len(topic_value) != 66:
        return None
    body = topic_value[2:].lower()
    if int(body, 16) == 0:
        return None
    return "0x" + body[-40:]


def complaint(item) -> str:
    error = item.get("error")
    if isinstance(error, dict):
        return ": " + str(error.get("message") or error)[:160]
    if error:
        return ": " + str(error)[:160]
    return ""


# ----------------------------------------------------------------- transport

class Rpc:
    """The app's transport, counted, so the credit cost is never a guess."""

    def __init__(self, key=None, upstream=None, public=None):
        self.key = key
        self.upstream = upstream or baserpc.DEFAULT_UPSTREAM
        self.public = public
        self.calls = 0
        self.label = None

    def batch(self, calls):
        self.calls += len(calls)
        mapping, self.label = baserpc.batch(calls, self.key, self.upstream, self.public)
        return mapping


def single(client, call):
    """One JSON-RPC call, returned as the node's own item."""
    call = dict(call)
    call["jsonrpc"] = "2.0"
    call.setdefault("id", 1)
    results = client.batch([call])
    item = results.get(call["id"]) if isinstance(results, dict) else None
    return item if isinstance(item, dict) else {}


# ------------------------------------------------------------------- history

def height(client) -> int:
    item = single(client, {"method": "eth_blockNumber", "params": []})
    value = baserpc.hex_int(item.get("result"))
    if value is None:
        raise RuntimeError("the node did not return a block height" + complaint(item))
    return value


def code_state(client, address: str, block: int) -> str:
    """present, absent, or unknown when the node will not serve that block."""
    item = single(client, {"method": "eth_getCode", "params": [address, hex(block)]})
    code = item.get("result")
    if not isinstance(code, str):
        return "unknown"
    return "absent" if code in ("0x", "") else "present"


def first_block(client, address: str, latest: int, low: int = 0):
    """First block with code at an address, by bisection, about 26 calls.

    A node that prunes state answers with an error rather than an empty code
    string, and that is reported as unknown instead of being read as "not
    deployed yet", which would silently cut the history in half.
    """
    state = code_state(client, address, latest)
    if state != "present":
        return None
    while low < latest:
        middle = (low + latest) // 2
        seen = code_state(client, address, middle)
        if seen == "unknown":
            return None
        if seen == "present":
            latest = middle
        else:
            low = middle + 1
    return low


def scan_logs(client, address: str, heads: list, start: int, end: int,
              window: int = DEFAULT_WINDOW, max_calls: int = DEFAULT_MAX_CALLS) -> dict:
    """Every log for one address over a range, in as few calls as the node allows.

    The window grows after a good page and halves after a rejection, and it
    remembers the widest range the node has accepted so it stops probing past
    it. A page that comes back full is treated as possibly truncated and
    re-asked smaller, because a silently clipped page would read as a missing
    grant, and a missing grant is exactly the thing this tool is looking for.
    """
    logs, narrowing, problems = [], [], []
    calls = pages = 0
    cursor = start
    current = max(MIN_WINDOW, window)
    widest = None
    complete = True

    while cursor <= end:
        if calls >= max_calls:
            complete = False
            problems.append(f"stopped after {calls} calls at block {cursor}, so the "
                            f"history is a lower bound; pass --from or --max-calls")
            break
        stop = min(cursor + current - 1, end)
        width = stop - cursor + 1
        item = single(client, {"method": "eth_getLogs", "params": [{
            "address": address,
            "fromBlock": hex(cursor),
            "toBlock": hex(stop),
            "topics": [heads],
        }]})
        calls += 1
        result = item.get("result")

        if item.get("error"):
            if current > MIN_WINDOW:
                current = max(MIN_WINDOW, current // 2)
                narrowing.append(f"{width} blocks refused{complaint(item)}, asking for "
                                 f"{current}")
                continue
            complete = False
            problems.append(f"logs unreadable from block {cursor}{complaint(item)}")
            break
        if not isinstance(result, list):
            complete = False
            problems.append(f"the node returned no log list for block {cursor}")
            break
        if len(result) >= LOG_CAP and current > MIN_WINDOW:
            current = max(MIN_WINDOW, current // 2)
            narrowing.append(f"{width} blocks came back with {len(result)} logs, "
                             f"re-asking smaller")
            continue

        logs.extend(result)
        pages += 1
        widest = width if widest is None else max(widest, width)
        cursor = stop + 1
        current = min(MAX_WINDOW, widest or MAX_WINDOW, current * 4)

    seen, unique = set(), []
    for log in logs:
        key = (log.get("transactionHash"), log.get("logIndex"))
        if key in seen:
            continue
        seen.add(key)
        unique.append(log)

    return {"logs": unique, "calls": calls, "window": current, "widest": widest,
            "pages": pages, "complete": complete,
            "narrowing": narrowing[-4:], "problems": problems[-4:]}


def decode(log) -> dict | None:
    """One log as an event, or None when it is not one this tool reads."""
    topics = log.get("topics") or []
    if not topics or not isinstance(topics[0], str):
        return None
    head = topics[0].lower()
    base = {"block": baserpc.hex_int(log.get("blockNumber")) or 0,
            "index": baserpc.hex_int(log.get("logIndex")) or 0,
            "tx": log.get("transactionHash")}

    if head in (ROLE_GRANTED, ROLE_REVOKED) and len(topics) >= 4:
        return dict(base, kind="grant" if head == ROLE_GRANTED else "revoke",
                    role=str(topics[1]).lower(), account=address_from(topics[2]),
                    sender=address_from(topics[3]))
    if head == ROLE_ADMIN_CHANGED and len(topics) >= 4:
        return dict(base, kind="admin", role=str(topics[1]).lower(),
                    previous=str(topics[2]).lower(), new=str(topics[3]).lower())
    if head == OWNERSHIP and len(topics) >= 3:
        return dict(base, kind="owner", previous=address_from(topics[1]),
                    current=address_from(topics[2]))
    if head == UPGRADED and len(topics) >= 2:
        return dict(base, kind="upgrade", implementation=address_from(topics[1]))
    return None


def replay(events: list) -> tuple:
    """Grant and revoke in block order: the holder set is what survives.

    A grant is recorded with the block it arrived in, so an address that was
    granted, revoked and granted again reads honestly rather than as one entry.
    """
    roles, ownership, upgrades = {}, {"current": None, "transfers": []}, []
    admins = {}

    for event in sorted(events, key=lambda item: (item["block"], item["index"])):
        kind = event["kind"]
        if kind in ("grant", "revoke"):
            entry = roles.setdefault(event["role"], {
                "holders": {}, "grants": 0, "revokes": 0, "lastChange": None, "grantedBy": []})
            if kind == "grant" and event["account"]:
                entry["holders"][event["account"]] = event["block"]
                entry["grants"] += 1
                if event["sender"] and event["sender"] not in entry["grantedBy"]:
                    entry["grantedBy"].append(event["sender"])
                entry["lastChange"] = event["block"]
            elif kind == "revoke" and event["account"]:
                entry["holders"].pop(event["account"], None)
                entry["revokes"] += 1
                entry["lastChange"] = event["block"]
        elif kind == "owner":
            if event["current"]:
                ownership["current"] = event["current"]
            ownership["transfers"].append({"from": event["previous"], "to": event["current"],
                                           "block": event["block"]})
        elif kind == "upgrade" and event["implementation"]:
            upgrades.append({"implementation": event["implementation"], "block": event["block"]})
        elif kind == "admin":
            admins[event["role"]] = {"previous": event["previous"], "new": event["new"],
                                     "block": event["block"]}

    shaped = {}
    for role, entry in roles.items():
        holders = sorted(entry["holders"].items(), key=lambda pair: pair[1])
        shaped[role] = {
            "holders": [{"address": address, "sinceBlock": block} for address, block in holders],
            "grants": entry["grants"],
            "revokes": entry["revokes"],
            "lastChange": entry["lastChange"],
            "grantedBy": entry["grantedBy"],
        }
    return shaped, ownership, upgrades, admins


# ---------------------------------------------------------------- confirming

def confirm(client, roles: dict, ownership: dict) -> dict:
    """Ask the token who holds what, so the replay is checked, not trusted."""
    calls, keys = [], []
    index = 1
    for role, entry in roles.items():
        for holder in entry["holders"]:
            calls.append({"id": index, "method": "eth_call", "params": [
                {"to": DIEM, "data": SEL_HAS_ROLE + role[2:] + address_word(holder["address"])},
                "latest"]})
            keys.append(("hasRole", role, holder["address"]))
            index += 1
    for role in (MINTER_BURNER_ROLE, DEFAULT_ADMIN_ROLE):
        calls.append({"id": index, "method": "eth_call", "params": [
            {"to": DIEM, "data": SEL_GET_ROLE_ADMIN + role[2:]}, "latest"]})
        keys.append(("roleAdmin", role, None))
        index += 1
    calls.append({"id": index, "method": "eth_call", "params": [{"to": STAKING, "data": SEL_OWNER}, "latest"]})
    keys.append(("owner", None, None))

    results = client.batch(calls)
    out = {"hasRole": [], "roleAdmin": {}, "owner": None, "agree": True}
    for index, (kind, role, address) in enumerate(keys, start=1):
        item = results.get(index) or {}
        result = item.get("result")
        if kind == "hasRole":
            flag = bool(baserpc.hex_int(result))
            out["hasRole"].append({"role": role, "address": address, "held": flag})
            if not flag:
                out["agree"] = False
        elif kind == "roleAdmin":
            out["roleAdmin"][role] = result if isinstance(result, str) else None
        elif kind == "owner":
            out["owner"] = address_from(result) if isinstance(result, str) and len(result) == 66 else None
    if ownership.get("current") and out["owner"] and out["owner"] != ownership["current"].lower():
        out["agree"] = False
        out["ownerMismatch"] = {"history": ownership["current"], "chain": out["owner"]}
    return out


def implementation(client) -> dict:
    """Which logic the proxy points at, from the ERC-1967 slot itself."""
    item = single(client, {"method": "eth_getStorageAt", "params": [STAKING, EIP1967_IMPL, "latest"]})
    value = item.get("result")
    if not isinstance(value, str) or len(value) != 66:
        return {"error": "the slot did not read back as a word" + complaint(item)}
    address = "0x" + value[-40:].lower()
    return {"slot": EIP1967_IMPL, "logic": address,
            "matchesVerified": address == VERIFIED_LOGIC.lower(),
            "expected": VERIFIED_LOGIC}


def verdict(minters: set, admins: set, complete: bool, agree: bool) -> str:
    if not complete or not agree:
        return "unresolved: the history is partial or the chain disagreed with it"
    if not minters:
        return "no minter: nothing in the history holds the role, so the curve path would revert"
    extra = sorted(minters - {STAKING.lower()})
    if extra:
        return f"open: {len(extra)} address(es) outside the curve can mint DIEM"
    return "closed: only the staking contract mints, so the table is the only path"


# --------------------------------------------------------------------- build

def build(args, client) -> dict:
    latest = args.to if args.to else height(client)
    out = {"contracts": {"Diem": DIEM, "Staking": STAKING}, "block": latest}

    start = args.start
    deployments = {}
    guessed = False
    if start is None:
        for name, address, _heads in TARGETS:
            deployments[name] = first_block(client, address, latest)
        out["deployed"] = deployments
        found = [block for block in deployments.values() if block]
        start = min(found) if found else 0
        guessed = not found
    else:
        out["deployed"] = {"scannedFrom": start}

    events, scans, calls = [], {}, 0
    for name, address, heads in TARGETS:
        result = scan_logs(client, address, heads, start, latest,
                           window=args.window, max_calls=args.max_calls)
        calls += result["calls"]
        scans[name] = {key: result[key] for key in
                       ("calls", "window", "widest", "pages", "complete", "narrowing", "problems")}
        for log in result["logs"]:
            event = decode(log)
            if event:
                event["contract"] = name
                events.append(event)

    complete = all(entry["complete"] for entry in scans.values())
    roles, ownership, upgrades, admins = replay(events)
    checked = confirm(client, roles, ownership)
    logic = implementation(client)

    minters = {holder["address"].lower() for holder in
               roles.get(MINTER_BURNER_ROLE, {}).get("holders", [])}
    admin_holders = {holder["address"].lower() for holder in
                     roles.get(DEFAULT_ADMIN_ROLE, {}).get("holders", [])}

    transport = getattr(client, "calls", None) or calls
    out["scan"] = {"range": [start, latest], "logCalls": calls, "calls": transport,
                   "credits": transport * CREDITS_PER_CALL,
                   "source": getattr(client, "label", None), "contracts": scans}
    out["roles"] = {name: roles.get(role, {"holders": [], "grants": 0, "revokes": 0})
                    for name, role in (("MINTER_BURNER_ROLE", MINTER_BURNER_ROLE),
                                       ("DEFAULT_ADMIN_ROLE", DEFAULT_ADMIN_ROLE))}
    out["roleAdmin"] = admins
    out["ownership"] = ownership
    out["upgrades"] = upgrades
    out["implementation"] = logic
    out["confirm"] = checked
    out["verdict"] = verdict(minters, admin_holders, complete, checked["agree"])

    notes = []
    if not complete:
        notes.append("the scan did not cover the whole history, so the holder sets are lower bounds")
    if guessed:
        notes.append("the node would not say when the contracts were deployed, so the scan "
                     "started at genesis and may be partial; pass --from to pin it")
    if admin_holders:
        notes.append("an admin can grant itself MINTER_BURNER_ROLE, so the admin set is also "
                     "a mint authority")
    if logic.get("matchesVerified") is False:
        notes.append("the proxy does not point at the verified logic, so the ABI in this "
                     "bundle may not be what runs")
    if upgrades:
        notes.append(f"the proxy has been upgraded {len(upgrades)} time(s), so earlier code "
                     f"is in the log too")
    admin_of_role = admins.get(MINTER_BURNER_ROLE, {}).get("new")
    if admin_of_role and admin_of_role.lower() != DEFAULT_ADMIN_ROLE.lower():
        notes.append("the role admin of MINTER_BURNER_ROLE is not DEFAULT_ADMIN_ROLE, so "
                     "some other role grants it")
    out["notes"] = notes
    return out


def check_one(args, client) -> dict:
    """A single address against both roles and the owner read, four calls."""
    address = args.check
    if not (isinstance(address, str) and len(address) == 42 and address.startswith("0x")):
        raise SystemExit("--check needs a 0x address")
    calls = []
    for index, role in enumerate((MINTER_BURNER_ROLE, DEFAULT_ADMIN_ROLE), start=1):
        calls.append({"id": index, "method": "eth_call", "params": [
            {"to": DIEM, "data": SEL_HAS_ROLE + role[2:] + address_word(address)}, "latest"]})
    calls.append({"id": 3, "method": "eth_call", "params": [{"to": STAKING, "data": SEL_OWNER}, "latest"]})
    results = client.batch(calls)
    owner = results.get(3, {}).get("result")
    return {
        "address": address,
        "MINTER_BURNER_ROLE": bool(baserpc.hex_int(results.get(1, {}).get("result"))),
        "DEFAULT_ADMIN_ROLE": bool(baserpc.hex_int(results.get(2, {}).get("result"))),
        "owner": address_from(owner) if isinstance(owner, str) and len(owner) == 66 else None,
        "calls": 3,
    }


# ----------------------------------------------------------------- self test

def self_test() -> int:
    failures = []

    def check(name, got, want):
        if got != want:
            failures.append(f"{name}: got {got!r}, want {want!r}")

    check("RoleGranted topic", ROLE_GRANTED,
          "0x2f8788117e7eff1d82e926ec794901d17c78024a50270940304540a733656f0d")
    check("RoleRevoked topic", ROLE_REVOKED,
          "0xf6391f5c32d9c69d2a47ea670b442974b53935d1edc7fd64eb21e047a839171b")
    check("MINTER_BURNER_ROLE", MINTER_BURNER_ROLE,
          "0xcfd53186d792f1ec9d0679afc2dc3ffc86fc31fe1e0f342b838eb6c3eade62b3")
    check("hasRole selector", SEL_HAS_ROLE, "0x91d14854")
    check("owner selector", SEL_OWNER, "0x8da5cb5b")

    safe = "0x" + "11" * 20
    rogue = "0x" + "22" * 20
    eoa = "0x" + "33" * 20
    zero = "0x" + "00" * 20

    def log(head, role_topics, block, index, contract=DIEM):
        return {"address": contract, "topics": [head] + role_topics, "data": "0x",
                "blockNumber": hex(block), "logIndex": hex(index),
                "transactionHash": "0x" + format(block * 1000 + index, "064x")}

    def grant(role, account, sender=safe, block=120, index=0, contract=DIEM):
        return log(ROLE_GRANTED, [role, "0x" + address_word(account), "0x" + address_word(sender)],
                   block, index, contract)

    def revoke(role, account, sender=safe, block=700, index=0, contract=DIEM):
        return log(ROLE_REVOKED, [role, "0x" + address_word(account), "0x" + address_word(sender)],
                   block, index, contract)

    class FakeChain:
        def __init__(self, logs, limit=500, head=1000, code_from=100, held=(), owner=None,
                     logic=VERIFIED_LOGIC, calls=0):
            self.logs = list(logs)
            self.limit = limit
            self.height = head
            self.code_from = code_from
            self.held = {(role.lower(), address.lower()) for role, address in held}
            self.owner = owner
            self.logic = logic
            self.calls = calls
            self.label = "fake"

        def batch(self, calls):
            self.calls += len(calls)
            out = {}
            for call in calls:
                cid, method = call.get("id"), call.get("method")
                params = call.get("params") or []
                if method == "eth_blockNumber":
                    out[cid] = {"result": hex(self.height)}
                elif method == "eth_getCode":
                    block = int(str(params[1]), 16)
                    out[cid] = {"result": "0x6080" if block >= self.code_from else "0x"}
                elif method == "eth_getLogs":
                    spec = params[0]
                    low, high = int(spec["fromBlock"], 16), int(spec["toBlock"], 16)
                    if high - low + 1 > self.limit:
                        out[cid] = {"error": {"code": -32005, "message": "block range too large"}}
                        continue
                    heads = spec.get("topics") or []
                    allowed = set(heads[0]) if heads and isinstance(heads[0], list) else set(heads[:1])
                    out[cid] = {"result": [
                        entry for entry in self.logs
                        if entry["address"] == spec["address"]
                        and entry["topics"][0] in allowed
                        and low <= int(entry["blockNumber"], 16) <= high]}
                elif method == "eth_getStorageAt":
                    out[cid] = {"result": "0x" + "00" * 12 + self.logic[2:].lower()}
                elif method == "eth_call":
                    data = params[0]["data"]
                    head_sig = data[:10]
                    if head_sig == SEL_HAS_ROLE:
                        role = "0x" + data[10:74]
                        account = "0x" + data[74 + 24:74 + 64]
                        out[cid] = {"result": bool_word((role.lower(), account.lower()) in self.held)}
                    elif head_sig == SEL_GET_ROLE_ADMIN:
                        out[cid] = {"result": DEFAULT_ADMIN_ROLE}
                    elif head_sig == SEL_OWNER:
                        out[cid] = {"result": "0x" + address_word(self.owner or zero)}
                    else:
                        out[cid] = {"error": {"message": "unknown selector"}}
                else:
                    out[cid] = {"error": {"message": "unknown method"}}
            return out

    base_logs = [
        grant(MINTER_BURNER_ROLE, STAKING, block=120, index=0),
        grant(DEFAULT_ADMIN_ROLE, safe, block=120, index=1),
        grant(MINTER_BURNER_ROLE, rogue, block=600, index=0),
        revoke(MINTER_BURNER_ROLE, rogue, block=700, index=0),
        log(OWNERSHIP, ["0x" + address_word(zero), "0x" + address_word(safe)], 110, 0, STAKING),
        log(OWNERSHIP, ["0x" + address_word(safe), "0x" + address_word(eoa)], 800, 0, STAKING),
        log(UPGRADED, ["0x" + address_word(VERIFIED_LOGIC)], 300, 0, STAKING),
    ]

    def scan_all(chain, start=100, end=1000, window=DEFAULT_WINDOW, max_calls=DEFAULT_MAX_CALLS):
        """Both targets, the way build() reads them, decoded and merged."""
        events, scans = [], {}
        for name, address, heads in TARGETS:
            result = scan_logs(chain, address, heads, start, end, window=window, max_calls=max_calls)
            scans[name] = result
            for entry in result["logs"]:
                event = decode(entry)
                if event:
                    event["contract"] = name
                    events.append(event)
        return events, scans

    # 1. a full history, with a grant that was taken back
    chain = FakeChain(base_logs, held=[(MINTER_BURNER_ROLE, STAKING), (DEFAULT_ADMIN_ROLE, safe)],
                      owner=eoa)
    check("deployment block", first_block(chain, DIEM, 1000), 100)
    events, scans = scan_all(chain)
    check("scan complete", all(entry["complete"] for entry in scans.values()), True)
    check("scan pages", scans["Diem"]["pages"] > 0, True)
    check("scan found every role event", scans["Diem"]["logs"].__len__(), 4)
    check("scan found the proxy events", scans["Staking"]["logs"].__len__(), 3)

    roles, ownership, upgrades, admins = replay(events)
    check("minters after the revoke", [holder["address"] for holder in
                                       roles[MINTER_BURNER_ROLE]["holders"]], [STAKING.lower()])
    check("grants counted", roles[MINTER_BURNER_ROLE]["grants"], 2)
    check("revokes counted", roles[MINTER_BURNER_ROLE]["revokes"], 1)
    check("owner is the second transfer", ownership["current"], eoa)
    check("upgrade logged", upgrades[0]["implementation"].lower(), VERIFIED_LOGIC.lower())
    check("admin role untouched", admins, {})

    confirmed = confirm(chain, roles, ownership)
    check("history and chain agree", confirmed["agree"], True)
    check("owner confirmed", confirmed["owner"], eoa)
    minters = {holder["address"].lower() for holder in roles[MINTER_BURNER_ROLE]["holders"]}
    admins_held = {holder["address"].lower() for holder in roles[DEFAULT_ADMIN_ROLE]["holders"]}
    check("verdict closed", verdict(minters, admins_held, True, True),
          "closed: only the staking contract mints, so the table is the only path")
    check("logic slot", implementation(chain)["matchesVerified"], True)

    # 2. the same history without the revoke: the role stays open
    open_logs = [entry for entry in base_logs if entry["topics"][0] != ROLE_REVOKED]
    chain = FakeChain(open_logs, held=[(MINTER_BURNER_ROLE, STAKING), (MINTER_BURNER_ROLE, rogue),
                                       (DEFAULT_ADMIN_ROLE, safe)], owner=eoa)
    events, scans = scan_all(chain)
    roles, ownership, upgrades, admins = replay(events)
    minters = {holder["address"].lower() for holder in roles[MINTER_BURNER_ROLE]["holders"]}
    check("verdict open", verdict(minters, admins_held, True, True),
          "open: 1 address(es) outside the curve can mint DIEM")
    check("rogue is the extra", rogue.lower() in minters, True)

    # 3. a node that refuses every range the tool can ask for
    chain = FakeChain(base_logs, limit=100, held=[], owner=eoa)
    scanned = scan_logs(chain, DIEM, TARGETS[0][2], 100, 1000)
    check("narrow node incomplete", scanned["complete"], False)
    check("narrow node explained", bool(scanned["problems"]), True)
    check("unresolved verdict", verdict(set(), set(), False, True).startswith("unresolved"), True)

    # 4. a call budget that cannot finish
    chain = FakeChain(base_logs, limit=10, held=[], owner=eoa)
    scanned = scan_logs(chain, DIEM, TARGETS[0][2], 0, 1000, window=250, max_calls=2)
    check("budget stops the scan", scanned["complete"], False)
    check("budget respected", scanned["calls"] <= 2, True)

    # 5. a page that comes back full is re-asked smaller, not accepted as whole
    crowded = []
    for number in range(LOG_CAP + 500):
        crowded.append(grant(MINTER_BURNER_ROLE, "0x" + format(number + 1, "040x"),
                             block=100 + number // 4, index=number % 4))
    chain = FakeChain(crowded, limit=100_000, held=[], owner=eoa)
    scanned = scan_logs(chain, DIEM, TARGETS[0][2], 100, 1000, window=LOG_CAP * 4)
    check("full page handled", scanned["complete"], True)
    check("no log lost to truncation", len(scanned["logs"]), LOG_CAP + 500)
    check("halving was reported",
          any("re-asking smaller" in entry for entry in scanned["narrowing"]), True)

    # 6. one address, three calls
    chain = FakeChain([], held=[(MINTER_BURNER_ROLE, rogue)], owner=eoa)
    checked = check_one(argparse.Namespace(check=rogue), chain)
    check("check minter", checked["MINTER_BURNER_ROLE"], True)
    check("check admin", checked["DEFAULT_ADMIN_ROLE"], False)
    check("check owner", checked["owner"], eoa)
    check("check cost", checked["calls"], 3)

    # 7. the token disagreeing with its own log is not a pass
    chain = FakeChain(base_logs, held=[(MINTER_BURNER_ROLE, STAKING)], owner=eoa)
    roles, ownership, upgrades, admins = replay(scan_all(chain)[0])
    roles[DEFAULT_ADMIN_ROLE]["holders"].append({"address": rogue, "sinceBlock": 900})
    confirmed = confirm(chain, roles, ownership)
    check("a missing holder is caught", confirmed["agree"], False)
    check("and voids the verdict", verdict({STAKING.lower()}, admins_held, True, False).startswith("unresolved"), True)

    # 8. no code at the addresses: build() says the start is a guess, not a fact
    chain = FakeChain(base_logs, code_from=10_000, held=[], owner=eoa)
    report = build(argparse.Namespace(start=None, to=1000, window=DEFAULT_WINDOW,
                                      max_calls=DEFAULT_MAX_CALLS), chain)
    check("no deployment block found", report["deployed"]["Diem"], None)
    check("the guess is stated", any("genesis" in note for note in report["notes"]), True)
    check("and voids the verdict", report["verdict"].startswith("unresolved"), True)
    check("every call is counted", report["scan"]["calls"], chain.calls)

    for failure in failures:
        print("FAIL", failure)
    print("self-test:", "the gate has a name" if not failures else f"{len(failures)} failure(s)")
    return 1 if failures else 0


# ---------------------------------------------------------------------- main

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Who can mint DIEM, from the log")
    parser.add_argument("--scan", action="store_true", help="replay role and ownership history")
    parser.add_argument("--check", default=None, help="one address against both roles")
    parser.add_argument("--impl", action="store_true", help="the logic the proxy points at")
    parser.add_argument("--from", dest="start", type=int, default=None,
                        help="first block to scan, default the deployment block")
    parser.add_argument("--to", type=int, default=None, help="last block, default the head")
    parser.add_argument("--window", type=int, default=DEFAULT_WINDOW,
                        help="starting block range per eth_getLogs, it adapts")
    parser.add_argument("--max-calls", dest="max_calls", type=int, default=DEFAULT_MAX_CALLS,
                        help="stop the scan after this many calls and say it is partial")
    parser.add_argument("--key", default=None, help="Venice admin key, for the RPC proxy")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    client = Rpc(args.key)
    if args.check:
        print(json.dumps(check_one(args, client), indent=2))
        return 0
    if args.impl:
        print(json.dumps(implementation(client), indent=2))
        return 0
    print(json.dumps(build(args, client), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
