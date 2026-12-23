# Venice Deck 2.7

A local desktop client for the Venice API on macOS. Requests go out through an API
key that belongs to you, so usage bills to your own account credits. The key lives in
the macOS Keychain and is only used server-side; the page never sees it.

The server binds `127.0.0.1` and refuses any request whose `Host` or `Origin` is not
the local origin, so neither a web page nor another machine can drive it.

## What it does that a plain client does not

- **Conversations persist.** Every turn is written to `~/.venice-deck/state.json` as it
  streams, so reloading or relaunching keeps your history. Rename (double-click a chat
  in the rail), delete, or export a chat to Markdown from the header.
- **Local token authority with caps.** Mint `owner` / `admin` / `user` tokens that carry
  an expiry, a total use limit, a **per-day cap**, and an optional model allowlist.
  Revoke by id. Caps are enforced server-side before any upstream request is made.
- **Usage accounting on this machine.** Requests, tokens in and out, and average latency
  for today, from this app's own traffic.
- **Credit, broken down and cross-checked.** Settings reads `/billing/balance` on your own
  ADMIN key (account wallet: DIEM left, USD, bundled, earned, epoch allocation, billing
  currency, can-consume) and `/api_keys/rate_limits` on any key (per-key DIEM/USD/bundled
  balances and the exact `nextEpochBegins` boundary). It computes used-this-epoch and a
  countdown to the refresh, reads staked DIEM straight from the Diem contract's
  `stakedInfos`, and prints a linkage verdict: staked DIEM on Base should equal the
  account's epoch allocation; staked-but-unallocated means the wallet is not attached to
  the account. Spend order is DIEM, earned, bundled, USD; 1 staked DIEM is $1 per day,
  refreshed 00:00 UTC, no rollover, 0.1 staked minimum. Chat replies also surface the
  live `x-venice-balance-diem` header Venice sends on every inference response. The
  `/billing/usage-history` ledger is folded into a 7-day daily spend breakdown with a
  top-model ranking, and the on-chain card reports the live Mint Rate by quoting
  `getDiemAmountOut` for exactly 1 sVVV.
- **On-chain wallet reads.** Paste the Base address that holds your VVV or DIEM and
  the app reports VVV, sVVV, DIEM and ETH at the latest block, plus how far the staked
  position is from the 100 VVV Venice Pro mark. sVVV needs no separate address: the
  staking contract `0x321b…340Ff` is itself the sVVV ERC-20, so `balanceOf` on it is the
  staked position. Only `balanceOf` and `decimals` are called: no private key, no
  signature, no write. Reads go through Venice's own Base RPC proxy first and fall back
  to a public Base node.
- **The funding chain, stated plainly.** VVV is the liquid token; staking it credits
  sVVV; locking sVVV at the Mint Rate mints DIEM; staking DIEM gives $1 of API credit per
  DIEM per day, refreshed 00:00 UTC. The read-only card performs none of them. The Funding PoC
  card can build and submit them through your injected wallet, which keeps private keys outside
  Venice Deck.
- **What your stake would mint.** Beyond balances, the card asks the contract itself:
  `getDiemAmountOut(uint256)` on the staking contract quotes how much DIEM your unlocked
  sVVV would mint, and the card turns that quote into a dollars-per-day figure. It also
  splits sVVV into unlocked and locked (`balanceOfUnlocked`), reports the protocol total
  (`totalLockedStakedVVV`), and reads any pending unstake from `stakes(address)`.
  Selectors are derived from the verified `StakingV2` implementation and were checked
  against 4byte.directory, and two guards keep the display honest: an unlocked figure
  above the balance, or an unstake date outside a 30-day window, is reported as unknown
  rather than printed as fact.
- **Funding PoC with wallet signing.** Settings can build owner-only transaction plans for
  VVV staking, DIEM minting and staking, DIEM burning, and both unstake flows. Every plan
  states what you receive for the entered amount: staking and burning are 1:1, minting quotes
  the contract, staked DIEM is $1/day of credit, and unstakes pay out their cooldown amount.
  Select an action, build the plan, then approve each transaction in an injected EIP-1193
  wallet on Base. The app simulates transactions with `eth_call` before signing, waits for
  receipts, and never receives a private key or seed phrase.
- **Wallet-linked API keys.** The same wallet can sign Venice's short-lived `personal_sign`
  challenge to mint an INFERENCE or ADMIN key, with an optional per-epoch DIEM consumption cap
  (Venice's `consumptionLimit`). The minted key goes directly into the existing Keychain vault
  and is not displayed in the page.
- **x402 wallet rail.** The third billing rail: prepaid USDC on Base, scoped to the wallet
  rather than an account. Settings reads `GET /x402/balance/{address}` by building Venice's spec
  SIGN-IN-WITH-X proof in the page (fresh single-use nonce, five-minute validity, `eip191`
  signature over the EIP-4361 message), signing it with the injected wallet, and relaying it
  through the local server. No private key, no transaction, no account needed.
- **Venice account sign-in.** Settings links to venice.ai's own wallet sign-in: signing in there
  with the same wallet attaches its staked DIEM credit to the Venice account, and API keys from
  that account bill to it. The sign-in runs on venice.ai's page, which builds the SIWE message
  and sets the session cookie first-party; a localhost page is cross-origin to venice.ai and
  cannot carry Venice's CSRF cookie, so the deck deliberately does not sign in on Venice's behalf.
- **Owner console.** A scoped diagnostics and maintenance panel for the owner session: build,
  port, uptime, state counts, a tail of the server log, an upstream probe, model-cache reset,
  stat and audit pruning, a redacted state export (secrets, session and token values are
  stripped), a server restart that reloads edited code without relaunching the app, bulk token
  revocation and bulk chat deletion. Every action is a fixed, audited command; the app
  deliberately exposes no shell.
- **Key removal.** Settings can remove the inference or admin key from the Keychain, not just
  replace it.
- **Key probing.** Saving a key makes one cheap call to Venice and reports whether it was
  accepted, so a bad key is caught at save time rather than mid-conversation.
- **Streaming that survives hiccups.** A 429 or 5xx from Venice is retried once with a
  short backoff before any bytes reach the window.
- **Model metadata and prices.** The picker shows display names with context size and, when
  Venice publishes them, input/output prices per 1M tokens. Each chat reply estimates its own
  cost from the token counts and the current model's price sheet.

## Code layout

| File | Job |
| --- | --- |
| `server.py` | Loopback HTTP server: routing, token authority, key vault, owner console, chat streaming. |
| `baserpc.py` | The one Base JSON-RPC transport: addresses, ABI selectors, encoders, batching, and the meter that prices what the node billed. |
| `chain.py` | Read-only wallet state: balances, staked DIEM, the Mint Rate quote, cooldowns. |
| `funding.py` | Unsigned transaction plans, the `receive` quote for each action, receipts. |
| `tools/target.py` | The mint table run backwards: the least sVVV that mints a wanted DIEM, and the bucket window it needs. |
| `ui/` | The page: `index.html`, `style.css`, `app.js`. No build step, no bundler. |

`baserpc.py` exists because `chain.py` and `funding.py` used to carry their own copy of
the selectors and their own batch client, and the two copies disagreed about what a null
result meant. One definition means one behaviour: a well-formed node answer is
authoritative, even when it carries a per-call error, so a revert reason is never lost by
failing over to another node. Only transport trouble moves to the next node.

## Checking your work

```bash
cd ~/Applications/VeniceDeck.app/Contents/Resources
python3 tools/qa.py          # compiles, runs the tests, checks the page against the server
python3 tests/test_core.py   # the unit tests on their own, verbosely
```

`tools/qa.py` fails if any module does not compile, any unit test fails, the page
references an element id that `index.html` does not define, or the page calls an endpoint
the server does not route. Those last two are the drift that silently breaks a button
after a refactor. It takes `--root PATH` if you want to point it at another tree.

The tests replace `baserpc.post` with a fixture node, so they never touch the network and
finish in milliseconds. They cover the encoders, the failover rules, billing flattening,
the wallet read guards, every funding branch and the amount parser.

## Landing a staked DIEM amount

`tools/land.py` resolves one amount into the complete route and prints the calldata for
each leg, so the numbers never have to be typed by hand:

```bash
cd ~/Applications/VeniceDeck.app/Contents/Resources
python3 tools/land.py --address 0xYourBaseAddress --usdt 1000000 --price 29.79
python3 tools/land.py --address 0xYourBaseAddress --diem 72
python3 tools/land.py --address 0xYourBaseAddress --svvv 33600 --simulate
python3 tools/land.py --verify --address 0xYourBaseAddress --key ADMIN_KEY
```

The route is `approve VVV -> stake VVV -> mint DIEM -> stake DIEM`, with the approval
dropped when the allowance already covers the stake. The mint leg quotes
`getDiemAmountOut` for its own amount, so the DIEM that gets staked is the contract's
answer, and `minOut` is that quote less `--slippage` basis points (100 by default).

Chain reads work without a key through `mainnet.base.org`; the Venice RPC proxy is used
when one is passed. `--simulate` replays every leg as `eth_call` before you open a
wallet. `--verify` compares staked DIEM with the account's `diemEpochAllocation` and
prints `attached`, or says what is missing. The tool never signs and never sends.

## Mapping the surface

`tools/surface.py` lists every callable on the three contracts with the gate in front of
it, and reads the live state the app never shows:

```bash
cd ~/Applications/VeniceDeck.app/Contents/Resources
python3 tools/surface.py --list          # 74 functions, four gates
python3 tools/surface.py --levers        # the 18 gated writes, none with a timelock
python3 tools/surface.py --roles         # MINTER_BURNER_ROLE and the zero admin word
python3 tools/surface.py --read --address 0xYourBase
python3 tools/surface.py --econ --price 29.79 --supply 113400000 --locked 17450000
```

Selectors are derived from the signature at run time, not copied, and the self test
recomputes the 22 the rest of `tools/` already used. `--read` is one batch of 23 calls
for an address: the owner, the emission rate, both Venice cuts, both cooldown clocks, the
reward accumulators, your own stakes and your pending VVV. `--econ` turns the emission
rate into the two rates that matter, `14M(1-v)/S` unlocked and 0.8 of that locked, which
is what the sVVV behind a DIEM position actually earns.

## Naming the holders

`tools/roles.py` answers the question the gate inventory leaves open: which addresses
actually hold the roles, and which Safe owns the staking proxy. AccessControl here has no
enumerator, so the answer is rebuilt from the one record that cannot be edited, the
`RoleGranted`, `RoleRevoked`, `RoleAdminChanged`, `OwnershipTransferred` and `Upgraded`
logs, and then every holder is confirmed with `hasRole`:

```bash
cd ~/Applications/VeniceDeck.app/Contents/Resources
python3 tools/roles.py --scan
python3 tools/roles.py --scan --from 20000000 --key ADMIN_KEY
python3 tools/roles.py --check 0xSomeAddress
python3 tools/roles.py --impl
```

The verdict is one of `closed` (only the staking contract mints DIEM, so the mint table is
the only path), `open` (some other address can mint DIEM with no curve and no ceiling),
`no minter`, or `unresolved` when the scan was partial or the token disagreed with its own
log. `--impl` compares the proxy's ERC-1967 logic slot with the verified `StakingV2`.
The scan finds the deployment block by bisection, then adapts the log range to what the
node allows, refuses to trust a full page, and stops at `--max-calls` rather than
returning a short history as if it were complete. It prints how many calls and credits it
spent. Nothing here signs or sends.

## Reading the credit ledger

`tools/credits.py` is the account side of the same map. It models how a staked DIEM
balance becomes spendable credits, sizes a position against real usage, and checks what
Venice actually reports for an address:

```bash
cd ~/Applications/VeniceDeck.app/Contents/Resources
python3 tools/credits.py                       # the rules and the next refresh
python3 tools/credits.py --staked 72 --spend 9000
python3 tools/credits.py --need 5000
python3 tools/credits.py --yields --rate 467.668 --vvv-price 29.79
python3 tools/credits.py --reconcile --address 0xYourBaseAddress --key ADMIN_KEY
```

The ledger is short: one staked DIEM is one dollar of the epoch, a dollar is 100 credits,
so credits per epoch are 100 times the staked DIEM, refreshed at 00:00 UTC with no
rollover, spent in the order DIEM, earned, bundled, USD. Nothing on the client side is an
input. `--staked` with `--spend` shows the shortfall for that usage and the DIEM that would
close it; `--need` goes the other way and sizes a position from a daily spend target.
`--yields` prices one credit by route, from the mint table or from the market.
`--reconcile` reads `stakedInfos` on chain and `diemEpochAllocation` from
`/api/v1/billing/balance`, then returns a verdict: `attached`, `staked more than
allocated`, `allocated more than is staked`, `no epoch allocation`, `below the 0.1 DIEM
minimum`, or a note that the billing side could not be read. It is read only and never
writes a balance.

## Asking for an amount, backwards

Every plan so far runs forward: name an sVVV amount and the contract answers with DIEM.
The other question, "mint me exactly 72 DIEM", is the one a person arrives with, and it
used to mean guessing at the mint box until the quote came close. `tools/target.py`
inverts the curve instead, and the funding panel offers it as **Mint an exact DIEM
amount**:

```bash
cd ~/Applications/VeniceDeck.app/Contents/Resources
python3 tools/target.py --self-test
```

The plan reads only the buckets the target can reach. It anchors the curve at the live
DIEM total supply, shifts the slice so its first entry is the bucket the supply is
sitting in, and pulls just those rates. A 72 DIEM target from a 12,340 DIEM supply is two
rate reads and one confirming quote, not 256 entries. Past 32 buckets the plan refuses
and asks for the target in steps, because quoting a curve the target will have moved by
the time it reaches the far end is not a plan, it is a guess with calldata.

The guard is the target itself. A forward mint sets `minOut` to a quote less a slippage
band; a reverse mint already knows the number it wants, so `minOut` is that number and
the slippage field is disabled for the action. When the contract's own quote floors a wei
short of the target, `least_svvv_for_diem` prices the gap at the marginal rate the quote
reached, raises the input, and asks again, up to four rounds. If it still comes up short
the plan is refused with both numbers rather than signed at a discount. If the target
costs more unlocked sVVV than the wallet holds, that is stated in sVVV before anything is
built.

## What a read costs

The Venice RPC proxy answers each call with `x-venice-rpc-credits` and
`x-venice-rpc-cost-usd`, and those headers used to be read and dropped. A funding plan
that spends a few hundred credits therefore looked free standing next to the inference
spend it exists to fund. `baserpc.Meter` now keeps them, per source, and two places read
it back:

- the owner console shows **RPC calls** and **RPC credits** since the server started,
  with the unpriced calls counted separately
- every funding plan returns a `cost` block, and the status line under the plan says what
  that plan cost to build

A public node states nothing about price. That is recorded as unpriced, not as zero,
because "free" and "unknown" are different claims and only one of them is safe to put in
a budget. The meter counts calls even when a node bills nothing, so the cheap path and
the silent path stay distinguishable.

## First run

1. Double-click `VeniceDeck.app` in `~/Applications`.
2. Settings (the gear, bottom-left), paste an inference key from venice.ai, Save.
   Add an admin key for the credit breakdown, and your Base address for the on-chain
   readout. Credit and staking live at venice.ai/token; keys at venice.ai/settings/api.
3. Reload the model list if needed, then chat.

## Tokens

Local HMAC-signed credentials for tools you point at this app:

```bash
curl -s http://127.0.0.1:8787/api/chat \
  -H 'X-Venice-Deck: 1' \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer vd1....' \
  -d '{"model":"venice-uncensored-1-2","messages":[{"role":"user","content":"ping"}]}'
```

A `role: owner` claim written by hand fails signature verification; only the server can
mint one, and a `user` token cannot mint, list, or read credits. These tokens gate this
app on this machine. They grant nothing on the Venice service.

## Files and lifecycle

- State, threads, tokens, stats, audit: `~/.venice-deck/state.json` (0600)
- Log: `~/.venice-deck/server.log`
- Key: Keychain, service `venice-deck` (0600 `keys.json` fallback). Reads are held for
  half a second in memory and dropped on write, so one request does not spawn the
  `security` tool several times over.
- Port: 8787 to 8810, first free; a healthy instance is reused
- Build fingerprint: the server reports a hash of its own source in `/health`, and the
  launcher replaces a running instance whose hash no longer matches the files on disk.
  Editing any Python resource therefore takes effect on the next launch; editing the UI takes
  effect on window reload, since static files are served with `no-store`.
- `tests/` and `tools/` are developer files. They are not imported by the server and do
  not affect the build fingerprint.

## Licence and attribution

An independent local client. Not affiliated with, endorsed by, or derived from Venice AI,
Inc. Venice and the Venice API are theirs; this app talks to their published API the way
any third-party client does.
