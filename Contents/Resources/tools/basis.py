#!/usr/bin/env python3
"""basis.py - is a burn refunded at the current rate, or at what you paid?

This settles, from the published event log alone, whether rate moves can be
turned into value. Two adjacent rows of the same log answer it:

  * a mint pays the live table rate, so every mint today implies the same
    number
  * a burn returns sVVV. If that return used the live rate too, every burn
    would imply the same number as the mints

If the burns spread instead, the escrow is a per-position ledger: each mint
records its own cost and a burn returns that cost, not the current price. That
kills the obvious vector (mint at a low rate, burn at a high one) without
needing a node, and it tells you what the probe should try next.

Amounts in the public log are printed to two decimals, so every implied rate
comes out as an interval, not a point. The intervals are what the verdict uses.

    python3 tools/basis.py
    python3 tools/basis.py --json
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal

DIEM = 10 ** 18
DP = Decimal("0.005")          # half of the two decimals the log prints
LIVE_RATE = Decimal("468")     # contract's own quote, 2026-12-23
MIN_DIEM = Decimal("0.10")     # below this the print rounding swamps the rate

# (kind, DIEM amount as printed, sVVV moved, supply after)
ROWS = [
    ("burn", "0.16", 59, 37319),
    ("mint", "0.22", 104, 37319),
    ("mint", "0.04", 20, 37319),
    ("burn", "1.01", 444, 37319),
    ("burn", "0.02", 10, 37320),
    ("burn", "0.05", 12, 37320),
    ("burn", "0.01", 3, 37320),
    ("burn", "0.17", 106, 37320),
    ("mint", "0.07", 33, 37320),
    ("burn", "0.71", 379, 37320),
    ("burn", "0.01", 4, 37321),
    ("mint", "0.01", 4, 37321),
    ("burn", "0.02", 11, 37321),
    ("mint", "0.11", 50, 37321),
    ("mint", "0.21", 100, 37320),
    ("burn", "0.76", 211, 37320),
    ("mint", "0.04", 17, 37321),
    ("burn", "1.00", 286, 37321),
    ("burn", "0.05", 32, 37321),
]


def intervals(rows=ROWS) -> list:
    """Implied sVVV per DIEM for each row, widened by the print rounding."""
    out = []
    for kind, amount, moved, supply in rows:
        center = Decimal(amount)
        if center <= 0:
            continue
        low = Decimal(moved) / (center + DP)
        high = Decimal(moved) / (center - DP)
        out.append({"kind": kind, "diem": amount, "svvv": moved, "supply": supply,
                    "low": float(low.quantize(Decimal("0.01"))),
                    "high": float(high.quantize(Decimal("0.01")))})
    return out


def summarise(rows=ROWS) -> dict:
    """Separate the refund rule using only rows large enough to imply a rate."""
    rows = intervals(rows)
    big = [row for row in rows if Decimal(row["diem"]) >= MIN_DIEM]
    mints = [row for row in big if row["kind"] == "mint"]
    burns = [row for row in big if row["kind"] == "burn"]

    def band(group):
        if not group:
            return None
        return {"low": min(row["low"] for row in group),
                "high": max(row["high"] for row in group),
                "count": len(group)}

    mint_band, burn_band = band(mints), band(burns)
    outside = [row for row in burns if mint_band and
               (row["high"] < mint_band["low"] or row["low"] > mint_band["high"])]
    ratio = (burn_band["high"] / burn_band["low"]) if burn_band else 1.0
    verdict, detail = "inconclusive", "the log is too short to separate the two refund rules"
    if mint_band and burn_band:
        if len(outside) >= 2 and ratio > 1.5:
            verdict = "path dependent"
            detail = (f"{len(outside)} of {len(burns)} large burns imply a rate outside the "
                      f"mint band ({mint_band['low']}..{mint_band['high']}), spread {ratio:.2f}x. "
                      "Each burn returns what its own mint paid, so waiting for a rate move "
                      "does not turn into value: the escrow is a per-position ledger")
        elif not outside:
            verdict = "single rate"
            detail = ("burns imply the same rate as mints, so a burn is refunded at the live "
                      "rate; a rate move would then reprice every open position at once")
    return {"liveRate": float(LIVE_RATE), "sizeFloor": float(MIN_DIEM),
            "mints": mint_band, "burns": burn_band,
            "outsideMintBand": len(outside), "burnSpread": round(ratio, 3),
            "mintsConsistentWithLive": f"{len([r for r in mints if r['low'] <= float(LIVE_RATE) <= r['high']])}/{len(mints)}",
            "verdict": verdict, "detail": detail, "rows": rows,
            "note": "printed amounts are two decimals, so a rate is an interval; the "
                    "probe's wei level quotes replace these with exact numbers"}


def self_test() -> int:
    failures = []

    def check(name, got, want):
        if got != want:
            failures.append(f"{name}: got {got!r}, want {want!r}")

    # A row that paid the live rate must produce an interval containing it.
    rows = intervals([("mint", "0.22", 104, 37319)])
    check("mint interval contains the published quote",
          rows[0]["low"] <= float(LIVE_RATE) <= rows[0]["high"], True)
    wide = intervals([("burn", "0.01", 3, 0)])[0]
    narrow = intervals([("burn", "1.00", 300, 0)])[0]
    check("a small amount implies a wider interval",
          (wide["high"] - wide["low"]) > (narrow["high"] - narrow["low"]), True)
    check("the size floor keeps small rows out of the band",
          summarise([("mint", "1.00", 468, 0), ("burn", "0.01", 3, 0)])["burns"], None)

    # Two burns at the same live rate would read as a single rate; one cheap
    # and one dear must read as path dependent.
    same = summarise([("mint", "1.00", 468, 0), ("burn", "1.00", 468, 0)])
    check("a matching burn is a single rate", same["verdict"], "single rate")
    spread = summarise([("mint", "1.00", 468, 0), ("burn", "1.00", 286, 0),
                        ("burn", "1.00", 640, 0)])
    check("a spread reads as path dependent", spread["verdict"], "path dependent")

    # The shipped sample has to keep the verdict it was chosen for.
    sample = summarise()
    check("sample verdict", sample["verdict"], "path dependent")
    check("every large mint is near the live rate", sample["mints"]["low"] > 420, True)
    check("the live quote fits every large mint", sample["mintsConsistentWithLive"],
          f"{sample['mints']['count']}/{sample['mints']['count']}")

    for failure in failures:
        print("FAIL", failure)
    print("self-test:", "the refund rule is readable from the log" if not failures
          else f"{len(failures)} failure(s)")
    return 1 if failures else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Mint rate vs burn refund, from published events")
    parser.add_argument("--json", action="store_true", help="raw rows as well as the verdict")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    report = summarise()
    if not args.json:
        report = {key: value for key, value in report.items() if key != "rows"}
        report["rows"] = [f"{row['kind']} {row['diem']} DIEM -> {row['svvv']} sVVV "
                           f"(rate {row['low']}..{row['high']})" for row in intervals()]
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
