"""The mainnet operator CLI's guards, its commands and its status output.
Offline, except the tests that need a node: what the fork calls itself, the
commands that send (`deposit` and the withdrawal commands, refusing and going
through), and the WithdrawManager check.
Provisioning and `verify` themselves run against the fork in test_sandbox.py."""

import re
import time
from argparse import ArgumentTypeError, Namespace
import dataclasses
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from types import SimpleNamespace
from typing import Any, cast

import pytest
from eth_typing import ChecksumAddress
from ipor_fusion import (
    ERC20,
    Amount,
    BalanceProposal,
    Period,
    Shares,
    Web3Context,
    WithdrawManager,
    WithdrawRequestInfo,
)
from web3 import Web3
from web3.exceptions import TimeExhausted
from web3.types import RPCEndpoint, Timestamp

import hyperevm
from config import ConfigError, load_config
from core_venue import FundingEntry
from perp_leg import PerpLeg
from tests.anvil import AnvilForkContainer
from tests.conftest import SANDBOX_PRICE_SOURCES, Sandbox, assert_fits_small_block
from tests.constants import TEST_WALLET, WHALE
from tests.core_stubs import StubVenue, funding_entry, short_position
from tests.forked_context import ForkedWeb3Context
from tests.test_config import env
from tests.test_nav_custodians import (
    MASTER,
    FakeChain,
    FakeInfo,
    UnwiredCtx,
    portfolio,
    proposal,
    recorded,
    spot_state,
)
from tests.test_tick import _UBTC, _USDC, MID, StubSpotLeg, bot
from tests.test_tick import config as tick_config
from nav import CoreAccountReader, CoreAccountValue, format_usdc
from logging_config import usd_to_str
from provisioning import scrub_urls
from spot_leg import SpotLeg
from vault_admin import (
    NAV_MAX_AGE_S,
    CoreStatus,
    NavStatus,
    Status,
    VaultTotals,
    VaultTotalsReads,
    VaultWithdrawReads,
    WithdrawalStatus,
    _address,
    _node_identity,
    big_blocks_flag,
    cmd_deposit,
    cmd_redeem,
    cmd_release,
    cmd_request_withdraw,
    cmd_status,
    describe_nav,
    format_age,
    format_funding,
    format_local_time,
    format_nav,
    format_signed_usd,
    format_status,
    format_usd,
    format_withdrawal,
    json_output,
    nav_reads_if_wired,
    _parser,
    parse_since,
    parse_units,
    parse_usdc,
    read_cache_drift,
    read_nav,
    read_status,
    read_totals,
    read_vault_drift,
    read_vault_nav,
    read_withdrawal,
    release_time,
    status_fields,
    refuse_unless_mainnet,
    refuse_unless_nav_fresh,
    refuse_unless_redeemable,
    set_big_blocks,
    with_big_blocks,
    withdraw_manager,
    withdraw_reads_if_configured,
)

MAINNET_RPC = "https://rpc.hyperliquid.xyz/evm"
MAINNET_NODE = (hyperevm.CHAIN_ID, "hyperliquid evm Mainnet")
SIGNER = Web3.to_checksum_address("0x" + "ab" * 20)


class FakeCore:
    """Core's big-block flag as the EVM RPC reports it, `lag` reads after
    `use_big_blocks` accepts a change, plus the key's mined nonce."""

    def __init__(self, reject: bool = False, lag: int = 0):
        self.flag = False
        self.calls: list[bool] = []
        self.reject = reject
        self.lag = lag
        self.nonce = 0
        self._reads_until_applied = 0
        self._requested = False

    def use_big_blocks(self, enable: bool) -> Any:
        """Record the request; accept it unless `reject`, applying it at once
        or `lag` flag reads later."""
        self.calls.append(enable)
        if self.reject:
            return {"status": "err", "response": "rejected"}
        self._requested = enable
        self._reads_until_applied = self.lag
        if self.lag == 0:
            self.flag = enable
        return {"status": "ok", "response": {"type": "default"}}

    def read_flag(self) -> bool:
        """The flag as the EVM reports it; each read counts down the lag."""
        if self._reads_until_applied > 0:
            self._reads_until_applied -= 1
            if self._reads_until_applied == 0:
                self.flag = self._requested
        return self.flag

    def read_nonce(self) -> int:
        return self.nonce


def run(core: FakeCore, action, **kwargs):
    """`with_big_blocks` around `action`, wired to `core`."""
    return with_big_blocks(
        action,
        cast(Any, core),
        core.read_flag,
        core.read_nonce,
        poll_s=0,
        **kwargs,
    )


def ctx_answering(response: dict) -> Web3Context:
    """A ctx whose RPC answers every raw request with `response`."""
    provider = SimpleNamespace(make_request=lambda method, params: response)
    return cast(Web3Context, SimpleNamespace(web3=SimpleNamespace(provider=provider)))


# --- refusing anything but mainnet -----------------------------------------


def test_refuses_another_chain():
    with pytest.raises(ConfigError, match="not HyperEVM"):
        refuse_unless_mainnet(MAINNET_RPC, lambda: (1, "hyperliquid evm Mainnet"))


@pytest.mark.parametrize(
    "url", ["http://localhost:8545", "http://127.0.0.1:8545", "http://10.0.0.2:8545"]
)
def test_refuses_a_local_node_before_connecting(url: str):
    def node_identity() -> tuple[int, str]:
        raise AssertionError("refused before connecting")

    # Our anvil fork keeps chain id 999: the URL is the only tell here.
    with pytest.raises(ConfigError, match="local node"):
        refuse_unless_mainnet(url, node_identity)


def test_a_refusal_names_the_host_only():
    url = "http://127.0.0.1:8545/v1/secret-key?token=secret-token"
    with pytest.raises(ConfigError) as refusal:
        refuse_unless_mainnet(url, lambda: MAINNET_NODE)
    assert "127.0.0.1" in str(refusal.value)
    assert "secret" not in str(refusal.value)


def test_accepts_mainnet():
    refuse_unless_mainnet(MAINNET_RPC, lambda: MAINNET_NODE)


def test_refuses_a_fork_behind_a_hostname(anvil: AnvilForkContainer):
    # A Docker service name looks remote and the fork answers chain id 999;
    # only the client version gives it away. Asked of the real anvil node, so
    # a change in what anvil calls itself fails here, not on mainnet.
    with pytest.raises(ConfigError, match="not HyperEVM's node"):
        refuse_unless_mainnet(
            "http://anvil:8545", lambda: _node_identity(anvil.http_url)
        )


# --- reading the flag -------------------------------------------------------


@pytest.mark.parametrize("value", [True, False])
def test_the_flag_is_read_from_the_rpc(value: bool):
    assert big_blocks_flag(ctx_answering({"result": value}), SIGNER) is value


def test_an_rpc_without_the_flag_raises():
    # What a fork answers: it has no eth_usingBigBlocks.
    ctx = ctx_answering({"error": {"code": -32601, "message": "method not found"}})
    with pytest.raises(RuntimeError, match="method not found"):
        big_blocks_flag(ctx, SIGNER)


# --- setting the flag -------------------------------------------------------


def test_waits_for_the_evm_to_report_the_flag():
    core = FakeCore(lag=3)
    set_big_blocks(cast(Any, core), True, core.read_flag, poll_s=0)
    assert core.flag is True
    assert core.calls == [True]


def test_times_out_if_the_evm_never_reports_the_flag():
    core = FakeCore(lag=10**9)
    with pytest.raises(TimeoutError, match="big-block flag set to True"):
        set_big_blocks(cast(Any, core), True, core.read_flag, timeout_s=0, poll_s=0)


def test_a_flag_already_set_signs_nothing():
    core = FakeCore()
    core.flag = True
    set_big_blocks(cast(Any, core), True, core.read_flag)
    assert core.calls == []


def test_an_unreadable_flag_signs_nothing():
    # A fork has no eth_usingBigBlocks: the read must fail before Core changes.
    core = FakeCore()

    def unreadable() -> bool:
        raise RuntimeError("eth_usingBigBlocks failed")

    with pytest.raises(RuntimeError):
        set_big_blocks(cast(Any, core), True, unreadable)
    assert core.calls == []


# --- the flag around one action ---------------------------------------------


def test_big_blocks_on_for_the_action_only():
    core = FakeCore()
    seen: list[bool] = []

    def action() -> str:
        seen.append(core.flag)
        return "cloned"

    assert run(core, action) == "cloned"
    assert seen == [True]
    assert core.calls == [True, False]
    assert core.flag is False


def test_big_blocks_off_after_a_failed_action():
    core = FakeCore()

    def action() -> None:
        raise RuntimeError("clone reverted")

    with pytest.raises(RuntimeError, match="clone reverted"):
        run(core, action)
    assert core.calls == [True, False]
    assert core.flag is False


def test_rejected_toggle_skips_the_action(capsys: pytest.CaptureFixture[str]):
    core = FakeCore(reject=True)
    ran: list[bool] = []

    with pytest.raises(RuntimeError, match="rejected"):
        run(core, lambda: ran.append(True))
    assert ran == []
    # Once a switch-on was sent, the switch-off is sent too, whatever Core said.
    assert core.calls == [True, False]
    assert "not cleared" in capsys.readouterr().err


def test_a_slow_switch_on_is_still_switched_off(capsys: pytest.CaptureFixture[str]):
    """Core accepts, the EVM does not show it in time: the switch-on raises,
    and the flag can still turn on a moment later. The cleanup must sign the
    switch-off anyway, not skip it because the EVM still reads "off"."""
    core = FakeCore(lag=10**9)
    ran: list[bool] = []

    with pytest.raises(TimeoutError, match="set to True"):
        run(core, lambda: ran.append(True), flag_timeout_s=0)
    assert ran == []
    assert core.calls == [True, False]


def test_a_flag_already_on_is_switched_off_after():
    core = FakeCore()
    core.flag = True
    assert run(core, lambda: "cloned") == "cloned"
    assert core.calls == [False]
    assert core.flag is False


def test_an_unreadable_flag_signs_nothing_around_the_action():
    core = FakeCore()

    def unreadable() -> bool:
        raise RuntimeError("eth_usingBigBlocks failed")

    with pytest.raises(RuntimeError, match="eth_usingBigBlocks"):
        with_big_blocks(lambda: "cloned", cast(Any, core), unreadable, core.read_nonce)
    assert core.calls == []


def test_failed_switch_off_keeps_the_clone(capsys: pytest.CaptureFixture[str]):
    core = FakeCore()

    def switch_off_rejected() -> str:
        core.reject = True
        return "cloned"

    assert run(core, switch_off_rejected) == "cloned"
    assert "big-blocks-off" in capsys.readouterr().err


def test_a_transaction_in_flight_keeps_the_flag_on(
    capsys: pytest.CaptureFixture[str],
):
    """A clone whose receipt wait timed out is still in flight, and fits only
    a big block: clearing the flag under it would strand it and every later
    nonce of the key."""
    core = FakeCore()

    def receipt_timed_out() -> None:
        raise TimeExhausted("not in the chain after 120 seconds")

    with pytest.raises(TimeExhausted):
        run(core, receipt_timed_out, landing_timeout_s=0)
    assert core.calls == [True]
    assert core.flag is True
    assert "left ON" in capsys.readouterr().err


def test_a_transaction_that_lands_late_lets_the_flag_off():
    core = FakeCore()

    def receipt_timed_out() -> None:
        core.nonce += 1  # mined just after web3 stopped waiting
        raise TimeExhausted("not in the chain after 120 seconds")

    with pytest.raises(TimeExhausted):
        run(core, receipt_timed_out)
    assert core.calls == [True, False]
    assert core.flag is False


def test_an_unreadable_nonce_keeps_the_flag_on(capsys: pytest.CaptureFixture[str]):
    core = FakeCore()
    reads = iter([0])

    def nonce_then_rpc_down() -> int:
        try:
            return next(reads)
        except StopIteration:
            raise ConnectionError("RPC down") from None

    def receipt_timed_out() -> None:
        raise TimeExhausted("not in the chain after 120 seconds")

    # The action's own exception is what reaches the caller, not the RPC's.
    with pytest.raises(TimeExhausted):
        with_big_blocks(
            receipt_timed_out, cast(Any, core), core.read_flag, nonce_then_rpc_down
        )
    assert core.calls == [True]
    assert "left ON" in capsys.readouterr().err


def test_a_failure_before_sending_does_not_wait_for_a_landing():
    core = FakeCore()

    def reverted_in_estimate() -> None:
        raise RuntimeError("execution reverted")

    # The default landing timeout is 10 min: waiting at all would hang here.
    with pytest.raises(RuntimeError, match="reverted"):
        run(core, reverted_in_estimate)
    assert core.calls == [True, False]


# --- scrubbing --------------------------------------------------------------


URLLIB3_ERROR = (
    "HTTPSConnectionPool(host='rpc.example', port=443): Max retries exceeded "
    "with url: /v2/SECRETKEY (Caused by ...)"
)
FULL_URL = "Could not reach https://rpc.example/v2/SECRETKEY"


@pytest.mark.parametrize(
    "text", [URLLIB3_ERROR, FULL_URL], ids=["bare path", "full URL"]
)
def test_scrub_urls_masks_a_key_in_either_form(text: str):
    assert "SECRETKEY" not in scrub_urls(text)


# --- deposit ---------------------------------------------------------------


def deposit_args(
    vault: ChecksumAddress,
    price_manager: ChecksumAddress,
    usdc: str = "1",
    allow_stale_nav: bool = False,
) -> Namespace:
    return Namespace(
        vault=vault,
        price_manager=price_manager,
        usdc=usdc,
        allow_stale_nav=allow_stale_nav,
    )


def allowance_to(alpha_ctx: Web3Context, spender: ChecksumAddress) -> int:
    return ERC20(alpha_ctx, hyperevm.USDC).allowance(TEST_WALLET, spender).call()


def test_deposit_refuses_an_address_that_is_not_a_vault(
    alpha_ctx: Web3Context, sandbox: Sandbox
):
    not_a_vault = hyperevm.USDC
    args = deposit_args(not_a_vault, sandbox.instance.price_manager)
    with pytest.raises(ConfigError, match="does not read as a PlasmaVault"):
        cmd_deposit(args, alpha_ctx, {})
    assert allowance_to(alpha_ctx, not_a_vault) == 0


def test_deposit_refuses_a_vault_that_fails_verify(
    alpha_ctx: Web3Context, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
):
    # The sandbox registers stub feeds, not the mainnet ones `deposit` expects.
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    vault = sandbox.instance.plasma_vault
    allowed = allowance_to(alpha_ctx, vault)
    args = deposit_args(vault, sandbox.instance.price_manager)
    assert cmd_deposit(args, alpha_ctx, {}) == 1
    assert allowance_to(alpha_ctx, vault) == allowed


def test_deposit_refuses_more_than_the_signer_holds(
    alpha_ctx: Web3Context, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("vault_admin.MAINNET_PRICE_SOURCES", SANDBOX_PRICE_SOURCES)
    vault = sandbox.instance.plasma_vault
    allowed = allowance_to(alpha_ctx, vault)
    args = deposit_args(vault, sandbox.instance.price_manager, usdc="1000000000")
    with pytest.raises(ConfigError, match="less than"):
        cmd_deposit(args, alpha_ctx, {})
    assert allowance_to(alpha_ctx, vault) == allowed


def fund_test_wallet(anvil: AnvilForkContainer, usdc_units: int) -> None:
    anvil.set_balance(WHALE, 10**19)  # gas for the impersonated whale
    whale_ctx = ForkedWeb3Context.from_url(url=anvil.http_url, impersonate=WHALE)
    ERC20(whale_ctx, hyperevm.USDC).transfer(TEST_WALLET, Amount(usdc_units)).send()


@pytest.mark.usefixtures("restore_chain")  # the whale's USDC
def test_deposit_refuses_a_vault_without_nav(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
):
    """The sandbox has no NAV wired: refused before the prompt."""
    monkeypatch.setattr("vault_admin.MAINNET_PRICE_SOURCES", SANDBOX_PRICE_SOURCES)
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    fund_test_wallet(anvil, 10**6)
    vault = sandbox.instance.plasma_vault
    allowed = allowance_to(alpha_ctx, vault)
    args = deposit_args(vault, sandbox.instance.price_manager)
    with pytest.raises(ConfigError, match="NAV not wired"):
        cmd_deposit(args, alpha_ctx, env(PLASMA_VAULT_ADDRESS=vault))
    assert allowance_to(alpha_ctx, vault) == allowed


@pytest.mark.usefixtures("restore_chain")  # the whale's USDC
def test_deposit_allowed_without_nav_warns_and_shows_it_in_the_prompt(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Declined at the prompt, so nothing is sent."""
    monkeypatch.setattr("vault_admin.MAINNET_PRICE_SOURCES", SANDBOX_PRICE_SOURCES)
    prompts: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "")
    fund_test_wallet(anvil, 10**6)
    vault = sandbox.instance.plasma_vault
    allowed = allowance_to(alpha_ctx, vault)
    args = deposit_args(vault, sandbox.instance.price_manager, allow_stale_nav=True)
    assert cmd_deposit(args, alpha_ctx, env(PLASMA_VAULT_ADDRESS=vault)) == 1
    assert "WARNING: NAV not wired;" in capsys.readouterr().err
    # The sandbox holds no UBTC and has cached none.
    assert "(NAV not wired, cache drift $0.00)" in prompts[0]
    assert allowance_to(alpha_ctx, vault) == allowed


@pytest.mark.usefixtures("restore_chain")  # the whale's USDC
def test_deposit_refuses_a_nav_gone_stale_at_the_prompt(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
):
    """Fresh before the prompt, stale after it: refused, nothing sent."""
    monkeypatch.setattr("vault_admin.MAINNET_PRICE_SOURCES", SANDBOX_PRICE_SOURCES)
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    navs = iter([nav_status(), nav_aged(NAV_MAX_AGE_S + 1)])
    monkeypatch.setattr("vault_admin.read_vault_nav", lambda *args: next(navs))
    fund_test_wallet(anvil, 10**6)
    vault = sandbox.instance.plasma_vault
    allowed = allowance_to(alpha_ctx, vault)
    args = deposit_args(vault, sandbox.instance.price_manager)
    with pytest.raises(ConfigError, match="NAV confirmed 35m ago"):
        cmd_deposit(args, alpha_ctx, env(PLASMA_VAULT_ADDRESS=vault))
    assert next(navs, None) is None  # both read
    assert allowance_to(alpha_ctx, vault) == allowed


@pytest.mark.usefixtures("restore_chain")  # the whale's USDC and the deposit
def test_deposit_allowed_without_nav_deposits(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
):
    """`--allow-stale-nav` and `yes`: NAV read once, both transactions sent."""
    monkeypatch.setattr("vault_admin.MAINNET_PRICE_SOURCES", SANDBOX_PRICE_SOURCES)
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    navs: list[NavStatus | None] = []
    monkeypatch.setattr(
        "vault_admin.read_vault_nav", lambda *args: navs.append(None) or None
    )
    fund_test_wallet(anvil, 10**6)
    vault = sandbox.instance.plasma_vault
    shares_before = sandbox.vault.balance_of(TEST_WALLET).call()
    usdc_before = sandbox.usdc.balance_of(TEST_WALLET).call()
    head = alpha_ctx.web3.eth.block_number
    args = deposit_args(vault, sandbox.instance.price_manager, allow_stale_nav=True)
    assert cmd_deposit(args, alpha_ctx, env(PLASMA_VAULT_ADDRESS=vault)) == 0
    assert len(navs) == 1
    assert sandbox.usdc.balance_of(TEST_WALLET).call() == usdc_before - 10**6
    assert sandbox.vault.balance_of(TEST_WALLET).call() > shares_before
    # anvil mines each transaction in a block of its own.
    blocks = [
        alpha_ctx.web3.eth.get_block(number)
        for number in range(head + 1, alpha_ctx.web3.eth.block_number + 1)
    ]
    assert [len(block.get("transactions", [])) for block in blocks] == [1, 1]
    for block in blocks:  # approve, deposit
        gas_used = block.get("gasUsed")
        assert gas_used is not None  # `None` would skip the check
        assert_fits_small_block(gas_used)


# --- addresses --------------------------------------------------------------

CHECKSUMMED = "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed"


@pytest.mark.parametrize(
    "raw",
    [
        CHECKSUMMED,
        CHECKSUMMED.lower(),
        "0x" + CHECKSUMMED[2:].upper(),
        CHECKSUMMED[2:],
        "0X" + CHECKSUMMED[2:].lower(),
    ],
)
def test_an_address_in_any_valid_spelling_is_accepted(raw: str):
    assert _address(raw) == CHECKSUMMED


@pytest.mark.parametrize("raw", [CHECKSUMMED.replace("aA", "Aa"), "0x1234"])
def test_a_bad_checksum_or_length_is_refused(raw: str):
    with pytest.raises(ArgumentTypeError):
        _address(raw)


# --- amounts ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "units"), [("87", 87_000_000), ("0.5", 500_000), ("1.000001", 1_000_001)]
)
def test_parse_usdc(raw: str, units: int):
    assert parse_usdc(raw) == units


@pytest.mark.parametrize("raw", ["0", "-1", "1.0000001", "NaN", "Infinity", "ten"])
def test_parse_usdc_rejects(raw: str):
    with pytest.raises(ConfigError, match="--usdc"):
        parse_usdc(raw)


# --- status -----------------------------------------------------------------


# The first three hourly payments to the demo hedge, 2026-09-29 13:00-15:00
# in Warsaw (CEST), as the venue reported them.
DEMO_FUNDING = (
    funding_entry(1_790_679_600_030, "0.000091"),
    funding_entry(1_790_683_200_051, "0.000445"),
    funding_entry(1_790_686_800_058, "0.000493"),
)


@pytest.fixture
def warsaw():
    """Local time pinned, since the status text and `--since` both use it."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", "Europe/Warsaw")
        time.tzset()
        yield
    time.tzset()


# 2026-09-29 13:00 and 13:12 in Warsaw
CONFIRMED_AT = 1_790_679_600
BLOCK_TIMESTAMP = 1_790_680_320


# The master's account as Core reported it on 2026-10-07 18:09 UTC
CORE = CoreStatus(
    account=CoreAccountValue(equity_usdc=32_015_426, hedge_pnl_usdc=215_426),
    non_usdc={},
)
CORE_EQUITY = "$32.0154 (pnl $0.2154, deposits $31.8000)"
# What `status` reads of Core while NAV is not wired: nothing, so any read raises.
NO_CORE = cast(CoreAccountReader, None)

# The converged vault's accounting: idle, the spot market cached at $43.53
# (the leg is worth $43.5124 now) and the attested value; 86 shares.
TOTALS = VaultTotals(
    total_assets=87_437_139,
    total_supply=8_600_000_000,
    share_decimals=8,
    share_price=1_016_710,
    spot_market=43_530_000,
)


class FakeTotals:
    """`TotalsReads` answering `totals`."""

    def __init__(self, totals: VaultTotals = TOTALS):
        self._totals = totals

    def total_assets(self) -> int:
        return self._totals.total_assets

    def total_supply(self) -> int:
        return self._totals.total_supply

    def share_decimals(self) -> int:
        return self._totals.share_decimals

    def share_price(self, share_decimals: int) -> int:
        assert share_decimals == self._totals.share_decimals
        return self._totals.share_price

    def spot_market_assets(self) -> int:
        return self._totals.spot_market


DEPOSITOR = Web3.to_checksum_address("0x" + "de" * 20)
VAULT = Web3.to_checksum_address("0x" + "fa" * 20)
# The mainnet WithdrawManager's window.
WITHDRAW_WINDOW_S = 24 * 3600

# A request for 10 of TOTALS' 86 shares, released, its window ending a day
# after the confirm. 10 x totalAssets / totalSupply = 10.1671092 USDC, which
# `convertToAssets` rounds down.
RELEASED = WithdrawalStatus(
    request_shares=10 * 10**8,
    request_usdc=10_167_109,
    window_ends_at=CONFIRMED_AT + WITHDRAW_WINDOW_S,
    can_redeem=True,
    shares_to_release=10 * 10**8,
)
NO_REQUEST = WithdrawalStatus(
    request_shares=0,
    request_usdc=0,
    window_ends_at=0,
    can_redeem=False,
    shares_to_release=0,
)


class FakeWithdraws:
    """`WithdrawReads` with one account's request; any other account has
    none, as the contract answers."""

    def __init__(self, account: ChecksumAddress, request: WithdrawalStatus = RELEASED):
        self._account = account
        self._request = request

    def request(self, account: ChecksumAddress) -> WithdrawRequestInfo:
        request = self._request if account == self._account else NO_REQUEST
        return WithdrawRequestInfo(
            shares=Shares(request.request_shares),
            end_withdraw_window_timestamp=Timestamp(request.window_ends_at),
            can_withdraw=request.can_redeem,
            withdraw_window_in_seconds=Period(WITHDRAW_WINDOW_S),
        )

    def shares_to_release(self) -> int:
        return self._request.shares_to_release

    def assets_of(self, shares: int) -> int:
        """The request's payout; an account with no request asks for 0."""
        if shares == 0:
            return 0
        assert shares == self._request.request_shares
        return self._request.request_usdc


def nav_status(
    pending: BalanceProposal | None = None,
    confirmed_at: int = CONFIRMED_AT,
    attested: int = 405_208,
    confirmed: int | None = None,
) -> NavStatus:
    """`confirmed` defaults to `attested`: a refreshed vault."""
    return NavStatus(
        attested_usdc=attested,
        confirmed_usdc=attested if confirmed is None else confirmed,
        confirmed_at=confirmed_at,
        block_timestamp=BLOCK_TIMESTAMP,
        pending=pending,
    )


def status(
    held: int,
    short: str,
    idle: int = 0,
    funding: tuple[FundingEntry, ...] = (),
    nav: NavStatus | None = None,
    core: CoreStatus = CORE,
    totals: VaultTotals = TOTALS,
    withdrawal: WithdrawalStatus | None = None,
) -> Status:
    """`core` only with `nav`, as `read_status` reads it."""
    return Status(
        idle_usdc=Amount(idle),
        held_ubtc=Amount(held),
        usdc_per_ubtc=Fraction("84221.87"),
        short_btc=Decimal(short),
        margin_usd=Decimal("42.96"),
        funding=funding,
        nav=nav,
        core=None if nav is None else core,
        totals=totals,
        withdrawal=withdrawal,
        usdc_decimals=hyperevm.USDC_DECIMALS,
        ubtc_decimals=hyperevm.UBTC_DECIMALS,
    )


def status_lines(text: str) -> list[tuple[str, str]]:
    """`text`'s `label: value` lines, in order."""
    pairs = (
        line.split(":", 1)
        for line in text.splitlines()
        if line.startswith("  ") and ":" in line
    )
    return [(label.strip(), value.strip()) for label, value in pairs]


def field(text: str, label: str) -> str:
    """The value on `text`'s one `label:` line."""
    [value] = [value for name, value in status_lines(text) if name == label]
    return value


def test_the_status_of_a_converged_vault(warsaw: None):
    text = format_status(
        status(51664, "0.00051", idle=43501931, funding=DEMO_FUNDING, nav=nav_status())
    )
    assert text == (
        "vault\n"
        "  total assets:    $87.44 (idle $43.50, spot $43.53, Core $0.41)\n"
        "  cache drift:     +$0.02\n"
        "  supply:          86.0000 shares\n"
        "  share price:     $1.0167\n"
        "\n"
        "spot\n"
        "  held:            0.00051664 UBTC ($43.51)\n"
        "  target:          0.00051657 UBTC\n"
        "  BTC:             $84,221.87\n"
        "\n"
        "hedge\n"
        "  short:           0.00051000 BTC ($42.95)\n"
        "  delta:           $0.56 spot ahead\n"
        "  margin:          $42.96\n"
        "  funding:         +$0.0010, 3 payments since 2026-09-29 13:00\n"
        "\n"
        "nav\n"
        "  attested:        $0.4052\n"
        f"  equity:          {CORE_EQUITY}\n"
        "  non-USDC:        none\n"
        "  confirmed:       2026-09-29 13:00 (12m ago)\n"
        "  pending:         none\n"
        "\n"
        "withdrawal\n"
        "  not configured"
    )


def test_no_funding_reads_none():
    assert field(format_status(status(0, "0")), "funding") == "none"


def test_a_pending_proposal_follows_the_last_confirm(warsaw: None):
    pending = proposal(406_001, proposed_at=BLOCK_TIMESTAMP - 60)
    text = format_nav(nav_status(pending), CORE)
    assert field(text, "confirmed") == "2026-09-29 13:00 (12m ago)"
    assert field(text, "pending") == "$0.4060 (nonce 7) proposed 2026-09-29 13:11"


@pytest.mark.parametrize(
    ("pending", "shown"),
    [
        (None, "none"),
        (
            proposal(406_001, proposed_at=BLOCK_TIMESTAMP - 60),
            "$0.4060 (nonce 7) proposed 2026-09-29 13:11",
        ),
    ],
)
def test_a_never_confirmed_account_is_said_so(
    warsaw: None, pending: BalanceProposal | None, shown: str
):
    text = format_nav(nav_status(pending, confirmed_at=0, attested=0), CORE)
    assert field(text, "attested") == "$0.0000"
    assert field(text, "confirmed") == "never confirmed"
    assert field(text, "pending") == shown


def test_an_unwired_vault_shows_nav_as_not_wired():
    assert "\n\nnav\n  not wired\n\n" in format_status(status(0, "0"))


@pytest.mark.parametrize(
    ("seconds", "age"),
    [
        (0, "0s"),
        (59, "59s"),
        (60, "1m"),
        (3_599, "59m"),
        (3_600, "1h00m"),
        (3_900, "1h05m"),
        (86_400, "24h00m"),
        (-5, "0s"),
    ],
)
def test_the_age_of_a_confirm(seconds: int, age: str):
    assert format_age(seconds) == age


@pytest.mark.parametrize("pending", [None, proposal(406_001)])
def test_status_reads_the_attestation(pending: BalanceProposal | None):
    read = read_status(
        StubSpotLeg(),
        PerpLeg(StubVenue(mid=MID), tick_config().perp),
        usdc_decimals=hyperevm.USDC_DECIMALS,
        ubtc_decimals=hyperevm.UBTC_DECIMALS,
        since_ms=0,
        totals=FakeTotals(),
        nav=FakeChain(
            proposal=pending,
            last_update=CONFIRMED_AT,
            now=BLOCK_TIMESTAMP,
            attested_value=123_456,
        ),
        core=FakeInfo(portfolio([[1, "32.015426"]], [[1, "0.215426"]])),
        master=MASTER,
        withdrawal=None,
        depositor=DEPOSITOR,
    )
    assert read.nav == nav_status(pending, attested=123_456)
    assert read.core == CORE


@dataclasses.dataclass
class ReadRecorder(FakeChain):
    """A `FakeChain` recording the order of its reads."""

    reads: list[str] = dataclasses.field(default_factory=list)

    def pending(self) -> BalanceProposal | None:
        self.reads.append("pending")
        return super().pending()

    def last_updated(self) -> int:
        self.reads.append("last_updated")
        return super().last_updated()

    def confirmed(self) -> int:
        self.reads.append("confirmed")
        return super().confirmed()

    def attested(self) -> int:
        self.reads.append("attested")
        return super().attested()

    def latest_block_timestamp(self) -> int:
        self.reads.append("latest_block_timestamp")
        return super().latest_block_timestamp()


def test_read_nav_reads_the_confirm_s_time_before_both_values():
    """The order `read_nav`'s docstring argues for; a confirm the vault has
    not cached yet comes through as two values."""
    chain = ReadRecorder(
        last_update=CONFIRMED_AT,
        now=BLOCK_TIMESTAMP,
        attested_value=32_498_709,
        confirmed_value=32_624_835,
    )
    nav = read_nav(chain)
    assert (nav.confirmed_usdc, nav.attested_usdc) == (32_624_835, 32_498_709)
    assert chain.reads == [
        "pending",
        "last_updated",
        "confirmed",
        "attested",
        "latest_block_timestamp",
    ]


def read_wired(core: FakeInfo) -> Status:
    """`read_status` over a wired vault that has seen no confirm (the attested
    value is 0, as on mainnet before the first E)."""
    read = read_status(
        StubSpotLeg(),
        PerpLeg(StubVenue(mid=MID), tick_config().perp),
        usdc_decimals=hyperevm.USDC_DECIMALS,
        ubtc_decimals=hyperevm.UBTC_DECIMALS,
        since_ms=0,
        totals=FakeTotals(),
        nav=FakeChain(now=BLOCK_TIMESTAMP, attested_value=0),
        core=core,
        master=MASTER,
        withdrawal=None,
        depositor=DEPOSITOR,
    )
    return read


def test_status_shows_the_recorded_account_s_loss(warsaw: None):
    """The 2026-10-06 responses: E below the deposits, P negative."""
    read = read_wired(FakeInfo(recorded("portfolio"), recorded("spot-state")))
    text = format_nav(read.nav, read.core)
    assert field(text, "equity") == "$29.9538 (pnl -$1.8462, deposits $31.8000)"
    assert field(text, "confirmed") == "never confirmed"
    fields = status_fields(read)
    assert fields["nav_equity_usdc"] == "29.953810"
    assert fields["hedge_pnl_usdc"] == "-1.846190"
    assert fields["nav_net_deposits_usdc"] == "31.800000"
    assert fields["core_non_usdc"] is None


def test_status_shows_non_usdc_on_core_rather_than_raising(warsaw: None):
    """The custodians refuse to attest this; `status` still shows E, P and D."""
    core = FakeInfo(
        portfolio([[1, "32.015426"]], [[1, "0.215426"]]),
        spot_state(("USDC", "30.0"), ("HYPE", "0.5")),
    )
    read = read_wired(core)
    text = format_nav(read.nav, read.core)
    assert field(text, "equity") == CORE_EQUITY
    assert field(text, "non-USDC") == "HYPE:150=0.5"
    fields = status_fields(read)
    assert fields["nav_equity_usdc"] == "32.015426"
    assert fields["core_non_usdc"] == "HYPE:150=0.5"


@pytest.mark.parametrize(
    ("core", "error"),
    [
        (FakeInfo(portfolio([])), "malformed portfolio"),
        (FakeInfo(portfolio([[1, "NaN"]])), "non-finite all-time"),
        (FakeInfo(portfolio([[1, "30.0"]]), {"balances": None}), "malformed spot"),
    ],
)
def test_any_other_failed_core_read_raises(core: FakeInfo, error: str):
    with pytest.raises(ValueError, match=error):
        read_wired(core)


@pytest.mark.parametrize(
    ("units", "text"),
    [(0, "$0.0000"), (1_234_567_891, "$1,234.5679"), (-1_846_190, "-$1.8462")],
)
def test_format_usdc_puts_the_sign_before_the_dollar(units: int, text: str):
    assert format_usdc(units) == text


def test_a_vault_without_an_executor_is_not_wired():
    """Over a ctx that cannot sign, too: `status` sends nothing."""
    ctx = cast(Web3Context, UnwiredCtx(signer=None))
    vault, master = (Web3.to_checksum_address("0x" + d * 20) for d in ("cd", "ef"))
    assert nav_reads_if_wired(ctx, vault, master) is None


def test_funding_paid_is_negative(warsaw: None):
    paid = (funding_entry(1_790_679_600_030, "-0.0123"),)
    assert format_funding(paid) == "-$0.0123, 1 payment since 2026-09-29 13:00"


def test_funding_that_nets_to_zero_has_no_sign(warsaw: None):
    netted = (
        funding_entry(1_790_679_600_030, "0.0001"),
        funding_entry(1_790_683_200_051, "-0.0001"),
    )
    assert format_funding(netted) == "$0.0000, 2 payments since 2026-09-29 13:00"


@pytest.mark.parametrize(
    ("usd", "text", "json"),
    [
        (Fraction(5, 1_000), "$0.00", "0.00"),
        (Fraction(15, 1_000), "$0.02", "0.02"),
        (Fraction(123_456_789, 100), "$1,234,567.89", "1234567.89"),
    ],
)
def test_format_usd_rounds_half_cents_as_the_json_does(
    usd: Fraction, text: str, json: str
):
    """Half to even, exactly: a `float` would make $0.005 a cent."""
    assert format_usd(usd) == text
    assert usd_to_str(usd) == json


def test_a_flat_vault_has_no_delta_direction():
    text = format_status(status(0, "0"))
    assert field(text, "delta") == "$0.00"
    assert field(text, "target") == "0.00000000 UBTC"


def test_a_short_bigger_than_the_spot_is_hedge_ahead():
    text = format_status(status(51000, "0.00051664"))
    assert field(text, "delta") == "$0.56 hedge ahead"


def test_the_status_fields_of_a_converged_vault(warsaw: None):
    """The numbers of `test_the_status_of_a_converged_vault`, as JSON
    carries them; times in UTC whatever the local zone."""
    pending = proposal(406_001, proposed_at=BLOCK_TIMESTAMP - 60)
    fields = status_fields(
        status(
            51664,
            "0.00051",
            idle=43501931,
            funding=DEMO_FUNDING,
            nav=nav_status(pending),
        )
    )
    assert fields == {
        "idle_usdc": "43.501931",
        "total_assets_usdc": "87.437139",
        "spot_market_usdc": "43.530000",
        "cache_drift_usd": "0.02",
        "total_supply_shares": "86.00000000",
        "share_price_usdc": "1.016710",
        "spot_ubtc": "0.00051664",
        "spot_usd": "43.51",
        "perp_short_btc": "0.00051000",
        "perp_short_usd": "42.95",
        "spot_ahead_usd": "0.56",
        "spot_target_ubtc": "0.00051657",
        "margin_usd": "42.96",
        "btc_usd": "84221.87",
        "funding_usdc": "0.001029",
        "funding_payments": 3,
        "funding_since": "2026-09-29T11:00:00Z",
        "nav_wired": True,
        "nav_attested_usdc": "0.405208",
        "nav_equity_usdc": "32.015426",
        "hedge_pnl_usdc": "0.215426",
        "nav_net_deposits_usdc": "31.800000",
        "core_non_usdc": None,
        "nav_confirmed_at": "2026-09-29T11:00:00Z",
        "nav_confirmed_age_s": 720,
        "nav_pending_usdc": "0.406001",
        "nav_pending_nonce": 7,
        "nav_proposed_at": "2026-09-29T11:11:00Z",
        "withdraw_manager_configured": False,
        "withdraw_request_shares": None,
        "withdraw_request_usdc": None,
        "withdraw_window_ends_at": None,
        "withdraw_can_redeem": None,
        "withdraw_shares_to_release": None,
    }


# Every `status_fields` key and the text line that shows it. A key added to
# one side only fails `test_the_text_and_the_json_carry_the_same_fields`.
FIELD_LABELS: dict[str, str | None] = {
    # The parts of total assets are shown inside its line.
    "idle_usdc": "total assets",
    "total_assets_usdc": "total assets",
    "spot_market_usdc": "total assets",
    "cache_drift_usd": "cache drift",
    "total_supply_shares": "supply",
    "share_price_usdc": "share price",
    "spot_ubtc": "held",
    "spot_usd": "held",
    "perp_short_btc": "short",
    "perp_short_usd": "short",
    "spot_ahead_usd": "delta",
    "spot_target_ubtc": "target",
    "margin_usd": "margin",
    "btc_usd": "BTC",
    "funding_usdc": "funding",
    "funding_payments": "funding",
    "funding_since": "funding",
    # Implicit: the text's `nav` section reads `not wired` instead.
    "nav_wired": None,
    "nav_attested_usdc": "attested",
    "nav_equity_usdc": "equity",
    "hedge_pnl_usdc": "equity",
    "nav_net_deposits_usdc": "equity",
    "core_non_usdc": "non-USDC",
    "nav_confirmed_at": "confirmed",
    "nav_confirmed_age_s": "confirmed",
    "nav_pending_usdc": "pending",
    "nav_pending_nonce": "pending",
    "nav_proposed_at": "pending",
    # Implicit: the text's `withdrawal` section reads `not configured` instead.
    "withdraw_manager_configured": None,
    "withdraw_request_shares": "requested",
    "withdraw_request_usdc": "requested",
    "withdraw_window_ends_at": "window ends",
    "withdraw_can_redeem": "redeemable",
    "withdraw_shares_to_release": "released",
}


def shown_as(value: object) -> list[str]:
    """How the text may show a JSON value: an amount to 2, 4 or 8 places
    (unsigned: the text puts the sign before `$`), a UTC time in local time,
    a count as is or an age as `format_age` writes it, a flag as yes or no."""
    if isinstance(value, bool):
        return ["yes" if value else "no"]
    if isinstance(value, int):
        return [str(value), format_age(value)]
    assert isinstance(value, str)
    if value.endswith("Z"):
        return [format_local_time(datetime.fromisoformat(value).timestamp())]
    try:
        amount = abs(Decimal(value))
    except InvalidOperation:
        return [value]
    return [f"{amount:,.{places}f}" for places in (2, 4, 8)]


def test_the_text_and_the_json_carry_the_same_fields(warsaw: None):
    """Over a status with no null field: the text's lines are the table's,
    and each JSON key's value is on its line."""
    read = status(
        51664,
        "0.00051",
        idle=43501931,
        funding=DEMO_FUNDING,
        nav=nav_status(proposal(406_001, proposed_at=BLOCK_TIMESTAMP - 60)),
        core=replace(CORE, non_usdc={"HYPE:150": Decimal("0.5")}),
        withdrawal=RELEASED,
    )
    fields = status_fields(read)
    assert set(fields) == set(FIELD_LABELS)
    assert None not in fields.values()
    pairs = status_lines(format_status(read))
    lines = dict(pairs)
    assert len(lines) == len(pairs), "a label on two lines"
    assert set(lines) == {label for label in FIELD_LABELS.values() if label}
    for key, label in FIELD_LABELS.items():
        if label is not None:
            shown = shown_as(fields[key])
            assert any(on_its_own(form, lines[label]) for form in shown), (key, shown)


def on_its_own(form: str, line: str) -> bool:
    """`form` in `line` as a whole token: `3` is not in `13:00`, nor `0.00`
    in `$0.0010`."""
    # A `.` or `,` belongs to the number only with a digit on its far side.
    token = rf"(?<!\d)(?<!\d[.,]){re.escape(form)}(?!\d)(?![.,]\d)"
    return re.search(token, line) is not None


def test_status_fields_are_null_where_there_is_nothing():
    """Unwired NAV and no funding payments: the keys stay, the values are null."""
    fields = status_fields(status(0, "0"))
    assert fields["funding_usdc"] == "0"
    assert fields["funding_payments"] == 0
    assert fields["nav_wired"] is False
    absent = (
        "funding_since",
        "nav_attested_usdc",
        "nav_equity_usdc",
        "hedge_pnl_usdc",
        "nav_net_deposits_usdc",
        "core_non_usdc",
        "nav_confirmed_at",
        "nav_confirmed_age_s",
        "nav_pending_usdc",
        "nav_pending_nonce",
        "nav_proposed_at",
        "withdraw_request_shares",
        "withdraw_request_usdc",
        "withdraw_window_ends_at",
        "withdraw_can_redeem",
        "withdraw_shares_to_release",
    )
    assert fields["withdraw_manager_configured"] is False
    assert all(fields[k] is None for k in absent)
    always_present = (
        "total_assets_usdc",
        "spot_market_usdc",
        "cache_drift_usd",
        "total_supply_shares",
        "share_price_usdc",
    )
    assert all(fields[k] is not None for k in always_present)


def test_a_released_request(warsaw: None):
    assert format_withdrawal(status(0, "0", withdrawal=RELEASED)) == (
        "withdrawal\n"
        "  requested:       10.00000000 shares ($10.17)\n"
        "  window ends:     2026-09-30 13:00\n"
        "  redeemable:      yes\n"
        "  released:        10.00000000 shares"
    )
    fields = status_fields(status(0, "0", withdrawal=RELEASED))
    assert fields["withdraw_manager_configured"] is True
    assert fields["withdraw_request_shares"] == "10.00000000"
    assert fields["withdraw_request_usdc"] == "10.167109"
    assert fields["withdraw_window_ends_at"] == "2026-09-30T11:00:00Z"
    assert fields["withdraw_can_redeem"] is True
    assert fields["withdraw_shares_to_release"] == "10.00000000"


def test_a_request_not_yet_released():
    pending = replace(RELEASED, can_redeem=False, shares_to_release=0)
    text = format_status(status(0, "0", withdrawal=pending))
    assert field(text, "redeemable") == "no"
    assert field(text, "released") == "0.00000000 shares"
    fields = status_fields(status(0, "0", withdrawal=pending))
    assert fields["withdraw_can_redeem"] is False
    assert fields["withdraw_shares_to_release"] == "0.00000000"


def test_a_request_past_its_window_is_still_shown(warsaw: None):
    """Released, but not redeemed in time: the contract keeps the request,
    no longer redeemable."""
    expired = replace(RELEASED, window_ends_at=CONFIRMED_AT, can_redeem=False)
    text = format_status(status(0, "0", withdrawal=expired))
    assert field(text, "requested") == "10.00000000 shares ($10.17)"
    assert field(text, "window ends") == "2026-09-29 13:00"
    assert field(text, "redeemable") == "no"
    fields = status_fields(status(0, "0", withdrawal=expired))
    assert fields["withdraw_request_shares"] == "10.00000000"
    assert fields["withdraw_window_ends_at"] == "2026-09-29T11:00:00Z"
    assert fields["withdraw_can_redeem"] is False


def test_no_request_reads_none_but_the_released_shares():
    """The released shares are the vault's, not the depositor's: here another
    account's request was released, and ours was never made."""
    leftover = replace(NO_REQUEST, shares_to_release=5 * 10**8)
    text = format_status(status(0, "0", withdrawal=leftover))
    for label in ("requested", "window ends", "redeemable"):
        assert field(text, label) == "none"
    assert field(text, "released") == "5.00000000 shares"
    fields = status_fields(status(0, "0", withdrawal=leftover))
    assert fields["withdraw_manager_configured"] is True
    for key in (
        "withdraw_request_shares",
        "withdraw_request_usdc",
        "withdraw_window_ends_at",
        "withdraw_can_redeem",
    ):
        assert fields[key] is None
    assert fields["withdraw_shares_to_release"] == "5.00000000"


def test_a_redeemed_request_is_not_redeemable():
    """The contract keeps the redeemed request's window with 0 shares, and
    `canWithdraw` stays true for it: still nothing to redeem."""
    redeemed = replace(NO_REQUEST, can_redeem=True, window_ends_at=CONFIRMED_AT)
    read = read_withdrawal(FakeWithdraws(DEPOSITOR, redeemed), DEPOSITOR)
    assert (read.request_shares, read.can_redeem) == (0, False)


@pytest.mark.parametrize(
    ("account", "read"), [(DEPOSITOR, RELEASED), (MASTER, NO_REQUEST)]
)
def test_status_reads_the_depositor_s_request(
    account: ChecksumAddress, read: WithdrawalStatus
):
    """Only the depositor's own request: another account's is not shown, but
    the released shares are the vault's, whoever requested them."""
    status_read = read_status(
        StubSpotLeg(),
        PerpLeg(StubVenue(mid=MID), tick_config().perp),
        usdc_decimals=hyperevm.USDC_DECIMALS,
        ubtc_decimals=hyperevm.UBTC_DECIMALS,
        since_ms=0,
        totals=FakeTotals(),
        nav=None,
        core=NO_CORE,
        master=MASTER,
        withdrawal=FakeWithdraws(account),
        depositor=DEPOSITOR,
    )
    expected = replace(read, shares_to_release=RELEASED.shares_to_release)
    assert status_read.withdrawal == expected


def test_a_release_short_of_the_request_is_not_redeemable():
    """The window and the release time allow it, but the redeem would revert
    taking the request's shares off a smaller `sharesToRelease`."""
    short = replace(RELEASED, shares_to_release=RELEASED.request_shares - 1)
    read = read_withdrawal(FakeWithdraws(DEPOSITOR, short), DEPOSITOR)
    assert read == replace(short, can_redeem=False)


def test_no_withdraw_manager_is_not_configured():
    ctx = cast(Web3Context, None)
    assert withdraw_reads_if_configured(ctx, VAULT, {}) is None
    unset = {"WITHDRAW_MANAGER_ADDRESS": ""}
    assert withdraw_reads_if_configured(ctx, VAULT, unset) is None


def test_a_malformed_withdraw_manager_is_refused():
    with pytest.raises(ConfigError, match="WITHDRAW_MANAGER_ADDRESS"):
        withdraw_reads_if_configured(
            cast(Web3Context, None), VAULT, {"WITHDRAW_MANAGER_ADDRESS": "0x12"}
        )


def test_the_vault_s_withdraw_manager_is_accepted_and_read(
    alpha_ctx: Web3Context, sandbox: Sandbox
):
    manager = withdraw_manager(
        alpha_ctx, sandbox.vault, sandbox.instance.withdraw_manager
    )
    assert manager.address == sandbox.instance.withdraw_manager
    read = read_withdrawal(VaultWithdrawReads(sandbox.vault, manager), TEST_WALLET)
    assert read == NO_REQUEST


def test_another_contract_is_not_the_vault_s_withdraw_manager(
    alpha_ctx: Web3Context, sandbox: Sandbox
):
    with pytest.raises(ConfigError, match="expected ALPHA"):
        withdraw_manager(alpha_ctx, sandbox.vault, hyperevm.USDC)


def test_status_reads_the_vault_s_totals():
    read = read_status(
        StubSpotLeg(),
        PerpLeg(StubVenue(mid=MID), tick_config().perp),
        usdc_decimals=hyperevm.USDC_DECIMALS,
        ubtc_decimals=hyperevm.UBTC_DECIMALS,
        since_ms=0,
        totals=FakeTotals(),
        nav=None,
        core=NO_CORE,
        master=MASTER,
        withdrawal=None,
        depositor=DEPOSITOR,
    )
    assert read.totals == TOTALS


@pytest.mark.usefixtures("restore_chain")  # revert the swap
def test_the_spot_market_caches_the_ubtc_alone(
    spot_leg: SpotLeg, funded_sandbox: Sandbox
):
    """Its substrates include USDC, the vault's own asset; counting that too
    would show the idle USDC as cache drift."""
    target = Amount(int(Fraction(100) / spot_leg.usdc_per_ubtc() * 10**8))
    report = spot_leg.step_towards(target, max_step_usd=None)
    assert_fits_small_block(report.gas_used)

    totals = read_totals(VaultTotalsReads(funded_sandbox.vault))
    held = Fraction(int(spot_leg.read_position_ubtc()), 10**hyperevm.UBTC_DECIMALS)
    spot_units = held * spot_leg.usdc_per_ubtc() * 10**hyperevm.USDC_DECIMALS
    # Right after the swap refreshed it; the fuse rounds down, at most a unit.
    assert 0 <= spot_units - totals.spot_market < 1
    idle = int(spot_leg.read_idle_usdc())
    assert idle > 90 * totals.spot_market
    # Idle and the spot market, less the management fee accrued since the
    # last realization (the NAV market is not wired here).
    assert (
        0
        <= idle + totals.spot_market - totals.total_assets
        < totals.total_assets // 10_000
    )
    # USDC's 6 decimals plus the vault's offset of 2; a fork answering 0 fails.
    assert totals.share_decimals == 8
    assert totals.total_supply == funded_sandbox.vault.total_supply().call() > 0
    exact_price = Fraction(totals.total_assets * 10**8, totals.total_supply)
    assert 0 <= exact_price - totals.share_price < 1


def test_the_supply_scales_by_the_share_decimals():
    """Not the UBTC's 8: the vault's shares are 18-decimal here."""
    shares_18 = replace(TOTALS, share_decimals=18, total_supply=86 * 10**18)
    read = status(51664, "0.00051", totals=shares_18)
    assert field(format_status(read), "supply") == "86.0000 shares"
    assert status_fields(read)["total_supply_shares"] == "86." + "0" * 18


@pytest.mark.parametrize(
    ("units", "json"), [(43_512_386, "-0.00"), (43_512_387, "0.00")]
)
def test_a_drift_below_a_cent_keeps_its_sign_in_the_json(units: int, json: str):
    """Either side of the leg's $43.5123869; the JSON never writes a `+`."""
    drifted = status(51664, "0.00051", totals=replace(TOTALS, spot_market=units))
    assert status_fields(drifted)["cache_drift_usd"] == json


@pytest.mark.parametrize(
    ("nav", "total_assets", "shown"),
    [
        # TOTALS' $87.437139 with NAV not wired: the attested $0.41 is not one
        # of the parts.
        (None, 87_437_139, "$87.44 (idle $43.50, spot $43.53, other +$0.41)"),
        # $0.02 short of the parts, as a read landing mid-trade can be.
        (None, 87_011_931, "$87.01 (idle $43.50, spot $43.53, other -$0.02)"),
        # The parts exactly: no `other`.
        (None, 87_031_931, "$87.03 (idle $43.50, spot $43.53)"),
        # Below a cent, signed; the parts then may miss the total by a cent.
        (None, 87_031_932, "$87.03 (idle $43.50, spot $43.53, other +$0.00)"),
        (None, 87_035_931, "$87.04 (idle $43.50, spot $43.53, other +$0.00)"),
        (None, 87_027_000, "$87.03 (idle $43.50, spot $43.53, other -$0.00)"),
        # With NAV wired, `other` is what remains beside the Core account too.
        (
            nav_status(),
            87_417_139,
            "$87.42 (idle $43.50, spot $43.53, Core $0.41, other -$0.02)",
        ),
        (
            nav_status(),
            87_457_139,
            "$87.46 (idle $43.50, spot $43.53, Core $0.41, other +$0.02)",
        ),
    ],
)
def test_total_assets_beyond_idle_and_the_markets_is_other(
    nav: NavStatus | None, total_assets: int, shown: str
):
    read = status(
        51664,
        "0.00051",
        idle=43501931,
        nav=nav,
        totals=replace(TOTALS, total_assets=total_assets),
    )
    assert field(format_status(read), "total assets") == shown


def test_a_cache_below_the_spot_value_is_a_negative_drift():
    """$0.53 below the leg's $43.5124 now, as after BTC rose since the cache."""
    below = status(51664, "0.00051", totals=replace(TOTALS, spot_market=42_982_387))
    assert field(format_status(below), "cache drift") == "-$0.53"
    assert status_fields(below)["cache_drift_usd"] == "-0.53"


@pytest.mark.parametrize(
    ("usd", "text"),
    [
        (Fraction(53, 100), "+$0.53"),
        (Fraction(-53, 100), "-$0.53"),
        (Fraction(0), "$0.00"),
        (Fraction(-1, 1_000), "-$0.00"),
        (Fraction(1, 1_000), "+$0.00"),
        (Fraction(1_234_567, 100), "+$12,345.67"),
    ],
)
def test_format_signed_usd(usd: Fraction, text: str):
    assert format_signed_usd(usd) == text


def test_a_never_confirmed_account_has_no_confirm_fields():
    fields = status_fields(status(0, "0", nav=nav_status(confirmed_at=0)))
    assert fields["nav_confirmed_at"] is None
    assert fields["nav_confirmed_age_s"] is None
    assert fields["nav_attested_usdc"] == "0.405208"


def test_a_wired_account_with_nothing_pending_has_no_pending_fields():
    fields = status_fields(status(0, "0", nav=nav_status()))
    assert fields["nav_attested_usdc"] == "0.405208"
    assert fields["nav_pending_usdc"] is None
    assert fields["nav_pending_nonce"] is None
    assert fields["nav_proposed_at"] is None


def test_a_confirm_after_the_latest_block_is_0s_old():
    """A lagging node behind a load balancer, as in `format_age`."""
    nav = nav_status(confirmed_at=BLOCK_TIMESTAMP + 5)
    assert status_fields(status(0, "0", nav=nav))["nav_confirmed_age_s"] == 0


def test_funding_fields_are_the_exact_sum_since_the_earliest():
    unordered = (
        funding_entry(1_790_683_200_051, "0.0000005"),
        funding_entry(1_790_679_600_030, "-0.0123"),
    )
    fields = status_fields(status(0, "0", funding=unordered))
    assert fields["funding_usdc"] == "-0.0122995"
    assert fields["funding_payments"] == 2
    assert fields["funding_since"] == "2026-09-29T11:00:00Z"


def test_a_hedge_ahead_is_a_negative_delta():
    assert status_fields(status(51000, "0.00051664"))["spot_ahead_usd"] == "-0.56"


@pytest.mark.parametrize(
    ("flag", "tty", "expected"),
    [
        (True, True, True),
        (False, False, False),
        (None, True, False),
        (None, False, True),
    ],
)
def test_json_output_follows_the_flag_else_stdout(
    monkeypatch: pytest.MonkeyPatch, flag: bool | None, tty: bool, expected: bool
):
    monkeypatch.setattr("sys.stdout.isatty", lambda: tty)
    assert json_output(flag) is expected


@pytest.mark.parametrize(
    ("argv", "flag"), [([], None), (["--json"], True), (["--no-json"], False)]
)
def test_status_takes_json_or_no_json(argv: list[str], flag: bool | None):
    assert _parser().parse_args(["status", *argv]).json is flag


def test_status_reads_what_the_tick_reads():
    """Same stubs through `read_status` and `AlphaBot.tick`: the numbers the
    command prints are the ones the bot acts on."""
    held = int(Fraction(50, 100_000) * _UBTC)

    def legs() -> tuple[StubSpotLeg, StubVenue]:
        venue = StubVenue(mid=MID, position=short_position("0.0002"))
        return StubSpotLeg(idle_usdc=100 * _USDC, position=held), venue

    spot, venue = legs()
    report = bot(spot, venue).tick()
    spot, venue = legs()
    read = read_status(
        spot,
        PerpLeg(venue, tick_config().perp),
        usdc_decimals=hyperevm.USDC_DECIMALS,
        ubtc_decimals=hyperevm.UBTC_DECIMALS,
        since_ms=0,
        totals=FakeTotals(),
        nav=None,
        core=NO_CORE,
        master=MASTER,
        withdrawal=None,
        depositor=DEPOSITOR,
    )
    assert read.spot_ahead_usd == report.spot_ahead_usd == Fraction(30)
    assert read.target_ubtc == report.target_ubtc
    assert read.margin_usd == report.margin_usd
    assert read.short_btc == Decimal("0.0002")
    assert "step_towards" not in spot.calls
    assert venue.orders == []


def test_status_reads_the_hedge_s_coin_from_since_on():
    venue = StubVenue(
        mid=MID,
        funding=[
            funding_entry(1_000, "0.5"),
            funding_entry(2_000, "0.000091"),
            funding_entry(2_000, "0.7", coin="ETH"),
            funding_entry(3_000, "0.000445"),
        ],
    )
    read = read_status(
        StubSpotLeg(),
        PerpLeg(venue, tick_config().perp),
        usdc_decimals=hyperevm.USDC_DECIMALS,
        ubtc_decimals=hyperevm.UBTC_DECIMALS,
        since_ms=2_000,
        totals=FakeTotals(),
        nav=None,
        core=NO_CORE,
        master=MASTER,
        withdrawal=None,
        depositor=DEPOSITOR,
    )
    assert [(e.time_ms, e.usdc) for e in read.funding] == [
        (2_000, Decimal("0.000091")),
        (3_000, Decimal("0.000445")),
    ]


def test_status_refuses_a_testnet_core():
    """Before any venue is built: the refusal must not depend on reaching Core."""
    # A local RPC: with a remote one, load_config refuses testnet first.
    with pytest.raises(ConfigError, match="HL_NETWORK is not mainnet"):
        cmd_status(
            Namespace(since=0),
            cast(Web3Context, None),
            env(HL_NETWORK="testnet", PROVIDER_URL="http://127.0.0.1:8545"),
        )


@pytest.mark.parametrize(
    ("raw", "ms"),
    [
        ("2026-09-29", 1_790_632_800_000),
        ("2026-09-29T13:00", 1_790_679_600_000),
        ("2026-09-29 13:00", 1_790_679_600_000),
        ("2026-09-29T11:00+00:00", 1_790_679_600_000),
    ],
)
def test_since_is_local_time_unless_it_says_otherwise(warsaw: None, raw: str, ms: int):
    assert parse_since(raw) == ms


@pytest.mark.parametrize("raw", ["yesterday", "0001-01-01", "2026-13-01"])
def test_since_rejects_what_is_not_a_date(warsaw: None, raw: str):
    with pytest.raises(ArgumentTypeError, match="not a date"):
        parse_since(raw)


def test_since_defaults_to_the_whole_ledger():
    assert _parser().parse_args(["status"]).since == 0


# --- the deposit guard -------------------------------------------------------


def test_the_drift_is_read_only_for_the_configured_vault():
    """Refused before any read: the context answers nothing."""
    with pytest.raises(ConfigError, match="is not PLASMA_VAULT_ADDRESS"):
        read_vault_drift(cast(Web3Context, None), load_config(env()), VAULT)


def test_deposit_reads_the_same_drift_as_status():
    """`status`'s converged vault: its leg, its price, its cached $43.53."""
    drift = read_cache_drift(
        StubSpotLeg(position=51664, price=Fraction("84221.87")),
        FakeTotals(),
        usdc_decimals=hyperevm.USDC_DECIMALS,
        ubtc_decimals=hyperevm.UBTC_DECIMALS,
    )
    assert (
        drift
        == status(51664, "0.00051").cache_drift_usd
        == Fraction(43_530_000, 10**6) - Fraction(51664, 10**8) * Fraction("84221.87")
    )


def nav_aged(
    age_s: int, pending: BalanceProposal | None = None, **values: int
) -> NavStatus:
    return nav_status(pending, confirmed_at=BLOCK_TIMESTAMP - age_s, **values)


def refusal(nav: NavStatus | None) -> str:
    with pytest.raises(ConfigError) as refused:
        refuse_unless_nav_fresh(nav, allow=False)
    return str(refused.value)


@pytest.mark.parametrize("age_s", [0, 720, NAV_MAX_AGE_S, -5])
def test_a_nav_confirmed_within_the_limit_passes_silently(
    age_s: int, capsys: pytest.CaptureFixture[str]
):
    """-5: a confirm after the latest block, from a lagging node."""
    refuse_unless_nav_fresh(nav_aged(age_s), allow=False)
    assert capsys.readouterr().err == ""


def test_a_fresh_nav_with_a_proposal_passes():
    """Mid-cycle: the next value is proposed, the last one fresh."""
    refuse_unless_nav_fresh(nav_aged(720, pending=proposal(406_001)), allow=False)


@pytest.mark.parametrize(
    ("nav", "reason"),
    [
        (nav_aged(NAV_MAX_AGE_S + 1), "NAV confirmed 35m ago (2101 s, limit 2100 s)"),
        (nav_aged(2 * 3600 + 300), "NAV confirmed 2h05m ago (7500 s, limit 2100 s)"),
        (nav_status(confirmed_at=0), "NAV never confirmed"),
    ],
    ids=["a second over", "hours", "never"],
)
def test_a_stale_nav_is_refused_with_start_the_proposer(nav: NavStatus, reason: str):
    assert refusal(nav) == (
        f"{reason}; start the proposer and wait for the confirmer's `confirmed`"
        f" (or pass --allow-stale-nav)"
    )


@pytest.mark.parametrize(
    ("nav", "reason"),
    [
        (
            nav_aged(3600, pending=proposal(406_001)),
            "NAV confirmed 1h00m ago (3600 s, limit 2100 s)",
        ),
        (nav_status(proposal(406_001), confirmed_at=0), "NAV never confirmed"),
    ],
    ids=["stale", "the first proposal"],
)
def test_a_stale_nav_with_a_proposal_says_to_wait_for_the_confirmer(
    nav: NavStatus, reason: str
):
    """Restarting the proposer would not help: its proposal is unconfirmed."""
    assert refusal(nav) == (
        f"{reason}; proposal {proposal(406_001).nonce} awaits the confirmer"
        f" (or pass --allow-stale-nav)"
    )


def test_a_fresh_confirm_the_vault_has_not_cached_is_refused():
    """Confirmed, but not cached yet (the refresh is in flight or failed):
    `totalAssets` still holds the value before. Numbers from mainnet."""
    nav = nav_aged(240, confirmed=32_624_835, attested=32_498_709)
    assert refusal(nav) == (
        "NAV confirmed 32.624835 USDC but the vault caches 32.498709 USDC; the"
        " confirmer's refresh is in flight or failed: retry in a minute (or"
        " pass --allow-stale-nav)"
    )


def test_an_unwired_nav_is_refused():
    assert refusal(None) == "NAV not wired (or pass --allow-stale-nav)"


@pytest.mark.parametrize(
    ("nav", "problem"),
    [
        (None, "NAV not wired"),
        (
            nav_aged(3600),
            "NAV confirmed 1h00m ago (3600 s, limit 2100 s); start the proposer"
            " and wait for the confirmer's `confirmed`",
        ),
        (
            nav_aged(3600, pending=proposal(406_001)),
            "NAV confirmed 1h00m ago (3600 s, limit 2100 s); proposal"
            f" {proposal(406_001).nonce} awaits the confirmer",
        ),
        (
            nav_aged(240, confirmed=405_209),
            "NAV confirmed 0.405209 USDC but the vault caches 0.405208 USDC;"
            " the confirmer's refresh is in flight or failed: retry in a minute",
        ),
        (
            nav_aged(3600, confirmed=405_209),
            "NAV confirmed 1h00m ago (3600 s, limit 2100 s); start the proposer"
            " and wait for the confirmer's `confirmed`. Also: NAV confirmed"
            " 0.405209 USDC but the vault caches 0.405208 USDC; the confirmer's"
            " refresh is in flight or failed: retry in a minute",
        ),
    ],
    ids=["not wired", "stale", "stale, proposal pending", "not cached", "both"],
)
def test_an_allowed_stale_nav_only_warns(
    nav: NavStatus | None, problem: str, capsys: pytest.CaptureFixture[str]
):
    """The refusal's reason and hint, without its `(or pass ...)` tail."""
    refuse_unless_nav_fresh(nav, allow=True)
    assert capsys.readouterr().err == (
        f"WARNING: {problem}; going on (--allow-stale-nav)\n"
    )


@pytest.mark.parametrize(
    ("nav", "text"),
    [
        (nav_aged(720), "NAV confirmed 12m ago"),
        (nav_status(confirmed_at=0), "NAV never confirmed"),
        (None, "NAV not wired"),
    ],
)
def test_describe_nav(nav: NavStatus | None, text: str):
    assert describe_nav(nav) == text


def test_an_unwired_vault_reads_no_nav():
    ctx = cast(Web3Context, UnwiredCtx())
    assert read_vault_nav(ctx, VAULT, MASTER) is None


# --- withdrawal commands -----------------------------------------------------

REQUESTED_AT = 1_790_600_000
REQUEST = WithdrawRequestInfo(
    shares=Shares(10**8),
    end_withdraw_window_timestamp=Timestamp(REQUESTED_AT + WITHDRAW_WINDOW_S),
    can_withdraw=False,
    withdraw_window_in_seconds=Period(WITHDRAW_WINDOW_S),
)


def release_at(
    request: WithdrawRequestInfo = REQUEST,
    now: int = REQUESTED_AT + 60,
    last_release: int = 0,
    shares_to_release: int = 0,
    idle_usdc: int = 2 * 10**6,
    drop_released: bool = False,
) -> int:
    return release_time(
        request,
        now=now,
        last_release=last_release,
        shares_to_release=shares_to_release,
        idle_usdc=idle_usdc,
        drop_released=drop_released,
        payout_usdc=10**6,
    )


@pytest.mark.parametrize(
    ("overrides", "released_at"),
    [
        ({}, REQUESTED_AT + 59),
        (
            {"shares_to_release": REQUEST.shares, "last_release": REQUESTED_AT + 1},
            REQUESTED_AT + 59,
        ),
        # The accepting side of each boundary the refusals below test.
        (
            {"now": REQUESTED_AT + WITHDRAW_WINDOW_S - 60},
            REQUESTED_AT + WITHDRAW_WINDOW_S - 61,
        ),
        ({"now": REQUESTED_AT + 2}, REQUESTED_AT + 1),
        ({"last_release": REQUESTED_AT + 59}, REQUESTED_AT + 59),
        ({"idle_usdc": 10**6}, REQUESTED_AT + 59),
        ({"shares_to_release": 7, "drop_released": True}, REQUESTED_AT + 59),
    ],
    ids=[
        "a second before now",
        "already released",
        "60 s of the window left",
        "2 s old",
        "at the last release",
        "idle exactly the payout",
        "another released, dropped on purpose",
    ],
)
def test_a_release_the_contract_takes_is_a_second_before_now(
    overrides: dict[str, Any], released_at: int
):
    assert release_at(**overrides) == released_at


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"request": replace(REQUEST, shares=Shares(0))}, "no withdrawal request"),
        ({"now": REQUESTED_AT + WITHDRAW_WINDOW_S}, "window ends in 0s"),
        ({"now": REQUESTED_AT + WITHDRAW_WINDOW_S + 3600}, "window ended 1h00m ago"),
        (
            {"request": replace(REQUEST, withdraw_window_in_seconds=Period(2 * 10**9))},
            "predates a change of the withdraw window",
        ),
        ({"now": REQUESTED_AT + WITHDRAW_WINDOW_S - 59}, "window ends in 59s"),
        ({"now": REQUESTED_AT + 1}, "under 2 s old"),
        ({"last_release": REQUESTED_AT + 60}, "the last release is at"),
        ({"shares_to_release": 7}, "released for another request"),
        # The same size, but released before this request was made.
        (
            {"shares_to_release": REQUEST.shares, "last_release": REQUESTED_AT - 1},
            "released for another request",
        ),
        (
            {"shares_to_release": REQUEST.shares, "last_release": REQUESTED_AT},
            "released for another request",
        ),
        ({"idle_usdc": 10**6 - 1}, "less than the 1.000000 USDC"),
    ],
    ids=[
        "no request",
        "at the end",
        "ended",
        "window changed",
        "too near the end",
        "same block",
        "earlier than the last",
        "another released",
        "another of the same size released",
        "another of the same size released with it",
        "idle short",
    ],
)
def test_a_release_the_contract_would_refuse_is_refused(
    overrides: dict[str, Any], reason: str
):
    with pytest.raises(ConfigError, match=reason):
        release_at(**overrides)


def redeemable(
    withdrawal: WithdrawalStatus = RELEASED,
    held_shares: int = RELEASED.request_shares,
    idle_usdc: int = RELEASED.request_usdc,
) -> None:
    refuse_unless_redeemable(withdrawal, held_shares=held_shares, idle_usdc=idle_usdc)


@pytest.mark.parametrize(
    ("withdrawal", "overrides", "reason"),
    [
        (NO_REQUEST, {}, "no withdrawal request"),
        (replace(RELEASED, can_redeem=False), {}, "not redeemable"),
        (RELEASED, {"held_shares": RELEASED.request_shares - 1}, "fewer than the"),
        (
            RELEASED,
            {"idle_usdc": RELEASED.request_usdc - 1},
            "less than the 10.167109 USDC",
        ),
    ],
    ids=["no request", "not released", "shares short", "idle short"],
)
def test_a_redeem_that_would_revert_is_refused(
    withdrawal: WithdrawalStatus, overrides: dict[str, int], reason: str
):
    with pytest.raises(ConfigError, match=reason):
        redeemable(withdrawal, **overrides)


def test_a_released_request_held_and_covered_by_idle_is_redeemable():
    redeemable()


def test_shares_parse_at_the_vault_s_decimals():
    assert parse_units("1.5", "--shares", 8) == 150_000_000
    with pytest.raises(ConfigError, match="--shares must be positive"):
        parse_units("0.000000001", "--shares", 8)


def withdraw_args(sandbox: Sandbox, **extra: Any) -> Namespace:
    return Namespace(
        vault=sandbox.instance.plasma_vault,
        price_manager=sandbox.instance.price_manager,
        withdraw_manager=sandbox.instance.withdraw_manager,
        **extra,
    )


def assert_one_small_batch_since(ctx: Web3Context, head: int) -> None:
    """One transaction sent after block `head`, under the small-block ceiling;
    anvil mines each transaction in a block of its own."""
    blocks = [
        ctx.web3.eth.get_block(number)
        for number in range(head + 1, ctx.web3.eth.block_number + 1)
    ]
    assert [len(block.get("transactions", [])) for block in blocks] == [1]
    gas_used = blocks[0].get("gasUsed")
    assert gas_used is not None  # `None` would skip the check
    assert_fits_small_block(gas_used)


def latest_timestamp(ctx: Web3Context) -> int:
    timestamp = ctx.get_block("latest").get("timestamp")
    assert timestamp is not None
    return timestamp


@pytest.mark.usefixtures("restore_chain")  # the request, release and redeem
def test_request_release_and_redeem(
    alpha_ctx: Web3Context,
    funded_sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
):
    """The sandbox's own WithdrawManager, the test wallet as depositor and
    ALPHA; no NAV wired, so the redeem passes `--allow-stale-nav`."""
    sandbox = funded_sandbox
    monkeypatch.setattr("vault_admin.MAINNET_PRICE_SOURCES", SANDBOX_PRICE_SOURCES)
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    manager = WithdrawManager(alpha_ctx, sandbox.instance.withdraw_manager)
    if manager.get_withdraw_window().call() == 0:
        manager.update_withdraw_window(Period(WITHDRAW_WINDOW_S)).send()
    window = manager.get_withdraw_window().call()
    reads = VaultWithdrawReads(sandbox.vault, manager)
    one_share = 10 ** sandbox.vault.decimals().call()
    web3 = alpha_ctx.web3

    head = web3.eth.block_number
    assert cmd_request_withdraw(withdraw_args(sandbox, shares="1"), alpha_ctx, {}) == 0
    assert_one_small_batch_since(alpha_ctx, head)
    requested = read_withdrawal(reads, TEST_WALLET)
    assert requested.request_shares == one_share
    assert requested.window_ends_at == latest_timestamp(alpha_ctx) + window
    assert (requested.can_redeem, requested.shares_to_release) == (False, 0)
    assert 0 < requested.request_usdc == reads.assets_of(one_share)

    # The release names now - 1, which must postdate the request: advance 2 s.
    web3.provider.make_request(RPCEndpoint("evm_increaseTime"), [2])
    web3.provider.make_request(RPCEndpoint("evm_mine"), [])
    head = web3.eth.block_number
    assert cmd_release(withdraw_args(sandbox, drop_released=False), alpha_ctx, {}) == 0
    assert_one_small_batch_since(alpha_ctx, head)
    released = read_withdrawal(reads, TEST_WALLET)
    assert (released.can_redeem, released.shares_to_release) == (True, one_share)
    # Replaced now, the released request could never be redeemed.
    with pytest.raises(ConfigError, match="is released: redeem it first"):
        cmd_request_withdraw(withdraw_args(sandbox, shares="1"), alpha_ctx, {})

    usdc_before = sandbox.usdc.balance_of(TEST_WALLET).call()
    payout = reads.assets_of(one_share)
    head = web3.eth.block_number
    vault = sandbox.instance.plasma_vault
    args = withdraw_args(sandbox, allow_stale_nav=True)
    assert cmd_redeem(args, alpha_ctx, env(PLASMA_VAULT_ADDRESS=vault)) == 0
    assert_one_small_batch_since(alpha_ctx, head)
    # Paid at redeem time, a block after `payout` was quoted: rounding or the
    # management fee accrued since costs a unit (0.999999 for 1.000000).
    received = sandbox.usdc.balance_of(TEST_WALLET).call() - usdc_before
    assert payout - 1 <= received <= payout
    redeemed = read_withdrawal(reads, TEST_WALLET)
    assert (redeemed.request_shares, redeemed.shares_to_release) == (0, 0)
    assert not redeemed.can_redeem

    # A new cycle starts after a completed one.
    head = web3.eth.block_number
    assert cmd_request_withdraw(withdraw_args(sandbox, shares="1"), alpha_ctx, {}) == 0
    assert_one_small_batch_since(alpha_ctx, head)
