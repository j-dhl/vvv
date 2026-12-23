#!/usr/bin/env python3
"""One command that checks every layer of Venice Deck.

    python3 tools/qa.py

It compiles the Python, runs the unit tests, and sanity-checks the frontend
against the server: every element the page reaches for must exist, every
endpoint it calls must be routed, and no file may carry a tab. It exits non-zero
on the first class of failure, so it works in a pre-commit hook or by hand.

Nothing here touches the network.
"""

from __future__ import annotations

import py_compile
import re
import subprocess
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True  # leave no __pycache__ inside the bundle

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / "ui"
problems: list[str] = []


def set_root(path: str) -> None:
    """Point every check at another tree, so the checker itself can be tested."""
    global ROOT, UI
    ROOT = Path(path).resolve()
    UI = ROOT / "ui"


def step(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + ("" if ok or not detail else f"  ({detail})"))
    if not ok:
        problems.append(name)


def check_compile() -> None:
    print("\nPython")
    modules = (sorted(p for p in ROOT.glob("*.py"))
               + sorted((ROOT / "tools").glob("*.py"))
               + sorted((ROOT / "tests").glob("*.py")))
    bad = []
    for path in modules:
        try:
            py_compile.compile(str(path), doraise=True, cfile=str(ROOT / ".qa.pyc"))
        except py_compile.PyCompileError as exc:
            bad.append(f"{path.name}: {str(exc).splitlines()[-1][:120]}")
    step(f"{len(modules)} modules compile", not bad, "; ".join(bad))


def check_tests() -> None:
    print("\nTests")
    sys.path.insert(0, str(ROOT))
    suite = unittest.TestLoader().discover(str(ROOT / "tests"), pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=0, stream=open("/dev/null", "w")).run(suite)
    step(f"{result.testsRun} unit tests", result.wasSuccessful(),
         f"{len(result.failures)} failures, {len(result.errors)} errors"
         if not result.wasSuccessful() else "")


def check_frontend() -> None:
    print("\nFrontend against the server")
    html = (UI / "index.html").read_text("utf-8")
    script = (UI / "app.js").read_text("utf-8")
    server = (ROOT / "server.py").read_text("utf-8")

    ids = set(re.findall(r'\bid="([^"]+)"', html))
    wanted = set(re.findall(r"(?:\$|querySelector)\(\s*'#([A-Za-z][\w-]*)'", script))
    missing = sorted(wanted - ids)
    step(f"{len(wanted)} element ids the page uses exist", not missing, ", ".join(missing))

    routes = set(re.findall(r'\("(?:GET|POST|DELETE)", "([^"]+)"\)', server))
    called = set()
    # api() for JSON, fetch() for the streaming chat; template paths lose their
    # ${...} tail so they compare against the route pattern.
    for path in re.findall(r"""(?:api|fetch)\(\s*['"`](/api/[^'"`\s]*)""", script):
        head = re.split(r"[?$#]", path)[0].rstrip("/")
        called.add(head or path)
    unrouted = sorted(called - routes)
    step(f"{len(called)} called endpoints are routed", not unrouted, ", ".join(unrouted))

    # /health is polled by the launcher, not the page.
    shell_only = {"/health"}
    unused = sorted(routes - called - shell_only)
    step("no route is dead code", not unused, "unreferenced: " + ", ".join(unused))

    tabs = [p.name for p in [*ROOT.glob("*.py"), *UI.glob("*.js"), *UI.glob("*.css"),
                             *(ROOT / "tools").glob("*.py"),
                             *(ROOT / "tests").glob("*.py")] if "\t" in p.read_text("utf-8")]
    step("no file contains a tab", not tabs, ", ".join(tabs))

    for tag in ("div", "button", "span"):
        opened = len(re.findall(rf"<{tag}\b(?![^>]*/>)", html))
        closed = len(re.findall(rf"</{tag}>", html))
        step(f"{tag} tags balanced", opened == closed, f"{opened} open, {closed} closed")


def main() -> int:
    args = sys.argv[1:]
    if "--root" in args:
        set_root(args[args.index("--root") + 1])
    print(f"Venice Deck QA  {ROOT}")
    check_compile()
    check_tests()
    check_frontend()
    leftover = ROOT / ".qa.pyc"
    if leftover.exists():
        leftover.unlink()
    print()
    if problems:
        print(f"{len(problems)} check(s) failed: " + "; ".join(problems))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
