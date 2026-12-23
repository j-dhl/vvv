#!/usr/bin/env python3
"""target.py - a wanted DIEM amount, turned into the least sVVV that mints it.

The app has always planned forward: you name an sVVV amount and the contract
answers with DIEM. A person arrives with the other question, "I want 72 DIEM",
and answering it by hand means searching the curve. The inverse exists and is
exact, `diemcurve.Curve.invert`, so there is nothing to search.

What this module adds is the part that makes such a plan safe to sign:

  * the curve is built from the buckets the contract itself returned, with the
    live total supply as the anchor, so the estimate does not come from a
    shipped file that may have drifted
  * the estimate is then put back through the contract's own quote, and when
    the contract says it would mint less than the target, the input is raised
    by the marginal rate and asked again, a bounded number of times
  * a target the curve cannot reach inside the buckets that were read is
    refused rather than guessed
  * the guard handed to the transaction is the target itself, not a slippage
    band around an estimate, because the amount wanted is the amount wanted

Pure arithmetic over an object with the Curve interface. No node, no network,
so the whole thing is testable offline.

    python3 tools/target.py --self-test
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

ONE = 10 ** 18


class TargetError(ValueError):
    """A target that cannot be planned honestly."""


def _ceil_div(value: int, divisor: int) -> int:
    return -(-int(value) // int(divisor))


def buckets_to_read(bucket: int, supply: int, want: int) -> dict:
    """Which buckets a target can touch, so the plan reads only those.

    A target of 72 DIEM from a supply of zero touches one bucket; the same
    target from the top of the table touches the last one. Reading the window
    rather than all 256 entries is what keeps a reverse plan at a handful of
    calls instead of five hundred.
    """
    try:
        bucket, supply, want = int(bucket), int(supply), int(want)
    except (TypeError, ValueError):
        raise TargetError("bucket, supply and target must be integers") from None
    if bucket <= 0:
        raise TargetError("the bucket size must be positive")
    if supply < 0 or want <= 0:
        raise TargetError("a target must be positive and the supply cannot be negative")
    index = supply // bucket
    span = want // bucket + 2
    return {"index": index, "span": max(1, int(span))}


def least_svvv_for_diem(curve, want: int, quote=None, repairs: int = 4) -> dict:
    """The least sVVV that mints at least `want` DIEM, arbitrated with `quote`.

    `curve` is a `diemcurve.Curve` or anything with the same invert, rate_at,
    supply and bucket attributes. `quote`, when given, is called with an sVVV
    amount and returns what the contract says it would mint, which is the only
    number that decides whether the plan is worth signing.
    """
    try:
        want = int(want)
    except (TypeError, ValueError):
        raise TargetError("the target must be an integer amount in wei") from None
    if want <= 0:
        raise TargetError("the target must be positive")

    try:
        svvv = int(curve.invert(want))
    except TargetError:
        raise
    except Exception as exc:
        raise TargetError(f"the curve cannot invert {want} wei of DIEM: {exc}") from None
    if svvv <= 0:
        raise TargetError("the inverse returned a zero sVVV amount, so the curve is not usable")

    out = {"want": want, "svvv": svvv, "guard": want, "rounds": 1,
           "contract": None, "repaired": False, "excess": None}
    if quote is None:
        return out

    rounds = 0
    got = None
    while rounds < max(1, int(repairs)):
        rounds += 1
        got = int(quote(svvv))
        if got >= want:
            out.update(svvv=svvv, contract=got, rounds=rounds, excess=got - want)
            return out
        # The contract minted less than the curve predicted. Price the gap at
        # the marginal rate the quote itself reached, and ask again.
        try:
            rate = int(curve.rate_at(curve.supply + got))
        except Exception as exc:
            raise TargetError(f"cannot price the shortfall: {exc}") from None
        if rate <= 0:
            raise TargetError("the marginal rate is not positive, so the shortfall cannot be priced")
        bump = max(1, _ceil_div((want - got) * rate, ONE))
        svvv += bump
        out["repaired"] = True
        out["rounds"] = rounds

    raise TargetError(
        f"the contract still mints less than the target after {rounds} rounds: "
        f"asked for {want} wei, last quote gave {got} wei")


# ----------------------------------------------------------------- self test

class FakeCurve:
    """A curve with one rate and a known inverse, so the arithmetic is visible."""

    def __init__(self, rate: int, supply: int = 0, bucket: int = 500 * ONE):
        self.rate = int(rate)
        self.supply = int(supply)
        self.bucket = int(bucket)
        self.inverted = []

    def invert(self, want: int) -> int:
        self.inverted.append(int(want))
        return _ceil_div(int(want) * self.rate, ONE)

    def rate_at(self, supply: int) -> int:
        return self.rate


def self_test() -> int:
    failures = []

    def check(name, got, want):
        if got != want:
            failures.append(f"{name}: got {got!r}, want {want!r}")

    def raises(name, function, needle=""):
        try:
            function()
        except TargetError as exc:
            if needle and needle not in str(exc):
                failures.append(f"{name}: the message did not name {needle!r}: {exc}")
            return
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{name}: raised {type(exc).__name__}, not TargetError: {exc}")
            return
        failures.append(f"{name}: did not raise")

    rate = 468 * ONE
    want = 72 * ONE

    # 1. the contract agrees with the curve first time
    curve = FakeCurve(rate)
    plan = least_svvv_for_diem(curve, want, quote=lambda svvv: svvv * ONE // rate)
    check("inverse used", curve.inverted, [want])
    check("one round", plan["rounds"], 1)
    check("no repair", plan["repaired"], False)
    check("guard is the target", plan["guard"], want)
    check("contract agreed", plan["contract"], want)
    check("no excess", plan["excess"], 0)
    check("svvv", plan["svvv"], 72 * 468 * ONE)

    # 2. the contract floors and comes up short: one bump at the marginal rate
    calls = []

    def short_once(svvv):
        calls.append(svvv)
        return want - 1 if len(calls) == 1 else want

    curve = FakeCurve(rate)
    plan = least_svvv_for_diem(curve, want, quote=short_once)
    check("repaired", plan["repaired"], True)
    check("two rounds", plan["rounds"], 2)
    check("bump is one DIEM wei at the rate", plan["svvv"], 72 * 468 * ONE + 468)
    check("repaired quote clears", plan["contract"], want)
    check("the guard never moved", plan["guard"], want)

    # 3. a contract that never clears is refused, and says both numbers
    raises("always short",
           lambda: least_svvv_for_diem(FakeCurve(rate), want, quote=lambda svvv: want // 2),
           "still mints less")

    # 4. rounding in our favour is accepted and reported
    plan = least_svvv_for_diem(FakeCurve(rate), want, quote=lambda svvv: want + 5)
    check("excess reported", plan["excess"], 5)
    check("accepted in one round", plan["rounds"], 1)

    # 5. arithmetic the curve cannot do is refused, not guessed
    class Broken(FakeCurve):
        def invert(self, want):
            raise ValueError("supply beyond the last bucket")

    raises("unreachable", lambda: least_svvv_for_diem(Broken(rate), want), "cannot invert")

    # 6. nonsense targets
    raises("zero target", lambda: least_svvv_for_diem(FakeCurve(rate), 0), "positive")
    raises("negative target", lambda: least_svvv_for_diem(FakeCurve(rate), -1), "positive")

    # 7. the marginal rate is read at the supply the quote reached, not at zero
    class SupplyCurve(FakeCurve):
        def rate_at(self, supply):
            self.seen = supply
            return self.rate

    curve = SupplyCurve(rate, supply=10 * ONE)
    asks = []

    def short_then_fine(svvv):
        asks.append(svvv)
        return want - 10 if len(asks) == 1 else want

    least_svvv_for_diem(curve, want, quote=short_then_fine)
    check("rate read at the reached supply", curve.seen, 10 * ONE + want - 10)

    # 8. the bucket window
    check("window from zero", buckets_to_read(500 * ONE, 0, 72 * ONE), {"index": 0, "span": 2})
    check("window mid table", buckets_to_read(500 * ONE, 12_300 * ONE, 72 * ONE),
          {"index": 24, "span": 2})
    check("window for a large target", buckets_to_read(500 * ONE, 0, 4_000 * ONE),
          {"index": 0, "span": 10})
    check("window at least one bucket", buckets_to_read(500 * ONE, 0, 1),
          {"index": 0, "span": 2})
    raises("zero bucket", lambda: buckets_to_read(0, 0, want), "bucket size")
    raises("zero want", lambda: buckets_to_read(500 * ONE, 0, 0), "positive")

    for failure in failures:
        print("FAIL", failure)
    print("self-test:", "a target is a plan" if not failures else f"{len(failures)} failure(s)")
    return 1 if failures else 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--self-test" in argv:
        return self_test()
    print(__doc__.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
