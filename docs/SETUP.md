# Delta-neutral BTC bot: setup and operation

How to set up and run the alpha bot and its two NAV custodians. To change or
extend them, read
[DEVELOPMENT.md](DEVELOPMENT.md) after this guide; for designs that lift the
limits of the code, [EXTENDING.md](EXTENDING.md).

Audience: a Python developer who knows DeFi and the
[IPOR Fusion SDK](https://github.com/IPOR-Labs/ipor-fusion.py). This guide does
not cover deployment (containers, hosts, secret stores, restarts): choose those
yourself.

## Contents

- [1. Overview](#1-overview) – the strategy, NAV attestation, the three
  processes, one tick. Read first.
  - [The strategy](#the-strategy), [NAV attestation](#nav-attestation),
    [Three processes](#three-processes),
    [One tick of the alpha bot](#one-tick-of-the-alpha-bot)
- [2. Prerequisites](#2-prerequisites) – software, keys and funds, HyperEVM
  block types, the vault. Before the first start.
  - [Software](#software), [Accounts and funds](#accounts-and-funds),
    [Small and big blocks on HyperEVM](#small-and-big-blocks-on-hyperevm),
    [Setting up the vault](#setting-up-the-vault),
    [Mainnet addresses](#mainnet-addresses-hyperevm-chain-999),
    [Example vault](#example-vault)
- [3. Keys and roles](#3-keys-and-roles) – who creates each key, what it needs
  and signs; key safety. Before you create keys or go to production.
- [4. Configuration](#4-configuration) – every environment variable, defaults,
  tested values. When you fill in `.env` or tune the alpha bot.
- [5. Running](#5-running) – start order, startup checks, failures, operator
  commands, winding a vault down. First start and daily operation.
  - [Winding down a vault by hand](#winding-down-a-vault-by-hand) – unwind
    both legs, close the short, bring the Core margin back into the vault,
    redeem, clean up. To end a run.
- [6. Monitoring](#6-monitoring) – log events and fields to watch. When you set
  up alerts or look into a problem.
- [7. Risks and limits](#7-risks-and-limits) – risks of the strategy; limits of
  the code. Before real money goes in.
- [8. Glossary](#8-glossary) – terms used in this guide.

## 1. Overview

What the strategy does and how the three processes run it: the two legs, NAV
attestation, the processes and one tick. Read it first; later sections assume
it.

### The strategy

- A USDC [Fusion vault](https://ipor.io/docs/build-on-fusion/architecture-overview/what-is-a-fusion-vault)
  (PlasmaVault) on HyperEVM.
- **Spot leg** (HyperEVM): the vault buys UBTC (wrapped BTC, 1:1) with USDC and
  holds it.
- **Perp leg** (Hyper Core): a short BTC perp, the same BTC amount as the spot
  leg.
- The two legs cancel each other's BTC price exposure. The strategy earns the
  funding the short receives (when funding is positive).
- Capital split: the alpha bot targets `SPOT_SHARE` (50%, `alpha_bot.py`) of
  the vault's deployable capital (idle USDC + the spot UBTC's value) as UBTC.
  The other 50% stays idle in the vault.
- The perp margin sits on a Hyper Core account. You fund it by hand: the alpha
  bot does not move USDC between the vault and Hyper Core.
- Why the spot leg is on HyperEVM and not on Hyper Core's spot market: the
  vault reads its UBTC balance itself. Only the Core account's value must be
  attested (see below), and that account holds only the margin. With both
  legs on Hyper Core, almost all of the vault's value would rest on the
  custodians' attestation.
- The cost: the UBTC cannot back the short's margin (see
  [Risks of the strategy](#71-risks-of-the-strategy)). On Hyper Core, spot
  holdings back the margin only in the unified and portfolio-margin account
  modes (see
  [EXTENDING, Valuing the Core account by an allowlist](EXTENDING.md#valuing-the-core-account-by-an-allowlist)).

### NAV attestation

- The vault cannot see the Hyper Core account. Its value (equity: margin +
  PnL + funding - fees) must be written on-chain, or `totalAssets` would miss
  it.
- The vault's external-state market (market 50) holds this value. Two
  *custodians* write it:
  - the **proposer** reads the Core account's equity and proposes it;
  - the **confirmer** reads it again, independently, and confirms the proposal
    if both values agree within a tolerance. It then refreshes the vault, so
    the value reaches `totalAssets`.
- Deposits and redemptions are priced at `totalAssets`. A stale NAV means a
  wrong share price.

### Three processes

| Process | Command | Signs with | Runs every (default) | Does |
|---|---|---|---|---|
| alpha bot | `main.py --role=alpha` | `PRIVATE_KEY`, `HL_AGENT_KEY` | `SCHEDULE_INTERVAL_SECONDS` (60 s) | trades both legs |
| proposer | `main.py --role=proposer` | `NAV_PROPOSER_KEY` | `NAV_PROPOSE_SECONDS` (900 s) | proposes the Core equity |
| confirmer | `main.py --role=confirmer` | `NAV_CONFIRMER_KEY` | `NAV_CONFIRM_SECONDS` (30 s) | confirms it, refreshes the vault |

The confirmer checks every 30 s, but confirms at most once per proposal, so the
NAV changes on-chain about once per `NAV_PROPOSE_SECONDS`.

`main.py` runs all three from one codebase as an example. In production, run
them as separate services, with separate keys and separate environments, and
ideally on separate machines or by separate operators. The confirmer is a
control on the proposer: it is only useful if it is independent.

### One tick of the alpha bot

Every `SCHEDULE_INTERVAL_SECONDS`:

1. Check the Core account is funded.
2. Read the short.
3. Read the vault: idle USDC, UBTC held, the UBTC price (from the vault's own
   price oracle).
4. Compute the spot target: 50% of (idle USDC + UBTC value).
5. Move the spot leg toward the target: one swap, at most `MAX_STEP_USD`. If
   the short trails the spot by more than the perp minimum trade
   (`PERP_MIN_TRADE_USD`, $10), the spot may shrink this tick, but not grow.
6. Read the UBTC held again and move the short toward it: one IOC order, at
   most `MAX_STEP_USD`.

- The alpha bot keeps no state between ticks. It reads everything again on
  each tick, so a missed or failed step is fixed on the next tick.
- A deposit raises the target; the alpha bot deploys it over the next ticks. A
  withdrawal lowers it; the alpha bot sells spot and reduces the short.
- Why small steps (`MAX_STEP_USD`) and not one large trade:
  - **Unhedged exposure.** The spot swap and the perp order are separate
    transactions on separate systems. Between them, the position is unhedged
    by the size of the step. A small step keeps that small.
  - **Price impact.** A large swap moves the DEX price. The vault reverts a swap
    that loses more than 1%, so a large one may never go through.
  - **Mistakes.** A bad price, a wrong account or a bug moves at most one step
    per tick. The damage grows slowly, so you can see it in the logs and stop
    the alpha bot.

## 2. Prerequisites

What you need before the first start: software, keys and funds, the HyperEVM
block types, and the vault itself. Read it before you start the processes for
the first time.

### Software

Install yourself:

- [uv](https://docs.astral.sh/uv/). It also installs Python (3.12 or later) if
  you don't have it.
- Docker, for the fork tests only.

Installed by `uv sync` (versions in `pyproject.toml` and `uv.lock`):

- The IPOR Fusion SDK (`ipor-fusion`). Keep it up to date; the minimum version
  is in `pyproject.toml`.
- The official [Hyperliquid Python SDK](https://github.com/hyperliquid-dex/hyperliquid-python-sdk)
  (`hyperliquid-python-sdk`); it signs every Hyper Core action.
- The rest of the dependencies.

Then, in the repository root:

```bash
uv sync                # create .venv and install the dependencies
cp .env.example .env   # the configuration template
```

- Fill in `.env` as described in [Configuration](#4-configuration). Every
  variable in `.env.example` has a comment.
- `.env.example` contains anvil's public test key, for a local fork only.
  Replace it before you point `PROVIDER_URL` at mainnet, and keep real keys
  out of `.env` (see [Keys and roles](#3-keys-and-roles)).
- Run everything through `uv run` (as in the commands below), so it uses
  `.venv`.

### Accounts and funds

Create four keys yourself: three EVM keys (the alpha bot signer, the proposer,
the confirmer) and the master account's wallet. Hyperliquid generates the
fifth, the agent key.

- **Alpha bot signer, proposer and confirmer** (three EVM addresses): HYPE for
  gas.

  | Address | Gas per transaction | Transactions (default intervals) |
  |---|---|---|
  | alpha bot signer | up to `GAS_PER_BATCH` (1.6M, one swap) | at most one per tick, only on ticks that swap |
  | proposer | up to `CUSTODIAN_GAS_PER_PASS["proposer"]` (150k, propose) | one per `NAV_PROPOSE_SECONDS` (96 per day) |
  | confirmer | up to `CUSTODIAN_GAS_PER_PASS["confirmer"]` (500k, confirm + refresh) | at most one per proposal |

  - The gas constants are in `alpha_bot.py` (`GAS_PER_BATCH`,
    `MIN_PASSES_OF_GAS`) and `main.py` (`CUSTODIAN_GAS_PER_PASS`).
  - HYPE needed = gas x gas price x number of transactions. Use the current
    HyperEVM gas price; it changes.
  - At startup, each process logs `signer gas` with its balance (`balance_hype`),
    the gas price it used (`gas_price_gwei`) and how many transactions the
    balance covers (`passes_left`). Below `MIN_PASSES_OF_GAS` (20) it logs
    `signer gas low, top it up` instead.
  - Once the spot leg reaches its target, most ticks send nothing, so the alpha
    bot signer's real use is far below one swap per tick.
  - Gas used by the custodians' transactions, measured on a mainnet fork of
    the example vault (the first cycle, which costs the most, in
    parentheses):

    | Transaction | Sender | Gas used |
    |---|---|---|
    | `proposeBalance` | proposer | 109k-129k (146k) |
    | `confirmBalance` | confirmer | 78k-98k (130k) |
    | `updateMarketsBalances` (the refresh after a confirm) | confirmer | 224k-323k (343k) |

    `CUSTODIAN_GAS_PER_PASS` rounds the first cycle up: 150k for the
    proposer's propose (146k), 500k for the confirmer's confirm plus refresh
    (130k + 343k). At the default `NAV_PROPOSE_SECONDS` (900 s), a day is at
    most 96 passes: up to 14.4M gas for the proposer (96 x 150k) and 48M for
    the confirmer (96 x 500k).
  - A key needs more HYPE to send a transaction than the transaction costs.
    The node accepts it only if the sender holds gas limit x
    `maxFeePerGas`. The SDK's `Web3Context` sets:
    - gas limit: `gas_multiplier` (1.25) x the gas estimate;
    - `maxFeePerGas`: `BASE_FEE_HEADROOM_MULTIPLIER` (2) x the base fee +
      the priority fee;
    - priority fee: the node's gas price (`eth_gasPrice`) / 10, at most
      `DEFAULT_TRANSACTION_MAX_PRIORITY_FEE` (2 gwei).

    It pays only the base fee + the priority fee. The balance it needs is
    therefore up to about 2.5 x what the transaction costs: 1.25 x (2 x
    base fee + priority fee) / (base fee + priority fee). Keep several
    passes' worth of HYPE. The startup warning fires below
    `MIN_PASSES_OF_GAS` (20) passes at the current gas price.
- **Hyper Core master account** (`HL_MASTER_ADDRESS`): holds the perp margin in
  USDC.
  - A Hyper Core account has two separate USDC balances: **Spot** and
    **Perps**. Only the Perps balance is margin for the short.
  - If your USDC shows under Spot in the Hyperliquid app, move it with the
    app's transfer between Spot and Perps.
  - A deposit to Hyper Core creates the account. A new address has no account,
    and every action on it fails with "does not exist".
  - Deposit from HyperEVM, or from Arbitrum through the
    [Hyperliquid app](https://app.hyperliquid.xyz). The Arbitrum bridge has a
    minimum deposit; below it, funds are lost.
  - From HyperEVM, with two transactions from the master account:
    1. approve USDC to the Core deposit gateway (`CoreDepositWallet`, see
       [Mainnet addresses](#mainnet-addresses-hyperevm-chain-999));
    2. call `deposit(uint256 amount, uint32 destinationDex)` on it, with
       `amount` in USDC base units (`USDC_DECIMALS`, 6).

    `destinationDex` 0 credits Perps; `4294967295` (the uint32 maximum)
    credits Spot. Use 0: the USDC becomes margin with no transfer. The
    deposit is credited in full; the two transactions use about 55k and
    98k gas.
  - From Arbitrum, send only native USDC
    (`0xaf88d065e77c8cC2239327C5EDb3A432268e5831`). The bridge does not take
    the older bridged USDC.e (`0xFF970A61A04b1cA14834A43f5dE4533eBDDB5CC8`).
    Most wallets show both as "USDC": check the token address.
  - A new Hyper Core account pays a one-time activation fee of 1 USDC. This
    is what the documentation says; this project has not tested it beyond
    one transfer:
    - [Hyperliquid's documentation](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/activation-gas-fee):
      the first transaction with the new account as its destination pays
      it, whatever the asset. A transfer between two Core accounts
      (`usdSend`) to a new account delivers 1 USDC less.
    - [Circle's documentation](https://developers.circle.com/cctp/concepts/cctp-on-hypercore):
      a deposit through `CoreDepositWallet` is credited in full. The fee is
      charged on the account's first outbound action (a transfer or a
      withdrawal), which fails unless the account holds at least 1 USDC.
- **Agent (API) wallet** (`HL_AGENT_KEY`): created in the Hyperliquid app and
  approved by the master account.
  - It can trade but cannot withdraw.
  - Its private key is shown once. Copy it then.
  - It expires (180 days at most). Write down the date. An expired agent fails
    with "User or API Wallet does not exist", which looks like a signing bug.
  - Do not reuse an old agent address after it expired or was replaced. On
    re-approval Hyperliquid forgets the old address's nonces, so actions
    signed with it earlier can be replayed (Hyperliquid's page linked below).
  - Reads take the master address. `user_state` with the agent address
    returns an empty account, not an error.

  To create and approve it:
  1. Open <https://app.hyperliquid.xyz/API>, connected with the master
     account's wallet.
  2. Enter a name and generate a new API wallet.
  3. Set how many days it is valid.
  4. Click to authorize it, and sign with the master account's wallet.

  Hyperliquid's own description of API wallets (approval, expiry, why not to
  reuse an address):
  [Nonces and API wallets](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/nonces-and-api-wallets).

### Small and big blocks on HyperEVM

- HyperEVM has two kinds of blocks:
  - small blocks: ~1 per second, 3M gas limit;
  - big blocks: ~1 per minute, 30M gas limit.
- Which kind of block a transaction goes into depends on its sender, not on
  the transaction. Each EVM address has a "use big blocks" flag:
  - off (the default): all transactions from the address go into small blocks,
    so one that needs more than 3M gas never lands;
  - on: all transactions from the address wait for a big block, even small
    ones.
- You turn the flag on or off with a Hyper Core action (`evmUserModify`),
  signed with the key of that same address. An agent wallet cannot do it.
  `vault_admin.py` does it for you.
- Two setup transactions need a big block: the vault clone (~9M gas) and the
  NAV executor's deployment. Everything else, including every transaction of
  the three processes, fits a small block.
- The executor's deployment used 2,765,404 gas on a mainnet fork. That fits
  3M, but the SDK sets the gas limit to 1.25 x the estimate (~3.46M), and a
  small block does not take a transaction whose limit is over 3M. The
  largest other setup transaction measured, `grantMarketSubstrates` with 7
  substrates, used 396,523 gas.
- `vault_admin.py` turns the flag on for these two transactions and off right
  after. If it fails to turn it off, it says so: run
  `vault_admin.py big-blocks-off` once the transaction has landed.
- **Never start the alpha bot with the flag on.** Each tick would wait
  ~1 minute for a big block.
- Local forks (anvil) have a 30M gas limit for every block. A transaction that
  works on a fork can still fail on mainnet. See [DEVELOPMENT.md](DEVELOPMENT.md#testing).

### Setting up the vault

`vault_admin.py` runs against HyperEVM mainnet only and signs with
`PRIVATE_KEY`. Each command asks for confirmation before it sends anything.

1. **Provision.** Clones a vault from the Fusion factory (big block), then
   grants roles, adds fuses, grants substrates and registers price sources
   (small blocks). Not resumable: a failed run leaves a half-configured vault,
   and a new run clones a new one.

   ```bash
   uv run python3 vault_admin.py provision [--name ...] [--symbol ...]
   ```

   It prints the new addresses (vault, access manager, price manager,
   WithdrawManager, ...). Note them down; later commands take them as
   arguments.

   If you lose them, you can recover **all** of them from the vault address:
   - access manager, price manager, rewards claim manager: the vault's
     getters (`PlasmaVault.get_access_manager_address` and similar);
   - WithdrawManager, context manager, fee manager: the access manager's
     `RoleGranted` events for roles 6, 5 and 7 (no SDK function).

2. **Verify.** Reads the vault back and lists what differs from the expected
   setup. `provision` runs it too.

   ```bash
   uv run python3 vault_admin.py verify --vault 0x... --price-manager 0x...
   ```

3. **Wire NAV.** Grants the confirmer `UPDATE_MARKETS_BALANCES_ROLE`, adds the
   external-state fuses and substrates, then deploys the executor (big block).
   Stop the alpha bot first: it uses the same key. Not resumable.

   ```bash
   uv run python3 vault_admin.py wire-nav --vault 0x... --price-manager 0x... \
       --proposer 0x... --confirmer 0x...
   ```

   The attested account is `HL_MASTER_ADDRESS`'s Core account. The proposer,
   the confirmer and the alpha bot signer must be three different addresses.

What `provision` configures:

| Item | Value |
|---|---|
| Underlying asset | USDC |
| Redemption delay | 0 |
| Roles for the signer | ATOMIST, FUSE_MANAGER, ALPHA, WHITELIST, PRICE_ORACLE_MIDDLEWARE_MANAGER |
| Swapper market | Universal Token Swapper fuse; USDC, UBTC and the DEX router as substrates; slippage cap `SLIPPAGE_WAD` (1%, `hyperevm.py`) |
| ERC20 market | balance fuse over USDC and UBTC |
| Price sources | USDC: fixed $1 feed; UBTC: RedStone push feed |
| NAV market (`wire-nav`) | external-state fuses; Core account, two custodians and the guards as substrates |
| Balance dependencies | the swapper market and the NAV market (`wire-nav`) each depend on the ERC20 market, so the ERC20 market's cached balance follows any token they move |

The price sources are the vault's own. Fusion's global price oracle
middleware on HyperEVM prices none of USDC, UBTC and WHYPE: its
`getAssetPrice` reverts with `UnsupportedAsset()`. The vault's price manager
reads only `latestRoundData()` and `decimals()` from each source.

The vault is private: only `WHITELIST_ROLE` holders can deposit. See the
[access management docs](https://ipor.io/docs/build-on-fusion/atomists/vault-configuration-step-by-step/access-management).

### Mainnet addresses (HyperEVM, chain 999)

These are in `hyperevm.py`. The code reads them from there, never from the
environment.

| Name | Address |
|---|---|
| Fusion factory | `0x6bBc827F34b4e862d15215ABd4AC0E3886181665` |
| Universal Token Swapper fuse | `0xf7B343351bDD33E9Ec09f7ad4051887281779c69` |
| Swapper balance fuse | `0x139dc435B3023Afb75FB1ffD1064481e68Ccba19` |
| ERC20 balance fuse | `0x57d317872297deC31B95d52EB1a889f0Bfe85c2F` |
| External-state operation fuse | `0x96b2cfE0bdD6d9C6BB6381ae81b92b57AE23E473` |
| External-state balance fuse | `0x3E08042B8463028aAE02F3e23Ab9b96D3f2a1F91` |
| USDC | `0xb88339CB7199b77E23DB6E890353E22632Ba630f` |
| UBTC | `0x9FDBdA0A5e284c32744D2f17Ee5c74B284993463` |
| WHYPE | `0x5555555555555555555555555555555555555555` |
| Project X router (Uniswap V3 fork) | `0x1ebdfc75fFE3bA3De61e7138A3e8706aC841Af9b` |
| USDC price feed (fixed $1) | `0x2bB010b50dC49173a55EB75DC0B1de21e668C1f9` |
| UBTC price feed (RedStone) | `0x7d05cd5159f38694a7d4dbf58957146a63c8ad5a` |

- Swap route: USDC -> WHYPE (0.05% pool) -> UBTC (0.3% pool), both ways.
- HyperEVM RPC: `https://rpc.hyperliquid.xyz/evm`.
- Core deposit gateway (`CoreDepositWallet`):
  `0x6b9e773128f453f5c2c60935ee2de2cbc5390a24`. It is not in `hyperevm.py`:
  the code never deposits to Hyper Core.

### Example vault

The example vault: `0xdBEe6621Febce4C51Fa9DD1dB12dCd9d4CC3e7b9`
([explorer](https://hyperevmscan.io/address/0xdBEe6621Febce4C51Fa9DD1dB12dCd9d4CC3e7b9)).

- A read-only example of the setup `provision` and `wire-nav` produce. Do not
  deposit into it.
- It is wound down: no process runs on it, and it holds only dust.

## 3. Keys and roles

Every key and address the three processes use: who creates it, what it needs
and what it signs, and rules for keeping keys safe. Read it before you create
keys and before you move to production.

| Key / address | Created by | Where | Needs | Used for |
|---|---|---|---|---|
| `PRIVATE_KEY` (alpha bot signer) | you: any EVM key | HyperEVM | HYPE; ALPHA role | swaps, withdrawal `release`, the big-block flag |
| `HL_AGENT_KEY` | Hyperliquid; the master approves it | Hyper Core | approved agent of the master | perp orders, leverage |
| `HL_MASTER_ADDRESS` (no key) | you: a wallet you control | Hyper Core | USDC margin | holds the short; the processes only read it |
| `NAV_PROPOSER_KEY` | you: any EVM key | HyperEVM | HYPE; custodian substrate | proposes the NAV |
| `NAV_CONFIRMER_KEY` | you: any EVM key | HyperEVM | HYPE; custodian substrate; `UPDATE_MARKETS_BALANCES_ROLE` | confirms the NAV |

The master account's key never goes to any of the processes. You use it only
in the Hyperliquid app: to deposit margin and to approve the agent.

Rules:

- `provision` makes the alpha bot signer the vault owner and grants it every
  role. This is simple for a test, but not for production: keep the owner and
  atomist keys away from the alpha bot, and give the alpha bot signer only
  ALPHA.
- The proposer, the confirmer and the alpha bot signer must be different keys.
  `wire-nav` refuses otherwise, and the executor rejects a confirm by the
  proposer.
- Each process reads only its own keys. But `main.py` loads one `.env` for all
  roles, so in production give each process its own environment.
- `.env.example` contains anvil's public test key. Never use it with a mainnet
  `PROVIDER_URL`.
- `.env` is in `.gitignore`, but that does not keep it out of backups, archives
  or Docker images. Put real keys in your platform's secret store, not in
  `.env`.
- Keys never appear in logs: every log line is masked.

## 4. Configuration

Every environment variable, its default, and the tested values. Read it when
you fill in `.env` or tune the alpha bot.

All settings come from environment variables; `.env.example` documents each
one. Each process validates them at startup and exits with a clear message on
a bad value.

### Shared

| Variable | Required | Meaning |
|---|---|---|
| `PROVIDER_URL` | yes | HyperEVM RPC URL |
| `PLASMA_VAULT_ADDRESS` | yes | the vault |
| `HL_NETWORK` | yes | `mainnet` or `testnet`. No default, on purpose. `testnet` with a remote RPC is refused, and so is `mainnet` with a local RPC for the alpha bot ("Startup checks"). |
| `HL_MASTER_ADDRESS` | yes | the Core master account (not the agent) |

### Alpha bot

| Variable | Default | Meaning |
|---|---|---|
| `PRIVATE_KEY` | – | alpha bot signer key |
| `HL_AGENT_KEY` | – | agent wallet key |
| `SCHEDULE_INTERVAL_SECONDS` | 60 | tick period |
| `MAX_STEP_USD` | 25 | most USD either leg moves in one tick; must be >= `PERP_MIN_TRADE_USD` ($10) |
| `PERP_LEVERAGE` | 3 | cross-margin leverage; a whole number |
| `PERP_SLIPPAGE_BPS` | 50 | IOC limit price offset from mid |

Fixed in code (see [DEVELOPMENT.md](DEVELOPMENT.md#1-change-the-target-and-the-limits)):

- spot share: `SPOT_SHARE` (50%);
- minimum trade: `SPOT_MIN_TRADE_USD` ($5; smaller swaps cost more in fees
  than they are worth), `PERP_MIN_TRADE_USD` ($10; Hyper Core's minimum order
  value);
- the coin: BTC.

### NAV custodians

| Variable | Default | Meaning |
|---|---|---|
| `NAV_PROPOSER_KEY` | – | proposer key (proposer only) |
| `NAV_CONFIRMER_KEY` | – | confirmer key (confirmer only) |
| `NAV_PROPOSE_SECONDS` | 900 | time between proposals; must be > `NAV_MIN_UPDATE_INTERVAL_S` (30, `provisioning.py`) |
| `NAV_CONFIRM_SECONDS` | 30 | time between the confirmer's checks |
| `NAV_TOLERANCE_USD` | 0.05 | largest difference between the proposed and the re-read value that is still confirmed |

### `vault_admin.py`

The operator commands sign with `PRIVATE_KEY` through `PROVIDER_URL`.
`status`, `deposit` and `redeem` also need the alpha bot's whole environment
(see [Operator commands](#operator-commands)). One variable only they read:

| Variable | Default | Meaning |
|---|---|---|
| `WITHDRAW_MANAGER_ADDRESS` | – | the vault's WithdrawManager; `status` shows the signer's withdrawal only when it is set |

### Logging

| Variable | Default | Meaning |
|---|---|---|
| `LOG_FORMAT` | `console` on a terminal, else `json` | `json`: one object per line; `console`: for a person |
| `LOG_LEVEL` | `info` | `debug` ... `critical` |
| `SERVICE_NAME` | `ipor-fusion-alpha-delta-neutral-cex-example` | the `service` tag on every log line |
| `DEPLOY_ENV` | `dev` | the `env` tag on every log line |
| `GIT_SHA` | – | the `git_sha` tag on every log line; left out when unset |

### Suggested settings

These are the values the example vault ran with, at ~$170 of total assets.
They are not recommendations for a larger vault.

| Variable | Tested |
|---|---|
| `SCHEDULE_INTERVAL_SECONDS` | 60 |
| `MAX_STEP_USD` | 15 |
| `PERP_LEVERAGE` | 3 |
| `PERP_SLIPPAGE_BPS` | 50 |
| `NAV_PROPOSE_SECONDS` | 900 |
| `NAV_CONFIRM_SECONDS` | 30 |
| `NAV_TOLERANCE_USD` | 0.05 |

When you scale up:

- `MAX_STEP_USD`: bound it by the DEX pool depth, since a large swap moves the
  price. The vault reverts a swap that loses more than `SLIPPAGE_WAD` (1%).
- `PERP_LEVERAGE`: higher leverage needs less margin but moves the liquidation
  price closer. See [risks](#71-risks-of-the-strategy). With leverage `k`,
  the two legs hold `N` of spot and `N / k` of margin. They earn
  `funding / (1 + 1/k)` on that: 75% of the funding rate at 3x, 83% at 5x,
  and never more than the funding rate. Each step up in leverage adds less
  return than the one before, and brings liquidation closer.
- `PERP_SLIPPAGE_BPS`: fine for BTC. For another coin it must be more than one
  price tick, or the order never crosses (the alpha bot raises).
- `NAV_PROPOSE_SECONDS`: `vault_admin.py deposit` and `redeem` refuse a NAV
  older than `NAV_MAX_AGE_S` (35 minutes, `vault_admin.py`), so keep it well
  below that.
- `NAV_TOLERANCE_USD`: the difference between two reads grows with the short's
  size (PnL moves between reads). Raise it with the position size.
- `SCHEDULE_INTERVAL_SECONDS`: shorter ticks mean more gas and more Hyper Core
  requests.

## 5. Running

How to start the three processes, what they check at startup, what happens
when they fail, the operator commands for deposits and withdrawals, and how
to wind a vault down. Read it for the first start and for day-to-day
operation.

### Start order

1. Fund the Core account and the three EVM signers (see
   [Prerequisites](#2-prerequisites)).
2. Check the big-block flag is off for the alpha bot signer.
3. Start the proposer and the confirmer:

   ```bash
   uv run python3 main.py --role=proposer
   uv run python3 main.py --role=confirmer
   ```

   They exit at startup if NAV is not wired (`nav not wired`).
4. Wait for the confirmer's first `confirmed` log line.
5. Start the alpha bot:

   ```bash
   uv run python3 main.py --role=alpha
   ```

   At startup it checks the Core account is funded, checks the agent is
   approved by the master, sets the leverage, and logs `bot started`.

### Startup checks

Each process logs `signer gas` (or `signer gas low, top it up`) with its HYPE
balance. The alpha bot also refuses to start when:

- a required variable is missing or invalid (`configuration error`);
- `HL_NETWORK=mainnet` while `PROVIDER_URL` is a local node: real BTC would
  be shorted against spot that exists only on a fork;
- `HL_NETWORK=testnet` while `PROVIDER_URL` is a remote node: the vault's
  real spot would go unhedged, its hedge going to testnet Core;
- `MAX_STEP_USD` is below `PERP_MIN_TRADE_USD` ($10);
- the Core account is not funded, or `HL_AGENT_KEY` is not an agent of
  `HL_MASTER_ADDRESS`.

The custodians refuse to start when:

- a required variable is missing or invalid (`configuration error`);
- `HL_NETWORK=testnet` while `PROVIDER_URL` is a remote node: a testnet
  account's equity would be attested onto a mainnet vault;
- NAV is not wired (`nav not wired`).

A local node, for these checks, is one whose `PROVIDER_URL` host is
`localhost`, `0.0.0.0`, or a loopback or private IP address (such as
`127.0.0.1`, `10.0.0.7` or `192.168.1.10`). Any other host counts as remote,
a fork's included: another hostname, a public IP address, or an address in
`100.64.0.0/10` (carrier-grade NAT, used by some VPNs). Address a fork by
`localhost` or a loopback or private IP address, such as
`http://127.0.0.1:8545`. With any other host, such as `http://anvil:8545`, a
fork on `HL_NETWORK=testnet` is refused, and one on `HL_NETWORK=mainnet` is
not caught.

### Failures

- **Alpha bot:** a tick that raises stops the process. Restart it (your
  deployment's restart policy). This is safe unless the same spot step raises
  on every restart (next item): the alpha bot reads everything again at
  startup.
- **Alpha bot, a spot step that keeps raising:** a restart does not help,
  and the hedge stays where it was. The tick steps the spot leg before the
  perp leg, so a raise in the spot step stops the process before the hedge
  moves.
  - A raise before the swap leaves both legs as the last full tick left them.
  - A swap that lands and then raises (for example, a receipt timeout) leaves
    that one step unhedged until a tick completes.
  - Swaps that land and then raise on every restart add one step each. The
    hedge-lag check stops buying once the hedge trails too far. Selling (a
    withdrawal) is never held back, so the hedge can end up ahead of spot by
    any number of steps: net short.

  The same error on every restart is the sign. Fix its cause.
- **Alpha bot, perp order refused:** not a crash. The tick logs `perp_error`
  and the next tick tries again.
- **Custodians:** a failed pass is logged and the next pass runs as usual.

### Operator commands

`vault_admin.py` (mainnet only, signs with `PRIVATE_KEY`). Use these to test
the whole cycle: deposit, the alpha bot deploys, withdraw.

```bash
uv run python3 vault_admin.py status [--since 2026-09-29T13:00] [--json]
uv run python3 vault_admin.py deposit --vault 0x... --price-manager 0x... --usdc 25 \
    [--allow-stale-nav]
uv run python3 vault_admin.py request-withdraw --vault 0x... --price-manager 0x... \
    --withdraw-manager 0x... --shares 20
uv run python3 vault_admin.py release --vault 0x... --price-manager 0x... \
    --withdraw-manager 0x... [--drop-released]
uv run python3 vault_admin.py redeem --vault 0x... --price-manager 0x... \
    --withdraw-manager 0x... [--allow-stale-nav]
uv run python3 vault_admin.py big-blocks-off
```

- Every command that sends an EVM transaction shows what it will do and waits
  until you type `yes`. `big-blocks-off` asks nothing: it only clears the
  flag.
- `status`: read-only, safe beside a running alpha bot. Shows the vault
  totals, both legs, the funding received, the NAV, and the signer's
  withdrawal (with `WITHDRAW_MANAGER_ADDRESS` set). Needs the alpha bot's full
  environment.
- `deposit`: deposits the signer's USDC.
- `deposit` and `redeem` are priced at the vault's cached `totalAssets`.
  - Both refuse when the NAV was confirmed more than `NAV_MAX_AGE_S`
    (35 minutes) ago, or when the vault does not cache the confirmed value
    yet. They check before the prompt and again after it.
  - `--allow-stale-nav` turns both refusals into a warning.
  - The prompt shows the NAV's age and the spot market's cache drift.
  - Both need the alpha bot's full environment (`HL_AGENT_KEY` included), and
    `--vault` must be `PLASMA_VAULT_ADDRESS`.
  - The check is in `vault_admin.py` only: the vault itself accepts a deposit
    or a redeem at a stale NAV.
- A withdrawal is three steps, all for the signer's own shares:
  1. `request-withdraw`: asks for `--shares`;
  2. `release` (as ALPHA): marks the request redeemable. It refuses when:
     - the request is under 2 seconds old, or its window ends too soon to
       redeem;
     - idle USDC does not cover the payout;
     - shares released for another request are waiting: a release replaces
       them. Pass `--drop-released` if that request was abandoned.
  3. `redeem`: pays the shares out from **idle USDC**, at the current share
     price. Run it right after `release`: nothing reserves the released USDC,
     and the alpha bot may deploy it meanwhile.
- Depositors can also use the [IPOR Fusion app](https://app.ipor.io/fusion),
  if the vault is listed there.

Sample `status` output (the example vault, 2026-10-12, before its wind-down):

```
vault
  total assets:    $169.34 (idle $68.00, spot $69.21, Core $32.13)
  cache drift:     -$0.00
  supply:          140.6061 shares
  share price:     $1.2044

spot
  held:            0.00083159 UBTC ($69.21)
  target:          0.00082434 UBTC
  BTC:             $83,225.43

hedge
  short:           0.00083000 BTC ($69.08)
  delta:           $0.13 spot ahead
  margin:          $23.43
  funding:         +$0.1881, 185 payments since 2026-09-29 02:00

nav
  attested:        $32.1306
  equity:          $32.1605 (pnl $0.3605, deposits $31.8000)
  non-USDC:        none
  confirmed:       2026-10-12 11:58 (10m ago)
  pending:         none

withdrawal
  requested:       none
  window ends:     none
  redeemable:      none
  released:        0.00000000 shares
```

- `total assets`: the vault's `totalAssets`, then the parts it sums: idle
  USDC, the spot market (as last cached) and the Core account (as attested).
  A remainder the parts do not explain shows as `other`, only when there is
  one (none in the sample).
- A field with nothing to show reads `none`. Without NAV wired, the `nav`
  section is the one line `not wired`; without `WITHDRAW_MANAGER_ADDRESS`, the
  `withdrawal` section is `not configured`.
- `delta`: spot value minus short value. Should stay within
  ~`PERP_MIN_TRADE_USD` ($10).
- `cache drift`: the vault's cached spot value minus its value now. It grows
  while the alpha bot is stopped.

### Winding down a vault by hand

How to turn a vault back into USDC and pay it out, the Hyper Core margin
included. For anyone ending a run. No code in this repository unwinds the
legs or moves USDC off Hyper Core: each step below is a transaction you send
yourself, through this repository's classes, `vault_admin.py` or the
Hyperliquid app.

Every step has been run on mainnet.

#### Before you start

- Use the alpha bot's environment in every terminal: every variable of
  [Configuration](#4-configuration) the alpha bot needs.
  - `main.py` and `vault_admin.py` load `.env` from the current directory
    themselves (`dotenv.load_dotenv`).
  - In a Python shell, call `dotenv.load_dotenv()` first, then
    `config.load_config(os.environ)`.
  - If your keys are not in `.env`, set them in the shell's environment the
    way your deployment does.
- Run `vault_admin.py status` before you start and after every step.
- Keep the proposer and the confirmer running until the last `redeem`.
  `redeem` refuses a NAV confirmed more than `NAV_MAX_AGE_S` (35 minutes)
  ago, and the custodians carry the Core account's changes into
  `totalAssets`.
- If the processes have been stopped for a while, check what went stale:
  - the agent approval: with an expired agent, `PerpLeg` fails with "User
    or API Wallet does not exist" and `vault_admin.py status` refuses to
    run. Approve a new one (see [Accounts and funds](#accounts-and-funds));
  - the NAV: start the custodians and wait for a `confirmed` before any
    `redeem`;
  - the signers' HYPE: each process logs `signer gas` at startup;
  - the cached spot value: `cache drift` in `status`. The next swap
    refreshes it.

#### 1. Stop the alpha bot

A tick would buy the spot back and grow the short again.

#### 2. Unwind both legs, in rounds

- Each round sells part of the UBTC, then buys the short back to the UBTC
  left. These are the tick's steps 5 and 6 at a target of zero. Repeat until
  the vault holds no UBTC (`SpotLeg.read_position_ubtc`), or only dust.
- Run the calls from a Python shell in the repository root
  (`uv run python3`), with the alpha bot's environment loaded.
- Sell: `SpotLeg.step_towards(0, max_step_usd)`, with the leg built by
  `alpha_bot.spot_leg_from_config` and a `Web3Context` on `PRIVATE_KEY` (as
  `main.run_alpha` builds them). Keep `max_step_usd` at `MAX_STEP_USD`: the
  vault reverts a swap that loses more than `SLIPPAGE_WAD` (1%) to the
  oracle price.
- Once less than `MAX_STEP_USD` is left, sell all of it
  (`max_step_usd=None`). A remainder under `SPOT_MIN_TRADE_USD` ($5) cannot
  be sold and stays in the vault.
- Buy back: `PerpLeg.step_towards(target_btc)`, the target being the UBTC
  left in BTC (UBTC is 1:1 BTC, `UBTC_DECIMALS` 8). Build the leg as
  `main.run_alpha` does, on `HL_AGENT_KEY`. The order is `reduce_only`.
- `step_towards` does not send a buy-back under `PERP_MIN_TRADE_USD` ($10).
  Size the rounds so that each buy-back is at least that; whatever short is
  left under it after the last round, step 3 closes.
- Read the short (`PerpLeg.read_short_btc`) after each order. A short that
  moved by less than the order was partly filled: buy back again before you
  sell more spot.
- Measured on mainnet: a swap of UBTC to USDC used 479k gas, within the
  small-block budget.

#### 3. Close the short

- Close what is left in the Hyperliquid app with the master account's wallet
  (Positions, Close, market), or with `PerpLeg.step_towards(0)`. A short
  worth less than `PERP_MIN_TRADE_USD` ($10) closes only in the app:
  `step_towards` does not send an order that small.
- The margin is then in the master's Perps balance.

#### 4. Bring the margin back into the vault

The margin belongs to the vault's shareholders: `totalAssets` counts it
through the attestation. Move it into the vault as idle USDC:

1. In the Hyperliquid app, with the master account's wallet: transfer USDC
   from Perps to Spot, then from Spot to HyperEVM ("Transfer to EVM"). Leave
   a few cents on Core for the transfer fee: 200k gas at the HyperEVM base
   fee, times the HYPE price, paid from the Core balance.
2. On HyperEVM, from the master's address: a plain USDC `transfer` to the
   vault's address. The master needs HYPE for the gas.
3. Wait for the next `confirmed` (up to `NAV_PROPOSE_SECONDS`, 900 s). Until
   then `totalAssets` is wrong: it counts the USDC twice, both as idle and
   as attested. A `proposal refused` with `out of tolerance` during the
   move is expected; the next proposal passes. If it repeats, see
   [Monitoring](#6-monitoring).
4. `status` shows the Core part at the dust left, and `total assets` about
   equal to idle USDC plus any UBTC dust.

Do not deposit or redeem from the first transfer until `status` shows this.

If the alpha bot signer holds every share, the master may keep the margin
instead. Then the next `confirmed` lowers `totalAssets` by the margin, and
the share price falls with it. Every other shareholder (the fee recipients
included) loses their part of the margin.

#### 5. Redeem

- `request-withdraw`, `release`, `redeem`, as in
  [Operator commands](#operator-commands).
- Request fewer shares than the signer holds. The Core dust and any UBTC
  dust count in the share price but are not idle USDC, and `release`
  refuses a payout above the idle USDC. Request at most idle USDC /
  `share price` (both in `status`), minus about 1% for the price moving
  meanwhile.
- The fee recipients' shares stay: `vault_admin.py` withdraws only the
  signer's own. To redeem theirs, a fee recipient requests a withdrawal
  itself, and the ALPHA holder releases it.

#### 6. Clean up

- Stop the proposer and the confirmer.
- Revoke the agent: the Hyperliquid app's API page, signed with the master
  account's wallet.
- Move the signers' HYPE away, leaving the gas of the transfer itself.
- Left behind: the dust on Core and in the vault, and the shares you kept.

## 6. Monitoring

Which log events and fields show that the processes work or need attention.
Read it when you set up alerts or look into a problem.

Logs go to stderr. Each line has a constant `msg` and flat fields. Amounts are
decimal strings with the unit in the key (`value_usdc`, `margin_usd`).

### Events to watch

| `msg` | Process | Meaning | Act when |
|---|---|---|---|
| `tick` | alpha bot | one tick: what it saw and did | see the fields below |
| `signer gas low, top it up` | all | HYPE for < `MIN_PASSES_OF_GAS` (20) passes | always |
| `proposed` | proposer | value proposed | missing for > 2 periods |
| `confirmed` | confirmer | value confirmed, vault refreshed | missing for > `NAV_MAX_AGE_S` (35 min) |
| `proposal refused` | confirmer | `reason`: `out of tolerance`, `stale`, `non-USDC on Core`, `own signer` | repeated |
| `propose refused` | proposer | non-USDC token on the Core account | always: move it away by hand |
| `propose failed`, `confirm pass failed` | custodians | a pass raised | repeated |
| `confirmed but refresh failed` | confirmer | `totalAssets` lags until the next pass | no `caught up` within a minute |
| `caught up` | confirmer | a later pass refreshed the vault: `stale_usdc` (the cache before) to `confirmed_usdc` | never |
| `catch-up failed` | confirmer | a read or the refresh raised; the next pass tries again | repeated |

### `tick` fields

| Field | Watch for |
|---|---|
| `spot_ahead_usd` | the unhedged delta. Positive: net long; negative: net short. Should stay within ~`PERP_MIN_TRADE_USD` ($10). |
| `spot_held` | `true` tick after tick: the perp is not filling. With `perp_clamped_by` `dust`: the lot-rounding stall (see [Limits of the code](#72-limits-of-the-code)). |
| `perp_error` | set: the order was refused. Repeated: a real problem. |
| `perp_uncertain` | `true`: the order may have been applied; the next tick reads the venue again. |
| `perp_fill_btc` | `0` tick after tick: the IOC limit does not cross. |
| `margin_usd` | the Core account value. Falling: losses, or margin getting low. |
| `spot_clamped_by`, `perp_clamped_by` | why a step was smaller: `max_step`, `dust`, `usdc_available`. |
| `spot_tx_hash` | the swap's transaction. |

## 7. Risks and limits

What can go wrong: the risks of the strategy itself, and the limits of the
code. Read it before you put real money into the vault.

### 7.1. Risks of the strategy

These come with the strategy itself. Better code does not remove them.

- **Liquidation of the short.** If BTC rises fast, the short loses and its
  margin shrinks. At 3x leverage, a rise of less than ~30% can liquidate it
  (the maintenance margin makes it less). The
  spot gain is in the vault, not on Hyper Core, so it does not help the margin.
- **Leverage tiers.** Hyperliquid caps the leverage per coin, and lowers the
  cap as a position grows. Crossing a tier raises the margin for the whole
  position, not only for the new part. Hyperliquid can also change the
  tiers, so a position can need more margin with no trade of yours. The
  tiers are in the `info` `meta` answer: `maxLeverage` and `marginTableId`
  per coin, and `marginTables`. Read them live, since they change.
- **Negative funding.** When funding is negative, the short pays instead of
  receiving.
- **Basis.** The perp price and the UBTC price can diverge for a while. The
  hedge is in BTC units, not in USD value.
- **UBTC.** UBTC is a wrapped token. It depends on its issuer and bridge, and
  can depeg from BTC.
- **Hyperliquid.** Exchange outages, auto-deleveraging, changes to rules or
  APIs.
- **Oracles.** The vault prices UBTC with the RedStone feed. A wrong or stale
  price means a wrong `totalAssets` and a wrong spot target.
- **DEX liquidity.** Swap price impact and fees on every step. Pool liquidity
  can move to other fee tiers or pools.
- **Timing between HyperEVM and Hyper Core.** The two legs never move in the
  same transaction. Between the swap and the perp order, the position is not
  fully hedged.
- **NAV lag.** The vault sees the Core account's value only after a confirmed
  attestation. Between attestations, `totalAssets` is out of date.

### 7.2. Limits of the code

These are limits of this code, not of the strategy: better code can remove
them. [EXTENDING.md](EXTENDING.md) has designs for most of them.

- **Transfers between the vault and Hyper Core:** none. You fund the margin by
  hand and bring it back by hand (see
  [Winding down a vault by hand](#winding-down-a-vault-by-hand)). Nothing adds
  margin when it gets low, and nothing reduces the position when the margin
  is low.
- **Capital split:** a fixed 50% spot, 50% idle.
- **Withdrawals** are paid from idle USDC only. Nothing sells spot or reduces
  the short to pay a large withdrawal (the alpha bot does it over the next
  ticks, once the target drops).
- **Swap slippage:** the alpha bot sends swaps with no minimum output
  (`min_out` is 0). The vault's value cap, `SLIPPAGE_WAD` (1%), is the only
  protection, so a swap can lose up to 1% to front-running.
- **Lot-rounding stall:** the alpha bot stops growing spot while the hedge
  trails by more than `PERP_MIN_TRADE_USD` ($10). The perp leg rounds its
  order down to the lot size (`10**-szDecimals` BTC, from the `info` `meta`
  answer), so a lag less than one lot above `PERP_MIN_TRADE_USD` rounds to an
  order under it, and the perp leg sends nothing. Both legs then stop, with
  about `PERP_MIN_TRADE_USD` unhedged, until the BTC price moves by up to one
  lot divided by the lag in BTC. Withdrawals still reduce spot.
- **Price feed age:** not checked. The price manager accepts any positive
  price from the UBTC feed, and the alpha bot checks only that the price is
  positive. A stale price shifts the swapper's 1% cap: swaps in one
  direction revert sooner, swaps in the other can lose that much more. It
  also misvalues UBTC in `totalAssets` and in the spot target.
- **NAV bounds:** nothing on-chain limits the attested value. The vault does
  not install the executor's pause pre-hook, so the market's guards (staleness,
  big change) do not apply. The two custodians agreeing is the only control.
  Install the pre-hook before you accept outside deposits.
- **NAV custodians:**
  - any token sent to the Core account (even dust) stops attestation until a
    person moves it away;
  - only spot balances are checked; HLP deposits or staked HYPE on the account
    would be counted;
  - the age of Hyperliquid's equity value is not checked;
  - the custodians attest the Core account's whole equity, so use the account
    for this strategy only.
- **Keys:** one key provisions the vault and runs the alpha bot; keys are read
  from the environment (see [Keys and roles](#3-keys-and-roles)).
- **Alerts:** none. Build them on the log events in
  [Monitoring](#6-monitoring).
- **Funding attribution:** the alpha bot reports total funding received, not
  funding per deposit.
- **Agent wallet expiry:** nothing warns before the agent key expires.
- **Networks:** `vault_admin.py` works on HyperEVM mainnet only.

## 8. Glossary

Short definitions of the terms this guide uses.

| Term | Meaning |
|---|---|
| alpha | in IPOR Fusion, whoever rebalances a vault by calling `execute` with `ALPHA_ROLE`; here, the alpha bot |
| venue | the external system of record for a leg: Hyper Core for the perp, the DEX for the swap |
| venue position | what the exchange holds: one per (account, coin); owns the liquidation price |
| tick | one pass of the alpha bot over both legs |
| step | one trade of one leg, at most `MAX_STEP_USD` |
| dust | a trade below the leg's minimum (`SPOT_MIN_TRADE_USD`, `PERP_MIN_TRADE_USD`); never sent |
| delta | spot value minus short value (`spot_ahead_usd`) |
| NAV | here: the Core account's equity, attested to the vault |
| alpha bot | the process that trades both legs (`main.py --role=alpha`) |
| alpha bot signer | the EVM address of `PRIVATE_KEY`; holds `ALPHA_ROLE` |
| custodian | the proposer or the confirmer |
| master account | the Hyper Core account that holds the margin and the short |
| agent (API) wallet | a key the master approves to trade for it; cannot withdraw |
| big block | a 30M-gas HyperEVM block, ~1 per minute |
| small block | a 3M-gas HyperEVM block, ~1 per second |
