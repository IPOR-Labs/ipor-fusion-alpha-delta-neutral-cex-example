"""Narrated demo of the spot-leg module.

Deliberately NOT named ``test_*`` at the file level, so a bare ``pytest`` run
does not collect it (it sends real swaps and would slow every run). Run it
explicitly to watch the module drive a real vault on the fork:

    FORK_PROVIDER_URL=https://rpc.hyperliquid.xyz/evm \\
        uv run --no-sync pytest tests/demo_spot_leg.py -s -W ignore:websockets.legacy

(the -W flag hushes a transitive web3->websockets deprecation warning that is
emitted at import time, so it can only be filtered on the command line.)

It first prints the parameters that shape `step_towards` (min_trade_usd, the
slippage guard, the on-chain cap, the route fee, the deadline buffer), then runs
four scenes: an unbounded increase converging from below, an unbounded decrease
back to flat, a *tranched* increase where a finite max_step_usd splits the
rebalance into bounded steps, and a tranched decrease unwinding the same way.

Each step line shows both sides of the swap (in -> out), the running position
(held) and signed distance still to go at 8 dp (so a dust residual is visible, not
rounded to 0), and the realized cost split into the fixed route fee (in bps and
USDC) and the variable slippage (price impact), measured against the pool mid
before the step.

This is a DEMO FOR HUMANS, not part of the test suite. The ``demo_*`` filename
keeps pytest from collecting it on a normal run; it does not count toward test
coverage, and it need not assert anything -- any assertions it keeps (e.g. the
gas check) are a sanity bonus, not the point. The real regression coverage lives
in ``tests/test_spot_leg.py``. Keep this file self-contained and readable end to
end: duplication with ``tests/`` and with ``demo_guards.py`` is deliberate and
fine -- do NOT hoist anything from here into ``tests/conftest.py``.
"""

from fractions import Fraction

import pytest
from ipor_fusion import Amount, Web3Context

import hyperevm
from spot_leg import DEADLINE_BUFFER_SECONDS, SpotLeg, StepReport
from tests.conftest import (
    SANDBOX_MIN_TRADE_USD,
    Sandbox,
    assert_fits_small_block,
    usdc_per_ubtc,
)

_UBTC = 10**hyperevm.UBTC_DECIMALS
_USDC = 10**hyperevm.USDC_DECIMALS
_WAD = 10**18
_TARGET_USD = 5_000
_MAX_STEP_USD = 1_500  # < the ~$5k gap, so the increase splits into tranches


# Fixed route fee across both hops, in bps. The hop fees in hyperevm.py are in
# Uniswap units -- hundredths of a bip, i.e. ppm (500 = 0.05%, 3000 = 0.30%),
# hence the /1e6; compounding the two and scaling by 1e4 yields the route fee in
# bps. The rest of a step's realized cost vs mid is price impact ("slippage").
_FEE_BPS = (
    1 - (1 - hyperevm.FEE_USDC_WHYPE / 1e6) * (1 - hyperevm.FEE_WHYPE_UBTC / 1e6)
) * 10_000


def _step_cost(
    report: StepReport, mid: Fraction, usdc_delta: int, ubtc_delta: int
) -> tuple[float, float] | None:
    """This step's swap cost as `(total_bps, fee_usd)`, or None if no swap.

    `total_bps` is the realized cost vs the pool mid (fee + price impact):
    `usdc_delta` / `ubtc_delta` are the vault's signed balance changes, both
    legs valued at `mid` (USDC per UBTC) so the shortfall from a fair swap is
    comparable. `fee_usd` is the fixed route fee in USDC terms -- the swap's
    input notional times the route fee."""
    if report.direction == "increase":
        value_in = -usdc_delta / _USDC  # USDC spent
        value_out = (ubtc_delta / _UBTC) * float(mid)  # UBTC bought, at mid
    elif report.direction == "decrease":
        value_in = (-ubtc_delta / _UBTC) * float(mid)  # UBTC sold, at mid
        value_out = usdc_delta / _USDC  # USDC received
    else:
        return None
    if value_in <= 0 or value_out <= 0:
        return None
    total_bps = (value_in - value_out) / value_in * 10_000
    fee_usd = value_in * _FEE_BPS / 10_000
    return total_bps, fee_usd


def _print_parameters() -> None:
    """The inputs and config that influence step_towards, constant across the
    run (the per-call inputs target_ubtc / max_step_usd are in each heading)."""
    cap_pct = hyperevm.SLIPPAGE_WAD / _WAD * 100
    print("\nstep_towards parameters (constant across the run):")
    print(
        f"  min_trade_usd    ${SANDBOX_MIN_TRADE_USD:,.2f}   "
        "-- dust floor; a gap/step below this self-terminates (direction=none)"
    )
    print("  slippage guard   OnChainCapOnlyGuard -> off-chain min_amount_out = 0")
    print(
        f"  on-chain cap     {cap_pct:.2f}%   "
        "-- vault market-1202 Slippage substrate; the only active floor with the stub"
    )
    print(
        f"  route fee        {_FEE_BPS:.1f} bps   "
        "-- USDC -0.05%-> WHYPE -0.30%-> UBTC, both directions"
    )
    print(f"  deadline buffer  {DEADLINE_BUFFER_SECONDS} s")


def _narrate(
    call_target: Amount,
    report: StepReport,
    held: Amount,
    usdc_delta: int,
    ubtc_delta: int,
    step_cost: tuple[float, float] | None,
    mid: Fraction,
) -> None:
    assert_fits_small_block(report.gas_used)  # keep the demo honest about gas
    to_go = (int(call_target) - int(held)) / _UBTC

    if report.direction == "none":
        # No swap this call: there is no "after the swap" state, and held / to-go
        # are unchanged from the row above -- so print why the loop stopped
        # instead of the per-swap columns, with the final position as a summary.
        if report.clamped_by == "dust":
            # The dust floor is a USD notional, so show the residual in USD too
            # (at the pool mid) -- a bare BTC figure vs a $ threshold misleads.
            reason = (
                f"residual {to_go:+.8f} BTC (~${to_go * float(mid):,.2f}) below "
                f"min_trade ${SANDBOX_MIN_TRADE_USD:,.2f}"
            )
        elif report.clamped_by is None:
            reason = "already at target (gap 0)"
        else:
            reason = f"step clamped by {report.clamped_by} to below the dust floor"
        print(f"  none (converged) -- {reason} (held {held / _UBTC:.8f} BTC)")
        return

    if report.direction == "increase":
        tag = "inc "
        swap = (
            f"in {report.amount_in / _USDC:>10,.2f} USDC -> out "
            f"{ubtc_delta / _UBTC:.8f} BTC"
        )
    else:  # decrease
        tag = "dec "
        swap = (
            f"in {report.amount_in / _UBTC:.8f} BTC  -> out "
            f"{usdc_delta / _USDC:>10,.2f} USDC"
        )
    if report.clamped_by is not None:
        swap = f"{swap}  [{report.clamped_by}]"
    if step_cost is not None:
        total_bps, fee_usd = step_cost
        cost = (
            f"fee {_FEE_BPS:.1f}bps ${fee_usd:,.2f}  "
            f"slip {total_bps - _FEE_BPS:+.1f}bps"
        )
    else:
        cost = "-"
    gas = f"{report.gas_used:,}" if report.gas_used is not None else "--"
    # held / to-go are the state AFTER this row's swap.
    print(
        f"  {tag} {swap:<46} | held {held / _UBTC:.8f}  to go {to_go:+.8f} "
        f"| {cost:<34} | gas {gas:>7}"
    )


def _run_scene(
    spot_leg: SpotLeg,
    sandbox: Sandbox,
    ctx: Web3Context,
    heading: str,
    target: Amount,
    max_step_usd: float | None,
    max_calls: int = 8,
) -> None:
    vault = sandbox.instance.plasma_vault
    print(heading)
    for _ in range(max_calls):
        # Snapshot the pool mid and the vault's USDC before the step, so the
        # realized fill (from the balance deltas) can be costed against mid.
        mid = usdc_per_ubtc(ctx)
        usdc_before = sandbox.usdc.balance_of(vault).call()
        report = spot_leg.step_towards(target, max_step_usd=max_step_usd)
        held = spot_leg.read_position_ubtc()
        usdc_delta = sandbox.usdc.balance_of(vault).call() - usdc_before
        ubtc_delta = int(held) - int(report.position_ubtc_before)
        step_cost = _step_cost(report, mid, usdc_delta, ubtc_delta)
        _narrate(target, report, held, usdc_delta, ubtc_delta, step_cost, mid)
        if report.direction == "none":
            break


@pytest.mark.usefixtures("restore_chain")
def test_demo_spot_leg(
    spot_leg: SpotLeg, funded_sandbox: Sandbox, alpha_ctx: Web3Context
):
    _print_parameters()
    target = Amount(int(Fraction(_TARGET_USD) / usdc_per_ubtc(alpha_ctx) * _UBTC))
    t = int(target) / _UBTC

    # 1. Unbounded increase: converges from below (each buy undershoots, so the
    #    gap shrinks to the dust floor and the loop self-terminates on "none").
    _run_scene(
        spot_leg,
        funded_sandbox,
        alpha_ctx,
        f"\n\n-- 1. unbounded increase: step_towards(target={t:.8f} BTC, "
        "max_step=None) --",
        target,
        max_step_usd=None,
    )

    # 2. Unbounded decrease back to flat: exact, so one step sells the whole
    #    position and the next call sees gap==0.
    _run_scene(
        spot_leg,
        funded_sandbox,
        alpha_ctx,
        "\n-- 2. unbounded decrease: step_towards(target=0.0000 BTC, max_step=None) --",
        Amount(0),
        max_step_usd=None,
    )

    # 3. Same increase, tranched: a finite max_step_usd caps each step, so the
    #    rebalance lands in several bounded tranches (each flagged max_step)
    #    until the remainder falls under the cap.
    _run_scene(
        spot_leg,
        funded_sandbox,
        alpha_ctx,
        f"\n-- 3. tranched increase: step_towards(target={t:.8f} BTC, "
        f"max_step=${_MAX_STEP_USD:,}) --",
        target,
        max_step_usd=_MAX_STEP_USD,
    )

    # 4. Unwind that position to flat, tranched: the same finite cap splits the
    #    decrease into several bounded sells. Decrease is exact, so each step
    #    shrinks the gap by exactly its size and the last lands on gap==0
    #    (clamped_by=None), not the dust floor.
    _run_scene(
        spot_leg,
        funded_sandbox,
        alpha_ctx,
        f"\n-- 4. tranched decrease: step_towards(target=0.0000 BTC, "
        f"max_step=${_MAX_STEP_USD:,}) --",
        Amount(0),
        max_step_usd=_MAX_STEP_USD,
    )
