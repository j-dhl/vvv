#!/usr/bin/env python3
"""credits.py - the credit ledger, modelled instead of guessed.

Venice's published funding rules are a small, exact ledger, and every figure in
it is arithmetic on one number you already know: how much DIEM is staked.

    funding order     DIEM, then earned credits, then bundled credits, then USD
    daily allocation  one staked DIEM is one dollar of credit for that epoch
    credits per unit  one dollar is 100 credits
    rollover          none, the allowance refreshes at 00:00 UTC
    threshold         0.1 staked DIEM before any DIEM balance is spendable

So the model is: credits per day = staked DIEM x 100, capped by nothing, reset
every midnight, and anything unspent is gone. This tool turns that into the
numbers a plan actually needs, and reconciles the account's own figure against
the chain.

    python3 tools/credits.py --staked 71.78
    python3 tools/credits.py --staked 71.78 --spend 9000
    python3 tools/credits.py --need 5000
    python3 tools/credits.py --yields --rate 467.7 --vvv-price 29.79
    python3 tools/credits.py --reconcile --address 0x... --key ADMIN_KEY
    python3 tools/credits.py --self-test

Nothing here mints, claims or edits a balance. The reconcile path reads the
chain and the account and reports whether they agree, which is the only way to
know credits landed without trusting a dashboard.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, getcontext
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

getcontext().prec = 60
ONE = 10 ** 18

CREDITS_PER_USD = Decimal(100)
USD_PER_DIEM_DAY = Decimal(1)
MIN_STAKED_DIEM = Decimal("0.1")
DIEM_TOKEN = "0xF4d97F2da56e8c3098f3a8D538DB630A2606a024"
SEL_STAKED_INFOS = "0x9503b15c"


def address_word(address: str) -> str:
    return address.lower().replace("0x", "").rjust(64, "0")


def units(value) -> Decimal:
    """A token amount as a decimal number, from a string or a wei integer."""
    if isinstance(value, int):
        return Decimal(value) / ONE
    return Decimal(str(value))


def credits_for_usd(usd) -> Decimal:
    return Decimal(str(usd)) * CREDITS_PER_USD


def ledger(staked_diem, spend_credits=None) -> dict:
    """The epoch ledger for one staked amount, as the docs define it."""
    staked = Decimal(str(staked_diem))
    usd = staked * USD_PER_DIEM_DAY
    credits = credits_for_usd(usd)
    spendable = staked >= MIN_STAKED_DIEM
    out = {
        "stakedDiem": f"{staked.normalize():f}",
        "usdPerEpoch": f"{usd.normalize():f}",
        "creditsPerEpoch": f"{credits.normalize():f}",
        "spendable": spendable,
        "effectiveCreditsPerEpoch": (f"{credits.normalize():f}" if spendable else "0"),
        "refresh": "00:00 UTC, unspent does not roll over",
    }
    if not spendable:
        short = MIN_STAKED_DIEM - staked
        out["threshold"] = (f"below the {MIN_STAKED_DIEM} DIEM minimum by "
                            f"{short.normalize():f} DIEM, so nothing is spendable yet")
    if spend_credits is not None:
        spend = Decimal(str(spend_credits))
        out["dailySpend"] = f"{spend.normalize():f} credits"
        if spend <= credits:
            out["coverage"] = "covered by DIEM alone"
            out["headroom"] = f"{(credits - spend).normalize():f} credits expire unused"
        else:
            gap = spend - credits
            out["coverage"] = "falls through to earned, bundled, then USD"
            out["gapPerDay"] = f"{gap.normalize():f} credits, {gap / CREDITS_PER_USD:.2f} USD"
            out["gapPerMonth"] = f"{gap / CREDITS_PER_USD * 30:.2f} USD"
        out["diemNeededForFullCoverage"] = f"{(spend / CREDITS_PER_USD).normalize():f}"
    return out


def diem_for_spend(daily_spend_credits) -> dict:
    spend = Decimal(str(daily_spend_credits))
    return {
        "dailySpend": f"{spend.normalize():f} credits",
        "usdPerDay": f"{spend / CREDITS_PER_USD:.2f}",
        "diemToCover": f"{(spend / CREDITS_PER_USD).normalize():f} DIEM",
        "usdPerYear": f"{spend / CREDITS_PER_USD * 365:.2f}",
    }


def yields(diem_price=None, rate=None, vvv_price=None,
           credits_per_diem_year=Decimal(365), emission_yield=None) -> dict:
    """What a credit costs by route, in the only unit that compares them.

    Buying DIEM and minting it are both capital, not spending: the DIEM stays an
    asset, and when minted the sVVV behind it stays locked and keeps earning VVV.
    So the question is never "price per credit", it is "what does a perpetual
    dollar-a-day claim cost, and what does the capital do while it waits".
    """
    out = {"allowancePerDiemPerYear": f"${credits_per_diem_year:.0f} of usage, refreshed daily"}
    if diem_price:
        price = Decimal(str(diem_price))
        if price > 0:
            out["buyDiem"] = {
                "price": f"${price:.4f}",
                "usagePerYearPerDollar": f"{credits_per_diem_year / price:.1f}x the price, if the allowance holds",
                "creditsPerUsdSpent": f"{CREDITS_PER_USD / price:.2f}",
                "caveat": ("a perpetual claim priced far below the mint cost is the market pricing "
                           "policy risk, because the allowance is a Venice decision, not a contract"),
            }
    if rate and vvv_price:
        collateral = Decimal(str(rate)) * Decimal(str(vvv_price))
        if collateral > 0:
            row = {
                "collateralPerDiem": f"${collateral:.2f} of sVVV locked",
                "creditYield": f"{credits_per_diem_year / collateral * 100:.2f} percent on capital",
                "note": "the collateral is not spent, it stays staked and earns VVV emissions",
            }
            if emission_yield is not None:
                total = credits_per_diem_year / collateral * 100 + Decimal(str(emission_yield))
                row["emissionYield"] = f"{Decimal(str(emission_yield)):.2f} percent"
                row["totalCarry"] = f"{total:.2f} percent on capital"
            out["mintDiem"] = row
    if diem_price and rate and vvv_price:
        market = Decimal(str(diem_price))
        mint = Decimal(str(rate)) * Decimal(str(vvv_price))
        out["breakeven"] = {
            "mintCollateralUsd": f"${mint:.2f}",
            "cheaperCapital": "buy" if market < mint else "mint",
            "difference": f"${abs(mint - market):.2f} per DIEM",
        }
    return out


def next_epoch(now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    delta = tomorrow - now
    return {
        "now": now.isoformat(timespec="seconds"),
        "nextRefresh": tomorrow.isoformat(timespec="seconds"),
        "hoursRemaining": f"{delta.total_seconds() / 3600:.2f}",
        "note": "the allowance resets, it does not accumulate",
    }


def read_billing(key: str, upstream: str = "https://api.venice.ai/api/v1") -> dict:
    if not key:
        raise ValueError("an admin key is needed to read the account")
    request = urllib.request.Request(upstream.rstrip("/") + "/billing/balance",
                                     headers={"Authorization": f"Bearer {key}"},
                                     method="GET")
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read(1_000_000) or b"null")


def reconcile(address: str, key: str | None, chain, billing=read_billing) -> dict:
    """Chain staked DIEM against the account's own epoch allocation."""
    calls = [{"jsonrpc": "2.0", "id": 1, "method": "eth_call",
              "params": [{"to": DIEM_TOKEN, "data": SEL_STAKED_INFOS + address_word(address)},
                         "latest"]}]
    results, source = chain.batch(calls)
    first = results[0] if isinstance(results, list) and results else {}
    raw = (first.get("result") or "0x")[2:]
    words = [raw[i:i + 64] for i in range(0, len(raw), 64)]
    if len(words) != 3:
        return {"address": address, "error": "the DIEM contract returned an unexpected layout"}
    staked, end, cooling = (int(w, 16) for w in words)
    staked_diem = units(staked)
    out = {
        "address": address,
        "source": source,
        "stakedOnChain": f"{staked_diem.normalize():f} DIEM",
        "cooling": f"{units(cooling).normalize():f} DIEM",
        "cooldownEnds": (datetime.fromtimestamp(end, timezone.utc).isoformat(timespec="seconds")
                         if end else "none"),
        "expectedCreditsPerEpoch": f"{credits_for_usd(staked_diem * USD_PER_DIEM_DAY).normalize():f}",
        "epoch": next_epoch(),
    }
    if not key:
        out["verdict"] = "chain only: pass --key with an admin key to read the account"
        return out
    try:
        body = billing(key) or {}
    except Exception as exc:
        out["verdict"] = f"could not read the billing balance: {type(exc).__name__}"
        return out
    balances = body.get("balances") or {}
    allocation = body.get("diemEpochAllocation")
    out["billing"] = {"diem": balances.get("diem"), "usd": balances.get("usd"),
                      "diemEpochAllocation": allocation,
                      "consumptionCurrency": body.get("consumptionCurrency")}
    if allocation is None:
        out["verdict"] = "no epoch allocation: this wallet is not attached to the account"
        return out
    allocated = Decimal(str(allocation))
    difference = staked_diem - allocated
    out["difference"] = f"{difference.normalize():f} DIEM"
    if not staked_diem >= MIN_STAKED_DIEM:
        out["verdict"] = f"below the {MIN_STAKED_DIEM} DIEM minimum, so nothing is spendable"
    elif abs(difference) <= Decimal("0.01"):
        out["verdict"] = "attached: the epoch allocation equals the staked balance"
    elif difference > 0:
        out["verdict"] = ("staked more than allocated: the next epoch should pick it up, "
                          "or the wallet is attached to a different account")
    else:
        out["verdict"] = ("allocated more than is staked: this wallet was staked earlier "
                          "in the epoch, or another wallet feeds the same account")
    return out


def self_test() -> int:
    failures = []

    def check(name, got, want):
        if got != want:
            failures.append(f"{name}: got {got!r}, want {want!r}")

    check("one dollar is one hundred credits", credits_for_usd(1), Decimal(100))
    row = ledger("71.78")
    check("71.78 staked DIEM is 71.78 dollars a day", row["usdPerEpoch"], "71.78")
    check("and 7178 credits a day", row["creditsPerEpoch"], "7178")
    check("that is spendable", row["spendable"], True)
    check("the refresh is the UTC midnight", row["refresh"], "00:00 UTC, unspent does not roll over")

    thin = ledger("0.09")
    check("under the minimum is not spendable", thin["spendable"], False)
    check("and says so", "minimum" in thin["threshold"], True)
    edge = ledger("0.1")
    check("exactly the minimum is spendable", edge["spendable"], True)

    short = ledger("10", spend_credits="2500")
    check("a spend above the allocation is a gap", short["coverage"].startswith("falls through"), True)
    check("the gap is priced", short["gapPerDay"], "1500 credits, 15.00 USD")
    check("and the DIEM that would close it", short["diemNeededForFullCoverage"], "25")
    wide = ledger("40", spend_credits="2500")
    check("a spend under the allocation leaves expiring headroom",
          wide["headroom"], "1500 credits expire unused")

    need = diem_for_spend("5000")
    check("5000 credits a day needs 50 DIEM", need["diemToCover"], "50 DIEM")
    check("which is 18250 dollars a year of usage", need["usdPerYear"], "18250.00")

    assert ledger("0.05")["effectiveCreditsPerEpoch"] == "0"
    assert ledger("0.1")["effectiveCreditsPerEpoch"] == "10"

    bought = yields(diem_price="0.85", rate="467.7", vvv_price="29.79", emission_yield="9.88")
    check("buying is cheaper capital when the market price is below the collateral",
          bought["breakeven"]["cheaperCapital"], "buy")
    minted = yields(diem_price="20000", rate="467.7", vvv_price="29.79")
    check("minting is cheaper capital when the market price is above it",
          minted["breakeven"]["cheaperCapital"], "mint")
    check("a cheap DIEM is reported as a multiple, not a fantasy yield",
          bought["buyDiem"]["usagePerYearPerDollar"], "429.4x the price, if the allowance holds")
    check("the mint route's carry includes the emissions",
          bought["mintDiem"]["totalCarry"], "12.50 percent on capital")
    check("the mint route prices its collateral",
          bought["mintDiem"]["collateralPerDiem"], "$13932.78 of sVVV locked")
    check("the credit yield on that collateral is thin",
          bought["mintDiem"]["creditYield"], "2.62 percent on capital")

    fixed = datetime(2026, 12, 23, 18, 30, tzinfo=timezone.utc)
    boundary = next_epoch(fixed)
    check("the next refresh is the following midnight UTC",
          boundary["nextRefresh"], "2026-12-24T00:00:00+00:00")
    check("with 5.5 hours to go", boundary["hoursRemaining"], "5.50")

    for failure in failures:
        print("FAIL", failure)
    print("self-test:", "the ledger closes" if not failures else f"{len(failures)} failure(s)")
    return 1 if failures else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="The Venice credit ledger, modelled")
    parser.add_argument("--staked", default=None, help="DIEM staked, for the epoch ledger")
    parser.add_argument("--spend", default=None, help="daily spend in credits, to compare")
    parser.add_argument("--need", default=None, help="daily spend in credits, to size the DIEM")
    parser.add_argument("--yields", dest="show_yields", action="store_true",
                        help="cost of a credit by route")
    parser.add_argument("--diem-price", default=None, help="DIEM market price in USD")
    parser.add_argument("--rate", default=None, help="sVVV per DIEM from the mint table")
    parser.add_argument("--vvv-price", default=None, help="VVV price in USD")
    parser.add_argument("--emission-yield", default=None,
                        help="VVV emission yield on locked collateral, percent per year")
    parser.add_argument("--reconcile", action="store_true", help="chain against the account")
    parser.add_argument("--address", default=None)
    parser.add_argument("--key", default=None)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()
    if args.reconcile:
        if not args.address:
            parser.error("--reconcile needs --address")
        print(json.dumps(reconcile(args.address, args.key, Chain(args.key)), indent=2))
        return 0
    out = {}
    if args.staked is not None:
        out["ledger"] = ledger(args.staked, args.spend)
    elif args.spend is not None:
        out["ledger"] = ledger(0, args.spend)
    if args.need is not None:
        out["sizing"] = diem_for_spend(args.need)
    if args.show_yields:
        out["yields"] = yields(args.diem_price, args.rate, args.vvv_price,
                               emission_yield=args.emission_yield)
    if not out:
        out["epoch"] = next_epoch()
        out["rules"] = {
            "fundingOrder": ["DIEM", "earned credits", "bundled credits", "USD"],
            "creditsPerUsd": "100",
            "usdPerDiemPerEpoch": "1",
            "minimumStakedDiem": "0.1",
            "rollover": "none, refreshed at 00:00 UTC",
        }
    print(json.dumps(out, indent=2))
    return 0


class Chain:
    """The app's transport, imported late so this file runs without it."""

    def __init__(self, key: str | None = None):
        import baserpc
        self._rpc = baserpc
        self.key = key

    def batch(self, calls: list) -> tuple:
        return self._rpc.batch(calls, self.key)


if __name__ == "__main__":
    sys.exit(main())
