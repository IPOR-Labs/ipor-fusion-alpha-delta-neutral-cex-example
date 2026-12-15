# IPOR Fusion Alpha — Delta-Neutral BTC Strategy

Alpha service for a USDC-denominated, market-neutral BTC basis strategy on
HyperEVM + Hyper Core.

Long spot wrapped BTC hedged 1:1 by a short BTC perp on Hyper Core; yield =
perp funding.

Guides: [setup and operation](docs/SETUP.md), [development](docs/DEVELOPMENT.md),
[extending past the limits](docs/EXTENDING.md).

## Status

Frozen prototype, not maintained: no fixes, no dependency updates. It is the
first version of this alpha bot.

Provided as is, without warranty of any kind (see [LICENSE](LICENSE)). If you
run it with real funds, you run it at your own risk.

- **For a hedge on Hyperliquid, use its successor,**
  [ipor-fusion-alpha-delta-neutral-hl-example](https://github.com/IPOR-Labs/ipor-fusion-alpha-delta-neutral-hl-example).
  It prices the Hyper Core account on-chain, without custodians.
- **This repo stays a reference example** for what the successor does not
  cover: attesting an off-chain account's value to a vault through
  external-state fuses, and hedging on a centralized exchange, whose account
  no contract can read. See
  [Using it with a centralized exchange](#using-it-with-a-centralized-exchange).

Both legs converge and the tick loop drives them. Two custodian processes
attest the Core account's equity to the vault as its NAV market. Do not use it
for other people's money: see the limits below.

Each tick reads the vault's idle USDC and its spot position, aims the spot leg
at a 50/50 split of the two, lets it take one bounded step, then hedges the
spot the vault actually ended up holding. Nothing is remembered between ticks —
every leg re-reads its venue, so a missed, duplicated or half-applied step is
corrected by the next tick rather than by recovery logic.

The [example vault](docs/SETUP.md#example-vault) ran this code on HyperEVM
mainnet; it is wound down. The settings it ran with are in
[Suggested settings](docs/SETUP.md#suggested-settings) (for example
`MAX_STEP_USD` 15, against the default of 25).

### Limits and risks

A summary; [Risks and limits](docs/SETUP.md#7-risks-and-limits) has the
details, and [EXTENDING.md](docs/EXTENDING.md) has designs for lifting the
limits of the code.

Limits of the code:

- **Margin moves only by hand.** Nothing transfers USDC between the vault
  and the Core account (the master account, which holds the margin and the
  short). The master account's owner funds the margin and recovers it by hand
  ([Winding down a vault by hand](docs/SETUP.md#winding-down-a-vault-by-hand);
  [extending it](docs/EXTENDING.md#moving-usdc-between-the-vault-and-hyper-core)).
- **No liquidation monitoring.** The alpha bot checks only that the Core
  account's equity is above zero, and does not use the short's
  liquidation price. Nothing adds margin or reduces the short when the
  margin gets low
  ([Liquidation of the short](docs/SETUP.md#71-risks-of-the-strategy);
  [extending it](docs/EXTENDING.md#alerts-on-the-alpha-bot)).
- **Withdrawals are paid from idle USDC only.** They are three manual
  `vault_admin.py` commands: `request-withdraw`, `release` and `redeem`.
  Nothing reserves the USDC that `release` frees, so run `redeem` right
  after it
  ([Operator commands](docs/SETUP.md#operator-commands);
  [extending it](docs/EXTENDING.md#withdrawals-beyond-idle-usdc)).
- **Nothing on-chain bounds the attested NAV.** The vault does not install
  the pre-hook that pauses it on a stale or jumping NAV. The two custodians
  (proposer and confirmer) agreeing is the only control
  ([NAV bounds](docs/SETUP.md#72-limits-of-the-code);
  [extending it](docs/EXTENDING.md#bounding-the-attested-nav)).
- **The custodians do not check the equity's age.** Both read the same
  source, Hyperliquid's `info` API, so a stale value from it passes both
  ([NAV custodians](docs/SETUP.md#72-limits-of-the-code);
  [extending it](docs/EXTENDING.md#checking-the-age-of-the-equity-point)).
- **The custodians check only spot balances.** Any non-USDC spot token on
  the Core account stops attestation. HLP deposits and staked HYPE pass
  unchecked and are counted in the NAV. The Core account must hold this
  strategy only
  ([NAV custodians](docs/SETUP.md#72-limits-of-the-code);
  [extending it](docs/EXTENDING.md#valuing-the-core-account-by-an-allowlist)).
- **Swaps send no minimum output.** The vault's 1% value cap is the only
  slippage guard
  ([Swap slippage](docs/SETUP.md#72-limits-of-the-code);
  [extending it](docs/EXTENDING.md#a-real-minimum-output-on-swaps)).
- **Both legs can stall on lot rounding.** When spot leads the hedge by
  more than `PERP_MIN_TRADE_USD` ($10), but by less than that plus one lot
  (the perp's order size step), the spot leg is held back, while the perp
  leg rounds its order below that minimum. Both legs wait until the BTC
  price moves
  ([Lot-rounding stall](docs/SETUP.md#72-limits-of-the-code);
  [detecting it](docs/EXTENDING.md#a-liveness-monitor-for-the-legs)).
- **A failing spot step also stops the hedge.** The tick steps the spot leg
  before the perp leg, and a raising tick stops the process. A spot step
  that raises again after every restart leaves the hedge where it was
  ([Failures](docs/SETUP.md#failures)).
- **One key does everything.** The key that provisions the vault holds
  every role and runs the alpha bot. Every process loads the same `.env`,
  so each one holds every key
  ([Keys and roles](docs/SETUP.md#3-keys-and-roles);
  [extending it](docs/EXTENDING.md#keys-per-process)).
- **No error recovery and no persistent state.** A raising tick stops the
  process. After a restart, the alpha bot reads both venues again
  ([Failures](docs/SETUP.md#failures)).
- **Funding is reported only as a total.** The alpha bot does not attribute
  it to deposits
  ([extending it](docs/EXTENDING.md#funding-per-deposit)).

Risks of the strategy itself: liquidation of the 3x short in a BTC rally,
negative funding, UBTC depegging, Hyperliquid outages and auto-deleveraging,
wrong or stale oracle prices, thin DEX liquidity, and the trust depositors
place in the custodians and the master account's owner. The short runs at
`PERP_LEVERAGE` times leverage (3 by default): at 3x, a BTC rise of less
than ~30% can liquidate it. The spot gain stays in the vault and adds no
margin on Hyper Core ([risks](docs/SETUP.md#71-risks-of-the-strategy)).

### Using it with a centralized exchange

The code pairs Hyperliquid with external-state fuses: the hedge sits on a
separate Core account traded through an agent wallet (`CoreVenueHL`), and its
equity reaches the vault by attestation. If the hedge moves to a centralized
exchange:

- these stay: the external-state fuses, the attestation by a proposer and a
  confirmer, the `CoreVenue` protocol, the convergent tick;
- these are replaced: `CoreVenueHL` and the agent wallet, by that exchange's
  API client, and the NAV reader (see
  [Another perp venue](docs/DEVELOPMENT.md#4-another-perp-venue)).

Lessons that carry over:

- Keep a trade-only key apart from the custody key.
- Keep the probe account apart from the holder.
- Handle and test partial fills and malformed responses.
- Retry on a nonce conflict only once something writes concurrently.
- Make mainnet tests clean up after themselves.
- Check a trading key's expiry at startup, and refuse with an error that says
  it expired.
- Treat only a failure after the send as uncertain: one before it is a
  certain refusal.
- Read the account's mode at startup and refuse an unexpected one: an app
  toggle or a new default can change it, and with it what balance reads mean.
- Let a read-only command (`status`) read the venue without the trading key,
  so anyone can inspect a vault.
- Refuse a short on isolated margin: nothing tops it up, and a rally can
  liquidate it while the account has free margin.
- Price perp orders off the mark: the venue values the short, its margin and
  its liquidation at that price.

## Development setup

uv-managed:

```bash
uv sync
cp .env.example .env   # fill in the values it lists; they are all commented
uv run python3 main.py --role=alpha
```

Optional: with [direnv](https://direnv.net/) installed, `direnv allow` puts
`.venv/bin` on `PATH` on entering the directory, so editors, LSP servers and
test runners that do not go through `uv run` find the project's dependencies.
The checked-in `.envrc` does nothing without direnv.

### Running the tests

Integration tests fork HyperEVM into a local anvil container (Docker
required). The fork-source RPC URL is the only environment input and is
required:

```bash
FORK_PROVIDER_URL=https://rpc.hyperliquid.xyz/evm uv run pytest
```

### Running the demos

`tests/demo_spot_leg.py` and `tests/demo_guards.py` are narrated,
demonstration runs of the spot-leg module — not part of the default suite
(their `demo_*` filenames are skipped by pytest's collection). Run each
explicitly with `-s` to watch every step print (Docker required, same as the
tests):

```bash
# happy path: increase, decrease, then a tranched (max_step-capped) increase
FORK_PROVIDER_URL=https://rpc.hyperliquid.xyz/evm \
    uv run pytest tests/demo_spot_leg.py -s -W ignore:websockets.legacy

# guards and clamps: insufficient USDC, config rejection, bad inputs, dead feed
FORK_PROVIDER_URL=https://rpc.hyperliquid.xyz/evm \
    uv run pytest tests/demo_guards.py -s -W ignore:websockets.legacy
```

The `-W ignore:websockets.legacy` flag hushes a transitive web3 -> websockets
deprecation warning; it is emitted at import time, so it can only be filtered
on the command line (a per-test mark cannot catch a collection-time warning),
and keeping it on the demo command leaves the main test suite's warnings
intact. These are demos for humans to watch, not part of the automated suite
and not counted toward coverage; any assertions they keep are a sanity bonus,
not the point — the real regression coverage is in the `tests/test_*.py` files.

## Running

Three processes, one `main.py`, picked by `--role`; each reads `.env` (see
`.env.example`, which documents every variable):

```bash
uv run python3 main.py --role=alpha       # the strategy tick
uv run python3 main.py --role=proposer    # proposes the Core account's equity
uv run python3 main.py --role=confirmer   # re-reads it, confirms if it agrees
```

The bot signs with `PRIVATE_KEY` (EVM) and `HL_AGENT_KEY` (Core); each
custodian with its own `NAV_PROPOSER_KEY` / `NAV_CONFIRMER_KEY` and no other
key. Each process warns at startup when its signer is short of HYPE for gas.
The custodians exit at startup until the vault is wired (`wire-nav` below).

### Logs

Every process logs to stderr. `LOG_FORMAT=json` writes one JSON object per
line (for a log aggregator): a constant `msg` (`tick`, `proposed`, `confirmed`,
`proposal refused`, ...), context as flat fields, amounts as decimal strings
with the unit in the key (`value_usdc`). `LOG_FORMAT=console` renders the same
events for a person. Unset, it is console on a terminal and JSON otherwise —
so under `2>&1 | tee run.log` the screen shows JSON too; set
`LOG_FORMAT=console` there if a person is watching. Secrets (the keys, keyed
RPC URLs) are masked in every line.

### Operator commands

`vault_admin.py` runs against HyperEVM mainnet only and signs with
`PRIVATE_KEY`:

```bash
uv run python3 vault_admin.py provision      # clone and set up a vault
uv run python3 vault_admin.py verify --vault 0x... --price-manager 0x...
uv run python3 vault_admin.py deposit --vault 0x... --price-manager 0x... --usdc 87 \
    [--allow-stale-nav]
uv run python3 vault_admin.py request-withdraw --vault 0x... --price-manager 0x... \
    --withdraw-manager 0x... --shares 10
uv run python3 vault_admin.py release --vault 0x... --price-manager 0x... \
    --withdraw-manager 0x... [--drop-released]
uv run python3 vault_admin.py redeem --vault 0x... --price-manager 0x... \
    --withdraw-manager 0x... [--allow-stale-nav]
uv run python3 vault_admin.py wire-nav --vault 0x... --price-manager 0x... \
    --proposer 0x... --confirmer 0x...
uv run python3 vault_admin.py big-blocks-off
uv run python3 vault_admin.py status [--since 2026-09-29T13:00] [--json]
```

`deposit` prices the shares at the vault's total assets, so it refuses unless
NAV was confirmed within the last 35 minutes (start the proposer and wait for
the confirmer's `confirmed` line) and the vault caches the confirmed value
(the confirmer refreshes it right after); `--allow-stale-nav` overrides. Its
prompt shows the NAV's age and the cache drift (below). It reads the bot's
whole environment (`HL_AGENT_KEY` included, though it signs nothing on Core),
and `--vault` must be `PLASMA_VAULT_ADDRESS`.

A withdrawal is three commands, all for the signer's own shares, against the
vault's WithdrawManager (`--withdraw-manager`, checked against the vault's
AccessManager). `request-withdraw` asks for `--shares`, replacing any earlier
request and opening its window (24 hours on our vault); it refuses while the
earlier request is released and redeemable. `release`, as ALPHA, marks the
request redeemable; it needs the request at least 2 s old and a minute of its
window left, and refuses while another request's shares are released, since a
release replaces them (`--drop-released` replaces them anyway, for a release
whose redeem never came). `redeem` then pays the shares out of idle USDC at
today's share price, with `deposit`'s NAV guard, prompt and override. Run
`redeem` right after `release`: nothing reserves the released USDC, so the bot
may deploy it meanwhile. `release` and `redeem` check again after their prompt
and refuse rather than send a transaction that would revert; `redeem` also
refuses when the payout moved by more than 0.1% meanwhile.

`wire-nav` sends six transactions (the last in a big block) and is not
resumable once the executor exists; stop the bot first, since it signs with the
same key. `status` sends nothing and is safe beside a running bot: the vault's
totals (total assets, with the idle USDC and the markets' cached balances it
sums, supply, one share's value, which `redeem` pays while no exit fee is
set), both legs, the funding received, and the attestation. It
prints text, one field per line in sections, or with `--json` one JSON object
under the tick log's field names, with the same fields; without either flag,
JSON when stdout is not a terminal (`status | jq`). Beside the attested value
it shows the Core account's equity now (E, what the proposer would propose),
split into the hedge's PnL (P) and the net deposits (D = E - P), and any
non-USDC balance, which the custodians refuse to attest. With
`WITHDRAW_MANAGER_ADDRESS` set (the vault's WithdrawManager, checked against
the vault's AccessManager), it shows the signer's withdrawal request (shares,
what they would receive now, when its window ends, whether it is redeemable)
and the shares released for redemption. The cache drift is
the spot leg's balance as the vault last cached it minus its value now:
`deposit` and `redeem` price off the cached total, which ages while the bot is
stopped. The reads are not pinned to one block, so a tick trading while
`status` reads can show as drift.

## Terminology

Hyperliquid holds **exactly one perp position per (account, coin)**. Several of
our own positions can therefore be backed by a single exchange position, so
"position" alone is ambiguous. Throughout this codebase:

| Term | Meaning |
|---|---|
| **venue** | the external system of record for a leg — Hyperliquid, the DEX |
| **venue position** (*merged position*) | what the venue actually holds. One per (account, coin). Owns the leverage setting, the margin pool and the liquidation price. |

Two rules follow:

- **The venue is authoritative.** Each tick re-reads the venue; nothing the
  bot remembers overrides what the venue holds.
- Avoid unqualified "position" in code, comments and docstrings: name the
  venue position, or the leg.

## Implementation policy

All on-chain interaction goes through the IPOR Fusion Python SDK
(`ipor_fusion`); missing SDK surface (external-state/RWA, …)
is added to the SDK itself, not to this repo.

**Hyper Core is not "on-chain" in that sense.** Core has no contracts: it is
reached by signing a JSON action and POSTing it to the exchange API. That path
goes through the official `hyperliquid-python-sdk`, never hand-rolled — the
signing has several places to get subtly wrong, and each one yields a
structurally valid signature that recovers to the wrong address.

So: EVM through `ipor_fusion`; Core through `hyperliquid-python-sdk`. Two SDKs,
two domains, neither reimplemented.

## Secrets

**What the code does today:** `main.py` reads its keys from the process
environment, which `.env` supplies — `PRIVATE_KEY` for the EVM alpha bot
signer and `HL_AGENT_KEY` for the Hyper Core agent wallet, or one custodian's
`NAV_PROPOSER_KEY` / `NAV_CONFIRMER_KEY`. All of them therefore live *inside*
the repository directory, in one gitignored file that every process loads. None
is stored on the parsed config object — each goes straight from the environment
into the signer that consumes it. That keeps them out of the one object a
tick-loop traceback is most likely to render; it is not containment, since
`Web3Context` and the Hyperliquid `Exchange` both hold their key for the life of
the process.

That is weaker than it looks. A `.gitignore` entry protects against one accident
(`git add`); it does not protect against `git add -f`, `git stash`, a tarball or
`scp -r` of the working tree, an editor backup, a Docker `COPY . .`, or a
bind-mounted repo directory. So treat `.env` as holding a **burner key only**,
and keep anything that controls real value out of the tree — export it into the
environment for the run, or inject it from the platform's secret store.

`.env.example` ships anvil's public account #0 and an empty `PROVIDER_URL` for
that reason: filling in a mainnet endpoint without replacing the key would sign
mainnet transactions with a key the whole world holds.

## License

MIT, see [LICENSE](LICENSE).
