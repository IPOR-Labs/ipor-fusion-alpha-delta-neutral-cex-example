# Delta-neutral BTC bot: development guide

How the code is built and how to change it. Read [SETUP.md](SETUP.md) first: it
explains the strategy, the processes, the configuration and the
[glossary](SETUP.md#8-glossary). Designs for what the code leaves out are in
[EXTENDING.md](EXTENDING.md).

## Contents

- [Which SDK for which system](#which-sdk-for-which-system) – the Fusion SDK for
  HyperEVM, the Hyperliquid SDK for Hyper Core. Before you add a call to either.
- [Module map](#module-map) – what each module contains. To find where a change
  goes.
- [Design rules](#design-rules) – convergent legs, one thread, exact numbers,
  configuration, errors, logging. Before any change.
- [Extension points](#extension-points) – where to change the code: target and
  limits, spot asset, DEX or lending market, perp venue. Read only the part you
  need.
- [Testing](#testing) – formatter, linter and type checker, test suites, how
  the fork differs from mainnet, reading a vault with `cast`, checks before
  mainnet. Before any change.

## Which SDK for which system

Which library the code uses for HyperEVM and for Hyper Core, and why Hyper Core
actions must not be signed by hand. Read it before you add a call to either
system.

- **HyperEVM** (the vault, swaps, NAV attestation): the
  [IPOR Fusion SDK](https://github.com/IPOR-Labs/ipor-fusion.py)
  (`ipor_fusion`). No raw web3 calls in this repository.
- **Hyper Core** (the perp): the official
  [Hyperliquid Python SDK](https://github.com/hyperliquid-dex/hyperliquid-python-sdk)
  (`hyperliquid`). Hyper Core has no contracts: you sign a JSON action and post
  it to the exchange API.
- Do not sign Hyper Core actions by hand. A small mistake (the action hash, the
  EIP-712 domain, the mainnet/testnet `source` flag) gives a valid-looking
  signature for the wrong address. The exchange then answers "account does not
  exist", not "bad signature".
- If the Fusion SDK lacks something you need, add it to the SDK, not to this
  repository.

## Module map

What each Python module contains. Use it to find where a change goes.

| Module | Contents |
|---|---|
| `main.py` | entry point; `--role` picks the alpha bot or a custodian; wires the objects |
| `scheduler.py` | runs a job's `run_tick` every N seconds |
| `config.py` | environment -> typed, validated config; fixed limits (`SPOT_MIN_TRADE_USD`, ...) |
| `hyperevm.py` | chain facts: addresses, decimals, fee tiers, price feeds |
| `alpha_bot.py` | the tick: target, hedge-lag check, both legs, the `tick` log event |
| `spot_leg.py` | `SpotLeg`: one bounded swap toward a UBTC target; `SlippageGuard` |
| `dex.py` | Uniswap V3 path encoding and `exactInput` calldata |
| `perp_leg.py` | `PerpLeg`: one bounded IOC order toward a short target |
| `core_venue.py` | `CoreVenue` protocol: what the perp leg needs from an exchange; errors, value objects |
| `core_venue_hl.py` | `CoreVenueHL`: `CoreVenue` over the Hyperliquid SDK |
| `hl_precision.py` | Hyperliquid size and price grids |
| `nav.py` | reading the Core equity; `NavProposer`, `NavConfirmer` |
| `provisioning.py` | vault setup: clone, fuses, substrates, roles, price sources, NAV market; `verify` |
| `vault_admin.py` | operator CLI over `provisioning.py` and the vault |
| `logging_config.py` | structured logging, masking of secrets |

## Design rules

The rules the code follows: stateless legs that converge, ticks that never
overlap, exact numbers, validated configuration, error handling, logging.
Keep them when you change the code; the extension points below assume them.

### Convergent legs, no state

- Each leg has one method, `step_towards(target, max_step_usd)`. It reads the
  venue, takes **at most one bounded step** and returns a report.
- `direction == "none"` means "nothing to do now", not "done". The tick calls
  both legs every time.
- Nothing is stored between ticks. A missed, failed or repeated step is fixed by
  the next tick. Do not add recovery logic; read the venue instead.
- The perp leg hedges the UBTC the vault **holds after the swap**, read again,
  not the amount the swap was meant to buy.
- **The venue is always right.** Any record the code keeps can be stale; the
  venue's state is the truth.

### One thread, ticks never overlap

- Each process is long-running, with its own scheduler (`scheduler.py`),
  and runs `run_tick` on its only thread.
- The next tick starts `interval` seconds after the previous one ends: the
  `schedule` library sets the next run from the end of the last one. Missed
  times are not queued. Ticks start every `interval` + the tick's duration
  (+ up to 1 s, the polling step).
- The first tick is the exception: it runs at startup, and the second is
  due `interval` seconds after startup, or at once if the first took longer.
- Why: two ticks at once would read the same state and both act on it, for
  example both grow the short for the same swap. A cron job has the same
  problem when one run outlasts the interval.
- Do not move slow work (a transfer, an attestation) to a thread or an
  executor. Shorten the work or lengthen the interval.
- Run one alpha bot per vault: nothing in the code stops a second one, and
  two would act on the same reads like two overlapping ticks.

### Money and numbers

- No floats for money. On-chain amounts are integer units (`Amount`); prices and
  ratios are `Fraction`; Hyper Core sizes and prices are `Decimal`.
- Sizes and prices sent to Hyper Core must be on its grid
  (`hl_precision.normalize_sz`, `normalize_px`). The wrapper does not round for
  you.

### Configuration

- Chain facts (addresses, decimals, routes) live in `hyperevm.py`, not in the
  environment. A mistyped token address in `.env` would pass validation.
- Every environment value is parsed and checked in `config.py`, before the
  first tick.
- Secrets never go into a config object (it would show in a traceback). Use
  `read_secret` and pass the key straight to its signer.

### Errors

- **Alpha bot tick:** an exception stops the process; a restart starts clean.
  Do not catch broadly in `AlphaBot.run_tick`.
- **Perp order refused:** `PerpLeg` returns it as `error` in the report. The
  tick logs it and continues.
- **`CoreVenueError`** (a write): the venue refused; nothing happened.
  **`CoreVenueUncertainError`**: the write may have been applied (5xx, timeout).
  Read the venue again before you assume either.
- **Custodians:** each pass catches and logs its exceptions. The next pass
  replaces a missed one.
- **Fail loudly:** a dead feed, a zero mid price, a non-crossing limit price all
  raise. They must not look like "nothing to do".

### Logging

- `get_logger(name)`; one constant `msg` per event, context as flat fields.
- Amounts as strings, with the unit in the key: `units_to_str`, `usd_to_str`,
  `value_usdc`, `margin_usd`.
- `tick_fields` is a pure function of `TickReport`, so the tick event can be
  tested without a chain.

## Extension points

Where to change the code for the four most likely extensions. Each part names
the files and functions to change and what to check. Read only the part you
need.

### 1. Change the target and the limits

- **Spot share:** `SPOT_SHARE` (50%) in `alpha_bot.py`. `target_ubtc` takes the
  share as a parameter, so a share computed per tick changes only the caller in
  `AlphaBot.tick`.
- **Hedge-lag check:** `AppConfig.max_hedge_lag_usd` in `config.py`. It equals
  the perp minimum trade (`PERP_MIN_TRADE_USD`, $10), so any lag that stops the
  spot leg is at least the perp leg's minimum. The perp leg rounds its order
  down to the lot size first, so a lag less than one lot above the minimum can
  stop both legs until the BTC price moves (see
  [SETUP, Limits of the code](SETUP.md#72-limits-of-the-code)).
- **Minimum trade sizes:** `SPOT_MIN_TRADE_USD`, `PERP_MIN_TRADE_USD` in
  `config.py`. `MAX_STEP_USD` must stay above both (`AppConfig.__post_init__`
  checks it).
- **Slippage on swaps:** `SlippageGuard` in `spot_leg.py`. The current
  `OnChainCapOnlyGuard` returns 0 (no minimum output). A real guard (for
  example from a fresh DEX quote) is the first thing to add before a larger
  vault.
- **New checks in the tick:** add them to `AlphaBot.tick`, as a change of the
  target (like the hedge-lag check), not as a skipped call. The leg then reports
  "nothing to do", and the loop stays convergent.

### 2. Another spot asset (for example ETH)

- `hyperevm.py`: the token, its decimals, its price feed, the route's fee tiers.
- `config.py`: `PERP_COIN` and `_spot_config` (the swap paths, both ways).
- `provisioning.py`: `SWAPPER_SUBSTRATES`, `ERC20_SUBSTRATES`, `PriceSources`;
  then provision a new vault, or add the substrates and the price source to the
  existing one.
- `spot_leg.py`, `alpha_bot.py`: the names say `ubtc`; the logic assumes the
  spot token is 1:1 with the perp coin (`AlphaBot._ubtc_to_btc`).
- Check the perp coin's size decimals and price tick: `PERP_SLIPPAGE_BPS` must
  be more than one tick, or `PerpLeg.step_towards` raises.

### 3. Another DEX or a lending market

- **DEX:** `dex.py` builds the Uniswap V3 path and the `exactInput` calldata;
  `SpotLeg.step_towards` puts the approve and the swap into one
  Universal Token Swapper fuse action. A new router must be a target substrate
  of the swapper market (`SWAPPER_SUBSTRATES`). Liquidity per fee tier changes
  over time: check it before you raise trade sizes.
- **Lending:** the vault holds the spot token unlent. If a lending market for it
  exists (for example on Morpho):
  - the market's supply fuse, balance fuse and substrates go into
    `provisioning.configure_vault` (and `verify`), plus the balance dependency
    graph;
  - `SpotLeg.read_position_ubtc` must count the lent UBTC too, or the perp leg
    hedges only the unlent part;
  - supply after a buy and withdraw before a sell, in the same `execute` batch
    as the swap;
  - the whole batch must fit a small block (3M gas).

### 4. Another perp venue

- Implement the `CoreVenue` protocol (`core_venue.py`). `CoreVenueHL` is the
  reference implementation.
- Keep its contract:
  - reads take the account address; writes act on the venue's own account
    (`account_address`), and `PerpLeg` checks the two match;
  - `order` is IOC; a fill of size 0 means "did not cross", not an error;
  - a refused write raises `CoreVenueError`; an unknown result raises
    `CoreVenueUncertainError`;
  - `venue_position` returns the exchange's merged position for the coin.
- The protocol has no methods for transfers out of the account or for
  isolated margin (`CoreVenue`'s docstring). A strategy that needs them adds
  them to the protocol and to every venue.
- NAV: `nav.read_core_account` reads Hyperliquid's `portfolio`. Another venue
  needs its own reader returning `CoreAccountValue`. The NAV market itself
  (external state, market 50) does not depend on the venue.
- `tests/core_stubs.py` has `StubVenue`, a `CoreVenue` for offline tests.

## Testing

The static checks, the test suites, how the local fork differs from mainnet, how
to read a vault with `cast`, and what to check before a change goes to mainnet.
Read it before you change the code.

### Checks

Formatter, linter, type checker. Run them before every commit.

- `uv run ruff format ./ ; uv run ruff check ./`
- `uv run pyright`
- GitHub Actions runs these and the offline suite (see "Test suites") on every
  pull request and every push to `main`: `.github/workflows/checks.yml`. The
  fork suite runs only locally: it needs Docker and an RPC endpoint.

### Test suites

| Suite | Command | Needs |
|---|---|---|
| offline | `uv run pytest -m 'not fork'` | nothing (~5 s) |
| fork | `FORK_PROVIDER_URL=https://rpc.hyperliquid.xyz/evm uv run pytest` | Docker (a local anvil fork) |
| Hyper Core mainnet | see `tests/test_core_venue_mainnet.py` | a burner Core account; opt-in |

- The fork tests provision a vault on the fork (`tests/test_sandbox.py`) and run
  real swaps against the forked DEX.
- The mainnet Core test sends an order that cannot fill (a bid 10% below mid).
  It proves the signing path works on the real exchange, at no cost.
- `tests/demo_spot_leg.py`, `tests/demo_guards.py`: narrated runs of the spot
  leg (`pytest <file> -s`), not part of the suite.

### The fork is more permissive than mainnet

An anvil fork often returns a plausible value where mainnet would fail. Assert
the mainnet behavior explicitly:

| Fork | Mainnet | In tests |
|---|---|---|
| 30M gas per block | 3M gas small blocks | `assert_fits_small_block(gas_used)` (`tests/conftest.py`) on every batch |
| Core precompiles return empty data | real data | stub them; assert the stub's value comes back; never accept 0 |
| price feeds frozen at the fork block | feeds update | use a controlled feed (`tests/price_feed.py`) |
| no big-block flag | per-address flag | check at deployment, not in a test |
| no mempool, no front-running | front-running exists | not testable; use price bounds and slippage limits |

Things tests cannot cover: timing under stress (a Core fill while an EVM
transaction is pending, a slow RPC). The convergent design handles these: the
next tick reads the state again and continues.

### Reading a vault with `cast`

Foundry's `cast` reads a vault without this code: use it to check what the
code, or `vault_admin.py status`, reports. `$VAULT` is the vault, `$RPC` the
HyperEVM RPC (`PROVIDER_URL`), `$UBTC` the UBTC address from SETUP's
[address table](SETUP.md#mainnet-addresses-hyperevm-chain-999).

```bash
# 999 on mainnet
cast chain-id --rpc-url $RPC
# share decimals
cast call $VAULT "decimals()(uint8)" --rpc-url $RPC
# USDC, 6 decimals
cast call $VAULT "totalAssets()(uint256)" --rpc-url $RPC
cast call $VAULT "totalSupply()(uint256)" --rpc-url $RPC
# 1 share when decimals() is 8
cast call $VAULT "convertToAssets(uint256)(uint256)" 100000000 --rpc-url $RPC
# market 7: ERC20, 50: external state
cast call $VAULT "totalAssetsInMarket(uint256)(uint256)" 50 --rpc-url $RPC
cast call $VAULT "getFuses()(address[])" --rpc-url $RPC
# the vault's price manager
PM=$(cast call $VAULT "getPriceOracleMiddleware()(address)" --rpc-url $RPC)
# price, decimals (18)
cast call $PM "getAssetPrice(address)(uint256,uint256)" $UBTC --rpc-url $RPC
```

The external-state executor has no getter. Its address is the first field of
the vault's ERC-7201 storage `io.ipor.externalState.Executor`, so read the
slot (the last 20 bytes of the word are the address):

```bash
cast storage $VAULT \
  0x1781023874512ec457c16827ad102f41a5c5ce1cd7ba8aa8fcd2da52541d8a00 --rpc-url $RPC
```

A wrong slot reads zero, not an error: a zero word means the slot is wrong or
the vault has no external-state market. To decode a revert, `cast 4byte
<selector>` names it (`0x4bf4de4e` is `HandlerNotFound()`).

### Before you send a change to mainnet

- Run both suites.
- Check new batches with `assert_fits_small_block`.
- Run `vault_admin.py verify` after any change to provisioning.
- Start with a small `MAX_STEP_USD` and watch the `tick` events.
