#!/usr/bin/env python3
"""Verified Base transaction plans for Venice Deck.

This module builds unsigned transactions and reads receipts. It never handles a
private key and never submits a transaction itself. Signing is left to an
injected EIP-1193 wallet in the desktop UI.

Every plan answers two questions before the user signs anything: what will be
sent, and what comes back. Each branch therefore sets a "receive" block quoting
the payout for the amount that was entered, straight from the contract state
that was just read.

Nine actions, eight of them a contract call with an amount in front. The ninth,
mint_diem_target, is the same mintDiem read backwards: the curve is inverted for
the least sVVV that mints a wanted DIEM, the contract quote confirms it, and the
guard handed to the transaction is the target itself rather than a band around
an estimate.

The transport, addresses and selectors come from baserpc.py, so this module and
chain.py share one definition of the chain.
"""

from __future__ import annotations

import sys
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

import baserpc
from baserpc import (  # re-exported for the server and the tests
    BASE_CHAIN_ID,
    DEFAULT_UPSTREAM,
    DIEM_TOKEN,
    STAKING_TOKEN,
    VVV_TOKEN,
)

# The inverse and the bucket window live in tools/ with the rest of the
# arithmetic, so a reverse plan and the command line planners cannot disagree
# about the curve. Appended, not prepended, so nothing here can shadow a module
# the server already imports.
_TOOLS = str(Path(__file__).resolve().parent / "tools")
if _TOOLS not in sys.path:
    sys.path.append(_TOOLS)

from diemcurve import Curve  # noqa: E402
from target import TargetError, buckets_to_read, least_svvv_for_diem  # noqa: E402

ACTIONS = {
    "stake_vvv",
    "mint_diem",
    "mint_diem_target",
    "stake_diem",
    "burn_diem",
    "initiate_unstake_svvv",
    "finalize_unstake_svvv",
    "initiate_unstake_diem",
    "finalize_unstake_diem",
}

NO_AMOUNT_ACTIONS = {"finalize_unstake_svvv", "finalize_unstake_diem"}

# A reverse plan reads its rates live, so the number of buckets it may touch is
# capped: past this the honest answer is to split the target, not to spend two
# hundred calls quoting a curve that will have moved by the last one.
MAX_TARGET_BUCKETS = 32

# Human wording for the cooldowns the contracts enforce.
COOLDOWN_TEXT = {"svvv": "seven-day", "diem": "one-day"}


def valid_address(address) -> bool:
    return baserpc.valid_address(address)


def valid_tx_hash(tx_hash) -> bool:
    return baserpc.valid_tx_hash(tx_hash)


def parse_token_amount(value, decimals: int = 18) -> int:
    try:
        amount = Decimal(str(value if value is not None else "").strip())
    except (InvalidOperation, ValueError):
        raise ValueError("enter a valid token amount") from None
    if not amount.is_finite() or amount <= 0:
        raise ValueError("amount must be greater than zero")
    scaled = amount * (10 ** decimals)
    if scaled != scaled.to_integral_value():
        raise ValueError(f"amount has more than {decimals} decimal places")
    if scaled >= 2 ** 256:
        raise ValueError("amount is too large for a uint256 transfer")
    return int(scaled)


def decimal_amount(raw, decimals: int = 18) -> str:
    return format(Decimal(int(raw)) / (10 ** decimals), "f")


def _tx(label: str, to: str, data: str, description: str, address: str) -> dict:
    return {
        "label": label,
        "description": description,
        "from": address,
        "to": to,
        "data": data,
        "value": "0x0",
    }


def _read_state(address: str, key: str | None, upstream: str, public_rpc: str | None) -> dict:
    """Every number a plan can need, in one round trip."""
    owner = baserpc.address_word(address)
    calls = [
        baserpc.call(VVV_TOKEN, baserpc.SELECTOR_DECIMALS, 1),
        baserpc.call(STAKING_TOKEN, baserpc.SELECTOR_DECIMALS, 2),
        baserpc.call(DIEM_TOKEN, baserpc.SELECTOR_DECIMALS, 3),
        baserpc.call(VVV_TOKEN, baserpc.SELECTOR_BALANCE_OF + owner, 4),
        baserpc.call(STAKING_TOKEN, baserpc.SELECTOR_BALANCE_OF + owner, 5),
        baserpc.call(DIEM_TOKEN, baserpc.SELECTOR_BALANCE_OF + owner, 6),
        baserpc.call(VVV_TOKEN, baserpc.SELECTOR_ALLOWANCE + owner
                     + baserpc.address_word(STAKING_TOKEN), 7),
        baserpc.call(STAKING_TOKEN, baserpc.SELECTOR_UNLOCKED + owner, 8),
        baserpc.call(STAKING_TOKEN, baserpc.SELECTOR_STAKES + owner, 9),
        baserpc.call(STAKING_TOKEN, baserpc.SELECTOR_LOCKED_STAKES + owner, 10),
        baserpc.call(DIEM_TOKEN, baserpc.SELECTOR_DIEM_STAKED_INFOS + owner, 11),
    ]
    results, source = baserpc.batch(calls, key, upstream, public_rpc)
    decimals = {
        "vvv": baserpc.int_of(results, 1, "VVV decimals"),
        "svvv": baserpc.int_of(results, 2, "sVVV decimals"),
        "diem": baserpc.int_of(results, 3, "DIEM decimals"),
    }
    stakes = baserpc.words(baserpc.result_of(results, 9))
    locked = baserpc.words(baserpc.result_of(results, 10))
    diem_staked = baserpc.words(baserpc.result_of(results, 11))
    if len(stakes) != 3 or len(locked) != 2 or len(diem_staked) != 3:
        raise baserpc.RpcError("the node returned an unexpected staking layout")
    return {
        "decimals": decimals,
        "vvv": baserpc.int_of(results, 4, "VVV balance"),
        "svvv": baserpc.int_of(results, 5, "sVVV balance"),
        "diem": baserpc.int_of(results, 6, "DIEM balance"),
        "allowance": baserpc.int_of(results, 7, "VVV allowance"),
        "unlocked": baserpc.int_of(results, 8, "unlocked sVVV"),
        "stakes": {"reward_debt": stakes[0], "cooldown_end": stakes[1],
                   "cooldown_amount": stakes[2]},
        "locked": {"svvv": locked[0], "diem": locked[1]},
        "diem_staked": {"amount": diem_staked[0], "cooldown_end": diem_staked[1],
                        "cooldown_amount": diem_staked[2]},
        "source": source,
    }


def _quote_diem(svvv_raw: int, key: str | None, upstream: str, public_rpc: str | None) -> int:
    call = baserpc.call(STAKING_TOKEN, baserpc.SELECTOR_DIEM_QUOTE + baserpc.word(svvv_raw), 1)
    results, _source = baserpc.batch([call], key, upstream, public_rpc)
    return baserpc.int_of(results, 1, "DIEM quote")


def _live_buckets(target_raw: int, key: str | None, upstream: str,
                  public_rpc: str | None) -> dict:
    """The buckets a target can cross, read from the contract, not from a file.

    Two reads fix the frame, the live total supply and one bucket top, and then
    only the rates the target can reach are fetched. A shipped table would be
    one call cheaper and one more thing that can be stale.
    """
    head = [
        baserpc.call(DIEM_TOKEN, baserpc.SELECTOR_TOTAL_SUPPLY, 1),
        baserpc.call(STAKING_TOKEN, baserpc.SELECTOR_DIEM_SUPPLY + baserpc.word(0), 2),
    ]
    results, _source = baserpc.batch(head, key, upstream, public_rpc)
    supply = baserpc.int_of(results, 1, "the DIEM total supply")
    bucket = baserpc.int_of(results, 2, "the DIEM bucket size")
    window = buckets_to_read(bucket, supply, target_raw)
    index, span = window["index"], window["span"]
    if span > MAX_TARGET_BUCKETS:
        limit = MAX_TARGET_BUCKETS * bucket // 10 ** 18
        raise ValueError(f"that target crosses {span} buckets, which is more than one plan "
                         f"will read; split it into steps of at most {limit} DIEM")

    calls = [baserpc.call(STAKING_TOKEN,
                          baserpc.SELECTOR_DIEM_RATES + baserpc.word(index + step), step + 1)
             for step in range(span)]
    results, source = baserpc.batch(calls, key, upstream, public_rpc)
    rates = [baserpc.int_of(results, step + 1, f"the rate in bucket {index + step}")
             for step in range(span)]
    # Anchored at the live supply, shifted so bucket 0 of this slice is the
    # bucket the supply is actually sitting in.
    curve = Curve(rates, supply=supply - index * bucket, bucket=bucket)
    return {"curve": curve, "supply": supply, "bucket": bucket, "index": index,
            "span": span, "rates": rates, "source": source}


def _simulate(transactions: list, key: str | None, upstream: str,
              public_rpc: str | None) -> None:
    """eth_call each step from the owner's address so a revert is caught here."""
    if not transactions:
        return
    calls = [baserpc.call(tx["to"], tx["data"], index, sender=tx["from"])
             for index, tx in enumerate(transactions, start=1)]
    results, _source = baserpc.batch(calls, key, upstream, public_rpc)
    for index, tx in enumerate(transactions, start=1):
        item = results.get(index) or {}
        if item.get("error"):
            raise ValueError(f"{tx['label']} simulation failed: {item['error']}")
        if "result" not in item:
            raise ValueError(f"{tx['label']} could not be simulated")


def _cooldown_error(label: str, end: int, amount: int) -> ValueError:
    if not amount:
        return ValueError(f"no {label} cooldown is in progress")
    remaining = max(0, end - int(time.time()))
    if remaining:
        return ValueError(f"{label} cooldown has {remaining} seconds remaining")
    return ValueError(f"{label} cooldown ended but the node state does not agree")


def build_plan(action: str, address: str, amount: str = "", slippage_bps: int = 100,
               key: str | None = None, upstream: str = DEFAULT_UPSTREAM,
               public_rpc: str | None = None) -> dict:
    """Validate current state and build the unsigned transactions for one action."""
    if not baserpc.valid_address(address):
        raise ValueError("save a valid Base address first")
    if action not in ACTIONS:
        raise ValueError("unknown funding action")
    try:
        slippage_bps = int(slippage_bps)
    except (TypeError, ValueError):
        raise ValueError("slippage must be an integer") from None
    if not 0 <= slippage_bps < 10000:
        raise ValueError("slippage must be between 0 and 9999 basis points")

    state = _read_state(address, key, upstream, public_rpc)
    raw = None if action in NO_AMOUNT_ACTIONS else parse_token_amount(amount)
    transactions: list = []
    quote = None
    receive = None
    now = int(time.time())
    dec = state["decimals"]

    def amount_in(token: str) -> str:
        return decimal_amount(raw, dec[token])

    if action == "stake_vvv":
        if raw > state["vvv"]:
            raise ValueError("amount exceeds the wallet VVV balance")
        if state["allowance"] < raw:
            transactions.append(_tx(
                "Approve VVV", VVV_TOKEN,
                baserpc.SELECTOR_APPROVE + baserpc.address_word(STAKING_TOKEN)
                + baserpc.word(raw),
                "Allow the staking contract to transfer this exact VVV amount.", address))
        transactions.append(_tx(
            "Stake VVV", STAKING_TOKEN,
            baserpc.SELECTOR_STAKE_VVV + baserpc.address_word(address) + baserpc.word(raw),
            "Stake VVV and receive the same amount of sVVV.", address))
        receive = {"amount": amount_in("vvv"), "token": "sVVV", "note": "staking is 1:1"}

    elif action == "mint_diem":
        if raw > state["unlocked"]:
            raise ValueError("amount exceeds unlocked sVVV")
        quoted = _quote_diem(raw, key, upstream, public_rpc)
        if quoted <= 0:
            raise ValueError("the contract returned a zero DIEM quote")
        minimum = quoted * (10000 - slippage_bps) // 10000
        if minimum <= 0:
            raise ValueError("slippage leaves a zero minimum DIEM amount")
        quote = {
            "svvvRaw": str(raw),
            "diemRaw": str(quoted),
            "diem": decimal_amount(quoted, dec["diem"]),
            "minDiemRaw": str(minimum),
            "minDiem": decimal_amount(minimum, dec["diem"]),
            "slippageBps": slippage_bps,
        }
        transactions.append(_tx(
            "Mint DIEM", STAKING_TOKEN,
            baserpc.SELECTOR_MINT_DIEM + baserpc.word(raw) + baserpc.word(minimum),
            f"Lock {amount_in('svvv')} sVVV and mint at least "
            f"{decimal_amount(minimum, dec['diem'])} DIEM.", address))
        receive = {"amount": quote["diem"], "token": "DIEM",
                   "note": f"at least {quote['minDiem']} after slippage"}

    elif action == "mint_diem_target":
        live = _live_buckets(raw, key, upstream, public_rpc)
        try:
            planned = least_svvv_for_diem(
                live["curve"], raw,
                quote=lambda svvv: _quote_diem(svvv, key, upstream, public_rpc))
        except TargetError as exc:
            raise ValueError(str(exc)) from None
        if planned["svvv"] > state["unlocked"]:
            raise ValueError(
                f"the target needs {decimal_amount(planned['svvv'], dec['svvv'])} unlocked sVVV, "
                f"and the wallet has {decimal_amount(state['unlocked'], dec['svvv'])}")
        quote = {
            "targetRaw": str(raw),
            "target": decimal_amount(raw, dec["diem"]),
            "svvvRaw": str(planned["svvv"]),
            "svvv": decimal_amount(planned["svvv"], dec["svvv"]),
            "contractQuoteRaw": str(planned["contract"]),
            "contractQuote": decimal_amount(planned["contract"], dec["diem"]),
            "excessRaw": str(planned["excess"]),
            "excess": decimal_amount(planned["excess"], dec["diem"]),
            "rounds": planned["rounds"],
            "repaired": planned["repaired"],
            "minDiemRaw": str(raw),
            "minDiem": decimal_amount(raw, dec["diem"]),
            "slippageBps": 0,
            "curve": {"supply": str(live["supply"]),
                      "supplyDiem": decimal_amount(live["supply"], dec["diem"]),
                      "bucket": str(live["bucket"]), "index": live["index"],
                      "bucketsRead": live["span"]},
        }
        transactions.append(_tx(
            "Mint exact DIEM", STAKING_TOKEN,
            baserpc.SELECTOR_MINT_DIEM + baserpc.word(planned["svvv"]) + baserpc.word(raw),
            f"Lock {decimal_amount(planned['svvv'], dec['svvv'])} sVVV and mint at least "
            f"{decimal_amount(raw, dec['diem'])} DIEM, the amount that was asked for.",
            address))
        receive = {"amount": decimal_amount(raw, dec["diem"]), "token": "DIEM",
                   "note": f"the contract quotes {decimal_amount(planned['contract'], dec['diem'])} "
                           f"and the guard is the target itself"}

    elif action == "stake_diem":
        if raw > state["diem"]:
            raise ValueError("amount exceeds the wallet DIEM balance")
        transactions.append(_tx(
            "Stake DIEM", DIEM_TOKEN, baserpc.SELECTOR_DIEM_STAKE + baserpc.word(raw),
            "Stake DIEM for the daily Venice API allowance. No approval is needed.", address))
        receive = {"amount": amount_in("diem"), "token": "staked DIEM",
                   "note": f"${amount_in('diem')} of API credit per day"}

    elif action == "burn_diem":
        if raw > state["diem"]:
            raise ValueError("amount exceeds the wallet DIEM balance")
        if raw > state["locked"]["diem"]:
            raise ValueError("amount exceeds the DIEM backed by locked sVVV")
        transactions.append(_tx(
            "Burn DIEM", STAKING_TOKEN, baserpc.SELECTOR_BURN_DIEM + baserpc.word(raw),
            "Burn DIEM to unlock the corresponding locked sVVV.", address))
        receive = {"amount": decimal_amount(raw, dec["svvv"]), "token": "sVVV unlocked",
                   "note": "burning DIEM unlocks the sVVV that backed it, 1:1"}

    elif action == "initiate_unstake_svvv":
        if raw > state["unlocked"]:
            raise ValueError("amount exceeds unlocked sVVV")
        if state["stakes"]["cooldown_amount"]:
            raise ValueError("a VVV unstake is already in progress")
        transactions.append(_tx(
            "Start VVV unstake", STAKING_TOKEN,
            baserpc.SELECTOR_INITIATE_UNSTAKE + baserpc.word(raw),
            f"Start the {COOLDOWN_TEXT['svvv']} VVV unstake cooldown.", address))
        receive = {"amount": amount_in("svvv"), "token": "VVV",
                   "note": f"redeemable after the {COOLDOWN_TEXT['svvv']} cooldown"}

    elif action == "finalize_unstake_svvv":
        stake = state["stakes"]
        if not stake["cooldown_amount"] or now < stake["cooldown_end"]:
            raise _cooldown_error("VVV", stake["cooldown_end"], stake["cooldown_amount"])
        transactions.append(_tx(
            "Finalize VVV unstake", STAKING_TOKEN, baserpc.SELECTOR_FINALIZE_UNSTAKE,
            "Redeem the cooled-down VVV.", address))
        receive = {"amount": decimal_amount(stake["cooldown_amount"], dec["vvv"]),
                   "token": "VVV", "note": "the cooled-down unstake"}

    elif action == "initiate_unstake_diem":
        if raw > state["diem_staked"]["amount"]:
            raise ValueError("amount exceeds staked DIEM")
        if state["diem_staked"]["cooldown_amount"]:
            raise ValueError("a DIEM unstake is already in progress")
        transactions.append(_tx(
            "Start DIEM unstake", DIEM_TOKEN,
            baserpc.SELECTOR_INITIATE_UNSTAKE + baserpc.word(raw),
            f"Start the {COOLDOWN_TEXT['diem']} DIEM unstake cooldown.", address))
        receive = {"amount": amount_in("diem"), "token": "DIEM",
                   "note": f"redeemable after the {COOLDOWN_TEXT['diem']} cooldown"}

    elif action == "finalize_unstake_diem":
        staked = state["diem_staked"]
        if not staked["cooldown_amount"] or now < staked["cooldown_end"]:
            raise _cooldown_error("DIEM", staked["cooldown_end"], staked["cooldown_amount"])
        transactions.append(_tx(
            "Finalize DIEM unstake", DIEM_TOKEN, baserpc.SELECTOR_DIEM_UNSTAKE,
            "Redeem the cooled-down DIEM.", address))
        receive = {"amount": decimal_amount(staked["cooldown_amount"], dec["diem"]),
                   "token": "DIEM", "note": "the cooled-down unstake"}

    # A stake that follows a fresh approval cannot be simulated until that
    # approval is mined, so only the approval is checked.
    to_simulate = transactions[:1] if action == "stake_vvv" and len(transactions) == 2 \
        else transactions
    _simulate(to_simulate, key, upstream, public_rpc)

    return {
        "action": action,
        "address": address,
        "chainId": BASE_CHAIN_ID,
        "amountRaw": None if raw is None else str(raw),
        "quote": quote,
        "receive": receive,
        "transactions": transactions,
        "source": state["source"],
    }


def get_receipt(tx_hash: str, key: str | None = None,
                upstream: str = DEFAULT_UPSTREAM,
                public_rpc: str | None = None) -> dict:
    """Poll one transaction. "pending" until a node has the receipt."""
    if not baserpc.valid_tx_hash(tx_hash):
        raise ValueError("not a transaction hash (0x + 64 hex)")
    call = {"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt",
            "params": [tx_hash]}
    results, source = baserpc.batch([call], key, upstream, public_rpc)
    item = results.get(1) or {}
    if item.get("error"):
        raise baserpc.RpcError(str(item["error"]))
    receipt = item.get("result")
    if not isinstance(receipt, dict):
        return {"status": "pending", "transactionHash": tx_hash, "source": source}
    return {
        "status": "confirmed" if receipt.get("status") == "0x1" else "failed",
        "transactionHash": receipt.get("transactionHash") or tx_hash,
        "blockNumber": baserpc.hex_int(receipt.get("blockNumber")),
        "gasUsed": baserpc.hex_int(receipt.get("gasUsed")),
        "source": source,
    }
