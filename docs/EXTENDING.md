# Delta-neutral BTC bot: extending

Designs for extending the code past the limits in
[SETUP, Limits of the code](SETUP.md#72-limits-of-the-code): what each
extension needs, why, and where it goes in the code. For anyone taking the
example towards production. The designs build on how the code works
([DEVELOPMENT.md](DEVELOPMENT.md)); to set the alpha bot up and run it, read
[SETUP.md](SETUP.md).

- Each extension says how important it is, on one scale:
  - required before production with outside depositors' money;
  - should be done.
- Sizes are rough: lines changed, tests included.
- Names an extension introduces (constants, settings) are suggestions; the
  code has none of them.
- Some designs need an IPOR Fusion SDK newer than the minimum in
  `pyproject.toml`; each names the SDK method or class it needs.
- Terms: custodian, master account, tick, idle USDC and the others are in
  [SETUP's glossary](SETUP.md#8-glossary). `E` is the Core account's
  equity, the value the custodians attest. The NAV market is the vault's
  external-state market (market 50), whose balance is the attested `E`.

## Contents

- [Bounding the attested NAV](#bounding-the-attested-nav) – the executor's
  pause pre-hook, and a cap in the confirmer until it is installed. Required
  before production.
- [Moving USDC between the vault and Hyper Core](#moving-usdc-between-the-vault-and-hyper-core)
  – funding the margin from the vault and returning it, with the attested NAV
  kept right. Required before production.
- [Withdrawals beyond idle USDC](#withdrawals-beyond-idle-usdc) – unwinding
  the legs to pay a withdrawal, and keeping released USDC out of the spot
  target. Required before production.
- [Valuing the Core account by an allowlist](#valuing-the-core-account-by-an-allowlist)
  – attesting allowlisted tokens only, so a token sent to the account no
  longer halts the attestation. Required before production.
- [Smaller extensions](#smaller-extensions) – one entry per smaller limit.
  Required before production: the equity point's age, one snapshot per Core
  read, swap minimums, a guarded UBTC feed. Should be done: the perp limit
  price, funding per deposit, keys per process, alerts on the custodians, a
  liveness monitor, alerts on the alpha bot, gas, the stale-NAV guard,
  executor errors, coin names.

## Bounding the attested NAV

Nothing on-chain bounds the value the custodians attest. The two custodians
agreeing is the only control on what reaches `totalAssets`. Required before
production. Rough size: 40-80 lines for the pre-hook, about 10 lines plus
tests for the confirmer's cap.

- Why the confirmer is not enough: its re-read is independent of the
  proposer's process, but not of its source. Both read the same Hyperliquid
  `portfolio` response. A wrong, stale or hostile answer read alike by both is
  confirmed, with no bound.
- What is missing: the vault does not install `ExternalStatePausePreHook`.
  Without it, the NAV market's guards do not apply to deposits and
  withdrawals:
  - `NAV_BIG_CHANGE_BPS` (50_000, 500%) is set, but nothing pauses the vault
    when a confirm moves the value by more;
  - `NAV_STALENESS_MAX_S` (one day) bounds only how long a proposal stays
    confirmable.
- The fix:
  - register the pre-hook (deployed on HyperEVM; its address is in IPOR
    Fusion's published deployment addresses as `ExternalStatePausePreHook`)
    on `deposit`, `mint`, `depositWithPermit`, `redeem` and `withdraw`, with
    `PlasmaVault.set_pre_hook_implementations` in the SDK;
  - size `NAV_BIG_CHANGE_BPS` to the hedge: a bound that every legitimate
    move fits under. A BTC move `r` changes `E` by about `r` times the
    short's notional, so by about `r` times the short's notional divided by
    `E` in relative terms: roughly `r` times the leverage;
  - set `NAV_STALENESS_MAX_S` to a few proposer intervals, so a stopped
    custodian blocks deposits and withdrawals instead of letting them run at
    an old price;
  - apply the new guard values. A new vault takes the constants at
    provisioning. The executor of a wired vault keeps the guards it cached,
    so revoke the two guard substrates, grant them with the new values, then
    send `syncSubstrates()` to the executor as a transaction of its own
    (`ExternalStateExecutor.sync_substrates` in the SDK). `wire-nav` refuses
    a wired vault.
- A tripped big-change pause stays until it is cleared by
  `ExternalStateUnpauseFuse`: an alpha executes it, carrying the atomist's
  signature. `configure_nav` does not add that fuse: add it with the
  pre-hook, and plan for the unpause before tightening the bound.
- A cheap off-chain bound until then: in `NavConfirmer._confirm_pending`,
  refuse and log at error when a proposal moves the value by more than a cap
  from `chain.attested()`. Choose the cap's form: absolute USD, basis points,
  or both.
- Pointers: `provisioning.NAV_BIG_CHANGE_BPS`, `NAV_STALENESS_MAX_S`,
  `nav_substrates`, `configure_nav`; `nav.NavConfirmer`.

## Moving USDC between the vault and Hyper Core

Nothing moves USDC between the vault and the Core account. The master
account's owner funds the margin by hand and recovers it by hand. Required
before production. Rough size: several hundred lines, depending on the
route.

- Why it matters:
  - the margin cannot follow deposits: `SPOT_SHARE` (1/2) keeps half of the
    vault's capital idle as the counterpart of a margin funded outside the
    vault;
  - a withdrawal cannot reach the Core account's equity;
  - a manual move puts `totalAssets` out of step. USDC sent from Core to the
    vault counts twice (idle and attested) until the custodians attest the
    drop. USDC sent the other way counts nowhere until they attest the rise.
- Route 1, keep the attestation:
  - move the USDC through accounts the vault controls, never by hand;
  - order every move against the attestation, so that `totalAssets` never
    counts the USDC twice or not at all. For example, block deposits and
    withdrawals across the move, or land the attested change in the same
    refresh as the transfer. Blocking needs a pause the vault can set on
    demand: the pause pre-hook of
    [Bounding the attested NAV](#bounding-the-attested-nav) blocks only on a
    big change or a stale NAV;
  - the custodians must attest a value that excludes USDC in transit.
- Route 2, drop the attestation: let the vault own the Core account and price
  it on-chain, through IPOR Fusion's Hyper Core fuses and their balance
  fuse. The vault then moves margin both ways itself, and no custodian is
  trusted. The Hyperliquid example
  ([ipor-fusion-alpha-delta-neutral-hl-example](https://github.com/IPOR-Labs/ipor-fusion-alpha-delta-neutral-hl-example))
  takes this route.
- Pointers: `alpha_bot.SPOT_SHARE`, `target_ubtc`; `core_venue.CoreVenue`
  (its docstring names transfers out of the Core account as not
  implemented); `nav.read_core_account`.

## Withdrawals beyond idle USDC

Withdrawals are paid from idle USDC only, by three manual `vault_admin.py`
commands: `request-withdraw`, `release` and `redeem`. Nothing reserves
released USDC for its redeem. Required before production. Needs
[Moving USDC between the vault and Hyper Core](#moving-usdc-between-the-vault-and-hyper-core)
first, for the Core account's part. Rough size: 150-300 lines.

- Reserving released USDC: released shares stay in idle USDC until the
  redeem. `target_ubtc` counts them as deployable, so the next tick can swap
  them into UBTC, and the redeem then fails for want of idle USDC. Subtract
  the released shares' value (`get_shares_to_release`, at the share price)
  from idle USDC before `target_ubtc`.
- Unwinding: subtract the value of the pending requests, `W`, from the
  deployable capital, so the spot target drops, the spot leg sells and the
  perp leg follows. The margin freed on Core must then come back to the
  vault.
- Open points:
  - what `W` is: the withdraw manager's pending requests, valued at the share
    price. `WithdrawManager.read_pending_requests_info` in the SDK sums their
    shares;
  - who releases the requests, the alpha bot or `vault_admin.py`, and when;
  - latency: the unwind takes several ticks, against the withdraw window.
- Several depositors: `releaseFunds` sets the released shares rather than
  adding to them. `vault_admin.py release` refuses to replace another
  request's released shares, but cannot tell them from its own when they are
  the same size. For several depositors, release the sum of the pending
  requests.
- Pointers: `alpha_bot.target_ubtc`, `AlphaBot.tick` (steps 3 and 4);
  `vault_admin.cmd_request_withdraw`, `cmd_release`,
  `releases_other_shares`, `cmd_redeem`.

## Valuing the Core account by an allowlist

The custodians attest the Core account's whole equity (`E`), which counts
every spot token at its mark. They refuse while any non-USDC balance is
non-zero. That keeps unknown tokens out of `E`, apart from vault deposits
and staked HYPE (below) and the race in
[One snapshot for the Core read](#one-snapshot-for-the-core-read).
But anyone can send a token, dust included, to the account and halt the
attestation until a person moves it away. The NAV then goes stale, not
wrong. Required before production. Rough size: 100-200 lines.

- Hyper Core account modes (`info` `userAbstraction` reports the mode):
  - standard (`default`): separate Spot and Perps USDC balances, as
    [SETUP, Accounts and funds](SETUP.md#accounts-and-funds) describes;
  - unified (`unifiedAccount`): one balance, and spot USDC is the perps'
    collateral;
  - portfolio margin (`portfolioMargin`): spot holdings count towards the
    perps' margin too;
  - the owner can switch modes in the Hyperliquid app.
- The fix: compute `E` from allowlisted tokens only, and stop refusing. Two
  ways:
  - by the account's mode: in unified mode, spot `total`; in standard mode,
    spot plus each perp dex's `accountValue` (Hyperliquid can run several
    perp order books, each with its own margin). Refuse any other mode,
    portfolio margin included, by checking `userAbstraction` on each read;
  - by subtraction: `portfolio`'s value less each non-allowlisted token's
    `total` times its mark (`spotMeta` maps a token to its pair, `allMids`
    gives the mark).
- Cover more than spot tokens: vault deposits (HLP, Hyperliquid's
  market-making vault) and staked HYPE. `nav.non_usdc_balances` checks spot
  balances only, so if `portfolio` counts either, it reaches `E`
  unrefused. Only the account's own key can create either.
- A cross-check that comes with it: on a unified account, `portfolio`'s
  `allTime` value equals spot USDC `total` (both include the perp's
  unrealized PnL). Refusing when they differ by more than a tolerance catches
  Hyperliquid changing either endpoint's meaning. Costs:
  - a tolerance for price moves between the two calls;
  - one more way to halt the attestation;
  - a check of the account's mode (`userAbstraction`), since the identity
    holds only in unified mode.
- Pointers: `nav.read_core_account`, `parse_portfolio`, `non_usdc_balances`,
  `NonUsdcOnCoreError`.

## Smaller extensions

One entry per smaller limit: what it needs, why, where in the code, how
important (the scale at the top) and a rough size.

### Checking the age of the equity point

- What: in `nav.parse_portfolio`, raise when the last `accountValueHistory`
  point's timestamp (milliseconds) is more than about ten minutes old, for
  example `MAX_POINT_AGE_S` (600). The custodian's pass logs it and skips.
- Why: both custodians read the same source. A stale point served by
  Hyperliquid passes the confirmer's tolerance check, so this guard, not the
  second read, is what catches a lagging source. Hyperliquid has so far
  stamped the point with the query's own time, so no stale point has been
  seen yet.
- Importance: required before production. Rough size: 20-40 lines.

### One snapshot for the Core read

- What: in `nav.read_core_account`, read the spot state, then `portfolio`,
  then the spot state again; refuse if either spot read shows a non-USDC
  balance. It costs one more call to Hyperliquid's `info` API per read.
- Why: the non-USDC check and the read of `E` are two calls. A token arriving
  between them is valued into `E` unrefused. The confirmer reads with its own
  pair of calls, so both custodians miss the same token only rarely, but they
  can.
- Importance: required before production, unless
  [the allowlist](#valuing-the-core-account-by-an-allowlist) replaces the
  refusal. Rough size: 15-30 lines.

### A real minimum output on swaps

- What: a swap guard with a real floor: a fresh quote for the swap's exact
  amount and path from the DEX's QuoterV2 (`quoteExactInput`), less a
  tolerance. `OnChainCapOnlyGuard.min_out` returns 0, so only the swapper's
  cap (`SLIPPAGE_WAD`, 1%) bounds a swap, and a swap can lose up to 1% to
  front-running.
- Why a quote and not the oracle price: the quote already includes both
  hops' fees (0.05% and 0.3%) and the price impact at the step's size. A
  floor from the oracle price must leave room for them, and they grow with
  the step.
- The tolerance is a bound on a normal fill, not a loss budget:
  `expected cost + z x noise`.
  - expected cost: what the quote leaves out. Small, since the quote prices
    this exact swap.
  - noise: how far the price moves between the quote and the block,
    `sigma_annual x sqrt(block time / one year)`. About 1.2 bps for BTC at
    50% annual volatility over 2 s.
  - z: how often a normal swap may revert. z = 2 reverts about 1 swap in 40
    if the noise is normal.
  - Log the quote with the realized output. A growing difference means
    someone trades against the swaps, or the tolerance is wrong.
- The swapper's cap stays as a second floor, independent of the first: it
  uses the oracle price, so a pool moved before the quote does not move it.
- `min_out` has an `urgency` argument, which the spot leg passes as 0. A
  guard can widen the tolerance with it when the hedge is far behind, up to
  the cap.
- Tests: the floor reaches the batch, and an unreachable floor reverts it.
- Where: `spot_leg.py`, next to `OnChainCapOnlyGuard`;
  `alpha_bot.spot_leg_from_config` picks the guard. The paths are
  `SpotLegConfig.increase_path` and `decrease_path`. The IPOR Fusion SDK has
  no QuoterV2 wrapper: add one there.
- Importance: required before production. Rough size: 60-120 lines.

### A guarded UBTC price feed

- What: wrap the RedStone UBTC feed in a `ChainlinkGuardedPriceFeed` and
  register the wrapper as UBTC's price source. Fusion's factory makes it:
  `ChainlinkGuardedPriceFeedFactoryProxy`
  (`0xb08E30BB4d30F4332a89594a050f2a9691C1af23`), `create`. The wrapper
  reverts when the feed's `updatedAt` is older than `MAX_STALE_PERIOD`.
- Why: the price manager checks only that the price is positive. A feed that
  stopped updating keeps pricing UBTC, and nothing reports it.
- Only the staleness guard works on this feed. The wrapper's deviation guard
  compares the latest answer with the mean of earlier rounds, read with
  `getRoundData`. The RedStone feed keeps no earlier rounds: it reports round
  id 1, and `getRoundData` answers for no other round. The wrapper skips the
  deviation check while the round is the one it was created at.
- `MAX_STALE_PERIOD`: above the feed's longest gap between updates, and at
  most 7 days (the contract's limit). RedStone pushes on a price move or a
  heartbeat. Measure the gap from `updatedAt` in `latestRoundData()` over a
  few days before you choose. `create` reverts if the feed is already stale.
- The cost: while the feed is stale, every read of UBTC's price reverts. The
  alpha bot cannot swap or size its target. The confirmer's balance update
  reverts too: it refreshes the ERC20 market, which values UBTC. So
  attestation stops until the feed updates. Alert on it.
- A guard against price jumps, if you need one: the price manager's own price
  validation. An ATOMIST sets a maximum change per asset
  (`updatePriceValidation`). The vault then reverts a hooked call when the
  price has moved further than that from a stored baseline. Three catches:
  - the vault runs the check only through `ValidateAllAssetsPricesPreHook`,
    which is not deployed on HyperEVM;
  - the IPOR Fusion SDK wraps neither `updatePriceValidation` nor that
    pre-hook;
  - a real BTC move past the limit reverts the hooked calls until an ATOMIST
    resets the baseline. In a crash, that is when the spot leg must swap.
- Feed traits, for any other wrapper: 8 decimals; `description()` and
  `version()` answer; `aggregator()` reverts (RedStone's own adapter, not a
  Chainlink proxy).
- Where: `hyperevm.UBTC_PRICE_FEED` is the source `provision` registers and
  `verify` expects; point it at the wrapper. On an existing vault, a holder
  of `PRICE_ORACLE_MIDDLEWARE_MANAGER_ROLE` calls
  `PriceOracleMiddlewareManager.set_assets_price_sources`.
- Importance: required before production. Rough size: 5-20 lines, plus the
  wrapper's deployment.

### A perp limit price from the spread

- What: derive the perp leg's IOC limit price from the order book, not from
  the fixed `PERP_SLIPPAGE_BPS` (default 50) offset from mid.
- Why:
  - the leg reads only mid (`CoreVenue.mid`), never the bid, the ask or the
    depth, so it cannot know the spread;
  - a limit on the right side of mid but inside the spread fills nothing. It
    comes back as an empty fill with no error (`perp_fill_btc` 0), every
    tick. The leg's own check catches only an offset under one price tick;
  - 50 bps is loose for BTC: close to a market order with a safety net.
- The tolerance, as for swaps: `expected cost + z x noise`. Expected cost is
  half the spread plus the impact at the step's size. Noise is about 1.2 bps
  (see [swaps](#a-real-minimum-output-on-swaps)), so the spread dominates.
  An estimate, not measured: 10-25 bps should fill a small BTC order. Check
  it against real fills first.
- Widening with the gap: `tolerance(gap) = base + widening x urgency(gap)`.
  Tight while the hedge is close to its target; wider when it is far
  behind, since an unhedged gap also costs: about
  `gap_usd x sigma_annual x sqrt(expected delay / one year)`.
- Keep `MAX_STEP_USD` fixed and let the tolerance be the knob that adapts. A
  leg that both widens and shrinks its steps under stress pays more per BTC
  and takes longer.
- Where: `perp_leg.PerpLeg.step_towards`, where it computes `limit_px`; a
  book read in `CoreVenue` and `core_venue_hl.CoreVenueHL`.
- Importance: should be done. Rough size: 60-120 lines.

### Funding per deposit

- What: attribute the funding the short receives to deposits, and reconcile
  the attribution with the venue position. The code reports total funding
  only (`CoreVenue.funding_since`, shown by `vault_admin.py status`).
- Why: with several depositors entering and leaving at different times,
  total funding says nothing about what each earned.
- Shape: keep slices (our bookkeeping entries, each a part of the venue
  position) in a persistent store, and correct them from the venue: the
  venue is always right. The code keeps no state between ticks, so this
  adds the first persistent store.
- Reconciliation, on every read of the venue position: compare its `szi`
  with the sum of the slices, and log loudly when they differ. A
  liquidation shows up exactly like this: the slices exceed the venue.
- A guard in the funding split: attribute at most the whole payment,
  `share = min(1, sum of slices / abs(szi))`. A stale record then only ever
  attributes less funding, never invents it. The guard contains the error,
  the reconciliation reports it: build both. A guard alone hides a
  liquidation.
- The store:
  - write atomically: a temporary file, then `os.replace`. A crash in the
    middle of a plain write leaves a file that cannot be read, while the
    venue position is still open;
  - keep the previous version (`.bak`) to restore by hand;
  - validate on load: required fields, plausible ranges, known coins. A
    file that parses can still be wrong;
  - write on every tick; never keep state only in memory;
  - current state (the slices) fits a JSON file. Append-only history
    (funding entries) goes to SQLite or JSONL: rewriting a whole file per
    entry gets slow;
  - keep it behind a small interface, like `CoreVenue`, so that the
    storage can change without touching the tick;
  - take a lock per Core account at startup and refuse to start when it is
    held: two processes on one account attribute the funding twice.
- Where: `core_venue.VenuePerpPosition` (`szi`), `CoreVenue.funding_since`.
- Importance: should be done. Rough size: 200-400 lines.

### Keys per process

- What: give each process (`--role=alpha`, `proposer`, `confirmer`) only its
  own key, for example with an `--env-file` argument (default `.env`) and one
  file per role.
- Why: `main.py` loads one `.env`, so every process holds `PRIVATE_KEY`,
  `HL_AGENT_KEY` and both custodian keys, and reads its own by discipline
  only. The two custodians then guard against a bug, not a compromise: one
  exploited process holds both custodian keys.
- A cheap first step: `main.run_custodian` warns at startup when the other
  custodian's key or `PRIVATE_KEY` is set in its environment.
- Importance: should be done. Rough size: 20-40 lines.

### Alerts on the custodians

- What, in increasing cost:
  - count the confirmer's consecutive refused proposals and log at error
    after N;
  - an absence check outside the processes: no `confirmed` event for longer
    than the proposer's interval plus a margin, while the proposer is meant
    to run (`vault_admin.py status` shows the last confirm's age);
  - a real alert channel on the log events of
    [SETUP, Monitoring](SETUP.md#6-monitoring).
- Why: a confirmer that refuses every proposal logs one warning per proposal
  and nothing else. One refusal is ordinary drift between the two reads;
  many in a row are not. The attested value stops moving while the hedge
  moves, and `totalAssets` goes stale quietly.
- The tolerance: `NAV_TOLERANCE_USD` (default `DEFAULT_NAV_TOLERANCE_USD`,
  $0.05) is a fixed amount, while `E` moves with BTC between the proposal and
  the re-read. Make it grow with the hedge: a fraction of `E` with a dollar
  floor, or the short's size times an expected BTC move over the confirm
  delay. Otherwise refusals become routine as the short grows.
- The Core account's mode: `info` `userAbstraction` (unified, portfolio
  margin or default) decides what every balance read means, and the owner
  can change it in the Hyperliquid app. Log it in the `custodian started`
  event, or refuse an unexpected mode.
- Importance: should be done. Rough size: 30-60 lines for the counter and the
  mode; the rest depends on the alert channel.

### A liveness monitor for the legs

- What: escalate when the hedge stays out of band for too long. Two checks,
  the first to build first:
  - dwell: one timestamp, `out_of_band_since`. Clear it in band, set it on
    the first tick out of band, escalate when it is older than `T_MAX_S`;
  - rate: is the gap in BTC shrinking? Smooth it over the last `W` ticks
    (about 10) where a leg traded; escalate when it does not shrink, or
    when the projected time to the band exceeds `T_MAX_S`.
- Why: every tick steps towards the target, but nothing checks that it
  arrives. A leg that stalls logs a normal `tick` event every time. The
  stalls, from the `tick` fields:
  - not enough Core margin to grow the short: `perp_error`, every tick.
    Needs a transfer to Core, not another order;
  - a limit price that does not cross: `perp_fill_btc` 0, every tick. See
    [the perp limit price](#a-perp-limit-price-from-the-spread);
  - a gap that grows faster than `MAX_STEP_USD` per tick:
    `perp_clamped_by` `max_step`, every tick. Needs a larger step or a
    shorter interval;
  - a lag just over `PERP_MIN_TRADE_USD` that the lot rounding shrinks
    under it: `spot_held` `true` and `perp_clamped_by` `dust`, every tick.
    Ends when the BTC price moves (see
    [SETUP, Limits of the code](SETUP.md#72-limits-of-the-code));
  - Hyperliquid in reduce-only mode or capping the position: increases
    refused, decreases accepted. Only a person can act.
- Which stalls matter: one that blocks growing the short leaves the vault
  net long, which is dangerous. One that blocks reducing it is not.
- Units: the dwell check in USD (`spot_ahead_usd`), since the risk is a
  dollar amount. The rate check in BTC, since only trades change it: in
  USD, a falling BTC price shrinks the gap with no trade at all.
- The band: the code has none, the perp leg trades any gap from
  `PERP_MIN_TRADE_USD` ($10) up. Set it above `MAX_STEP_USD`: the logged
  `spot_ahead_usd` is read before the tick's own swap and perp order, so a
  healthy tick can log a gap of up to `MAX_STEP_USD`.
- `T_MAX_S` is a risk setting: how long you accept carrying a gap of that
  size. A loss of about `gap_usd x sigma_annual x sqrt(T_MAX_S / one year)` is
  what you accept.
- Persist `out_of_band_since`: a process that restarts resets it, and a
  crash-looping one never alerts.
- Where: `alpha_bot.AlphaBot.tick` and `TickReport`; the persistent store of
  [Funding per deposit](#funding-per-deposit), or a check on the `tick`
  events outside the process.
- Importance: should be done. Rough size: 40-80 lines.

### Alerts on the alpha bot

- What: signals for the alpha bot, beside those of the `tick` fields
  ([SETUP, Monitoring](SETUP.md#6-monitoring)):
  - the age of the last `tick` event, checked outside the process;
  - the distance from mark price to the short's liquidation price;
  - the alpha bot signer's big-block flag, at startup and then about
    hourly;
  - gas per swap batch, against the small-block limit (3M gas, see
    [SETUP, Small and big blocks](SETUP.md#small-and-big-blocks-on-hyperevm));
  - BTC's maximum leverage on Hyperliquid, when it changes;
  - the tick's duration: alert when its 95th percentile over an hour
    exceeds 0.8 x `SCHEDULE_INTERVAL_SECONDS`, not on a single slow tick.
- Why:
  - a supervisor that restarts the process misses one that hangs (an RPC
    call with no timeout) or crash-loops. The tick's age catches both;
  - nothing reads the liquidation price, though the code parses it;
  - with the flag on, every swap waits about a minute for a big block and
    trades on an old price. SETUP's start order checks it by hand only;
  - with the flag off, a batch whose gas limit is over 3M never lands. The
    SDK sets the limit to 1.25 x the estimate, so a batch fails once its
    gas estimate passes 2.4M (3M / 1.25). The swap batch measured about
    1.6M gas (`GAS_PER_BATCH`);
  - Hyperliquid can lower the maximum leverage. A position then needs more
    margin with no trade of ours (see
    [SETUP, Risks of the strategy](SETUP.md#71-risks-of-the-strategy));
  - a slow tick delays the next one (see
    [DEVELOPMENT, One thread](DEVELOPMENT.md#one-thread-ticks-never-overlap)),
    so the alpha bot reacts more slowly and logs nothing about it. A single
    slow tick is usually a slow RPC; a rising average is the signal. The
    code does not log the duration: time `AlphaBot.run_tick`, or take the
    gap between two `tick` events less the interval.
- Where: `core_venue.VenuePerpPosition.liquidation_px`, read by
  `core_venue_hl.CoreVenueHL`; `vault_admin.big_blocks_flag`; the maximum
  leverage is `maxLeverage` in the `info` `meta` answer. `CoreVenueHL`
  caches that answer at construction (for `szDecimals`), so read it again
  for this check.
- Importance: should be done. Rough size: 40-80 lines; the rest depends on
  the alert channel.

### Watching the signers' gas

- What:
  - a minimum runway per role: `check_signer_gas` warns below
    `MIN_PASSES_OF_GAS` (20) passes. That fits the alpha bot, which sends only
    on deposits and drift. A custodian sends every cycle, so 20 passes is a
    few hours of warning;
  - re-run the check about hourly for all three processes, as a second, slow
    job in the `Scheduler`. `check_signer_gas` runs at startup only, so a
    process running for days never warns again;
  - show the custodians' HYPE in `vault_admin.py status`, with its runway:
    gas per transaction times transactions per hour times the gas price. Both
    addresses are in the NAV market's substrates.
- Why: a signer that runs dry fails as a transaction error, which reads as a
  broken pass rather than an empty wallet.
- Pointers: `alpha_bot.check_signer_gas`, `MIN_PASSES_OF_GAS`;
  `main.CUSTODIAN_GAS_PER_PASS`, `run_custodian`; `scheduler.py`.
- Importance: should be done. Rough size: 40-80 lines.

### The stale-NAV guard and the node's clock

- What: in `vault_admin.refuse_unless_nav_fresh`, also refuse when the
  machine's time minus the latest block's timestamp exceeds a small bound.
- Why: `NavStatus.confirmed_age_s` measures against the node's latest block.
  A node stuck hours behind reads an old confirm as fresh, since both
  timestamps come from it.
- A related assumption: the NAV stays younger than `NAV_MAX_AGE_S` (35
  minutes) only because `NavProposer` proposes every cycle, whether or not
  `E` moved. Whoever makes it propose only on a change also needs a
  heartbeat proposal well inside `NAV_MAX_AGE_S`, or a guard comparing `E`
  with the attested value instead of the age.
- Importance: should be done. Rough size: 10-20 lines.

### Telling a missing executor from a misread

- What: around `ExternalStateExecutor.for_vault`, take only "no executor
  deployed" (its storage slot reads zero) as "not wired", and let every
  other error propagate. The code catches `ValueError`. The SDK's
  `ExternalStateError` covers both a zero slot and a malformed one (not an
  address), so catching it alone still reads a corrupt slot as "not wired":
  tell the two apart, or have the SDK raise a distinct error for each.
- Why: web3 raises `json.JSONDecodeError`, a `ValueError`, when an RPC
  answers 200 with a body that is not JSON. Such a misread:
  - in `nav.VaultNavReads.__init__`, becomes `NavNotWiredError`, so a
    custodian exits at startup and `status` prints "NAV not wired";
  - in `vault_admin.cmd_wire_nav`, skips the check that the vault has no
    executor yet, and `wire-nav` runs against a wired vault.
- Importance: should be done. Rough size: 10-30 lines, plus an SDK newer
  than the minimum in `pyproject.toml`.

### Coin names from Hyper Core

- What: reject or quote coin names outside `[A-Za-z0-9._-]` in
  `nav.describe_balances`.
- Why: it prints spot coin names as Hyper Core sends them, into the
  custodians' `core_non_usdc` log field and `vault_admin.py status`. Anyone
  can send a token to the account, so the name is chosen by its sender. A
  separator of the status line (`|`, `,` or `=`) in a name breaks that line,
  and a control character garbles a terminal. The JSON output escapes both,
  and Hyperliquid restricts token names today.
- Importance: should be done. Rough size: 10-20 lines.
