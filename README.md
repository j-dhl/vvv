# Venice Deck

The `Contents/` tree of a local macOS client for the Venice API. See
[Contents/Resources/README.md](Contents/Resources/README.md) for what it does, how to
run it, and the licence and attribution notes.

- `Contents/Resources/` is the application: a loopback Python server, a static page,
  and a `tools/` directory of read-only Base contract tooling.
- `Contents/MacOS/VeniceDeck` is the bash launcher. A fresh clone needs
  `chmod +x Contents/MacOS/VeniceDeck` before the bundle will open.
- Keys and state never live in this tree: the server reads keys from the macOS
  Keychain or a local vault file and keeps state in `~/.venice-deck`.

Not affiliated with, endorsed by, or derived from Venice AI, Inc.
