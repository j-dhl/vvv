#!/usr/bin/env python3
"""Unit tests for Venice Deck's chain layer.

Run from the app's Resources directory:

    python3 tests/test_core.py        or        python3 tools/qa.py

Nothing here touches the network: baserpc.post is replaced with a fixture that
answers like a Base node, so the tests are fast and deterministic.
"""

from __future__ import annotations

import json
import os
import sys
import time
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import baserpc
import chain
import funding

ADDRESS = "0x1111111111111111111111111111111111111111"
OTHER = "0x2222222222222222222222222222222222222222"
NODE = "https://node.invalid"
DAY = 86400


def word(number: int) -> str:
    return format(int(number), "064x")


def data_of(raw: str) -> str:
    return "0x" + "".join(word(part) for part in raw)


class Revert:
    """Fixture value: answer with a JSON-RPC error, the way a revert arrives."""

    def __init__(self, message: str = "execution reverted"):
        self.message = message


class Fixture:
    """A node that answers from a table keyed by (contract, selector)."""

    def __init__(self, table: dict, fail_urls: tuple = ()):
        # Keys are (contract, selector) for a whole method, or (contract, full
        # calldata) to single out one argument set such as the 1 sVVV rate quote.
        self.table = {self._key(k): v for k, v in table.items()}
        self.fail_urls = fail_urls
        self.calls = []

    @staticmethod
    def _key(key):
        contract, data = key
        return (contract.lower(), data.lower())

    def __call__(self, url, headers, body, timeout=25):
        if any(marker in url for marker in self.fail_urls):
            raise urllib.error.URLError("blocked")
        calls = json.loads(body)
        self.calls.append((url, calls))
        out = []
        for item in calls:
            if item.get("method") == "eth_getBalance":
                out.append({"jsonrpc": "2.0", "id": item["id"], "result": "0x" + word(0)})
                continue
            params = item["params"][0]
            exact = self._key((params["to"], params["data"]))
            key = exact if exact in self.table else self._key((params["to"], params["data"][:10]))
            if key not in self.table:
                out.append({"jsonrpc": "2.0", "id": item["id"],
                            "error": {"code": -32000, "message": "no fixture for " + key[1]}})
                continue
            value = self.table[key]
            if isinstance(value, Revert):
                out.append({"jsonrpc": "2.0", "id": item["id"],
                            "error": {"code": 3, "message": value.message}})
                continue
            if callable(value):
                value = value(item)
            out.append({"jsonrpc": "2.0", "id": item["id"], "result": value})
        return json.dumps(out).encode("utf-8")


def wallet_table(vvv=0, svvv=0, diem=0, unlocked=0, stakes=(0, 0, 0),
                 locked=(0, 0), diem_staked=(0, 0, 0), quote=0, rate=0):
    return {
        (baserpc.VVV_TOKEN, baserpc.SELECTOR_DECIMALS): "0x12",
        (baserpc.STAKING_TOKEN, baserpc.SELECTOR_DECIMALS): "0x12",
        (baserpc.DIEM_TOKEN, baserpc.SELECTOR_DECIMALS): "0x12",
        (baserpc.VVV_TOKEN, baserpc.SELECTOR_BALANCE_OF): "0x" + word(vvv),
        (baserpc.STAKING_TOKEN, baserpc.SELECTOR_BALANCE_OF): "0x" + word(svvv),
        (baserpc.DIEM_TOKEN, baserpc.SELECTOR_BALANCE_OF): "0x" + word(diem),
        (baserpc.VVV_TOKEN, baserpc.SELECTOR_ALLOWANCE): "0x" + word(0),
        (baserpc.STAKING_TOKEN, baserpc.SELECTOR_UNLOCKED): "0x" + word(unlocked),
        (baserpc.STAKING_TOKEN, baserpc.SELECTOR_STAKES): data_of(stakes),
        (baserpc.STAKING_TOKEN, baserpc.SELECTOR_LOCKED_STAKES): data_of(locked),
        (baserpc.DIEM_TOKEN, baserpc.SELECTOR_DIEM_STAKED_INFOS): data_of(diem_staked),
        (baserpc.STAKING_TOKEN, baserpc.SELECTOR_DIEM_QUOTE): "0x" + word(quote),
        (baserpc.STAKING_TOKEN, baserpc.SELECTOR_APPROVE): "0x" + word(1),
        (baserpc.STAKING_TOKEN, baserpc.SELECTOR_STAKE_VVV): "0x" + word(1),
        (baserpc.VVV_TOKEN, baserpc.SELECTOR_APPROVE): "0x" + word(1),
        (baserpc.STAKING_TOKEN, baserpc.SELECTOR_MINT_DIEM): "0x" + word(1),
        (baserpc.DIEM_TOKEN, baserpc.SELECTOR_DIEM_STAKE): "0x" + word(1),
        (baserpc.STAKING_TOKEN, baserpc.SELECTOR_BURN_DIEM): "0x" + word(1),
        (baserpc.STAKING_TOKEN, baserpc.SELECTOR_INITIATE_UNSTAKE): "0x" + word(1),
        (baserpc.STAKING_TOKEN, baserpc.SELECTOR_FINALIZE_UNSTAKE): "0x" + word(1),
        (baserpc.DIEM_TOKEN, baserpc.SELECTOR_DIEM_UNSTAKE): "0x" + word(1),
    }


def target_table(supply=0, bucket=500 * 10 ** 18, rates=(500, 501), **wallet):
    """A wallet table plus the live mint frame a reverse plan reads."""
    table = wallet_table(**wallet)
    table[(baserpc.DIEM_TOKEN, baserpc.SELECTOR_TOTAL_SUPPLY)] = "0x" + word(supply)
    table[(baserpc.STAKING_TOKEN, baserpc.SELECTOR_DIEM_SUPPLY + word(0))] = "0x" + word(bucket)
    for index, rate in enumerate(rates):
        table[(baserpc.STAKING_TOKEN,
               baserpc.SELECTOR_DIEM_RATES + word(index))] = "0x" + word(rate * 10 ** 18)
    return table


class Base(unittest.TestCase):
    def use(self, fixture):
        self._real = baserpc.post
        baserpc.post = fixture
        self.addCleanup(self.restore)

    def restore(self):
        baserpc.post = self._real


# ------------------------------------------------------------------- encoding

class EncodingTests(unittest.TestCase):
    def test_word_pads_and_rejects_overflow(self):
        self.assertEqual(baserpc.word(0), "0" * 64)
        self.assertEqual(baserpc.word(255), "0" * 62 + "ff")
        with self.assertRaises(ValueError):
            baserpc.word(-1)
        with self.assertRaises(ValueError):
            baserpc.word(2 ** 256)

    def test_address_word_requires_a_base_address(self):
        self.assertTrue(baserpc.address_word(ADDRESS).endswith("1" * 40))
        for bad in ("", "0x123", ADDRESS + "0", "1111111111111111111111111111111111111111", None):
            with self.assertRaises(ValueError):
                baserpc.address_word(bad)

    def test_valid_address_and_hash(self):
        self.assertTrue(baserpc.valid_address(ADDRESS))
        self.assertTrue(baserpc.valid_address("0x" + "AB" * 20), "hex letters may be upper case")
        self.assertFalse(baserpc.valid_address("0X" + "ab" * 20), "the prefix must be lower case")
        self.assertFalse(baserpc.valid_address("0x" + "g" * 40))
        self.assertFalse(baserpc.valid_address(12345))
        self.assertTrue(baserpc.valid_tx_hash("0x" + "a" * 64))
        self.assertFalse(baserpc.valid_tx_hash("0x" + "a" * 63))

    def test_hex_int_is_lenient_about_junk(self):
        self.assertEqual(baserpc.hex_int("0x1f"), 31)
        self.assertIsNone(baserpc.hex_int("0x"))
        self.assertIsNone(baserpc.hex_int("0xzz"))
        self.assertIsNone(baserpc.hex_int(None))
        self.assertIsNone(baserpc.hex_int("31"))

    def test_words_rejects_ragged_return_data(self):
        self.assertEqual(baserpc.words(data_of((1, 2, 3))), [1, 2, 3])
        self.assertEqual(baserpc.words("0x"), [])
        for bad in ("", "0x" + "a" * 63, "nope", None):
            with self.assertRaises(baserpc.RpcError):
                baserpc.words(bad)

    def test_int_of_names_the_missing_value(self):
        with self.assertRaises(baserpc.RpcError) as caught:
            baserpc.int_of({}, 7, "DIEM quote")
        self.assertIn("DIEM quote", str(caught.exception))


# ------------------------------------------------------------------ transport

class BatchTests(Base):
    def test_empty_batch_is_a_caller_bug(self):
        with self.assertRaises(baserpc.RpcError):
            baserpc.batch([], None)

    def test_public_node_answers_without_a_key(self):
        self.use(Fixture({(baserpc.VVV_TOKEN, baserpc.SELECTOR_DECIMALS): "0x12"}))
        calls = [baserpc.call(baserpc.VVV_TOKEN, baserpc.SELECTOR_DECIMALS, 1)]
        results, source = baserpc.batch(calls, None, NODE)
        self.assertEqual(source, "public-base")
        self.assertEqual(baserpc.int_of(results, 1, "decimals"), 18)

    def test_falls_over_to_the_public_node(self):
        self.use(Fixture({(baserpc.VVV_TOKEN, baserpc.SELECTOR_DECIMALS): "0x12"},
                         fail_urls=("venice",)))
        calls = [baserpc.call(baserpc.VVV_TOKEN, baserpc.SELECTOR_DECIMALS, 1)]
        results, source = baserpc.batch(calls, "key", "https://venice.invalid/api/v1")
        self.assertEqual(source, "public-base")
        self.assertEqual(baserpc.int_of(results, 1, "decimals"), 18)

    def test_null_result_is_authoritative_not_a_failover(self):
        """A pending receipt is an answer. Failing over would hide it."""
        def pending(url, headers, body, timeout=25):
            calls = json.loads(body)
            return json.dumps([{"jsonrpc": "2.0", "id": calls[0]["id"], "result": None}]).encode()

        self._real_post = baserpc.post
        baserpc.post = pending
        self.addCleanup(lambda: setattr(baserpc, "post", self._real_post))
        call = {"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt",
                "params": ["0x" + "a" * 64]}
        results, source = baserpc.batch([call], None, NODE)
        self.assertEqual(source, "public-base")
        self.assertIsNone(baserpc.result_of(results, 1))

    def test_per_call_errors_come_back_to_the_caller(self):
        self.use(Fixture({}))  # every selector answers an error
        results, _source = baserpc.batch(
            [baserpc.call(baserpc.VVV_TOKEN, "0xdeadbeef", 1)], None, NODE)
        self.assertIn("error", results[1])

    def test_envelope_error_moves_to_the_next_node(self):
        def envelope(url, headers, body, timeout=25):
            if "venice" in url:
                return json.dumps({"error": "invalid api key"}).encode()
            return json.dumps([{"jsonrpc": "2.0", "id": 1, "result": "0x12"}]).encode()

        self._real_post = baserpc.post
        baserpc.post = envelope
        self.addCleanup(lambda: setattr(baserpc, "post", self._real_post))
        results, source = baserpc.batch(
            [baserpc.call(baserpc.VVV_TOKEN, baserpc.SELECTOR_DECIMALS, 1)],
            "key", "https://venice.invalid/api/v1")
        self.assertEqual(source, "public-base")
        self.assertEqual(baserpc.result_of(results, 1), "0x12")

    def test_oversized_response_is_refused(self):
        def huge(url, headers, body, timeout=25):
            return b" " * (baserpc.MAX_RESPONSE + 10)

        self._real_post = baserpc.post
        baserpc.post = huge
        self.addCleanup(lambda: setattr(baserpc, "post", self._real_post))
        with self.assertRaises(baserpc.RpcError):
            baserpc.batch([baserpc.call(baserpc.VVV_TOKEN, baserpc.SELECTOR_DECIMALS, 1)],
                          None, NODE)

    def test_every_node_failing_names_them(self):
        self.use(Fixture({}, fail_urls=("venice", "mainnet.base.org")))
        with self.assertRaises(baserpc.RpcError) as caught:
            baserpc.batch([baserpc.call(baserpc.VVV_TOKEN, baserpc.SELECTOR_DECIMALS, 1)],
                          "key", "https://venice.invalid/api/v1")
        message = str(caught.exception)
        self.assertIn("venice-rpc", message)
        self.assertIn("public-base", message)


# ---------------------------------------------------------------------- chain

class BillingTests(unittest.TestCase):
    def test_flattens_the_documented_body(self):
        out = chain.parse_billing({
            "balances": {"diem": 4.5, "usd": 3.0, "bundledCredits": 1.0,
                         "earnedCredits": 0.5, "VCU": 9},
            "consumptionCurrency": "DIEM",
            "canConsume": True,
            "diemEpochAllocation": 4.5,
        })
        self.assertEqual(out["diem"], 4.5)
        self.assertEqual(out["usd"], 3.0)
        self.assertEqual(out["bundled"], 1.0)
        self.assertEqual(out["earned"], 0.5)
        self.assertEqual(out["currency"], "DIEM")
        self.assertTrue(out["can_consume"])
        self.assertEqual(out["daily_credit"], 4.5)
        self.assertNotIn("vcu", out)

    def test_ignores_junk_without_raising(self):
        for junk in (None, [], "x", 3):
            self.assertEqual(chain.parse_billing(junk), {})
        self.assertEqual(chain.parse_billing({"balances": {"diem": True}}), {})
        self.assertEqual(chain.parse_billing({"canConsume": "yes"}), {})

    def test_daily_credit_prefers_the_epoch_allocation(self):
        self.assertEqual(
            chain.parse_billing({"diemEpochAllocation": 2, "balances": {"diem": 7}})["daily_credit"], 2.0)
        self.assertEqual(chain.parse_billing({"balances": {"diem": 7}})["daily_credit"], 7.0)
        self.assertNotIn("daily_credit", chain.parse_billing({"balances": {"diem": 0}}))


class WalletTests(Base):
    def test_rejects_a_non_address(self):
        with self.assertRaises(ValueError):
            chain.read_wallet("nope", None, NODE)

    def test_empty_wallet_makes_one_round_trip(self):
        fixture = Fixture(wallet_table())
        self.use(fixture)
        result = chain.read_wallet(ADDRESS, None, NODE)
        self.assertTrue(result["configured"])
        self.assertEqual(len(fixture.calls), 1, "no stake should not quote a mint")
        self.assertIsNone(result["mint"])
        self.assertEqual(result["tokens"]["vvv"]["amount"], 0.0)
        self.assertFalse(result["staked_meets_pro"])

    def test_staked_wallet_reads_unlocked_and_quotes_the_mint(self):
        one = 10 ** 18
        table = wallet_table(svvv=150 * one, unlocked=100 * one, quote=250 * one)
        # The Mint Rate is the same method quoted for exactly 1 sVVV.
        table[(baserpc.STAKING_TOKEN,
               baserpc.SELECTOR_DIEM_QUOTE + word(one))] = "0x" + word(2 * one)
        self.use(Fixture(table))
        result = chain.read_wallet(ADDRESS, None, NODE)
        self.assertEqual(result["unlocked_svvv"], 100.0)
        self.assertEqual(result["locked_svvv"], 50.0)
        self.assertTrue(result["staked_meets_pro"], "150 VVV is past the 100 VVV Pro mark")
        self.assertEqual(result["mint"]["diem"], 250.0)
        self.assertEqual(result["mint"]["credit_per_day"], 250.0)
        self.assertEqual(result["mint"]["diem_per_svvv"], 2.0)
        self.assertEqual(result["mint"]["svvv_per_diem"], 0.5)
        self.assertEqual(result["mint"]["basis"], "unlocked sVVV")

    def test_unlocked_above_balance_is_treated_as_unknown(self):
        one = 10 ** 18
        self.use(Fixture(wallet_table(svvv=10 * one, unlocked=99 * one, quote=one)))
        result = chain.read_wallet(ADDRESS, None, NODE)
        self.assertIsNone(result["unlocked_svvv"])
        self.assertIsNone(result["locked_svvv"])
        self.assertEqual(result["mint"]["basis"], "whole sVVV balance")

    def test_cooldown_needs_a_plausible_end(self):
        one = 10 ** 18
        real = int(time.time())
        self.use(Fixture(wallet_table(svvv=10 * one, unlocked=10 * one,
                                      stakes=(0, real + 3 * DAY, 2 * one))))
        self.assertEqual(chain.read_wallet(ADDRESS, None, NODE)["cooldown"]["amount"], 2.0)
        self.use(Fixture(wallet_table(svvv=10 * one, unlocked=10 * one,
                                      stakes=(0, real + 900 * DAY, 2 * one))))
        self.assertIsNone(chain.read_wallet(ADDRESS, None, NODE)["cooldown"],
                          "a cooldown 900 days out is a misreading")

    def test_cooldown_larger_than_the_stake_is_ignored(self):
        one = 10 ** 18
        self.use(Fixture(wallet_table(svvv=one, unlocked=one,
                                      stakes=(0, int(time.time()) + DAY, 5 * one))))
        self.assertIsNone(chain.read_wallet(ADDRESS, None, NODE)["cooldown"])

    def test_staked_diem_is_read_from_the_diem_token(self):
        one = 10 ** 18
        self.use(Fixture(wallet_table(diem=5 * one, diem_staked=(5 * one, 0, 0))))
        result = chain.read_wallet(ADDRESS, None, NODE)
        self.assertEqual(result["diem_staked"], 5.0)
        self.assertEqual(result["diem_stake"]["cooldown_amount"], 0.0)

    def test_a_failed_quote_does_not_lose_the_balances(self):
        one = 10 ** 18
        table = wallet_table(svvv=10 * one, unlocked=10 * one)
        table.pop((baserpc.STAKING_TOKEN, baserpc.SELECTOR_DIEM_QUOTE))
        self.use(Fixture(table))
        result = chain.read_wallet(ADDRESS, None, NODE)
        self.assertEqual(result["tokens"]["svvv"]["amount"], 10.0)
        self.assertIsNone(result["mint"]["diem"])
        self.assertIn("no fixture", result["mint"]["error"],
                      "the node's own complaint should reach the user")


# -------------------------------------------------------------------- funding

class AmountTests(unittest.TestCase):
    def test_parses_decimals_exactly(self):
        self.assertEqual(funding.parse_token_amount("1"), 10 ** 18)
        self.assertEqual(funding.parse_token_amount("0.000001"), 10 ** 12)
        self.assertEqual(funding.parse_token_amount(" 2.5 "), 25 * 10 ** 17)
        self.assertEqual(funding.parse_token_amount("1", 6), 10 ** 6)

    def test_rejects_bad_amounts(self):
        for bad in ("", "0", "-1", "abc", None, "0.0000000000000000001", "1e400"):
            with self.assertRaises(ValueError):
                funding.parse_token_amount(bad)

    def test_formats_back_to_a_decimal_string(self):
        self.assertEqual(funding.decimal_amount(10 ** 18), "1")
        self.assertEqual(funding.decimal_amount(15 * 10 ** 17), "1.5")
        self.assertEqual(funding.decimal_amount(0), "0")


class PlanTests(Base):
    def test_rejects_unknown_actions_and_bad_addresses(self):
        self.use(Fixture(wallet_table()))
        with self.assertRaises(ValueError):
            funding.build_plan("mint_everything", ADDRESS, "1", 100, None, NODE)
        with self.assertRaises(ValueError):
            funding.build_plan("stake_vvv", "nope", "1", 100, None, NODE)
        with self.assertRaises(ValueError):
            funding.build_plan("stake_vvv", ADDRESS, "1", -1, None, NODE)
        with self.assertRaises(ValueError):
            funding.build_plan("stake_vvv", ADDRESS, "1", 10000, None, NODE)

    def test_stake_vvv_adds_an_approval_only_when_one_is_needed(self):
        one = 10 ** 18
        self.use(Fixture(wallet_table(vvv=10 * one)))
        plan = funding.build_plan("stake_vvv", ADDRESS, "2", 100, None, NODE)
        self.assertEqual([tx["label"] for tx in plan["transactions"]],
                         ["Approve VVV", "Stake VVV"])
        self.assertEqual(plan["receive"]["amount"], "2")
        self.assertEqual(plan["receive"]["token"], "sVVV")
        self.assertEqual(plan["chainId"], 8453)

        table = wallet_table(vvv=10 * one)
        table[(baserpc.VVV_TOKEN, baserpc.SELECTOR_ALLOWANCE)] = "0x" + word(10 * one)
        self.use(Fixture(table))
        plan = funding.build_plan("stake_vvv", ADDRESS, "2", 100, None, NODE)
        self.assertEqual([tx["label"] for tx in plan["transactions"]], ["Stake VVV"])

    def test_stake_vvv_above_the_balance_is_refused(self):
        self.use(Fixture(wallet_table(vvv=10 ** 18)))
        with self.assertRaises(ValueError):
            funding.build_plan("stake_vvv", ADDRESS, "2", 100, None, NODE)

    def test_mint_diem_applies_slippage_and_quotes_the_receive(self):
        one = 10 ** 18
        self.use(Fixture(wallet_table(svvv=10 * one, unlocked=10 * one, quote=3 * one)))
        plan = funding.build_plan("mint_diem", ADDRESS, "1", 100, None, NODE)
        self.assertEqual(plan["quote"]["diemRaw"], str(3 * one))
        self.assertEqual(plan["quote"]["minDiemRaw"], str(3 * one * 9900 // 10000))
        self.assertEqual(plan["receive"]["amount"], "3")
        self.assertEqual(plan["receive"]["token"], "DIEM")
        self.assertIn("after slippage", plan["receive"]["note"])
        self.assertEqual(plan["transactions"][0]["label"], "Mint DIEM")

    def test_mint_diem_above_unlocked_is_refused(self):
        one = 10 ** 18
        self.use(Fixture(wallet_table(svvv=10 * one, unlocked=1 * one, quote=one)))
        with self.assertRaises(ValueError):
            funding.build_plan("mint_diem", ADDRESS, "2", 100, None, NODE)

    def test_burn_diem_reports_the_unlocked_svvv(self):
        one = 10 ** 18
        self.use(Fixture(wallet_table(diem=5 * one, locked=(9 * one, 5 * one))))
        plan = funding.build_plan("burn_diem", ADDRESS, "5", 100, None, NODE)
        self.assertEqual(plan["receive"]["amount"], "5")
        self.assertEqual(plan["receive"]["token"], "sVVV unlocked")
        self.assertEqual(plan["transactions"][0]["label"], "Burn DIEM")

    def test_burn_diem_is_capped_by_what_is_locked(self):
        one = 10 ** 18
        self.use(Fixture(wallet_table(diem=5 * one, locked=(1 * one, 2 * one))))
        with self.assertRaises(ValueError):
            funding.build_plan("burn_diem", ADDRESS, "5", 100, None, NODE)

    def test_finalize_waits_for_the_cooldown(self):
        one = 10 ** 18
        self.use(Fixture(wallet_table(svvv=10 * one, unlocked=10 * one,
                                      stakes=(0, int(time.time()) + 3600, one))))
        with self.assertRaises(ValueError) as caught:
            funding.build_plan("finalize_unstake_svvv", ADDRESS, "", 100, None, NODE)
        self.assertIn("seconds remaining", str(caught.exception))

        self.use(Fixture(wallet_table(svvv=10 * one, unlocked=10 * one,
                                      stakes=(0, int(time.time()) - 60, one))))
        plan = funding.build_plan("finalize_unstake_svvv", ADDRESS, "", 100, None, NODE)
        self.assertEqual(plan["receive"]["amount"], "1")
        self.assertIsNone(plan["amountRaw"])

    def test_a_revert_during_simulation_is_reported(self):
        one = 10 ** 18
        table = wallet_table(diem=5 * one, diem_staked=(5 * one, 0, 0))
        table[(baserpc.DIEM_TOKEN, baserpc.SELECTOR_DIEM_STAKE)] = Revert()
        self.use(Fixture(table))
        with self.assertRaises(ValueError) as caught:
            funding.build_plan("stake_diem", ADDRESS, "1", 100, None, NODE)
        self.assertIn("simulation failed", str(caught.exception))

    def test_bad_staking_layout_is_refused(self):
        one = 10 ** 18
        table = wallet_table(svvv=one, unlocked=one)
        table[(baserpc.STAKING_TOKEN, baserpc.SELECTOR_STAKES)] = data_of((1, 2))
        self.use(Fixture(table))
        with self.assertRaises(baserpc.RpcError):
            funding.build_plan("stake_diem", ADDRESS, "1", 100, None, NODE)


class TargetPlanTests(Base):
    def test_a_target_becomes_one_transaction_guarded_by_the_target(self):
        one = 10 ** 18
        self.use(Fixture(target_table(svvv=40_000 * one, unlocked=40_000 * one,
                                      quote=72 * one)))
        plan = funding.build_plan("mint_diem_target", ADDRESS, "72", 100, None, NODE)
        self.assertEqual(plan["action"], "mint_diem_target")
        self.assertEqual([tx["label"] for tx in plan["transactions"]], ["Mint exact DIEM"])
        data = plan["transactions"][0]["data"]
        self.assertEqual(data[:10], baserpc.SELECTOR_MINT_DIEM)
        self.assertEqual(int(data[10:74], 16), 36_000 * one, "500 sVVV per DIEM at the floor")
        self.assertEqual(int(data[74:138], 16), 72 * one, "the guard is the target itself")
        self.assertEqual(plan["quote"]["slippageBps"], 0)
        self.assertEqual(plan["quote"]["repaired"], False)
        self.assertEqual(plan["quote"]["rounds"], 1)
        self.assertEqual(plan["quote"]["curve"]["bucketsRead"], 2)
        self.assertEqual(plan["quote"]["curve"]["index"], 0)
        self.assertEqual(plan["receive"]["amount"], "72")
        self.assertEqual(plan["receive"]["token"], "DIEM")

    def test_a_contract_that_floors_short_is_bumped_and_asked_again(self):
        one = 10 ** 18
        seen = []

        def quote(item):
            seen.append(item["params"][0]["data"])
            return "0x" + word(72 * one - 1 if len(seen) == 1 else 72 * one)

        table = target_table(svvv=40_000 * one, unlocked=40_000 * one, quote=0)
        table[(baserpc.STAKING_TOKEN, baserpc.SELECTOR_DIEM_QUOTE)] = quote
        self.use(Fixture(table))
        plan = funding.build_plan("mint_diem_target", ADDRESS, "72", 100, None, NODE)
        self.assertEqual(plan["quote"]["repaired"], True)
        self.assertEqual(plan["quote"]["rounds"], 2)
        self.assertEqual(len(seen), 2)
        data = plan["transactions"][0]["data"]
        self.assertGreater(int(data[10:74], 16), 36_000 * one, "the input did not move")
        self.assertEqual(int(data[74:138], 16), 72 * one, "the guard moved with it")

    def test_a_contract_that_never_clears_is_refused(self):
        one = 10 ** 18
        self.use(Fixture(target_table(svvv=40_000 * one, unlocked=40_000 * one,
                                      quote=71 * one)))
        with self.assertRaises(ValueError) as caught:
            funding.build_plan("mint_diem_target", ADDRESS, "72", 100, None, NODE)
        self.assertIn("still mints less", str(caught.exception))

    def test_a_target_above_unlocked_svvv_names_both_amounts(self):
        one = 10 ** 18
        self.use(Fixture(target_table(svvv=one, unlocked=one, quote=72 * one)))
        with self.assertRaises(ValueError) as caught:
            funding.build_plan("mint_diem_target", ADDRESS, "72", 100, None, NODE)
        message = str(caught.exception)
        self.assertIn("unlocked sVVV", message)
        self.assertIn("36000", message)

    def test_a_target_that_crosses_too_many_buckets_is_refused(self):
        one = 10 ** 18
        fixture = Fixture(target_table(svvv=10 ** 30, unlocked=10 ** 30, quote=one))
        self.use(fixture)
        with self.assertRaises(ValueError) as caught:
            funding.build_plan("mint_diem_target", ADDRESS, "20000", 100, None, NODE)
        self.assertIn("buckets", str(caught.exception))
        self.assertIn("split", str(caught.exception))
        selectors = {item["params"][0]["data"][:10]
                     for _url, calls in fixture.calls for item in calls}
        self.assertNotIn(baserpc.SELECTOR_DIEM_RATES, selectors,
                         "it read the table before deciding the target was too big")


class ReceiptTests(Base):
    def test_rejects_a_bad_hash(self):
        with self.assertRaises(ValueError):
            funding.get_receipt("0x123", None, NODE)

    def test_pending_and_confirmed(self):
        tx = "0x" + "b" * 64
        table = {("receipt", "0x"): None}

        def receipt_pending(url, headers, body, timeout=25):
            return json.dumps([{"jsonrpc": "2.0", "id": 1, "result": None}]).encode()

        def receipt_ok(url, headers, body, timeout=25):
            return json.dumps([{"jsonrpc": "2.0", "id": 1, "result": {
                "status": "0x1", "transactionHash": tx, "blockNumber": "0x10",
                "gasUsed": "0x5208"}}]).encode()

        for handler, status, block in ((receipt_pending, "pending", None),
                                       (receipt_ok, "confirmed", 16)):
            self._real_post = baserpc.post
            baserpc.post = handler
            self.addCleanup(lambda: setattr(baserpc, "post", self._real_post))
            out = funding.get_receipt(tx, None, NODE)
            self.assertEqual(out["status"], status)
            self.assertEqual(out.get("blockNumber"), block)


class MeterTests(unittest.TestCase):
    def test_priced_and_unpriced_stay_separate(self):
        meter = baserpc.Meter()
        meter.record("venice", 3, {"x-venice-rpc-credits": "20",
                                   "x-venice-rpc-cost-usd": "0.01"})
        meter.record("public", 2, {})
        snap = meter.snapshot()
        self.assertEqual(snap["calls"], 5)
        self.assertEqual(snap["credits"], 20)
        self.assertEqual(snap["pricedCalls"], 3)
        self.assertEqual(snap["bySource"]["public"]["credits"], 0)
        self.assertIsNone(snap["last"]["credits"], "an unpriced call is not a free one")
        step = baserpc.diff(snap, meter.snapshot())
        self.assertEqual((step["calls"], step["credits"]), (0, 0))

    def test_diff_attributes_one_operation_and_reads_headers_case_insensitively(self):
        meter = baserpc.Meter()
        before = meter.snapshot()
        meter.record("venice", 1, {"X-Venice-RPC-Credits": "5"})
        step = baserpc.diff(before, meter.snapshot())
        self.assertEqual((step["calls"], step["credits"], step["pricedCalls"]), (1, 5, 1))
        self.assertEqual(step["sources"][0]["source"], "venice")


if __name__ == "__main__":
    unittest.main(verbosity=2)
