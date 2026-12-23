#!/usr/bin/env python3
"""surface.py - every callable on the Venice staking stack, with its gate.

The map so far answered what the eight funding actions do. This tool answers the
question behind them: for each function on the three deployed contracts, who is
allowed to call it, and what does calling it move?

Three gates exist on this stack, and none of them has a timelock:

    anyone        public, as long as the arguments and balances allow
    owner         onlyOwner on the UUPS proxy, the 4-of-6 Safe
    role          AccessControl: DEFAULT_ADMIN_ROLE grants MINTER_BURNER_ROLE,
                  which mints DIEM with no curve and no supply ceiling

    python3 tools/surface.py --list
    python3 tools/surface.py --levers
    python3 tools/surface.py --grep cooldown
    python3 tools/surface.py --reads
    python3 tools/surface.py --read --address 0x... --key KEY
    python3 tools/surface.py --econ --price 29.79 --locked 33600 --days 365
    python3 tools/surface.py --self-test

Selectors are derived from the signature at run time with the same keccak the
rest of tools/ uses, so nothing here is transcribed. Every row comes from the
verified source of StakingV2 (which inherits Staking), Diem, or the OpenZeppelin
base those two build on.
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal, getcontext
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

getcontext().prec = 60
ONE = 10 ** 18
YEAR = 365 * 24 * 60 * 60

VVV_TOKEN = "0xacfE6019Ed1A7Dc6f7B508C02d1b04ec88cC21bf"
STAKING_TOKEN = "0x321b7ff75154472B18EDb199033fF4D116F340Ff"
DIEM_TOKEN = "0xF4d97F2da56e8c3098f3a8D538DB630A2606a024"

# --------------------------------------------------------------- keccak 256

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


# ------------------------------------------------------------------ the map

ANY, OWNER, ROLE, INIT = "anyone", "owner", "role", "initializer"

# contract, signature, gate, holder of the gate, what calling it moves
INVENTORY = [
    # ---- StakingV2 reads
    ("StakingV2", "balanceOf(address)", ANY, "", "sVVV balance, locked part included"),
    ("StakingV2", "balanceOfUnlocked(address)", ANY, "", "sVVV free to stake into DIEM or unstake"),
    ("StakingV2", "totalSupply()", ANY, "", "all sVVV, the reward denominator"),
    ("StakingV2", "stakes(address)", ANY, "", "rewardDebt, cooldownEnd, cooldownAmount for VVV exits"),
    ("StakingV2", "lockedStakes(address)", ANY, "", "sVVV locked against DIEM, and the DIEM issued"),
    ("StakingV2", "totalLockedStakedVVV()", ANY, "", "protocol collateral, also the locked reward weight"),
    ("StakingV2", "getDiemAmountOut(uint256)", ANY, "", "the mint quote, reverts past the last bucket"),
    ("StakingV2", "diemSupply(uint256)", ANY, "", "bucket top in DIEM, 256 of them"),
    ("StakingV2", "diemMintRates(uint256)", ANY, "", "sVVV per DIEM inside that bucket"),
    ("StakingV2", "diem()", ANY, "", "the DIEM token address"),
    ("StakingV2", "venice()", ANY, "", "the VVV token address, also the emission source"),
    ("StakingV2", "oracle()", ANY, "", "the V1 utilization oracle, unused by the V2 percentage"),
    ("StakingV2", "treasury()", ANY, "", "where the Venice cut of emissions is minted"),
    ("StakingV2", "owner()", ANY, "", "the 4-of-6 Safe behind every owner function"),
    ("StakingV2", "pendingRewards(address)", ANY, "", "VVV accrued and unclaimed, unlocked plus locked"),
    ("StakingV2", "accRewardPerShare()", ANY, "", "VVV per sVVV, scaled by 1e36, unlocked bucket"),
    ("StakingV2", "accRewardPerShareLocked()", ANY, "", "the same for locked collateral"),
    ("StakingV2", "lastRewardTimestamp()", ANY, "", "the last time the global accumulator moved"),
    ("StakingV2", "emissionRatePerSecond()", ANY, "", "VVV minted per second, the inflation rate"),
    ("StakingV2", "cooldownDuration()", ANY, "", "the VVV exit clock, seven days at deployment"),
    ("StakingV2", "veniceEmissionsPercentage()", ANY, "", "the Venice cut taken before stakers"),
    ("StakingV2", "veniceEmissionsPercentageWhenLocked()", ANY, "", "the extra cut on locked collateral"),
    ("StakingV2", "getVenicePercentage()", ANY, "", "what the cut actually resolves to now"),
    ("StakingV2", "ACC_REWARD_SCALE()", ANY, "", "1e36, the accumulator's fixed point"),
    ("StakingV2", "proxiableUUID()", ANY, "", "ERC1967 slot, proves the proxy points where it claims"),
    # ---- StakingV2 writes anyone can reach
    ("StakingV2", "stake(address,uint256)", ANY, "", "VVV in, sVVV out, 1:1, claims first"),
    ("StakingV2", "mintDiem(uint256,uint256)", ANY, "", "locks sVVV, mints DIEM against it, claims first"),
    ("StakingV2", "burnDiem(uint256)", ANY, "", "burns DIEM, unlocks sVVV at the caller's average rate"),
    ("StakingV2", "initiateUnstake(uint256)", ANY, "", "starts the VVV clock, one at a time"),
    ("StakingV2", "finalizeUnstake()", ANY, "", "pays the cooled VVV, no argument, no gate"),
    ("StakingV2", "claim()", ANY, "", "pays accrued VVV to the caller"),
    ("StakingV2", "claimAndStake()", ANY, "", "claims then restakes the reward, needs an approval"),
    # ---- StakingV2 owner writes
    ("StakingV2", "setDiemMintCurve(uint256[256],uint256[256])", OWNER, "Safe 4-of-6",
     "replaces all 256 buckets in one call: the price of every future mint"),
    ("StakingV2", "setEmissionRate(uint256)", OWNER, "Safe 4-of-6",
     "VVV per second paid to stakers, settled before the change"),
    ("StakingV2", "setVeniceEmissionsPercentage(uint256)", OWNER, "Safe 4-of-6",
     "the cut taken before stakers, 0 to 1e18, no upper bound but 100 percent"),
    ("StakingV2", "setVeniceEmissionsPercentageWhenLocked(uint256)", OWNER, "Safe 4-of-6",
     "the extra cut on locked collateral, 20 percent at upgrade"),
    ("StakingV2", "setCooldownDuration(uint256)", OWNER, "Safe 4-of-6",
     "the VVV exit clock, applies to new exits only"),
    ("StakingV2", "setTreasury(address)", OWNER, "Safe 4-of-6", "where the cut is minted"),
    ("StakingV2", "upgradeInitialize(address)", OWNER, "Safe 4-of-6",
     "one-shot in the V2 layout, wires the DIEM token"),
    ("StakingV2", "upgradeToAndCall(address,bytes)", OWNER, "Safe 4-of-6",
     "UUPS upgrade, arbitrary code, no timelock"),
    ("StakingV2", "transferOwnership(address)", OWNER, "Safe 4-of-6", "moves every owner function"),
    ("StakingV2", "renounceOwnership()", OWNER, "Safe 4-of-6", "freezes the levers, upgrade included"),
    # ---- initializers
    ("StakingV2", "initialize(address,address,address)", INIT, "already consumed",
     "the V1 wiring, reverts on a live proxy"),
    # ---- DIEM token
    ("DIEM", "balanceOf(address)", ANY, "", "wallet DIEM"),
    ("DIEM", "totalSupply()", ANY, "", "minted DIEM, the bucket input for the quote"),
    ("DIEM", "allowance(address,address)", ANY, "", "needed for transferFrom, not for stake"),
    ("DIEM", "decimals()", ANY, "", "18"),
    ("DIEM", "name()", ANY, "", "Diem"),
    ("DIEM", "symbol()", ANY, "", "DIEM"),
    ("DIEM", "transfer(address,uint256)", ANY, "", "DIEM moves freely, unlike sVVV"),
    ("DIEM", "approve(address,uint256)", ANY, "", "only for third-party pulls"),
    ("DIEM", "transferFrom(address,address,uint256)", ANY, "", "only with an allowance"),
    ("DIEM", "stake(uint256)", ANY, "", "stakes DIEM for the Venice allocation, no approval"),
    ("DIEM", "initiateUnstake(uint256)", ANY, "", "starts or extends the DIEM clock, clock restarts"),
    ("DIEM", "unstake()", ANY, "", "pays the cooled DIEM"),
    ("DIEM", "stakedInfos(address)", ANY, "", "amountStaked, coolDownEnd, coolDownAmount"),
    ("DIEM", "totalStaked()", ANY, "", "protocol staked DIEM, the allocation denominator"),
    ("DIEM", "cooldownDuration()", ANY, "", "the DIEM exit clock, one day at deployment"),
    ("DIEM", "hasRole(bytes32,address)", ANY, "", "who holds a role, worth asking before trusting a lever"),
    ("DIEM", "getRoleAdmin(bytes32)", ANY, "", "the role that can grant it"),
    ("DIEM", "DEFAULT_ADMIN_ROLE()", ANY, "", "the role that administers every other role"),
    ("DIEM", "MINTER_BURNER_ROLE()", ANY, "", "held by StakingV2, and grantable to anyone by the admin"),
    ("DIEM", "mint(address,uint256)", ROLE, "MINTER_BURNER_ROLE", "issues DIEM with no curve and no ceiling"),
    ("DIEM", "burn(address,uint256)", ROLE, "MINTER_BURNER_ROLE", "destroys DIEM from any address"),
    ("DIEM", "grantRole(bytes32,address)", ROLE, "DEFAULT_ADMIN_ROLE",
     "hands out the minter role: the strongest lever on the stack"),
    ("DIEM", "revokeRole(bytes32,address)", ROLE, "DEFAULT_ADMIN_ROLE", "takes it back, and can take StakingV2's"),
    ("DIEM", "renounceRole(bytes32,address)", ROLE, "the holder", "gives up a role"),
    ("DIEM", "setCooldownDuration(uint256)", ROLE, "DEFAULT_ADMIN_ROLE",
     "the DIEM exit clock, applies to new exits only"),
    # ---- VVV token
    ("VVV", "mint(address,uint256)", ROLE, "StakingV2 holds the minter role",
     "the emission path: every reward and the Venice cut are new VVV"),
    ("VVV", "balanceOf(address)", ANY, "", "wallet VVV"),
    ("VVV", "allowance(address,address)", ANY, "", "the approve leg of a stake"),
    ("VVV", "approve(address,uint256)", ANY, "", "the only approval any route needs"),
    ("VVV", "transfer(address,uint256)", ANY, "", "VVV moves freely"),
    ("VVV", "decimals()", ANY, "", "18"),
]

# The 22 selectors the map already carried, as a regression on the hash.
KNOWN = {
    "decimals()": "0x313ce567",
    "balanceOf(address)": "0x70a08231",
    "allowance(address,address)": "0xdd62ed3e",
    "approve(address,uint256)": "0x095ea7b3",
    "balanceOfUnlocked(address)": "0xceddd07d",
    "stakes(address)": "0x16934fc4",
    "lockedStakes(address)": "0x92417dc7",
    "totalLockedStakedVVV()": "0x25bef746",
    "getDiemAmountOut(uint256)": "0x87716cbf",
    "stake(address,uint256)": "0xadc9772e",
    "mintDiem(uint256,uint256)": "0x2006efcb",
    "burnDiem(uint256)": "0x4d44f110",
    "initiateUnstake(uint256)": "0xae5ac921",
    "finalizeUnstake()": "0x0ea94341",
    "stake(uint256)": "0xa694fc3a",
    "unstake()": "0x2def6620",
    "stakedInfos(address)": "0x9503b15c",
    "diemSupply(uint256)": "0xb4f70f72",
    "diemMintRates(uint256)": "0xe3a68402",
    "setDiemMintCurve(uint256[256],uint256[256])": "0x0caf48d3",
    "pendingRewards(address)": "0x31d7a262",
    "claimAndStake()": "0xcb1a4fc0",
}


def rows() -> list:
    out = []
    for contract, signature, gate, holder, effect in INVENTORY:
        out.append({"contract": contract, "signature": signature, "selector": selector(signature),
                    "gate": gate, "holder": holder, "effect": effect})
    return out


def levers() -> list:
    """Writes that sit behind a gate, which is the power map."""
    return [row for row in rows() if row["gate"] in (OWNER, ROLE, INIT)]


def describe(pattern: str | None = None) -> dict:
    selected = rows()
    if pattern:
        needle = pattern.lower()
        selected = [row for row in selected
                    if needle in row["signature"].lower() or needle in row["effect"].lower()
                    or needle in row["contract"].lower()]
    header = (f"{len(rows())} functions across three contracts: "
              f"{sum(1 for r in selected if r['gate'] == ANY)} open, "
              f"{sum(1 for r in selected if r['gate'] == OWNER)} owner, "
              f"{sum(1 for r in selected if r['gate'] == ROLE)} role, "
              f"{sum(1 for r in selected if r['gate'] == INIT)} initializer")
    return {"summary": header, "matches": len(selected), "functions": selected}


def roles() -> dict:
    """Role identifiers, the one place the hash is the value rather than a selector."""
    return {
        "MINTER_BURNER_ROLE": "0x" + keccak256(b"MINTER_BURNER_ROLE").hex(),
        "DEFAULT_ADMIN_ROLE": "0x" + "00" * 32,
        "note": ("DEFAULT_ADMIN_ROLE is the zero word in OpenZeppelin, not a hash of its name, "
                 "so hashing the name here would be wrong in a way that looks right"),
    }


# ------------------------------------------------------------ the read set

READS = [
    ("owner", STAKING_TOKEN, "owner()", [], "address"),
    ("diem", STAKING_TOKEN, "diem()", [], "address"),
    ("treasury", STAKING_TOKEN, "treasury()", [], "address"),
    ("emissionRatePerSecond", STAKING_TOKEN, "emissionRatePerSecond()", [], "uint"),
    ("cooldownDuration", STAKING_TOKEN, "cooldownDuration()", [], "uint"),
    ("diemCooldownDuration", DIEM_TOKEN, "cooldownDuration()", [], "uint"),
    ("veniceShare", STAKING_TOKEN, "veniceEmissionsPercentage()", [], "uint"),
    ("veniceShareLocked", STAKING_TOKEN, "veniceEmissionsPercentageWhenLocked()", [], "uint"),
    ("accRewardPerShare", STAKING_TOKEN, "accRewardPerShare()", [], "uint"),
    ("accRewardPerShareLocked", STAKING_TOKEN, "accRewardPerShareLocked()", [], "uint"),
    ("lastRewardTimestamp", STAKING_TOKEN, "lastRewardTimestamp()", [], "uint"),
    ("totalSupplySvvv", STAKING_TOKEN, "totalSupply()", [], "uint"),
    ("totalLockedStakedVVV", STAKING_TOKEN, "totalLockedStakedVVV()", [], "uint"),
    ("diemTotalSupply", DIEM_TOKEN, "totalSupply()", [], "uint"),
    ("diemTotalStaked", DIEM_TOKEN, "totalStaked()", [], "uint"),
    ("minterRole", DIEM_TOKEN, "MINTER_BURNER_ROLE()", [], "bytes32"),
]


def word(value: int) -> str:
    return f"{value:064x}"


def address_word(address: str) -> str:
    return address.lower().replace("0x", "").rjust(64, "0")


def personal_reads(address: str) -> list:
    return [
        ("stakes", STAKING_TOKEN, "stakes(address)", [address_word(address)], "words3"),
        ("lockedStakes", STAKING_TOKEN, "lockedStakes(address)", [address_word(address)], "words2"),
        ("stakedInfos", DIEM_TOKEN, "stakedInfos(address)", [address_word(address)], "words3"),
        ("pendingRewards", STAKING_TOKEN, "pendingRewards(address)", [address_word(address)], "uint"),
        ("unlockedSvvv", STAKING_TOKEN, "balanceOfUnlocked(address)", [address_word(address)], "uint"),
        ("diemBalance", DIEM_TOKEN, "balanceOf(address)", [address_word(address)], "uint"),
        ("vvvBalance", VVV_TOKEN, "balanceOf(address)", [address_word(address)], "uint"),
    ]


def build_batch(address: str | None = None) -> list:
    entries = list(READS) + (personal_reads(address) if address else [])
    calls = []
    for index, (label, target, signature, args, _kind) in enumerate(entries, start=1):
        calls.append({"jsonrpc": "2.0", "id": index, "method": "eth_call",
                      "params": [{"to": target, "data": selector(signature) + "".join(args)},
                                 "latest"]})
    return calls


# --------------------------------------------------------------- the money

def econ(rate_wei: int = 14_000_000 * ONE // YEAR, svvv_supply_wei: int = 113_400_000 * ONE,
         locked_wei: int = 0, venice_share: int = 0, locked_share: int = 2 * 10 ** 17,
         price: str | None = None, locked_vvv: str = "0", days: int = 365,
         vvv_supply_wei: int = 113_400_000 * ONE) -> dict:
    """What the emission rate is worth, split the way the contract splits it.

    Mirrors _updateGlobalReward: the Venice cut comes off the top, the rest is
    divided between unlocked and locked collateral by their share of sVVV supply,
    and the locked bucket pays another cut before it reaches the staker.

    Two rates fall out of that arithmetic and only one variable matters:

        unlocked APR = rate * year / sVVV supply
        locked APR   = (1 - locked cut) * rate * year / sVVV supply

    Neither depends on how much is locked, because a bigger locked bucket both
    earns more and is divided by more. Only the sVVV supply sets the rate.
    """
    seconds = Decimal(days) * 86400
    minted = Decimal(rate_wei) / ONE * seconds
    to_venice = minted * Decimal(venice_share) / ONE
    stakers = minted - to_venice
    share_locked = (Decimal(locked_wei) / Decimal(svvv_supply_wei)) if svvv_supply_wei else Decimal(0)
    locked_gross = stakers * share_locked
    unlocked_pool = stakers - locked_gross
    locked_cut = locked_gross * Decimal(locked_share) / ONE
    locked_net = locked_gross - locked_cut
    annual = Decimal(rate_wei) * YEAR / ONE
    out = {
        "days": days,
        "emissionRatePerSecond": f"{Decimal(rate_wei) / ONE:.6f} VVV",
        "annualised": f"{annual:.0f} VVV",
        "minted": f"{minted:.4f} VVV",
        "toVenice": f"{to_venice:.4f} VVV",
        "toStakers": f"{stakers:.4f} VVV",
        "lockedShareOfSupply": f"{share_locked * 100:.2f} percent",
        "toLockedGross": f"{locked_gross:.4f} VVV",
        "lockedCut": f"{locked_cut:.4f} VVV",
        "toLockedNet": f"{locked_net:.4f} VVV",
        "toUnlocked": f"{unlocked_pool:.4f} VVV",
    }
    if svvv_supply_wei:
        unlocked_apr = (annual * (1 - Decimal(venice_share) / ONE)
                        / (Decimal(svvv_supply_wei) / ONE))
        out["unlockedApr"] = f"{unlocked_apr * 100:.2f} percent, after the Venice cut"
        out["lockedApr"] = (f"{unlocked_apr * (1 - Decimal(locked_share) / ONE) * 100:.2f} percent, "
                            "the locked bucket after its extra cut")
    if vvv_supply_wei:
        out["inflationOnVvvSupply"] = f"{annual / (Decimal(vvv_supply_wei) / ONE) * 100:.2f} percent"
    collateral = Decimal(locked_vvv) if locked_vvv else Decimal(0)
    if collateral > 0:
        per_vvv = (locked_net / (Decimal(locked_wei) / ONE) * collateral) if locked_wei else Decimal(0)
        out["collateral"] = f"{collateral:.4f} VVV"
        out["collateralEarned"] = f"{per_vvv:.4f} VVV over {days} days"
        if price:
            out["collateralEarnedUsd"] = f"${per_vvv * Decimal(price):.2f}"
    return out


# ------------------------------------------------------------------ reading

def read(address: str, key: str | None) -> dict:
    import baserpc
    entries = list(READS) + personal_reads(address)
    calls = build_batch(address)
    results, source = baserpc.batch(calls, key)
    by_id = {}
    for item in results if isinstance(results, list) else []:
        if isinstance(item, dict) and "id" in item:
            by_id[item["id"]] = item
    out = {"source": source, "address": address, "values": {}}
    for index, (label, target, signature, _args, kind) in enumerate(entries, start=1):
        item = by_id.get(index) or {}
        raw = item.get("result") or "0x"
        if not raw.startswith("0x") or len(raw) < 66:
            out["values"][label] = {"error": item.get("error", {}).get("message", "no result")} \
                if isinstance(item.get("error"), dict) else {"error": "no result"}
            continue
        body = raw[2:]
        words = [body[i:i + 64] for i in range(0, len(body), 64)]
        want = {"words2": 2, "words3": 3}.get(kind)
        if want and len(words) != want:
            out["values"][label] = {"error": f"expected {want} words, got {len(words)}"}
            continue
        if kind == "address":
            out["values"][label] = "0x" + words[0][24:]
        elif kind == "bytes32":
            out["values"][label] = "0x" + words[0]
        elif kind in ("words2", "words3"):
            out["values"][label] = [int(w, 16) for w in words]
        else:
            out["values"][label] = int(words[0], 16)
    values = out["values"]
    if isinstance(values.get("stakes"), list):
        out["vvvCooldown"] = cooldown_note(values["stakes"][1], values["stakes"][2])
    if isinstance(values.get("stakedInfos"), list):
        out["diemCooldown"] = cooldown_note(values["stakedInfos"][1], values["stakedInfos"][2])
    if isinstance(values.get("pendingRewards"), int):
        out["pendingRewardsVvv"] = f"{Decimal(values['pendingRewards']) / ONE:.6f}"
    if isinstance(values.get("diemTotalStaked"), int) and isinstance(values.get("diemTotalSupply"), int):
        supply = values["diemTotalSupply"]
        if supply:
            out["stakedShareOfDiem"] = f"{values['diemTotalStaked'] / supply * 100:.2f} percent"
    return out


def cooldown_note(end: int, amount: int) -> dict:
    if not amount:
        return {"amount": 0, "state": "nothing cooling"}
    from datetime import datetime, timezone
    when = datetime.fromtimestamp(end, timezone.utc).isoformat()
    return {"amount": str(amount), "endsAt": when, "state": "cooling, finalize after endsAt"}


# ---------------------------------------------------------------- self test

def self_test() -> int:
    failures = []

    def check(name, got, want):
        if got != want:
            failures.append(f"{name}: got {got!r}, want {want!r}")

    for signature, known in KNOWN.items():
        check(f"selector {signature}", selector(signature), known)

    table = rows()
    selectors = [row["selector"] for row in table]
    by_selector = {}
    for row in table:
        by_selector.setdefault(row["selector"], set()).add(row["signature"])
    check("a selector never stands for two signatures",
          sorted(k for k, v in by_selector.items() if len(v) > 1), [])
    check("one signature keeps one selector across contracts",
          {row["selector"] for row in table if row["signature"] == "balanceOf(address)"},
          {KNOWN["balanceOf(address)"]})
    check("every gate is one of four", sorted({row["gate"] for row in table}),
          sorted({ANY, OWNER, ROLE, INIT}))
    check("every owner function names the Safe",
          [row["signature"] for row in table if row["gate"] == OWNER and "Safe" not in row["holder"]], [])
    check("every role function names its role",
          [row["signature"] for row in table if row["gate"] == ROLE and not row["holder"]], [])

    power = levers()
    check("the levers exclude anything public",
          [row["signature"] for row in power if row["gate"] == ANY], [])
    check("the curve, the rate, both cuts, the clock and the upgrade are all levers",
          sorted({row["signature"] for row in power} & {
              "setDiemMintCurve(uint256[256],uint256[256])", "setEmissionRate(uint256)",
              "setVeniceEmissionsPercentage(uint256)", "setVeniceEmissionsPercentageWhenLocked(uint256)",
              "setCooldownDuration(uint256)", "upgradeToAndCall(address,bytes)"}),
          sorted({"setDiemMintCurve(uint256[256],uint256[256])", "setEmissionRate(uint256)",
                  "setVeniceEmissionsPercentage(uint256)", "setVeniceEmissionsPercentageWhenLocked(uint256)",
                  "setCooldownDuration(uint256)", "upgradeToAndCall(address,bytes)"}))
    check("DIEM can be minted without the curve, by role only",
          [row["gate"] for row in table if row["contract"] == "DIEM" and row["signature"] == "mint(address,uint256)"],
          [ROLE])

    rate = 14_000_000 * ONE // YEAR
    one = econ(rate_wei=rate, svvv_supply_wei=100_000 * ONE, locked_wei=0, venice_share=0,
               locked_share=0, days=1)
    check("with nothing locked and no cut, stakers get the whole emission",
          one["toStakers"], one["minted"])
    split = econ(rate_wei=rate, svvv_supply_wei=100_000 * ONE, locked_wei=40_000 * ONE,
                 venice_share=0, locked_share=2 * 10 ** 17, days=1)
    check("the locked share of supply routes the locked portion",
          split["lockedShareOfSupply"], "40.00 percent")
    check("the locked bucket takes the extra cut",
          split["lockedCut"] != "0.0000 VVV", True)
    check("nothing is invented or lost between the buckets",
          Decimal(split["toLockedNet"].split()[0]) + Decimal(split["lockedCut"].split()[0])
          + Decimal(split["toUnlocked"].split()[0]),
          Decimal(split["toStakers"].split()[0]))
    with_cut = econ(rate_wei=rate, svvv_supply_wei=100_000 * ONE, locked_wei=0,
                    venice_share=5 * 10 ** 17, locked_share=0, days=1)
    check("a 50 percent cut halves what reaches stakers",
          Decimal(with_cut["toStakers"].split()[0]) * 2,
          Decimal(with_cut["minted"].split()[0]))

    ids = roles()
    check("the minter role is the hash of its name", ids["MINTER_BURNER_ROLE"],
          "0xcfd53186d792f1ec9d0679afc2dc3ffc86fc31fe1e0f342b838eb6c3eade62b3")
    check("the admin role is the zero word", ids["DEFAULT_ADMIN_ROLE"], "0x" + "00" * 32)

    address = "0x" + "1" * 40
    batch = build_batch(address)
    check("one batch, under the 100 item ceiling", len(batch) <= 100, True)
    check("ids are unique", len({call["id"] for call in batch}), len(batch))
    check("the personal reads are in the batch when an address is given",
          len(build_batch(address)) > len(build_batch()), True)

    rate_only = econ(rate_wei=rate, svvv_supply_wei=50_000 * ONE, locked_wei=10_000 * ONE,
                     venice_share=0, locked_share=0, days=1)
    rate_only_locked = econ(rate_wei=rate, svvv_supply_wei=50_000 * ONE, locked_wei=25_000 * ONE,
                            venice_share=0, locked_share=0, days=1)
    check("the APR depends on supply, not on how much is locked",
          rate_only["unlockedApr"], rate_only_locked["unlockedApr"])
    cut_20 = econ(rate_wei=rate, svvv_supply_wei=50_000 * ONE, locked_wei=25_000 * ONE,
                  venice_share=0, locked_share=2 * 10 ** 17, days=1)
    check("a locked cut of 20 percent leaves 80 percent of the APR",
          cut_20["lockedApr"].split(" ")[0],
          f"{Decimal(cut_20['unlockedApr'].split(' ')[0]) * Decimal('0.8'):.2f}")

    for failure in failures:
        print("FAIL", failure)
    print("self-test:", "the surface and its gates agree" if not failures
          else f"{len(failures)} failure(s)")
    return 1 if failures else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Who can call what on the Venice staking stack")
    parser.add_argument("--list", action="store_true", help="every function, grouped by gate")
    parser.add_argument("--levers", action="store_true", help="the gated writes only")
    parser.add_argument("--grep", default=None, help="filter by signature, effect or contract")
    parser.add_argument("--reads", action="store_true", help="print the batch payload")
    parser.add_argument("--roles", action="store_true", help="the two AccessControl identifiers")
    parser.add_argument("--read", action="store_true", help="read the surface for one address")
    parser.add_argument("--address", default=None)
    parser.add_argument("--key", default=None)
    parser.add_argument("--econ", action="store_true", help="what the emission rate is worth")
    parser.add_argument("--rate", default=None, help="emissionRatePerSecond override, wei")
    parser.add_argument("--supply", default="113400000", help="sVVV total supply, the split denominator")
    parser.add_argument("--vvv-supply", default="113400000", help="VVV supply, for the inflation figure")
    parser.add_argument("--locked", default="0", help="locked sVVV, for the split")
    parser.add_argument("--locked-vvv", default="0", help="collateral to price the carry on")
    parser.add_argument("--venice-share", default="0", help="fraction of 1e18")
    parser.add_argument("--locked-share", default="200000000000000000", help="fraction of 1e18")
    parser.add_argument("--price", default=None, help="VVV price in USDT")
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()
    if args.read:
        if not args.address:
            parser.error("--read needs --address")
        print(json.dumps(read(args.address, args.key), indent=2))
        return 0
    if args.roles:
        print(json.dumps(roles(), indent=2))
        return 0
    if args.reads:
        print(json.dumps(build_batch(args.address), indent=2))
        return 0
    if args.econ:
        print(json.dumps(econ(
            rate_wei=int(args.rate) if args.rate else 14_000_000 * ONE // YEAR,
            svvv_supply_wei=int(Decimal(args.supply) * ONE),
            locked_wei=int(Decimal(args.locked) * ONE),
            venice_share=int(args.venice_share),
            locked_share=int(args.locked_share),
            price=args.price,
            locked_vvv=args.locked_vvv,
            days=args.days,
            vvv_supply_wei=int(Decimal(args.vvv_supply) * ONE)), indent=2))
        return 0
    if args.levers:
        print(json.dumps({"summary": f"{len(levers())} gated writes, none with a timelock",
                          "functions": levers()}, indent=2))
        return 0
    print(json.dumps(describe(args.grep), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
