import argparse
import os
import sys
from functools import partial
from typing import NoReturn

from dotenv import load_dotenv
from eth_account import Account
from hyperliquid.info import Info
from ipor_fusion import Web3Context

from alpha_bot import AlphaBot, check_signer_gas
from config import (
    NAV_ROLE_KEYS,
    ConfigError,
    apply_log_settings,
    load_config,
    load_log_settings,
    load_nav_config,
    read_secret,
)
from core_venue_hl import HTTP_TIMEOUT_S, CoreVenueHL
from logging_config import get_logger
from nav import (
    NavConfirmer,
    NavNotWiredError,
    NavProposer,
    VaultNavChain,
    read_core_account,
)
from perp_leg import PerpLeg
from scheduler import Scheduler

# Before any logging: the redaction reads the environment at the first line.
load_dotenv(verbose=True)

logger = get_logger("main")

# The gas of one NAV custodian pass that sends: a propose, or a confirm plus the
# refresh after it. The most a fork measured, rounded up: 146k and 130k + 343k,
# both on the first cycle, which costs the most.
CUSTODIAN_GAS_PER_PASS = {"proposer": 150_000, "confirmer": 500_000}


def configure_logging() -> None:
    try:
        settings = load_log_settings(os.environ)
    except ConfigError as exc:
        # No logger yet to report it through.
        print(f"configuration error: {exc}", file=sys.stderr)
        exit(1)
    apply_log_settings(settings)


def exit_on_config_error(exc: ConfigError) -> NoReturn:
    logger.error(
        "configuration error",
        error=str(exc),
        hint="fix it in your .env file or environment, then rerun",
    )
    exit(1)


def run_alpha() -> None:
    try:
        config = load_config(os.environ)
    except ConfigError as exc:
        exit_on_config_error(exc)

    # Both keys go straight from the environment into the object that signs
    # with them and are never held anywhere else -- see config.py's docstring.
    ctx = Web3Context.from_url(
        url=config.provider_url,
        private_key=read_secret("PRIVATE_KEY", os.environ),
    )
    venue = CoreVenueHL.from_account(
        config.core_network,
        Account.from_key(read_secret("HL_AGENT_KEY", os.environ)),
        account_address=config.perp.address,
    )

    # The free read before the signed write: a signer with no gas should stop
    # the operator here, not at the first rebalance.
    check_signer_gas(ctx, logger)

    bot = AlphaBot.from_config(
        ctx=ctx,
        venue_perp=PerpLeg(venue, config.perp),
        config=config,
    )
    bot.start()

    Scheduler(job=bot, interval=config.tick_seconds).schedule()


def run_custodian(role: str) -> None:
    """A NAV custodian: reads only its own key, not the bot's two."""
    key_var = NAV_ROLE_KEYS[role]
    try:
        config = load_nav_config(os.environ, key_var)
    except ConfigError as exc:
        exit_on_config_error(exc)

    ctx = Web3Context.from_url(
        url=config.provider_url,
        private_key=read_secret(key_var, os.environ),
    )
    check_signer_gas(
        ctx,
        logger,
        gas_per_pass=CUSTODIAN_GAS_PER_PASS[role],
        role=role,
    )
    try:
        chain = VaultNavChain(ctx, config.plasma_vault, config.master)
    except NavNotWiredError as exc:
        logger.error(
            "nav not wired", error=str(exc), hint="run `vault_admin.py wire-nav` first"
        )
        exit(1)
    # A read-only client: `portfolio` and `spotClearinghouseState` are public
    # endpoints, so no Core key (the bot's HL_AGENT_KEY signs orders; nothing
    # here signs on Core). Built once, since its constructor fetches the spot
    # metadata over the network.
    info = Info(config.core_network.api_url, skip_ws=True, timeout=HTTP_TIMEOUT_S)
    read_account = partial(read_core_account, info, config.master)

    if role == "proposer":
        job = NavProposer(chain, read_account)
        interval = config.propose_seconds
    else:  # "confirmer", the only other role `--role` admits
        job = NavConfirmer(chain, read_account, config.tolerance_usd)
        interval = config.confirm_seconds
    logger.info(
        "custodian started",
        role=role,
        signer=chain.signer,
        master=config.master,
        vault=config.plasma_vault,
        interval_s=interval,
    )
    Scheduler(job=job, interval=interval).schedule()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="The delta-neutral alpha bot, or one of the two NAV custodians."
    )
    parser.add_argument(
        "--role",
        choices=("alpha", *NAV_ROLE_KEYS),
        required=True,
        help="alpha: the strategy tick; proposer / confirmer: the two "
        "custodians attesting the Core account's equity as the vault's NAV market",
    )
    args = parser.parse_args()
    configure_logging()
    if args.role == "alpha":
        run_alpha()
    else:
        run_custodian(args.role)
