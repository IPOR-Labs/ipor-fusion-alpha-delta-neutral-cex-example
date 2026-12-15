"""The NAV custodians' decisions, offline: what value is attested, and when the
confirmer confirms it.

The chain is a plain fake of `nav.NavChain`, not of the SDK's `Call`s. The
real `VaultNavChain` is tested here only for what it refuses to build over;
`test_nav.py`'s fork cycle reads through its `VaultNavReads` half and makes
the same sends, but directly."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from eth_typing import ChecksumAddress
from ipor_fusion import BalanceProposal
from ipor_fusion.types import Amount
from structlog.testing import capture_logs
from structlog.typing import EventDict
from web3 import Web3

from nav import (
    CoreAccountValue,
    NavConfirmer,
    NavNotWiredError,
    NavProposer,
    NonUsdcOnCoreError,
    VaultNavChain,
    read_core_account,
)
from provisioning import NAV_MIN_UPDATE_INTERVAL_S, NAV_STALENESS_MAX_S
from tests.constants import CONFIRMER, PROPOSER

MASTER = Web3.to_checksum_address("0x" + "4a" * 20)
PROPOSAL_HASH = b"\x5a" * 32
TOLERANCE = Decimal("0.05")
TOLERANCE_UNITS = 50_000
NOW = 1_790_000_000
# The master's responses as Hyperliquid sent them, read in the same second;
# re-serialized for reading, values unchanged. They come from a real Core
# account, but hold no address and no key, and Hyperliquid's `info` API
# serves the same data to anyone, for any address.
RECORDED = Path(__file__).parent / "recorded"


# --- read_core_account ---------------------------------------------------------


# Core spot token indices, as `spotMeta` lists them.
TOKENS = {"USDC": 0, "PURR": 1, "HYPE": 150, "USDE": 235, "USDT0": 268}


def spot_state(*balances: tuple[str, str]) -> dict[str, Any]:
    """A `spotClearinghouseState` response of `(coin, total)` pairs; USDC only
    by default."""
    entries = balances or (("USDC", "30.0"),)
    return {
        "balances": [
            {
                "coin": coin,
                "token": TOKENS[coin],
                "total": total,
                "hold": "0.0",
                "entryNtl": "0.0",
            }
            for coin, total in entries
        ],
        "tokenToAvailableAfterMaintenance": [],
    }


@dataclass
class FakeInfo:
    response: Any
    spot: Any = field(default_factory=spot_state)

    def portfolio(self, user: str) -> Any:
        assert user == MASTER
        return self.response

    def spot_user_state(self, address: str) -> Any:
        assert address == MASTER
        return self.spot


def portfolio(equity: list[list[Any]], pnl: list[list[Any]] | None = None) -> list[Any]:
    """A `portfolio` response with decoy periods around `allTime`."""
    decoy = {
        "accountValueHistory": [[1, "999.0"]],
        "pnlHistory": [[1, "999.0"]],
        "vlm": "0.0",
    }
    all_time = {
        "accountValueHistory": equity,
        "pnlHistory": [[1, "0.0"]] if pnl is None else pnl,
        "vlm": "1.0",
    }
    return [["day", decoy], ["allTime", all_time], ["perpAllTime", decoy]]


def recorded(name: str) -> Any:
    return json.loads((RECORDED / f"hl-master-{name}-2026-10-06.json").read_text())


def test_the_recorded_account_reads_as_its_ledger() -> None:
    """E and P as the ledger reconciles them: deposits 81.8 less sends 50.0 make
    D = E - P = 31.8. Its `perpAllTime` reports 23.231654, the under-report a
    wrong period would attest."""
    info = FakeInfo(recorded("portfolio"), recorded("spot-state"))
    account = read_core_account(info, MASTER)
    assert account == CoreAccountValue(
        equity_usdc=29_953_810, hedge_pnl_usdc=-1_846_190
    )
    assert account.equity_usdc - account.hedge_pnl_usdc == 31_800_000


def test_e_and_p_are_the_last_all_time_points() -> None:
    info = FakeInfo(portfolio([[1, "7.0"], [2, "30.5"]], [[1, "1.0"], [2, "-1.25"]]))
    assert read_core_account(info, MASTER) == CoreAccountValue(30_500_000, -1_250_000)


def test_one_usdc_unit_is_one_unit() -> None:
    info = FakeInfo(portfolio([[1, "0.000001"]], [[1, "0.000001"]]))
    assert read_core_account(info, MASTER) == CoreAccountValue(1, 1)


def test_both_values_round_down_to_usdc_units() -> None:
    # Towards minus infinity: E is never overstated, and P rounds the same way.
    info = FakeInfo(portfolio([[1, "0.4052089999"]], [[1, "-1.8461905"]]))
    assert read_core_account(info, MASTER) == CoreAccountValue(405_208, -1_846_191)


@pytest.mark.parametrize(
    ("equity", "units", "attestable"),
    [
        ("-12.5", -12_500_000, 0),
        ("-0.000001", -1, 0),
        ("0", 0, 0),
        ("0.0000009", 0, 0),
        ("0.000001", 1, 1),
    ],
)
def test_the_attestable_value_floors_a_negative_equity_at_zero(
    equity: str, units: int, attestable: int
) -> None:
    """The executor's value is a `uint256`; the equity itself stays signed."""
    account = read_core_account(FakeInfo(portfolio([[1, equity]])), MASTER)
    assert (account.equity_usdc, account.attestable) == (units, attestable)


def test_a_negative_pnl_is_kept() -> None:
    account = read_core_account(
        FakeInfo(portfolio([[1, "30.0"]], [[1, "-12.5"]])), MASTER
    )
    assert account.hedge_pnl_usdc == -12_500_000


@pytest.mark.parametrize(
    "response",
    [
        None,
        [],
        "allTime",
        [["day", {"accountValueHistory": [[1, "1.0"]], "pnlHistory": [[1, "1.0"]]}]],
        [["allTime", {"accountValueHistory": [[1, "1.0"]]}]],
        [["allTime", {"pnlHistory": [[1, "1.0"]]}]],
        portfolio([]),
        portfolio([[1, "1.0"]], []),
        portfolio([[1, "one dollar"]]),
        portfolio([[1, "1.0"]], [[1, "one dollar"]]),
        portfolio([[1]]),
        portfolio([[1, None]]),
        portfolio([[1, "NaN"]]),
        portfolio([[1, "Infinity"]]),
        portfolio([[1, "1.0"]], [[1, "-Infinity"]]),
    ],
)
def test_a_malformed_portfolio_raises_rather_than_reading_zero(response: Any) -> None:
    with pytest.raises(ValueError):
        read_core_account(FakeInfo(response), MASTER)


def test_zero_non_usdc_balances_do_not_count() -> None:
    spot = spot_state(("USDC", "29.95381"), ("USDE", "0.0"), ("USDT0", "0"))
    info = FakeInfo(portfolio([[1, "29.95381"]]), spot)
    assert read_core_account(info, MASTER).equity_usdc == 29_953_810


def test_a_token_named_usdc_under_another_index_is_not_usdc() -> None:
    spot = spot_state(("USDC", "30.0"))
    spot["balances"].append({"coin": "USDC", "token": 999, "total": "5.0"})
    with pytest.raises(NonUsdcOnCoreError):
        read_core_account(FakeInfo(portfolio([[1, "35.0"]]), spot), MASTER)


def test_tokens_sharing_a_name_are_reported_apart() -> None:
    spot = spot_state(("USDC", "30.0"))
    spot["balances"] += [
        {"coin": "USDC", "token": 998, "total": "5.0"},
        {"coin": "USDC", "token": 999, "total": "7.0"},
    ]
    with pytest.raises(NonUsdcOnCoreError) as raised:
        read_core_account(FakeInfo(portfolio([[1, "42.0"]]), spot), MASTER)
    assert raised.value.describe() == "USDC:998=5.0,USDC:999=7.0"


def test_non_usdc_is_refused_before_the_portfolio_is_read() -> None:
    # A refusal, not a malformed read: the proposer logs the two apart.
    info = FakeInfo(None, spot_state(("USDC", "30.0"), ("HYPE", "0.5")))
    with pytest.raises(NonUsdcOnCoreError):
        read_core_account(info, MASTER)


def test_a_non_usdc_balance_refuses_the_read() -> None:
    spot = spot_state(
        ("USDC", "30.0"), ("HYPE", "0.5"), ("USDE", "0.0"), ("PURR", "-12")
    )
    with pytest.raises(NonUsdcOnCoreError) as raised:
        read_core_account(FakeInfo(portfolio([[1, "30.0"]]), spot), MASTER)
    # A negative balance is not zero either.
    assert raised.value.describe() == "HYPE:150=0.5,PURR:1=-12"
    # Not a malformed read: no `except ValueError` may take it for one.
    assert not isinstance(raised.value, ValueError)


@pytest.mark.parametrize(
    "spot",
    [
        None,
        {},
        {"balances": None},
        {"balances": [{"coin": "HYPE"}]},
        {"balances": [{"total": "1.0"}]},
        {"balances": [{"coin": "USDC", "total": "1.0"}]},
        {"balances": [{"coin": "USDC", "token": 0.0, "total": "1.0"}]},
        {"balances": [{"coin": "USDC", "token": False, "total": "1.0"}]},
        {"balances": [{"coin": "USDC", "token": "0", "total": "1.0"}]},
        spot_state(("USDC", "thirty")),
        spot_state(("HYPE", "half")),
        spot_state(("HYPE", "NaN")),
    ],
)
def test_a_malformed_spot_state_raises(spot: Any) -> None:
    with pytest.raises(ValueError):
        read_core_account(FakeInfo(portfolio([[1, "30.0"]]), spot), MASTER)


# --- the custodians ------------------------------------------------------------


@dataclass
class FakeChain:
    """A `NavChain` that records what would have been sent."""

    signer: ChecksumAddress = CONFIRMER
    proposal: BalanceProposal | None = None
    last_update: int = 0
    now: int = NOW
    attested_value: int = 405_208
    # `None` mirrors `attested_value`: a vault refreshed after its last confirm
    confirmed_value: int | None = None
    fail_refresh: bool = False
    fail_totals: bool = False
    sent: list[tuple[Any, ...]] = field(default_factory=list)

    def pending(self) -> BalanceProposal | None:
        return self.proposal

    def last_updated(self) -> int:
        return self.last_update

    def latest_block_timestamp(self) -> int:
        return self.now

    def propose(self, value: int) -> int:
        self.sent.append(("propose", value))
        return 7

    def confirm(self, proposal_hash: bytes) -> None:
        self.sent.append(("confirm", proposal_hash))

    def refresh(self) -> None:
        if self.fail_refresh:
            raise ConnectionError("reset by https://rpc.example/v2/s3cr3t")
        self.sent.append(("refresh",))

    def attested(self) -> int:
        if self.fail_totals:
            raise ConnectionError("reset by https://rpc.example/v2/s3cr3t")
        return self.attested_value

    def confirmed(self) -> int:
        if self.confirmed_value is None:
            return self.attested_value
        return self.confirmed_value

    def total_assets(self) -> int:
        return 139_910_000


def proposal(
    value: int, proposer: ChecksumAddress = PROPOSER, proposed_at: int = NOW - 60
) -> BalanceProposal:
    return BalanceProposal(
        balance_account=MASTER,
        proposer=proposer,
        value=Amount(value),
        nonce=7,
        proposed_at=proposed_at,
        proposal_hash=PROPOSAL_HASH,
    )


class Reads:
    """A custodian's Core read, counting its calls; an exception as `equity`
    is raised instead."""

    def __init__(self, equity: int | Exception, pnl: int = 0):
        self.equity = equity
        self.pnl = pnl
        self.calls = 0

    def __call__(self) -> CoreAccountValue:
        self.calls += 1
        if isinstance(self.equity, Exception):
            raise self.equity
        return CoreAccountValue(equity_usdc=self.equity, hedge_pnl_usdc=self.pnl)


def non_usdc(**balances: str) -> NonUsdcOnCoreError:
    return NonUsdcOnCoreError(
        MASTER, {coin: Decimal(total) for coin, total in balances.items()}
    )


def events(logs: list[EventDict]) -> list[str]:
    return [entry["event"] for entry in logs]


def refusals(logs: list[EventDict]) -> list[tuple[str, str]]:
    """The reason and level of each refusal logged, in order."""
    return [
        (entry["reason"], entry["log_level"])
        for entry in logs
        if entry["event"] == "proposal refused"
    ]


CONFIRMED = [("confirm", PROPOSAL_HASH), ("refresh",)]


def confirm_pass(chain: FakeChain, own: int | Exception = 405_208) -> Reads:
    read = Reads(own)
    NavConfirmer(chain, read, TOLERANCE).run_tick()
    return read


def test_nothing_pending_sends_nothing_and_reads_nothing() -> None:
    chain = FakeChain()
    assert confirm_pass(chain).calls == 0
    assert chain.sent == []


def test_an_agreeing_proposal_is_confirmed_then_refreshed() -> None:
    chain = FakeChain(proposal=proposal(405_208))
    confirm_pass(chain)
    assert chain.sent == CONFIRMED


def test_never_updated_is_not_too_soon() -> None:
    chain = FakeChain(proposal=proposal(405_208), last_update=0)
    confirm_pass(chain)
    assert chain.sent == CONFIRMED


def test_a_proposal_by_the_confirmers_own_signer_is_refused() -> None:
    chain = FakeChain(proposal=proposal(405_208, proposer=CONFIRMER))
    confirmer = NavConfirmer(chain, Reads(405_208), TOLERANCE)
    with capture_logs() as logs:
        confirmer.run_tick()
    assert chain.sent == []
    assert refusals(logs) == [("own signer", "error")]


@pytest.mark.parametrize("gap", [TOLERANCE_UNITS + 1, -(TOLERANCE_UNITS + 1)])
def test_a_proposal_beyond_the_tolerance_is_refused(gap: int) -> None:
    """The check the second custodian exists for, in both directions."""
    chain = FakeChain(proposal=proposal(1_000_000 + gap))
    confirm_pass(chain, own=1_000_000)
    assert chain.sent == []


def test_a_refusal_is_logged_once_per_proposal() -> None:
    # The proposal stays pending until overwritten; at one pass every 30 s a
    # log line per pass would bury everything else.
    chain = FakeChain(proposal=proposal(1_000_000))
    confirmer = NavConfirmer(chain, Reads(2_000_000), TOLERANCE)
    with capture_logs() as logs:
        confirmer.run_tick()
        confirmer.run_tick()
        assert refusals(logs) == [("out of tolerance", "warning")]
        chain.proposal = replace(proposal(1_000_000), nonce=8)
        confirmer.run_tick()
    assert refusals(logs) == [("out of tolerance", "warning")] * 2
    assert chain.sent == []


def test_a_refused_proposal_is_confirmed_once_the_reads_agree() -> None:
    # The dedupe silences the log only: a transient disagreement between the
    # two reads must not leave the proposal unconfirmed for good.
    chain = FakeChain(proposal=proposal(1_000_000))
    read = Reads(2_000_000)
    confirmer = NavConfirmer(chain, read, TOLERANCE)
    confirmer.run_tick()
    assert chain.sent == []
    read.equity = 1_000_000
    confirmer.run_tick()
    assert chain.sent == CONFIRMED


@pytest.mark.parametrize("gap", [TOLERANCE_UNITS, -TOLERANCE_UNITS])
def test_a_proposal_at_the_tolerance_is_confirmed(gap: int) -> None:
    chain = FakeChain(proposal=proposal(1_000_000 + gap))
    confirm_pass(chain, own=1_000_000)
    assert chain.sent == CONFIRMED


def test_within_the_minimum_update_interval_the_confirmer_waits() -> None:
    # A confirm sent now would revert; a later pass picks the proposal up.
    chain = FakeChain(
        proposal=proposal(405_208), last_update=NOW - NAV_MIN_UPDATE_INTERVAL_S + 1
    )
    # Nor does it read Core: a pass that waits has no use for the value.
    assert confirm_pass(chain).calls == 0
    assert chain.sent == []


def test_at_the_minimum_update_interval_the_confirmer_confirms() -> None:
    chain = FakeChain(
        proposal=proposal(405_208), last_update=NOW - NAV_MIN_UPDATE_INTERVAL_S
    )
    confirm_pass(chain)
    assert chain.sent == CONFIRMED


def test_a_proposal_at_the_staleness_limit_is_refused_once() -> None:
    # A confirm would revert; and without the dedupe a dead proposer would
    # fill the log with one failure per pass.
    chain = FakeChain(proposal=proposal(405_208, proposed_at=NOW - NAV_STALENESS_MAX_S))
    read = Reads(405_208)
    confirmer = NavConfirmer(chain, read, TOLERANCE)
    with capture_logs() as logs:
        confirmer.run_tick()
        confirmer.run_tick()
    assert chain.sent == []
    assert read.calls == 0
    assert refusals(logs) == [("stale", "warning")]


def test_a_proposal_just_inside_the_staleness_limit_is_confirmed() -> None:
    chain = FakeChain(
        proposal=proposal(405_208, proposed_at=NOW - NAV_STALENESS_MAX_S + 1)
    )
    confirm_pass(chain)
    assert chain.sent == CONFIRMED


def test_a_failed_read_neither_sends_nor_raises() -> None:
    chain = FakeChain(proposal=proposal(405_208))
    confirm_pass(chain, own=ValueError("malformed portfolio response"))
    assert chain.sent == []


def test_a_failed_refresh_keeps_the_confirm() -> None:
    chain = FakeChain(proposal=proposal(405_208), fail_refresh=True)
    confirmer = NavConfirmer(chain, Reads(405_208), TOLERANCE)
    with capture_logs() as logs:
        confirmer.run_tick()
    assert chain.sent == [("confirm", PROPOSAL_HASH)]
    assert events(logs) == ["confirmed but refresh failed"]


def test_a_pass_after_a_failed_refresh_catches_up() -> None:
    chain = FakeChain(attested_value=405_000, confirmed_value=405_208)
    with capture_logs() as logs:
        confirm_pass(chain)
    assert chain.sent == [("refresh",)]
    assert events(logs) == ["caught up"]
    assert logs[0]["stale_usdc"] == "0.405000"


def test_a_vault_caching_the_confirmed_value_is_not_refreshed() -> None:
    chain = FakeChain()
    confirm_pass(chain)
    assert chain.sent == []


def test_a_waiting_proposal_does_not_hold_the_catch_up_back() -> None:
    chain = FakeChain(
        proposal=proposal(405_208),
        last_update=NOW - NAV_MIN_UPDATE_INTERVAL_S + 1,
        attested_value=405_000,
        confirmed_value=405_208,
    )
    confirm_pass(chain)
    assert chain.sent == [("refresh",)]


def test_a_confirm_pass_sends_no_catch_up_refresh() -> None:
    # The refresh right behind a confirm is what fails on a stale nonce; a
    # second one in the same pass would fail the same way.
    chain = FakeChain(
        proposal=proposal(405_208),
        fail_refresh=True,
        attested_value=405_000,
        confirmed_value=405_208,
    )
    with capture_logs() as logs:
        confirm_pass(chain)
    assert chain.sent == [("confirm", PROPOSAL_HASH)]
    assert events(logs) == ["confirmed but refresh failed"]


def test_a_failed_catch_up_is_logged_and_does_not_raise() -> None:
    chain = FakeChain(
        attested_value=405_000, confirmed_value=405_208, fail_refresh=True
    )
    with capture_logs() as logs:
        confirm_pass(chain)
    assert chain.sent == []
    assert events(logs) == ["catch-up failed"]


def test_a_failed_catch_up_read_sends_nothing_and_does_not_raise() -> None:
    chain = FakeChain(fail_totals=True)
    with capture_logs() as logs:
        confirm_pass(chain)
    assert chain.sent == []
    assert events(logs) == ["catch-up failed"]


def test_a_failed_totals_read_still_logs_the_confirm() -> None:
    chain = FakeChain(proposal=proposal(405_208), fail_totals=True)
    confirmer = NavConfirmer(chain, Reads(405_208), TOLERANCE)
    with capture_logs() as logs:
        confirmer.run_tick()
    assert chain.sent == CONFIRMED
    assert events(logs) == ["confirmed"]
    assert "totals_error" in logs[0]


@dataclass
class UnwiredCtx:
    """A `Web3Context` over a vault never wired: its executor slot reads zero."""

    signer: ChecksumAddress | None = CONFIRMER

    def get_storage_at(self, address: str, slot: Any) -> bytes:
        return bytes(32)


def test_a_vault_without_an_executor_is_reported_as_not_wired() -> None:
    """`main.py` turns this, and only this, into "run wire-nav first"."""
    with pytest.raises(NavNotWiredError):
        VaultNavChain(cast(Any, UnwiredCtx()), MASTER, MASTER)


def test_a_custodian_chain_needs_a_signer() -> None:
    with pytest.raises(RuntimeError, match="no signer"):
        VaultNavChain(cast(Any, UnwiredCtx(signer=None)), MASTER, MASTER)


def test_the_proposer_proposes_what_it_reads() -> None:
    chain = FakeChain(signer=PROPOSER)
    NavProposer(chain, Reads(405_208)).run_tick()
    assert chain.sent == [("propose", 405_208)]


def test_a_failed_read_proposes_nothing_and_does_not_raise() -> None:
    chain = FakeChain(signer=PROPOSER)
    NavProposer(chain, Reads(ValueError("malformed"))).run_tick()
    assert chain.sent == []


def test_the_proposer_proposes_a_negative_equity_as_zero() -> None:
    chain = FakeChain(signer=PROPOSER)
    NavProposer(chain, Reads(-3_000_000)).run_tick()
    assert chain.sent == [("propose", 0)]


def test_the_proposal_is_logged_with_the_hedges_pnl() -> None:
    chain = FakeChain(signer=PROPOSER)
    with capture_logs() as logs:
        NavProposer(chain, Reads(29_953_810, pnl=-1_846_190)).run_tick()
    assert [(e["event"], e["value_usdc"], e["hedge_pnl_usdc"]) for e in logs] == [
        ("proposed", "29.953810", "-1.846190")
    ]


def proposer_refusals(logs: list[EventDict]) -> list[tuple[str, str, str]]:
    return [
        (entry["reason"], entry["log_level"], entry["core_non_usdc"])
        for entry in logs
        if entry["event"] == "propose refused"
    ]


def test_non_usdc_refuses_the_proposal_once_per_set_of_coins() -> None:
    # Once per pass would repeat an alert every interval; once per set still
    # names a coin that arrives later.
    chain = FakeChain(signer=PROPOSER)
    read = Reads(non_usdc(HYPE="0.5"))
    proposer = NavProposer(chain, read)
    with capture_logs() as logs:
        proposer.run_tick()
        read.equity = non_usdc(HYPE="0.7")
        proposer.run_tick()
        read.equity = non_usdc(HYPE="0.7", PURR="12")
        proposer.run_tick()
    assert chain.sent == []
    assert proposer_refusals(logs) == [
        ("non-USDC on Core", "error", "HYPE=0.5"),
        ("non-USDC on Core", "error", "HYPE=0.7,PURR=12"),
    ]


def test_non_usdc_is_refused_again_after_it_cleared() -> None:
    chain = FakeChain(signer=PROPOSER)
    read = Reads(non_usdc(HYPE="0.5"))
    proposer = NavProposer(chain, read)
    with capture_logs() as logs:
        proposer.run_tick()
        read.equity = 30_000_000
        proposer.run_tick()
        read.equity = non_usdc(HYPE="0.5")
        proposer.run_tick()
    assert chain.sent == [("propose", 30_000_000)]
    assert len(proposer_refusals(logs)) == 2


def test_non_usdc_refuses_the_confirm_once_per_proposal() -> None:
    # Caught at the re-read: left to the pass's catch-all it would be logged as
    # a failed pass every 30 s.
    chain = FakeChain(proposal=proposal(405_208))
    confirmer = NavConfirmer(chain, Reads(non_usdc(HYPE="0.5")), TOLERANCE)
    with capture_logs() as logs:
        confirmer.run_tick()
        confirmer.run_tick()
    assert chain.sent == []
    assert refusals(logs) == [("non-USDC on Core", "error")]
    assert events(logs) == ["proposal refused"]


def test_a_failed_read_does_not_repeat_a_non_usdc_refusal() -> None:
    # Only a successful read ends the refusal; a failed read in between does not.
    chain = FakeChain(signer=PROPOSER)
    read = Reads(non_usdc(HYPE="0.5"))
    proposer = NavProposer(chain, read)
    with capture_logs() as logs:
        proposer.run_tick()
        read.equity = ValueError("malformed portfolio response")
        proposer.run_tick()
        read.equity = non_usdc(HYPE="0.5")
        proposer.run_tick()
    assert len(proposer_refusals(logs)) == 1


def test_the_confirmer_agrees_with_zero_on_a_negative_equity() -> None:
    chain = FakeChain(proposal=proposal(0))
    confirm_pass(chain, own=-3_000_000)
    assert chain.sent == CONFIRMED


def test_a_non_usdc_refusal_only_logs() -> None:
    # The same proposal is confirmed once the token is gone.
    chain = FakeChain(proposal=proposal(405_208))
    read = Reads(non_usdc(HYPE="0.5"))
    confirmer = NavConfirmer(chain, read, TOLERANCE)
    confirmer.run_tick()
    assert chain.sent == []
    read.equity = 405_208
    confirmer.run_tick()
    assert chain.sent == CONFIRMED


@pytest.mark.parametrize("first_non_usdc", [True, False])
def test_each_reason_is_logged_once_per_proposal(first_non_usdc: bool) -> None:
    # Non-USDC comes and goes on one pending proposal; the proposer, refusing
    # too, sends no new one. A refusal for the other reason must still show.
    chain = FakeChain(proposal=proposal(1_000_000))
    reads: list[int | Exception] = [non_usdc(HYPE="0.5"), 2_000_000]
    if not first_non_usdc:
        reads.reverse()
    read = Reads(reads[0])
    confirmer = NavConfirmer(chain, read, TOLERANCE)
    with capture_logs() as logs:
        confirmer.run_tick()
        confirmer.run_tick()
        read.equity = reads[1]
        confirmer.run_tick()
        confirmer.run_tick()
    expected = [("non-USDC on Core", "error"), ("out of tolerance", "warning")]
    assert refusals(logs) == (expected if first_non_usdc else expected[::-1])
    assert chain.sent == []
