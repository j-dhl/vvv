#!/usr/bin/env python3
"""
chain.py - the funding layer for Venice Deck: read-only Base state.

Venice's funding chain is three tokens and two conversions deep:

  VVV   liquid token, the capital asset
  sVVV  staked VVV. The staking contract 0x321b...340Ff *is* the sVVV ERC-20,
        so staking does not mint a second address: stake() credits sVVV on the
        same contract. balanceOf(address) there is your staked position.
  DIEM  minted by locking sVVV through getDiemAmountOut/mintDiem. Staking DIEM
        yields $1 of API credit per DIEM per day, refreshed 00:00 UTC.

Everything here is eth_call: balanceOf, decimals, a quote and a few views. No
private keys, no signing, no transactions. The transport, the addresses and the
selectors live in baserpc.py so this module and funding.py cannot drift apart.

Batches are written so a wallet with nothing staked still answers in one round
trip: the two extra reads that need an unlocked sVVV balance are only made when
there is something to read.
"""

from __future__ import annotations

import time

import baserpc
from baserpc import (  # re-exported: the funding UI reads these off this module
    BASE_NETWORK,
    DEFAULT_UPSTREAM,
    DIEM_TOKEN,
    STAKING_TOKEN,
    VVV_TOKEN,
)

SVVV_TOKEN = STAKING_TOKEN

TOKENS = (
    ("vvv", VVV_TOKEN, "VVV"),
    ("svvv", STAKING_TOKEN, "sVVV"),
    ("diem", DIEM_TOKEN, "DIEM"),
)

BILLING_KEYS = (
    ("diem", "diem"),
    ("usd", "usd"),
    ("bundledcredits", "bundled"),
    ("earnedcredits", "earned"),
)

# One staked DIEM is $1 of API credit per day.
USD_PER_DIEM_DAY = 1.0
VVV_FOR_PRO = 100.0

# A real cooldown is days out. Anything outside this window is treated as a
# misreading rather than shown to the user as a countdown.
COOLDOWN_WINDOW_S = 30 * 86400


def valid_address(address) -> bool:
    return baserpc.valid_address(address)


def contracts() -> dict:
    return {name: address for name, address, _ in TOKENS}


# ------------------------------------------------------------------- billing

def parse_billing(payload) -> dict:
    """Flatten the documented /billing/balance body into plain numbers."""
    if not isinstance(payload, dict):
        return {}
    out: dict = {}
    balances = payload.get("balances")
    if isinstance(balances, dict):
        lower = {str(key).lower(): value for key, value in balances.items()}
        for source, target in BILLING_KEYS:
            value = lower.get(source)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                out[target] = float(value)
    currency = payload.get("consumptionCurrency")
    if isinstance(currency, str):
        out["currency"] = currency
    if isinstance(payload.get("canConsume"), bool):
        out["can_consume"] = payload["canConsume"]
    allocation = payload.get("diemEpochAllocation")
    if isinstance(allocation, (int, float)) and not isinstance(allocation, bool):
        out["epoch_allocation"] = float(allocation)
    for candidate in (out.get("epoch_allocation"), out.get("diem")):
        if isinstance(candidate, (int, float)) and candidate > 0:
            out["daily_credit"] = float(candidate)
            break
    return out


# --------------------------------------------------------------------- calls

def build_calls(address: str) -> tuple[list, dict]:
    """Batch one: ETH balance, then decimals()/balanceOf() per token, then
    stakedInfos(address) on the Diem token."""
    owner = baserpc.address_word(address)
    calls = [{"jsonrpc": "2.0", "id": 1, "method": "eth_getBalance",
              "params": [address, "latest"]}]
    ids: dict = {}
    nid = 2
    for name, token, _label in TOKENS:
        calls.append(baserpc.call(token, baserpc.SELECTOR_DECIMALS, nid))
        ids[("dec", name)] = nid
        nid += 1
        calls.append(baserpc.call(token, baserpc.SELECTOR_BALANCE_OF + owner, nid))
        ids[("bal", name)] = nid
        nid += 1
    # stakedInfos(address) returns (amount, cooldown end, cooldown amount). This
    # is the number Venice's daily epoch allocation should match.
    calls.append(baserpc.call(DIEM_TOKEN, baserpc.SELECTOR_DIEM_STAKED_INFOS + owner, nid))
    ids["diem_staked"] = nid
    return calls, ids


def build_stake_calls(address: str) -> tuple[list, dict]:
    """Batch two: how much sVVV is free to lock, any cooldown, protocol total."""
    owner = baserpc.address_word(address)
    calls = [
        baserpc.call(STAKING_TOKEN, baserpc.SELECTOR_UNLOCKED + owner, 1),
        baserpc.call(STAKING_TOKEN, baserpc.SELECTOR_STAKES + owner, 2),
        baserpc.call(STAKING_TOKEN, baserpc.SELECTOR_TOTAL_LOCKED, 3),
    ]
    return calls, {"unlocked": 1, "stakes": 2, "total_locked": 3}


def build_quote_call(svvv_raw: int) -> tuple[list, dict]:
    """Batch three: the contract's quote for locking that sVVV into DIEM, plus
    the same quote for exactly 1 sVVV, which is the current Mint Rate."""
    calls = [
        baserpc.call(STAKING_TOKEN, baserpc.SELECTOR_DIEM_QUOTE + baserpc.word(svvv_raw), 1),
        baserpc.call(STAKING_TOKEN, baserpc.SELECTOR_DIEM_QUOTE + baserpc.word(10 ** 18), 2),
    ]
    return calls, {"quote": 1, "rate": 2}


def _units(raw, decimals: int = 18):
    return round(raw / (10 ** decimals), 6) if raw is not None else None


def _cooldown(raw_state, backing: int | None) -> dict | None:
    """stakes()/stakedInfos() layout: (reward debt, cooldown end, amount)."""
    if not isinstance(raw_state, str) or len(raw_state) < 194:
        return None
    body = raw_state[2:]
    try:
        end = int(body[64:128], 16)
        amount = int(body[128:192], 16)
    except ValueError:
        return None
    if not amount or not end:
        return None
    # Guard: a cooldown must be backed by this position and be days out. A node
    # that answers nonsense gets no countdown, rather than a wrong one.
    if backing is not None and amount > backing:
        return None
    if not time.time() - COOLDOWN_WINDOW_S <= end <= time.time() + COOLDOWN_WINDOW_S:
        return None
    return {"amount": _units(amount), "ends_at": end}


def read_wallet(address: str, key: str | None, upstream: str = DEFAULT_UPSTREAM,
                public_rpc: str | None = None) -> dict:
    """VVV, sVVV, DIEM, ETH, the mint quote and any cooldowns for one address."""
    if not baserpc.valid_address(address):
        raise ValueError("not a Base address (0x + 40 hex)")

    calls, ids = build_calls(address)
    results, source = baserpc.batch(calls, key, upstream, public_rpc)

    tokens = {}
    for name, _token, label in TOKENS:
        decimals = baserpc.hex_int(baserpc.result_of(results, ids[("dec", name)]))
        raw = baserpc.hex_int(baserpc.result_of(results, ids[("bal", name)]))
        if not decimals or decimals <= 0:
            decimals = 18
        tokens[name] = {"label": label, "raw": raw, "decimals": decimals,
                        "amount": _units(raw, decimals)}

    svvv_raw = tokens["svvv"]["raw"] or 0

    # Staked DIEM, the position that actually pays the daily credit.
    diem_decimals = tokens["diem"]["decimals"]
    diem_staked = None
    diem_stake = None
    try:
        staked_words = baserpc.words(baserpc.result_of(results, ids["diem_staked"]) or "")
    except baserpc.RpcError:
        staked_words = []
    if len(staked_words) == 3:
        diem_staked = _units(staked_words[0], diem_decimals)
        diem_stake = {
            "amount": diem_staked,
            "cooldown_ends_at": staked_words[1] or None,
            "cooldown_amount": _units(staked_words[2], diem_decimals) if staked_words[2] else 0.0,
        }

    svvv_amount = tokens["svvv"]["amount"]
    snapshot = {
        "configured": True,
        "address": address,
        "network": BASE_NETWORK,
        "source": source,
        "eth": _units(baserpc.hex_int(baserpc.result_of(results, 1))),
        "tokens": tokens,
        "contracts": contracts(),
        "vvv_for_pro": VVV_FOR_PRO,
        "staked_meets_pro": bool(svvv_amount is not None and svvv_amount >= VVV_FOR_PRO),
        "unlocked_svvv": None,
        "locked_svvv": None,
        "cooldown": None,
        "protocol_locked_svvv": None,
        "diem_staked": diem_staked,
        "diem_stake": diem_stake,
        "mint": None,
    }
    if svvv_raw <= 0:
        # Nothing staked means nothing to lock, nothing to quote, nothing to wait for.
        return snapshot

    stake_error = None
    unlocked_raw = None
    try:
        calls2, ids2 = build_stake_calls(address)
        results2, _label = baserpc.batch(calls2, key, upstream, public_rpc)
        unlocked_raw = baserpc.hex_int(baserpc.result_of(results2, ids2["unlocked"]))
        snapshot["protocol_locked_svvv"] = _units(
            baserpc.hex_int(baserpc.result_of(results2, ids2["total_locked"])))
        # Guard: unlocked sVVV can never exceed the balance. If a node or a
        # changed implementation answers nonsense, report unknown, not a lie.
        if unlocked_raw is not None and not 0 <= unlocked_raw <= svvv_raw:
            unlocked_raw = None
        snapshot["cooldown"] = _cooldown(baserpc.result_of(results2, ids2["stakes"]), svvv_raw)
    except baserpc.RpcError as exc:  # the extra view is a bonus, never a single point of failure
        stake_error = str(exc)

    svvv_decimals = tokens["svvv"]["decimals"]
    unlocked_amount = _units(unlocked_raw, svvv_decimals)
    snapshot["unlocked_svvv"] = unlocked_amount
    if unlocked_amount is not None and svvv_amount is not None:
        snapshot["locked_svvv"] = round(max(0.0, svvv_amount - unlocked_amount), 6)

    mint_input = unlocked_raw if unlocked_raw else svvv_raw
    mint = {"from_svvv": _units(mint_input), "basis":
            "unlocked sVVV" if unlocked_raw else "whole sVVV balance",
            "quote": "getDiemAmountOut(uint256)", "diem": None,
            "credit_per_day": None, "diem_per_svvv": None, "svvv_per_diem": None}
    try:
        calls3, ids3 = build_quote_call(mint_input)
        results3, _label = baserpc.batch(calls3, key, upstream, public_rpc)
        # int_of, not hex_int: a node that refuses the quote should say why,
        # rather than leave the user with a blank where a number belongs.
        diem = _units(baserpc.int_of(results3, ids3["quote"], "a DIEM quote"))
        rate_diem = _units(baserpc.int_of(results3, ids3["rate"], "the Mint Rate"))
        mint["diem"] = diem
        mint["diem_per_svvv"] = rate_diem
        mint["credit_per_day"] = round(diem * USD_PER_DIEM_DAY, 6) if diem is not None else None
        mint["svvv_per_diem"] = round(1.0 / rate_diem, 6) if rate_diem else None
    except baserpc.RpcError as exc:
        mint["error"] = str(exc)
    snapshot["mint"] = mint
    if stake_error:
        snapshot["stake_error"] = stake_error
    return snapshot
