"""NAV attestation: the Core account's equity, proposed and confirmed onto the vault.

The vault's external-state market carries the value of the Core account behind
the hedge. Two custodians, each its own process with its own key, move it
on-chain: the proposer reads the value and proposes it; the confirmer re-reads
it independently, confirms the proposal if the two agree within a tolerance,
and refreshes the vault so the value reaches `totalAssets`.

What is attested is E, the account's equity:

    E = D + P
    D = the net amount deposited into the account: the hedge's margin
    P = uPnL + realized PnL + funding - fees: what the hedge has earned

The margin counts as the vault's, deposited by hand or not, so a hedge loss
shows as E falling. Hyperliquid reports E as the `accountValueHistory` series
of its `portfolio` and P as `pnlHistory`; each value is the last point of the
`allTime` period. `portfolio` gives E whatever the account's mode, which the
perp clearinghouse's `accountValue` does not: it under-reports on a unified
account. P is logged beside E, never attested; `allTime` covers the account's
whole life, so P is the hedge's only while the account holds nothing but this
strategy.

The executor tracks a `uint256`, so E is floored at 0 for the attestation; E
below 0 means a liquidated account, and 0 is right then.

`portfolio` values every spot token at its mark, so anything but USDC on the
account -- tokens anyone can send there included -- would reach the NAV
unasked. While any non-USDC spot balance is non-zero, both custodians refuse:
the proposer proposes nothing, the confirmer confirms nothing.

Known flaws, each with what would close it:

- Nothing on-chain bounds the attested value: without a pause pre-hook the
  market's guards are inert, so the two custodians agreeing is the only
  control on what reaches `totalAssets`. The confirmer's independent re-read
  is that control. Closed by installing the executor's pause pre-hook, which
  makes the market's big-change and staleness guards bind. Without it, the
  vault is unsafe for other people's money.
- Anyone can halt the attestation: a spot send of any token, dust included,
  to the account makes both custodians refuse until a person moves it away;
  the NAV goes stale, not wrong. Closed by valuing an allowlist of tokens
  instead of refusing.
- Only spot balances are checked. Should `portfolio` count vault deposits
  (such as HLP, Hyperliquid's market-making vault) or staked HYPE (both
  unchecked), they reach E unrefused; only the account's own key can make
  either. Closed by checking them too, or by the allowlist above.
- The non-USDC check and the read of E are two calls, not one snapshot: a
  token arriving between them is valued into E unrefused. The confirmer's
  independent pair of calls makes both custodians missing it unlikely. Closed
  by re-checking the spot state after the read.
- The `accountValueHistory` point is taken as current; its age is not checked
  (observed stamped with the query's own time, i.e. live). Closed by refusing
  a point older than a few minutes: both custodians read the same source, so
  this guard, not the second read, is what catches a lagging source.

Unlike the bot's tick, a custodian pass catches whatever it raises, logs it and
waits for the next pass: there is no hedge to protect by crashing, and a
missed pass is made up by the next one -- a stale proposal is overwritten by
the next propose.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any, Protocol

from eth_typing import ChecksumAddress
from ipor_fusion import (
    Amount,
    BalanceProposal,
    ExternalStateExecutor,
    PlasmaVault,
    Web3Context,
)

import hyperevm
from logging_config import get_logger, units_to_str
from provisioning import (
    ERC20_MARKET,
    NAV_MARKET,
    NAV_MIN_UPDATE_INTERVAL_S,
    NAV_STALENESS_MAX_S,
)


class CoreAccountReader(Protocol):
    """The two `hyperliquid.info.Info` calls the value needs."""

    def portfolio(self, user: str) -> Any: ...

    def spot_user_state(self, address: str) -> Any: ...


@dataclass(frozen=True)
class CoreAccountValue:
    """The Core account's equity E and the hedge's all-time PnL P, in USDC
    units, rounded down; both signed. From one `portfolio` response, so the two
    are the same snapshot."""

    equity_usdc: int
    hedge_pnl_usdc: int

    @property
    def attestable(self) -> int:
        """E as the executor can hold it: a `uint256`."""
        return max(self.equity_usdc, 0)

    @property
    def net_deposits_usdc(self) -> int:
        """D = E - P: what was moved into the account, net of what left it."""
        return self.equity_usdc - self.hedge_pnl_usdc


class NonUsdcOnCoreError(RuntimeError):
    """The Core account holds a spot token other than USDC: `portfolio` would
    count it into E at its mark."""

    def __init__(self, master: ChecksumAddress, balances: Mapping[str, Decimal]):
        self.balances = dict(balances)
        super().__init__(f"non-USDC on Core account {master}: {self.describe()}")

    def describe(self) -> str:
        return describe_balances(self.balances)


def describe_balances(balances: Mapping[str, Decimal]) -> str:
    """`HYPE:150=0.5,PURR:1=12`: for a log field and for a person."""
    return ",".join(f"{coin}={total}" for coin, total in balances.items())


def read_core_account(
    info: CoreAccountReader, master: ChecksumAddress
) -> CoreAccountValue:
    """E and P of `master`'s Core account. Raises `NonUsdcOnCoreError` while it
    holds anything but USDC, and `ValueError` on a malformed response: a
    malformed read must not be attested as 0."""
    balances = non_usdc_balances(info.spot_user_state(master), master)
    if balances:
        raise NonUsdcOnCoreError(master, balances)
    return parse_portfolio(info.portfolio(master), master)


def parse_portfolio(response: Any, master: ChecksumAddress) -> CoreAccountValue:
    """E and P from a `portfolio` response, in USDC units.

    The response is a list of `[period, {"accountValueHistory": [[ms,
    "value"], ...], "pnlHistory": [...], ...}]`; E and P are `allTime`'s last
    points. Raises `ValueError` on any other shape."""
    try:
        all_time = dict(response)["allTime"]
        _, raw_equity = all_time["accountValueHistory"][-1]
        _, raw_pnl = all_time["pnlHistory"][-1]
        equity, pnl = Decimal(raw_equity), Decimal(raw_pnl)
    except (KeyError, IndexError, TypeError, ValueError, InvalidOperation) as exc:
        raise ValueError(f"malformed portfolio response for {master}: {exc!r}") from exc
    if not (equity.is_finite() and pnl.is_finite()):
        raise ValueError(
            f"non-finite all-time value for {master}: {raw_equity!r}, {raw_pnl!r}"
        )
    return CoreAccountValue(
        equity_usdc=_usdc_units_floor(equity), hedge_pnl_usdc=_usdc_units_floor(pnl)
    )


# USDC's spot token index on Core; a token is USDC only by name and index both.
CORE_USDC_TOKEN = 0


def non_usdc_balances(response: Any, master: ChecksumAddress) -> dict[str, Decimal]:
    """The non-zero spot balances other than USDC, keyed `coin:token` (a name
    alone need not be unique), from a `spotClearinghouseState` response
    (`{"balances": [{"coin": .., "token": .., "total": ..}, ...], ...}`), in
    its order. Raises `ValueError` on any other shape."""
    try:
        totals = [
            (entry["coin"], entry["token"], Decimal(entry["total"]))
            for entry in response["balances"]
        ]
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise ValueError(f"malformed spot state for {master}: {exc!r}") from exc
    for coin, token, total in totals:
        # `type`, not `isinstance`: `False` and `0.0` must not pass as index 0.
        if type(token) is not int:
            raise ValueError(f"malformed spot token index for {master}: {token!r}")
        if not total.is_finite():
            raise ValueError(f"non-finite spot balance for {master}: {coin} {total}")
    return {
        f"{coin}:{token}": total
        for coin, token, total in totals
        if (coin, token) != ("USDC", CORE_USDC_TOKEN) and total != 0
    }


def _usdc_units_floor(value: Decimal) -> int:
    # Towards minus infinity: E is never overstated, and P rounds the same way.
    return int(
        value.scaleb(hyperevm.USDC_DECIMALS).to_integral_value(rounding=ROUND_FLOOR)
    )


def format_usdc(units: int) -> str:
    """For a person: `vault_admin.py`'s output; `-$1.8462` when negative."""
    # Four places: the value is a few dollars, and two reads of it differ by
    # fractions of a cent.
    sign = "-" if units < 0 else ""
    return f"{sign}${Decimal(abs(units)).scaleb(-hyperevm.USDC_DECIMALS):,.4f}"


def usdc_str(units: int) -> str:
    """For a log field (`value_usdc`): full precision, no symbol."""
    return units_to_str(units, hyperevm.USDC_DECIMALS)


class NavReads(Protocol):
    """What can be read of one account's attestation, without sending.

    Declared by the consumers, like `alpha_bot.SpotLegProtocol`: the
    custodians and `vault_admin.py status` can then be tested over a plain fake
    rather than over faked SDK `Call`s. `VaultNavReads` is the real one."""

    def pending(self) -> BalanceProposal | None:
        """The proposal awaiting confirmation; `None` between cycles, since a
        confirm deletes it."""
        ...

    def last_updated(self) -> int:
        """Block timestamp of the last confirm; 0 if there has never been one."""
        ...

    def latest_block_timestamp(self) -> int:
        """The clock `last_updated` is compared with."""
        ...

    def attested(self) -> int:
        """The NAV market's value in the vault, USDC units."""
        ...

    def confirmed(self) -> int:
        """The executor's balance of the account, USDC units: the value last
        confirmed. `attested` caches it once the vault is refreshed."""
        ...


class NavChain(NavReads, Protocol):
    """What the custodians need from the chain, bound to one signer and one
    attested account: the reads, plus the sends. `VaultNavChain` is the real
    one."""

    @property
    def signer(self) -> ChecksumAddress: ...

    def propose(self, value: int) -> int:
        """Propose `value` in USDC units; the proposal's nonce."""
        ...

    def confirm(self, proposal_hash: bytes) -> None: ...

    def refresh(self) -> None:
        """Re-read the vault's markets, so a confirmed value reaches
        `totalAssets`."""
        ...

    def total_assets(self) -> int: ...


class NavNotWiredError(RuntimeError):
    """The vault has no external-state executor: `wire-nav` has not run."""


def latest_block_timestamp(ctx: Web3Context) -> int:
    """`ValueError` if the node leaves the timestamp out."""
    block = ctx.get_block("latest")
    if "timestamp" not in block:
        raise ValueError("the latest block came without a timestamp")
    return block["timestamp"]


class VaultNavReads:
    """The real `NavReads`, over the `ipor_fusion` SDK: the vault's
    external-state executor for the proposal and the last confirm, the vault
    itself for the attested value. It matches the Protocol structurally, so it
    does not name it as a base class."""

    def __init__(
        self, ctx: Web3Context, vault_address: ChecksumAddress, master: ChecksumAddress
    ):
        """Raises `NavNotWiredError` if the vault has no executor yet."""
        self._ctx = ctx
        self._master = master
        self._vault = PlasmaVault(ctx, vault_address)
        try:
            self._executor = ExternalStateExecutor.for_vault(ctx, vault_address)
        except ValueError as exc:
            raise NavNotWiredError(str(exc)) from exc

    def pending(self) -> BalanceProposal | None:
        return self._executor.pending_proposals(self._master).call()

    def last_updated(self) -> int:
        return self._executor.last_updated(self._master).call()

    def latest_block_timestamp(self) -> int:
        return latest_block_timestamp(self._ctx)

    def attested(self) -> int:
        return self._vault.total_assets_in_market(NAV_MARKET).call()

    def confirmed(self) -> int:
        return self._executor.balances(self._master).call()


class VaultNavChain(VaultNavReads):
    """The real `NavChain`: the reads, plus the custodians' sends on the
    vault's NAV market as `ctx`'s signer."""

    def __init__(
        self, ctx: Web3Context, vault_address: ChecksumAddress, master: ChecksumAddress
    ):
        """Raises `NavNotWiredError` if the vault has no executor yet, and
        `RuntimeError` if `ctx` cannot sign."""
        if ctx.signer is None:
            raise RuntimeError("Web3Context has no signer; a custodian must send")
        super().__init__(ctx, vault_address, master)
        self._signer = ctx.signer

    @property
    def signer(self) -> ChecksumAddress:
        return self._signer

    def propose(self, value: int) -> int:
        receipt = self._executor.propose_balance(self._master, Amount(value)).send()
        return self._executor.find_balance_proposed(receipt["logs"], self._master).nonce

    def confirm(self, proposal_hash: bytes) -> None:
        self._executor.confirm_balance(self._master, proposal_hash).send()

    def refresh(self) -> None:
        # The ERC20 market too: it carries the spot UBTC, and its cached value
        # goes stale between the bot's batches just the same.
        self._vault.update_markets_balances([ERC20_MARKET, NAV_MARKET]).send()

    def total_assets(self) -> int:
        return self._vault.total_assets().call()


class NavProposer:
    """Each pass: read the value and propose it, logging the hedge's PnL
    beside it.

    No skip when unchanged: a pass costs little, and proposing every time keeps
    the pending value fresh for the confirmer's re-read.

    Non-USDC on the account refuses the pass, logged once per set of coins
    while it lasts rather than once per pass: it needs a person, and the log
    level is what alerts one."""

    def __init__(self, chain: NavChain, read_account: Callable[[], CoreAccountValue]):
        self._chain = chain
        self._read_account = read_account
        self._refused_coins: frozenset[str] | None = None
        self.logger = get_logger("NavProposer")

    def run_tick(self) -> None:
        try:
            account = self._read_account()
            self._refused_coins = None
            nonce = self._chain.propose(account.attestable)
        except NonUsdcOnCoreError as exc:
            coins = frozenset(exc.balances)
            if coins != self._refused_coins:
                self.logger.error(
                    "propose refused",
                    reason="non-USDC on Core",
                    core_non_usdc=exc.describe(),
                )
                self._refused_coins = coins
            return
        except Exception as exc:
            self.logger.error("propose failed", error=_describe(exc))
            return
        self.logger.info(
            "proposed",
            nonce=nonce,
            value_usdc=usdc_str(account.attestable),
            hedge_pnl_usdc=usdc_str(account.hedge_pnl_usdc),
        )


class NavConfirmer:
    """Each pass, confirm the pending proposal if this process agrees with it:

    1. nothing pending -> nothing to do;
    2. proposed by this process's own signer -> refuse (a misconfiguration:
       the executor rejects it too, but the log should name it);
    3. older than the executor's staleness limit -> refuse, since a confirm
       sent now reverts; the next propose replaces it;
    4. under the executor's minimum update interval since the last confirm ->
       wait for a later pass, since a confirm sent now reverts too;
    5. re-read the value independently; non-USDC on the account, or further
       from the proposal than the tolerance -> refuse and leave it to expire
       or be overwritten;
    6. confirm, then refresh the vault so the value reaches `totalAssets`.

    A pass that sends no confirm refreshes the vault if its cached value
    differs from the last confirmed one: a confirm whose refresh failed, or
    whose receipt never arrived although it landed, reaches `totalAssets` at
    the next pass.

    A refusal is logged once per proposal and reason, not once per pass."""

    def __init__(
        self,
        chain: NavChain,
        read_account: Callable[[], CoreAccountValue],
        tolerance_usd: Decimal,
    ):
        self._chain = chain
        self._read_account = read_account
        self._tolerance_units = int(tolerance_usd.scaleb(hyperevm.USDC_DECIMALS))
        self._refused: tuple[int, str] | None = None
        self.logger = get_logger("NavConfirmer")

    def run_tick(self) -> None:
        try:
            sent_confirm = self._confirm_pending()
        except Exception as exc:
            self.logger.error("confirm pass failed", error=_describe(exc))
            return
        if not sent_confirm:
            self._refresh_if_behind()

    def _refresh_if_behind(self) -> None:
        # Never in the pass of a confirm: a send right after another can read
        # a stale nonce from a load-balanced RPC and be rejected.
        try:
            attested = self._chain.attested()
            confirmed = self._chain.confirmed()
            if attested == confirmed:
                return
            self._chain.refresh()
        except Exception as exc:
            self.logger.error("catch-up failed", error=_describe(exc))
            return
        self.logger.info(
            "caught up",
            stale_usdc=usdc_str(attested),
            confirmed_usdc=usdc_str(confirmed),
        )

    def _confirm_pending(self) -> bool:
        """Whether a confirm was sent."""
        proposal = self._chain.pending()
        if proposal is None:
            return False
        proposed = int(proposal.value)
        if proposal.proposer == self._chain.signer:
            self._log_refusal_once(
                proposal.nonce,
                logging.ERROR,
                reason="own signer",
                value_usdc=usdc_str(proposed),
                proposer=proposal.proposer,
            )
            return False
        # `proposed_at` and `last_updated` are block timestamps, so the clock
        # to compare them with is the chain's, not this machine's. Both checks
        # come before the re-read, which a pass that cannot confirm does not
        # need.
        now = self._chain.latest_block_timestamp()
        age = now - proposal.proposed_at
        # `>=` errs towards refusing: the confirm would land in a later block.
        # A proposal checked a second or two under the limit can still land
        # past it and revert; rare, as it needs a proposer silent for a day.
        if age >= NAV_STALENESS_MAX_S:
            self._log_refusal_once(
                proposal.nonce,
                logging.WARNING,
                reason="stale",
                age_s=age,
                limit_s=NAV_STALENESS_MAX_S,
            )
            return False
        since = now - self._chain.last_updated()
        if since < NAV_MIN_UPDATE_INTERVAL_S:
            self.logger.info(
                "proposal waits",
                nonce=proposal.nonce,
                since_last_confirm_s=since,
                min_interval_s=NAV_MIN_UPDATE_INTERVAL_S,
            )
            return False
        try:
            own = self._read_account().attestable
        except NonUsdcOnCoreError as exc:
            self._log_refusal_once(
                proposal.nonce,
                logging.ERROR,
                reason="non-USDC on Core",
                value_usdc=usdc_str(proposed),
                core_non_usdc=exc.describe(),
            )
            return False
        if abs(proposed - own) > self._tolerance_units:
            self._log_refusal_once(
                proposal.nonce,
                logging.WARNING,
                reason="out of tolerance",
                value_usdc=usdc_str(proposed),
                read_usdc=usdc_str(own),
            )
            return False
        self._chain.confirm(proposal.proposal_hash)
        try:
            self._chain.refresh()
        except Exception as exc:
            # Logged apart from a failed pass: the confirm itself landed.
            # totalAssets lags until a later pass refreshes it.
            self.logger.error(
                "confirmed but refresh failed",
                nonce=proposal.nonce,
                value_usdc=usdc_str(proposed),
                error=_describe(exc),
            )
            return True
        # Read apart from the pass: confirm and refresh have both landed, and a
        # failed read must not be logged as a failed pass.
        try:
            totals: dict[str, object] = {
                "attested_usdc": usdc_str(self._chain.attested()),
                "total_assets_usdc": usdc_str(self._chain.total_assets()),
            }
        except Exception as exc:
            totals = {"totals_error": _describe(exc)}
        self.logger.info(
            "confirmed", nonce=proposal.nonce, value_usdc=usdc_str(proposed), **totals
        )
        return True

    def _log_refusal_once(
        self, nonce: int, level: int, reason: str, **fields: object
    ) -> None:
        # Logging only: the caller refuses by returning without a confirm. A
        # refused proposal stays pending until it is overwritten, so without
        # this one refusal would be logged on every pass until the next propose.
        # Keyed by the reason too: a transient one (non-USDC) can give way to
        # another on the same proposal, which must still be logged.
        if (nonce, reason) != self._refused:
            self.logger.log(
                level, "proposal refused", nonce=nonce, reason=reason, **fields
            )
            self._refused = (nonce, reason)


def _describe(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"
