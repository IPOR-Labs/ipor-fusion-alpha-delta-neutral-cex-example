"""Narrated demo of the spot-leg module's guards and clamps.

Companion to ``demo_spot_leg.py``. That file shows the happy path (increase,
decrease, converge); this one shows every branch that exists to STOP the module
doing the wrong thing. Each scene names the operational scenario and what would
break WITHOUT the guard, then exercises it. Same run recipe:

    FORK_PROVIDER_URL=https://rpc.hyperliquid.xyz/evm \\
        uv run --no-sync pytest tests/demo_guards.py -s -W ignore:websockets.legacy

(the -W flag hushes a transitive web3->websockets deprecation warning that is
emitted at import time, so it can only be filtered on the command line.)

Each scene prints the actual inputs to ``step_towards`` (or the config being
built), the relevant vault state, and the result -- a ``StepReport`` or the
exception raised. Every line is hard-capped at 160 columns (long revert strings
are truncated).

Not named ``test_*`` at the file level, so a bare ``pytest`` run skips it.

This is a DEMO FOR HUMANS, not part of the test suite: it does not count toward
test coverage and need not assert anything -- the assertions the scenes keep are
a sanity bonus, not the point (the real coverage is in ``tests/test_spot_leg.py``).
Keep this file self-contained: duplication with ``tests/`` and with
``demo_spot_leg.py`` is deliberate -- do NOT hoist anything from here into
``tests/conftest.py``.
"""

from fractions import Fraction

import pytest
from ipor_fusion import Amount, Web3Context
from web3.exceptions import ContractCustomError

import hyperevm
from dex import encode_path
from spot_leg import SpotLeg, SpotLegConfig
from tests import price_feed
from tests.anvil import AnvilForkContainer
from tests.conftest import (
    Sandbox,
    assert_fits_small_block,
    latest_timestamp,
    usdc_per_ubtc,
)

_USDC = 10**hyperevm.USDC_DECIMALS
_UBTC = 10**hyperevm.UBTC_DECIMALS
_MAX_WIDTH = 160


def _emit(line: str) -> None:
    """Print a line, hard-capped at 160 columns (long revert strings included)."""
    print(line if len(line) <= _MAX_WIDTH else line[: _MAX_WIDTH - 3] + "...")


def _row(label: str, text: str) -> None:
    _emit(f"   {label + ':':<9}{text}")


def _target_ubtc(ctx: Web3Context, usd: float) -> Amount:
    return Amount(int(Fraction(usd) / usdc_per_ubtc(ctx) * _UBTC))


@pytest.mark.usefixtures("restore_chain")
def test_demo_guard_insufficient_usdc(
    spot_leg: SpotLeg, funded_sandbox: Sandbox, alpha_ctx: Web3Context
):
    _emit("\n-- guard: target needs more USDC than the vault holds --")
    _row(
        "why",
        "otherwise the swap tries to spend more than the balance, reverts,"
        " and the whole tick makes no progress at all",
    )
    vault = funded_sandbox.instance.plasma_vault
    usdc_before = funded_sandbox.usdc.balance_of(vault).call()
    ubtc_before = funded_sandbox.ubtc.balance_of(vault).call()

    target = _target_ubtc(alpha_ctx, 150_000)  # ~$150k of BTC vs ~$20k on hand
    _row(
        "inputs",
        f"target_ubtc={int(target) / _UBTC:.8f} BTC (~$150k), max_step_usd=None",
    )
    _row(
        "state",
        f"vault USDC={usdc_before / _USDC:,.2f}, UBTC={ubtc_before / _UBTC:.8f}",
    )

    report = spot_leg.step_towards(target, max_step_usd=None)
    assert_fits_small_block(report.gas_used)
    usdc_after = funded_sandbox.usdc.balance_of(vault).call()
    ubtc_after = funded_sandbox.ubtc.balance_of(vault).call()
    _row(
        "result",
        f"direction={report.direction} clamped_by={report.clamped_by} "
        f"spent={report.amount_in / _USDC:,.2f} USDC gas={report.gas_used:,}",
    )
    _row(
        "after",
        f"vault USDC={usdc_after / _USDC:,.2f}, UBTC={ubtc_after / _UBTC:.8f} "
        f"(bought {(int(ubtc_after) - int(ubtc_before)) / _UBTC:.8f} BTC)",
    )

    assert report.direction == "increase"
    assert report.clamped_by == "usdc_available"


def test_demo_guard_config_validation():
    _emit("\n-- guard: SpotLegConfig rejects a mis-wired route at construction --")
    _row(
        "why",
        "a swapped or truncated path otherwise reverts deep in the router"
        " with an opaque error, far from the cause",
    )
    _row(
        "note",
        "construction-time guard -- not a step_towards call, so no vault"
        " state is involved",
    )

    good_increase = encode_path(
        [hyperevm.USDC, hyperevm.WHYPE, hyperevm.UBTC],
        [hyperevm.FEE_USDC_WHYPE, hyperevm.FEE_WHYPE_UBTC],
    )
    good_decrease = encode_path(
        [hyperevm.UBTC, hyperevm.WHYPE, hyperevm.USDC],
        [hyperevm.FEE_WHYPE_UBTC, hyperevm.FEE_USDC_WHYPE],
    )

    def make(
        *,
        increase: bytes = good_increase,
        decrease: bytes = good_decrease,
        min_trade: float = 1.0,
    ) -> SpotLegConfig:
        return SpotLegConfig(
            usdc=hyperevm.USDC,
            ubtc=hyperevm.UBTC,
            usdc_decimals=hyperevm.USDC_DECIMALS,
            ubtc_decimals=hyperevm.UBTC_DECIMALS,
            swapper_fuse=hyperevm.SWAPPER_FUSE,
            router=hyperevm.PROJECTX_ROUTER,
            increase_path=increase,
            decrease_path=decrease,
            min_trade_usd=min_trade,
        )

    cases = [
        ("increase/decrease paths swapped", lambda: make(increase=good_decrease)),
        ("increase path bytes truncated", lambda: make(increase=good_increase[:-5])),
        ("non-positive dust floor (min_trade_usd=0)", lambda: make(min_trade=0.0)),
    ]
    for label, build in cases:
        _row("input", label)
        try:
            build()
        except ValueError as error:
            _row("raised", f"ValueError: {error}")
        else:
            raise AssertionError(f"{label} was not rejected")


def test_demo_guard_bad_inputs(spot_leg: SpotLeg, alpha_ctx: Web3Context):
    _emit("\n-- guard: step_towards rejects nonsensical inputs (fail-closed) --")
    _row(
        "why",
        "a negative target or non-positive max_step would otherwise slip"
        " into the sizing math and mis-size or livelock a real swap",
    )
    _row(
        "note", "these raise before any chain read, so the vault state is not consulted"
    )

    target = _target_ubtc(alpha_ctx, 5_000)
    cases = [
        (
            "target_ubtc=-1, max_step_usd=None",
            lambda: spot_leg.step_towards(Amount(-1)),
        ),
        (
            f"target_ubtc={int(target) / _UBTC:.8f} BTC, max_step_usd=0",
            lambda: spot_leg.step_towards(target, max_step_usd=0),
        ),
    ]
    for inputs, call in cases:
        _row("inputs", inputs)
        try:
            call()
        except ValueError as error:
            _row("raised", f"ValueError: {error}")
        else:
            raise AssertionError(f"not rejected: {inputs}")


@pytest.mark.usefixtures("restore_chain")
def test_demo_guard_dead_feed(
    spot_leg: SpotLeg,
    funded_sandbox: Sandbox,
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
):
    _emit("\n-- guard: a dead/zero price feed fails loud, not silently 'converged' --")
    _row(
        "why",
        "a 0 price would collapse the gap's USD notional to 0, so the module"
        " would report 'none/dust' and silently stop hedging",
    )

    target = _target_ubtc(alpha_ctx, 5_000)  # gap > 0 so the price is actually read
    _row("inputs", f"target_ubtc={int(target) / _UBTC:.8f} BTC, max_step_usd=None")
    price_feed.install_fixed_feed(
        anvil, price_feed.UBTC_FEED, 0, latest_timestamp(alpha_ctx)
    )
    vault = funded_sandbox.instance.plasma_vault
    _row(
        "state",
        "UBTC price feed forced to 0; vault USDC="
        f"{funded_sandbox.usdc.balance_of(vault).call() / _USDC:,.2f}, "
        f"UBTC={funded_sandbox.ubtc.balance_of(vault).call() / _UBTC:.8f}",
    )

    try:
        spot_leg.step_towards(target)
    except ContractCustomError as error:
        _row("raised", f"{type(error).__name__}: {error}")
    else:
        raise AssertionError("zero-price feed did not fail loud")
