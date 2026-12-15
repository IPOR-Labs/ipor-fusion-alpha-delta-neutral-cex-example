"""NAV attestation wired onto the sandbox vault, then one propose/confirm/refresh
cycle: the rehearsal of `vault_admin.py wire-nav`, of the custodian roles and
of what `vault_admin.py status` reads back.

The executor caches its substrates when it is created, so a wrong set cannot
be fixed on mainnet without another transaction; this is where it shows."""

import pytest
from ipor_fusion import ExternalStateExecutor, PlasmaVault, Web3Context
from ipor_fusion.types import Amount
from web3 import Web3

from nav import VaultNavReads

from provisioning import (
    ERC20_MARKET,
    NAV_MARKET,
    VaultStack,
    configure_nav,
    create_nav_executor,
    nav_substrates,
)
from tests.anvil import AnvilForkContainer
from tests.conftest import (
    BIG_BLOCK_GAS_CEILING,
    SMALL_BLOCK_GAS_LIMIT,
    Sandbox,
    assert_fits_small_block,
    gas_limit,
)
from tests.constants import (
    CONFIRMER,
    CONFIRMER_PRIVATE_KEY,
    PROPOSER,
    PROPOSER_PRIVATE_KEY,
)
from vault_admin import read_nav, read_vault_nav

# The account whose value is attested; on mainnet the Core master. Never signs.
BALANCE_ACCOUNT = Web3.to_checksum_address("0x" + "4a" * 20)
VALUE = Amount(29_953_810)  # $29.95381, the order of the Core account's equity


@pytest.mark.usefixtures("restore_chain")  # keep market 50 unwired for the rest
def test_wire_nav_and_attest_once(
    anvil: AnvilForkContainer, alpha_ctx: Web3Context, sandbox: Sandbox
):
    stack = VaultStack.from_instance(sandbox.instance)
    gas_used: dict[str, int] = {}
    configure_nav(
        alpha_ctx,
        stack,
        balance_account=BALANCE_ACCOUNT,
        proposer=PROPOSER,
        confirmer=CONFIRMER,
        gas_used=gas_used,
    )
    creation = create_nav_executor(alpha_ctx, stack, gas_used=gas_used)
    # The vault's set; the cycle below proves the executor's cached copy.
    granted = sandbox.vault.get_market_substrates(NAV_MARKET).call()
    assert set(granted) == set(nav_substrates(BALANCE_ACCOUNT, PROPOSER, CONFIRMER))
    graph = sandbox.vault.get_dependency_balance_graph(NAV_MARKET).call()
    assert graph == [ERC20_MARKET]
    executor_address = ExternalStateExecutor.for_vault(
        alpha_ctx, stack.plasma_vault
    ).address

    proposer_ctx = Web3Context.from_url(anvil.http_url, PROPOSER_PRIVATE_KEY)
    confirmer_ctx = Web3Context.from_url(anvil.http_url, CONFIRMER_PRIVATE_KEY)
    as_proposer = ExternalStateExecutor(proposer_ctx, executor_address)
    as_confirmer = ExternalStateExecutor(confirmer_ctx, executor_address)
    total_before = sandbox.vault.total_assets().call()
    reads = VaultNavReads(alpha_ctx, stack.plasma_vault, BALANCE_ACCOUNT)

    propose = as_proposer.propose_balance(BALANCE_ACCOUNT, VALUE).send()
    pending = as_confirmer.pending_proposals(BALANCE_ACCOUNT).call()
    assert pending is not None
    assert (pending.value, pending.proposer) == (VALUE, PROPOSER)
    proposed = read_nav(reads)
    assert (proposed.attested_usdc, proposed.confirmed_at) == (0, 0)
    assert proposed.confirmed_usdc == 0
    assert proposed.pending == pending
    confirm = as_confirmer.confirm_balance(
        BALANCE_ACCOUNT, pending.proposal_hash
    ).send()
    refresh = (
        PlasmaVault(confirmer_ctx, stack.plasma_vault)
        .update_markets_balances([ERC20_MARKET, NAV_MARKET])
        .send()
    )

    # The balance fuse prices the account at the USDC feed and the vault
    # converts back at the same feed, so at the stub's $1 the round trip is
    # exact.
    assert sandbox.vault.total_assets_in_market(NAV_MARKET).call() == VALUE
    assert sandbox.vault.total_assets().call() == total_before + VALUE
    confirmed = read_nav(reads)
    confirmed_at = alpha_ctx.get_block(confirm["blockNumber"]).get("timestamp")
    assert confirmed_at is not None
    assert (confirmed.attested_usdc, confirmed.pending) == (VALUE, None)
    assert confirmed.confirmed_usdc == VALUE
    assert confirmed.confirmed_at == confirmed_at <= confirmed.block_timestamp
    assert read_vault_nav(alpha_ctx, stack.plasma_vault, BALANCE_ACCOUNT) == confirmed

    # On mainnet only the executor's creation may need a big block. Its gasUsed
    # fits a 3M block, but block inclusion is checked against the padded limit
    # it is sent with, which does not.
    assert gas_used.pop("create NAV executor") < BIG_BLOCK_GAS_CEILING
    assert gas_limit(alpha_ctx, creation) > SMALL_BLOCK_GAS_LIMIT
    # A step sent without its gas recorded would escape the check below.
    assert set(gas_used) == {
        "grant UPDATE_MARKETS_BALANCES_ROLE",
        "add NAV operation fuse",
        "add NAV balance fuse",
        "grant NAV substrates",
        "wire NAV dependency graph",
    }
    for gas in gas_used.values():
        assert_fits_small_block(gas)
    for receipt in (propose, confirm, refresh):
        assert_fits_small_block(receipt["gasUsed"])
