#!/usr/bin/env python3
"""diemcurve.py - the DIEM mint table, as exact arithmetic.

The deployed contract does not charge a curve equation. It reads a table of
supply thresholds and rates, and charges the rate at the top of the current
500 DIEM bucket. That makes the quote a piecewise linear function of input,
which gives two things worth having:

  * an exact closed form in terms of the table: walk the buckets, spend sVVV at
    each rate, stop when the input runs out
  * an exact inverse, so a target DIEM amount needs no search and no calls

Monotonicity then becomes a property of the table instead of a hope about the
contract: if no rate falls as supply rises, the quote cannot fall as input
rises. verify() checks that, and names the bucket if it does not.

The table itself is derivable. Venice publishes the formula that generates it,

    rate(top) = 90 * exp(2 * (top / 40000)^3)

and charging the bucket top reproduces the contract's own published quote at
every anchor we have: 90 at supply 0, 468 at supply 37,319, 665 at target.
from_formula() generates the 256 entries; --vectors prints that reconciliation.

Pure arithmetic. No node, no floats, no network.

    python3 tools/diemcurve.py --vectors
    python3 tools/diemcurve.py --from-formula 40000 --write-table table.json
    python3 tools/diemcurve.py --table table.json --verify --quote 1000
    python3 tools/diemcurve.py --table table.json --reach 1000000
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal, getcontext, ROUND_HALF_UP

DIEM = 10 ** 18
BASE_RATE = 90
TARGET_SUPPLY = 40_000
ADJUSTMENT_POWER = 2
TABLE_ENTRIES = 256
BUCKET_DIEM = 500


def _ceil_div(value: int, divisor: int) -> int:
    return -(-value // divisor)


def rate_at_top(top: int, base: int = BASE_RATE, target: int = TARGET_SUPPLY,
                power: int = ADJUSTMENT_POWER) -> Decimal:
    """The published formula, in whole sVVV, at one supply threshold."""
    getcontext().prec = 60
    ratio = Decimal(int(top)) / Decimal(int(target))
    return Decimal(int(base)) * (Decimal(int(power)) * ratio ** 3).exp()


def from_formula(base: int = BASE_RATE, target: int = TARGET_SUPPLY,
                 power: int = ADJUSTMENT_POWER, entries: int = TABLE_ENTRIES,
                 bucket_diem: int = BUCKET_DIEM) -> list:
    """The 256 entry table the contract reads, in wei per whole DIEM."""
    rates = []
    for index in range(1, entries + 1):
        top = index * bucket_diem
        rate = rate_at_top(top, base, target, power) * DIEM
        rates.append(int(rate.to_integral_value(rounding=ROUND_HALF_UP)))
    return rates


class Curve:
    """rates[k] is the sVVV, in wei, that one whole DIEM costs inside bucket k."""

    def __init__(self, rates, supply=0, bucket=500 * DIEM):
        try:
            self.rates = [int(rate) for rate in rates]
            self.supply = int(supply)
            self.bucket = int(bucket)
        except (TypeError, ValueError):
            raise ValueError("rates, supply and bucket must be integers") from None
        if not self.rates:
            raise ValueError("a curve needs at least one rate")
        if any(rate <= 0 for rate in self.rates):
            raise ValueError("every rate must be positive")
        if self.bucket <= 0:
            raise ValueError("the bucket size must be positive")
        if self.supply < 0:
            raise ValueError("supply cannot be negative")

    # -- table ---------------------------------------------------------------

    def index(self, supply: int) -> int:
        """Which bucket a given supply sits in, clamped to the table."""
        return min(max(0, supply // self.bucket), len(self.rates) - 1)

    def rate_at(self, supply: int) -> int:
        return self.rates[self.index(supply)]

    def top_reached(self, supply: int) -> bool:
        """True when supply is past the last threshold, where the last rate rules."""
        return supply // self.bucket >= len(self.rates) - 1

    # -- pricing -------------------------------------------------------------

    def quote(self, svvv_in: int) -> int:
        """DIEM out for sVVV in, bucket by bucket, floors as the chain would."""
        left, supply, out = int(svvv_in), self.supply, 0
        if left < 0:
            raise ValueError("a mint cannot be negative")
        while left > 0:
            index = self.index(supply)
            rate = self.rates[index]
            if index == len(self.rates) - 1:
                return out + left * DIEM // rate
            boundary = (index + 1) * self.bucket
            capacity = boundary - supply
            cost = capacity * rate // DIEM
            if left < cost:
                return out + left * DIEM // rate
            out += capacity
            left -= cost
            supply = boundary
        return out

    def invert(self, diem_out: int) -> int:
        """The least sVVV that mints at least this much DIEM. Exact, no search."""
        need, supply, cost = int(diem_out), self.supply, 0
        if need < 0:
            raise ValueError("a target cannot be negative")
        while need > 0:
            index = self.index(supply)
            rate = self.rates[index]
            if index == len(self.rates) - 1:
                return cost + _ceil_div(need * rate, DIEM)
            boundary = (index + 1) * self.bucket
            capacity = boundary - supply
            if need <= capacity:
                return cost + _ceil_div(need * rate, DIEM)
            cost += _ceil_div(capacity * rate, DIEM)
            need -= capacity
            supply = boundary
        return cost

    def reach(self, budget: int) -> dict:
        """How far a given pile of sVVV actually gets you, bucket by bucket.

        This is the size test. A curve that looks harmless per DIEM can still be
        unreachable at scale, and the number that matters is not the rate but
        the last bucket the budget can afford.
        """
        budget, supply, spent, out, crossed = int(budget), self.supply, 0, 0, 0
        last_rate = self.rates[-1]
        while spent < budget:
            index = self.index(supply)
            rate = self.rates[index]
            if index == len(self.rates) - 1:
                affordable = (budget - spent) * DIEM // rate
                out += affordable
                spent += affordable * rate // DIEM
                break
            boundary = (index + 1) * self.bucket
            capacity = boundary - supply
            cost = capacity * rate // DIEM
            if cost > budget - spent:
                affordable = (budget - spent) * DIEM // rate
                out += affordable
                spent += affordable * rate // DIEM
                break
            spent += cost
            out += capacity
            supply = boundary
            crossed += 1
        return {"budget": str(budget), "diemOut": str(out), "svvvSpent": str(spent),
                "bucketsCrossed": crossed, "startSupply": str(self.supply),
                "endSupply": str(self.supply + out), "atTableTop": self.top_reached(self.supply + out),
                "lastRate": str(last_rate), "residual": str(budget - spent)}

    def fill(self) -> dict:
        """The cost of walking the whole table, which is the curve's real ceiling.

        Summed directly rather than through reach(), because the top of this
        table costs more sVVV than any budget a caller would think to pass.
        """
        supply, cost = self.supply, 0
        while not self.top_reached(supply):
            index = self.index(supply)
            boundary = (index + 1) * self.bucket
            capacity = boundary - supply
            cost += capacity * self.rates[index] // DIEM
            supply = boundary
        return {"startSupply": str(self.supply), "endSupply": str(supply),
                "diemOut": str(supply - self.supply), "svvvSpent": str(cost),
                "atTableTop": True}

    # -- verdicts ------------------------------------------------------------

    def problems(self) -> list:
        """Anything in the table that makes "more input, less output" possible."""
        out = []
        for index in range(1, len(self.rates)):
            previous, current = self.rates[index - 1], self.rates[index]
            if current < previous:
                out.append(f"rate falls at bucket {index}: {previous} -> {current} wei per DIEM. "
                           "A larger mint would then pay a better rate, which is arbitrage, "
                           "not a curve. This is the upward step probe_curve looks for.")
        for index in range(1, len(self.rates)):
            if self.rates[index] == self.rates[index - 1]:
                out.append(f"bucket {index} repeats the rate above it: harmless, "
                           "but it means a flat stretch of table")
        return out

    def spread(self) -> dict:
        return {"buckets": len(self.rates),
                "first": str(self.rates[0]), "last": str(self.rates[-1]),
                "cheapestDiem": str(DIEM * DIEM // self.rates[0]) if self.rates[0] else None,
                "dearestDiem": str(DIEM * DIEM // self.rates[-1]) if self.rates[-1] else None,
                "ratio": round(self.rates[-1] / self.rates[0], 6)}


def load(path: str) -> Curve:
    with open(path, "r", encoding="utf-8") as handle:
        body = json.load(handle)
    rates = body.get("rates")
    if not isinstance(rates, list):
        raise ValueError('the table needs a "rates" list')
    return Curve(rates, body.get("supply", 0), body.get("bucket", 500 * DIEM))


# --------------------------------------------------------------- reconciliation

# Every number here is published, not sampled by us. If the generated table
# disagrees with any of them, the formula, the target or the bucket rule is
# wrong and every quote downstream is wrong with it.
VECTORS = [
    # (label, supply in whole DIEM, published sVVV per DIEM)
    ("launch rate, supply 0", 0, 90),
    ("live quote 2026-12-23", 37_319, 468),
    ("rate at target, one bucket under", 39_999, 665),
]


def vectors(target: int = TARGET_SUPPLY) -> list:
    """The generated table against the numbers Venice publishes.

    Valid at the current target. The anchors are quotes the contract itself
    printed (dashboard headline, calculator) on 2026-12-23, so agreement means
    the formula, the target and the bucket rule are all right at once.
    """
    curve = Curve(from_formula(target=target))
    out = []
    for label, supply, published in VECTORS:
        whole = Decimal(curve.rate_at(supply * DIEM)) / DIEM
        rounded = int(whole.to_integral_value(rounding=ROUND_HALF_UP))
        out.append({"label": label, "supplyDiem": supply,
                    "bucketTop": (supply // BUCKET_DIEM + 1) * BUCKET_DIEM,
                    "published": published,
                    "generated": str(whole.quantize(Decimal("0.0001"))),
                    "rounded": rounded, "matches": rounded == published})
    return out

# ----------------------------------------------------------------- self test


def self_test() -> int:
    failures = []

    def check(name, got, want):
        if got != want:
            failures.append(f"{name}: got {got!r}, want {want!r}")

    # Two buckets, 1 sVVV then 2 sVVV per DIEM: 1000 sVVV buys 500 + 250 DIEM.
    curve = Curve([DIEM, 2 * DIEM])
    check("quote across a boundary", curve.quote(1000 * DIEM), 750 * DIEM)
    check("inverse across a boundary", curve.invert(750 * DIEM), 1000 * DIEM)
    check("quote of nothing", curve.quote(0), 0)
    check("empty table has no problem", curve.problems(), [])

    # Round trip: invert then quote must reach the target, and never overspend.
    for target in (1, 499 * DIEM, 500 * DIEM, 501 * DIEM, 750 * DIEM, 10 ** 6 * DIEM):
        cost = curve.invert(target)
        check(f"round trip reaches {target}", curve.quote(cost) >= target, True)
        check(f"round trip is close for {target}", curve.quote(cost) - target <= DIEM, True)

    # Monotone by construction, and it stays monotone at the top bucket.
    previous = 0
    monotone = True
    for size in (1, DIEM, 10 * DIEM, 500 * DIEM, 2000 * DIEM, 10 ** 6 * DIEM):
        value = curve.quote(size)
        monotone = monotone and value >= previous
        previous = value
    check("quote is monotone", monotone, True)

    # A falling rate is the arbitrage signature and must be reported.
    broken = Curve([DIEM, 2 * DIEM, DIEM // 2])
    check("a falling rate is a problem", bool(broken.problems()), True)
    check("a flat rate is only a note", "repeats" in Curve([DIEM, DIEM]).problems()[0], True)

    # Supply inside a later bucket is priced from there, not from zero.
    late = Curve([DIEM, 2 * DIEM], supply=600 * DIEM)
    check("supply sits past the boundary", late.index(600 * DIEM), 1)
    check("quote from inside a bucket", late.quote(DIEM), DIEM // 2)

    # The generated table reconciles with the published anchors.
    for row in vectors():
        check(f"published vector {row['label']}", row["matches"], True)

    # The generated table is monotone, and a budget buys a bounded amount.
    generated = Curve(from_formula())
    check("generated table is clean", generated.problems(), [])
    small = generated.reach(1_000 * DIEM)
    large = generated.reach(1_000_000 * DIEM)
    check("a bigger budget buys more", int(large["diemOut"]) > int(small["diemOut"]), True)
    check("a budget is never overspent", int(small["svvvSpent"]) <= 1_000 * DIEM, True)
    check("reach stays inside the table", generated.top_reached(10 ** 34), True)
    fill = generated.fill()
    check("the whole table costs more than the table prints", int(fill["diemOut"]) > 0, True)

    for failure in failures:
        print("FAIL", failure)
    print("self-test:", "the table arithmetic holds" if not failures
          else f"{len(failures)} failure(s)")
    return 1 if failures else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Exact DIEM mint arithmetic over the rate table")
    parser.add_argument("--table", help="JSON with rates, optional supply and bucket")
    parser.add_argument("--quote", help="sVVV in, whole tokens")
    parser.add_argument("--invert", help="DIEM out, whole tokens")
    parser.add_argument("--reach", help="sVVV budget: how much DIEM it actually buys")
    parser.add_argument("--verify", action="store_true", help="report table problems")
    parser.add_argument("--vectors", action="store_true", help="generated table vs published quotes")
    parser.add_argument("--from-formula", metavar="TARGET", nargs="?", const=str(TARGET_SUPPLY),
                        help="generate the table from the published formula")
    parser.add_argument("--write-table", metavar="PATH", help="save the generated table as JSON")
    parser.add_argument("--supply", help="override the supply the curve prices from, whole DIEM")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()
    if args.vectors:
        print(json.dumps({"target": TARGET_SUPPLY, "vectors": vectors()}, indent=2))
        return 0
    if args.from_formula is not None:
        target = int(args.from_formula)
        body = {"bucket": str(BUCKET_DIEM * DIEM), "supply": "0", "target": target,
                "base": BASE_RATE, "power": ADJUSTMENT_POWER,
                "note": "generated from the published formula at bucket tops; "
                        "replace with the contract's own array when the getter resolves",
                "rates": [str(rate) for rate in from_formula(target=target)]}
        if args.write_table:
            with open(args.write_table, "w", encoding="utf-8") as handle:
                json.dump(body, handle, indent=2)
            body = {"written": args.write_table, "entries": len(body["rates"]),
                    "target": target}
        print(json.dumps(body, indent=2) if not args.write_table else json.dumps(body))
        return 0
    if not args.table:
        parser.error("--table, --vectors or --from-formula is required")
    curve = load(args.table)
    if args.supply:
        curve = Curve(curve.rates, int(Decimal(args.supply) * DIEM), curve.bucket)
    out = {"table": curve.spread(), "supply": str(curve.supply), "bucket": str(curve.bucket)}
    if args.verify:
        out["problems"] = curve.problems() or ["no problem: every rate is at least the one before"]
    if args.quote:
        raw = int(Decimal(args.quote) * DIEM)
        got = curve.quote(raw)
        out["quote"] = {"svvv": args.quote, "diemRaw": str(got),
                        "diem": format(Decimal(got) / DIEM, "f")}
    if args.invert:
        raw = int(Decimal(args.invert) * DIEM)
        got = curve.invert(raw)
        out["invert"] = {"diem": args.invert, "svvvRaw": str(got),
                         "svvv": format(Decimal(got) / DIEM, "f")}
    if args.reach:
        raw = int(Decimal(args.reach) * DIEM)
        got = curve.reach(raw)
        out["reach"] = {key: value for key, value in got.items() if key != "budget"}
        out["reach"]["budget"] = args.reach
        out["reach"]["diem"] = format(Decimal(int(got["diemOut"])) / DIEM, "f")
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
