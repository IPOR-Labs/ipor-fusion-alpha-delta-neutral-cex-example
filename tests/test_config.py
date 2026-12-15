"""Environment parsing at the composition boundary.

Every value the service reads from the environment gets a test that a
malformed string raises *here*, at startup, naming the variable -- because the
alternative for each of them is a failure far away and wearing a costume: a
float leverage arrives as the exchange's "account does not exist", an infinite
step cap as a rebalance that silently ignores its own bound.
"""

from decimal import Decimal

import pytest

from config import (
    DEFAULT_LEVERAGE,
    DEFAULT_MAX_STEP_USD,
    DEFAULT_NAV_CONFIRM_SECONDS,
    DEFAULT_NAV_PROPOSE_SECONDS,
    DEFAULT_NAV_TOLERANCE_USD,
    DEFAULT_SLIPPAGE_BPS,
    DEFAULT_TICK_SECONDS,
    NAV_SECRET_VARS,
    PERP_MIN_TRADE_USD,
    ConfigError,
    LogSettings,
    load_config,
    load_log_settings,
    load_nav_config,
    parse_address,
    read_secret,
)
from provisioning import NAV_MIN_UPDATE_INTERVAL_S

MASTER = "0x" + "ab" * 20
VAULT = "0x" + "cd" * 20


def env(**overrides: str) -> dict[str, str]:
    """A complete, valid environment, with `overrides` applied."""
    base = {
        "PROVIDER_URL": "https://rpc.hyperliquid.xyz/evm",
        "PLASMA_VAULT_ADDRESS": VAULT,
        "HL_MASTER_ADDRESS": MASTER,
        "HL_NETWORK": "mainnet",
        "PRIVATE_KEY": "0x" + "11" * 32,
        "HL_AGENT_KEY": "0x" + "22" * 32,
    }
    base.update(overrides)
    return base


def test_defaults_apply_when_optional_vars_are_absent() -> None:
    config = load_config(env())
    assert config.tick_seconds == DEFAULT_TICK_SECONDS
    assert config.max_step_usd == DEFAULT_MAX_STEP_USD
    assert config.perp.leverage == DEFAULT_LEVERAGE
    assert config.perp.perp_slippage_bps == DEFAULT_SLIPPAGE_BPS
    # Checksummed on the way through `parse_address`; the leg compares lowered.
    assert config.perp.address.lower() == MASTER


def test_optional_vars_are_parsed_when_present() -> None:
    config = load_config(
        env(
            SCHEDULE_INTERVAL_SECONDS="120",
            MAX_STEP_USD="25.50",
            PERP_LEVERAGE="5",
            PERP_SLIPPAGE_BPS="75",
        )
    )
    assert config.tick_seconds == 120
    assert config.max_step_usd == Decimal("25.50")
    assert config.perp.leverage == 5
    assert config.perp.perp_slippage_bps == 75


@pytest.mark.parametrize("missing", ["PROVIDER_URL", "PLASMA_VAULT_ADDRESS"])
def test_a_missing_required_var_is_named(missing: str) -> None:
    broken = env()
    del broken[missing]
    with pytest.raises(ConfigError, match=missing):
        load_config(broken)


def test_every_missing_var_is_reported_at_once() -> None:
    # One startup failure listing everything, rather than the operator fixing
    # them one rerun at a time.
    with pytest.raises(ConfigError) as caught:
        load_config({})
    for name in ("PROVIDER_URL", "PLASMA_VAULT_ADDRESS", "HL_MASTER_ADDRESS"):
        assert name in str(caught.value)


@pytest.mark.parametrize(
    "name, bad",
    [
        ("SCHEDULE_INTERVAL_SECONDS", "sixty"),
        ("SCHEDULE_INTERVAL_SECONDS", "60.0"),
        ("PERP_LEVERAGE", "three"),
        # The one this check exists for: int() rejects "3.0" too, so a float
        # leverage can never reach the msgpack hash that signs it.
        ("PERP_LEVERAGE", "3.0"),
        ("PERP_SLIPPAGE_BPS", "0.5"),
    ],
)
def test_a_non_integer_raises_and_names_its_variable(name: str, bad: str) -> None:
    with pytest.raises(ConfigError, match=name):
        load_config(env(**{name: bad}))


@pytest.mark.parametrize("bad", ["twenty-five", "$25", ""])
def test_a_malformed_max_step_raises(bad: str) -> None:
    if bad == "":
        # An empty value is "unset", which is the default, not an error.
        assert load_config(env(MAX_STEP_USD=bad)).max_step_usd == DEFAULT_MAX_STEP_USD
        return
    with pytest.raises(ConfigError, match="MAX_STEP_USD"):
        load_config(env(MAX_STEP_USD=bad))


@pytest.mark.parametrize("bad", ["Infinity", "-Infinity", "NaN"])
def test_a_non_finite_max_step_raises(bad: str) -> None:
    # Decimal parses all three happily. An infinite cap clamps nothing and
    # sends the whole gap as one order while the operator believes it bounded.
    with pytest.raises(ConfigError, match="MAX_STEP_USD"):
        load_config(env(MAX_STEP_USD=bad))


def test_a_bad_vault_address_raises() -> None:
    with pytest.raises(ConfigError, match="PLASMA_VAULT_ADDRESS"):
        load_config(env(PLASMA_VAULT_ADDRESS="not-an-address"))


@pytest.mark.parametrize(
    "bad",
    [
        "0xdeadbeef",  # right shape, wrong length
        "0x" + "zz" * 20,  # right length, not hex -- passes PerpLegConfig alone
    ],
)
def test_a_bad_master_address_names_its_variable(bad: str) -> None:
    with pytest.raises(ConfigError, match="HL_MASTER_ADDRESS"):
        load_config(env(HL_MASTER_ADDRESS=bad))


# `load_config` reports missing variables itself; `vault_admin` reads one alone.
@pytest.mark.parametrize("environment", [{}, {"HL_MASTER_ADDRESS": ""}])
def test_an_unset_address_is_named(environment: dict[str, str]) -> None:
    with pytest.raises(ConfigError, match="HL_MASTER_ADDRESS is not set"):
        parse_address(environment, "HL_MASTER_ADDRESS")


@pytest.mark.parametrize("bad", ["0", "-1", "10000"])
def test_an_out_of_range_slippage_raises(bad: str) -> None:
    with pytest.raises(ConfigError, match="PERP_SLIPPAGE_BPS"):
        load_config(env(PERP_SLIPPAGE_BPS=bad))


def test_a_sub_second_tick_raises() -> None:
    with pytest.raises(ConfigError, match="SCHEDULE_INTERVAL_SECONDS"):
        load_config(env(SCHEDULE_INTERVAL_SECONDS="0"))


def test_a_cap_below_the_dust_floor_is_rejected_at_startup() -> None:
    """The livelock guard, and the only place it belongs.

    A cap permanently under a leg's dust floor clamps every step to dust and
    reports no-trade forever. Rejecting it inside `step_towards` was tried and
    reverted: there the same pairing is a legitimate transient for a caller
    deriving its cap from live state. Here the cap is a fixed env value, so
    the pairing is static and knowable before the first tick."""
    below = PERP_MIN_TRADE_USD - 1
    with pytest.raises(ConfigError, match="below the dust floor"):
        load_config(env(MAX_STEP_USD=str(below)))


def test_the_default_cap_clears_the_dust_floor() -> None:
    assert load_config(env()).max_step_usd > PERP_MIN_TRADE_USD


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8545",
        "http://localhost:8545",
        "http://0.0.0.0:8545",
        "http://192.168.1.50:8545",
        "http://10.0.0.7:8545",
    ],
)
def test_mainnet_core_against_a_local_node_is_refused(url: str) -> None:
    """The pairing that shorts real BTC against fork spot.

    Hyper Core has no forks and no chain id to check, and our anvil fork keeps
    HyperEVM's own chain id 999, so nothing downstream can tell a forked vault
    from the real one. This is the only place the two halves are compared."""
    with pytest.raises(ConfigError, match="local PROVIDER_URL"):
        load_config(env(HL_NETWORK="mainnet", PROVIDER_URL=url))


@pytest.mark.parametrize("url", ["http://127.0.0.1:8545", "http://localhost:8545"])
def test_testnet_core_against_a_local_node_is_fine(url: str) -> None:
    assert not load_config(
        env(HL_NETWORK="testnet", PROVIDER_URL=url)
    ).core_network.is_mainnet


def test_mainnet_core_against_a_remote_node_is_fine() -> None:
    assert load_config(env(HL_NETWORK="mainnet")).core_network.is_mainnet


@pytest.mark.parametrize(
    "url",
    [
        "https://rpc.hyperliquid.xyz/evm",
        # A fork reached by hostname or by a carrier-grade NAT address looks
        # remote too.
        "http://anvil:8545",
        "http://100.64.0.5:8545",
    ],
)
def test_testnet_core_against_a_remote_node_is_refused_for_the_bot(url: str) -> None:
    """The pairing that leaves the vault's real spot unhedged, its hedge going
    to testnet Core."""
    with pytest.raises(ConfigError, match="remote PROVIDER_URL"):
        load_config(env(HL_NETWORK="testnet", PROVIDER_URL=url))


def test_the_bots_refusal_names_the_host_and_not_a_keyed_url() -> None:
    url = "https://rpc.example.com/v2/s3cr3t"
    with pytest.raises(ConfigError) as caught:
        load_config(env(HL_NETWORK="testnet", PROVIDER_URL=url))
    assert "rpc.example.com" in str(caught.value)
    assert "s3cr3t" not in str(caught.value)


@pytest.mark.parametrize(
    ("value", "url"),
    [
        ("MAINNET", "https://example.invalid"),
        (" mainnet ", "https://example.invalid"),
        ("testnet", "http://127.0.0.1:8545"),
    ],
)
def test_the_network_name_is_case_and_space_insensitive(value: str, url: str) -> None:
    config = load_config(env(HL_NETWORK=value, PROVIDER_URL=url))
    assert config.core_network.is_mainnet == (value.strip().lower() == "mainnet")


@pytest.mark.parametrize("bad", ["main", "prod", "fork", "1"])
def test_an_unknown_network_raises(bad: str) -> None:
    with pytest.raises(ConfigError, match="HL_NETWORK"):
        load_config(env(HL_NETWORK=bad))


def test_the_network_has_no_default() -> None:
    # The one variable with no safe default: "mainnet" is where the money is,
    # so a value nobody typed is exactly how a test run signs real orders.
    broken = env()
    del broken["HL_NETWORK"]
    with pytest.raises(ConfigError, match="HL_NETWORK"):
        load_config(broken)


def test_secrets_are_not_stored_on_the_config() -> None:
    """A frozen dataclass prints every field it holds, and this one lives for
    the length of the process -- so a traceback anywhere in the tick loop must
    not be able to print the keys."""
    config = load_config(env(PRIVATE_KEY="0xsecret1", HL_AGENT_KEY="0xsecret2"))
    assert "0xsecret1" not in repr(config)
    assert "0xsecret2" not in repr(config)


def test_a_missing_secret_is_reported_at_load_not_at_first_use() -> None:
    broken = env()
    del broken["HL_AGENT_KEY"]
    with pytest.raises(ConfigError, match="HL_AGENT_KEY"):
        load_config(broken)


def test_read_secret_returns_the_raw_value() -> None:
    assert read_secret("PRIVATE_KEY", env()) == "0x" + "11" * 32
    with pytest.raises(ConfigError, match="PRIVATE_KEY"):
        read_secret("PRIVATE_KEY", {})


# --- the NAV custodian roles ---------------------------------------------------

# For the tests where the role does not matter; the key's own tests take both.
CUSTODIAN_KEY = NAV_SECRET_VARS[0]


def nav_env(key: str = CUSTODIAN_KEY, **overrides: str) -> dict[str, str]:
    """A complete, valid custodian environment for the role reading `key` --
    without the bot's two keys, which a custodian must not need -- with
    `overrides` applied."""
    base = env(**{key: "0x" + "33" * 32})
    del base["PRIVATE_KEY"], base["HL_AGENT_KEY"]
    base.update(overrides)
    return base


def test_nav_defaults_apply_when_optional_vars_are_absent() -> None:
    config = load_nav_config(nav_env(), CUSTODIAN_KEY)
    assert config.propose_seconds == DEFAULT_NAV_PROPOSE_SECONDS
    assert config.confirm_seconds == DEFAULT_NAV_CONFIRM_SECONDS
    assert config.tolerance_usd == DEFAULT_NAV_TOLERANCE_USD
    assert config.master.lower() == MASTER
    assert config.plasma_vault.lower() == VAULT


def test_nav_optional_vars_are_parsed_when_present() -> None:
    config = load_nav_config(
        nav_env(
            NAV_PROPOSE_SECONDS="600",
            NAV_CONFIRM_SECONDS="15",
            NAV_TOLERANCE_USD="0.10",
        ),
        CUSTODIAN_KEY,
    )
    assert config.propose_seconds == 600
    assert config.confirm_seconds == 15
    assert config.tolerance_usd == Decimal("0.10")


@pytest.mark.parametrize("key", NAV_SECRET_VARS)
def test_the_role_key_is_required_and_named(key: str) -> None:
    broken = nav_env(key)
    del broken[key]
    with pytest.raises(ConfigError, match=key):
        load_nav_config(broken, key)


def test_the_other_roles_key_does_not_count() -> None:
    # Each role checks for its own key; the other custodian's is not a stand-in.
    with pytest.raises(ConfigError, match="NAV_CONFIRMER_KEY"):
        load_nav_config(nav_env("NAV_PROPOSER_KEY"), "NAV_CONFIRMER_KEY")


@pytest.mark.parametrize("key", NAV_SECRET_VARS)
def test_every_missing_nav_var_is_reported_at_once(key: str) -> None:
    with pytest.raises(ConfigError) as caught:
        load_nav_config({}, key)
    for name in (
        "PROVIDER_URL",
        "PLASMA_VAULT_ADDRESS",
        "HL_MASTER_ADDRESS",
        "HL_NETWORK",
        key,
    ):
        assert name in str(caught.value)


@pytest.mark.parametrize(
    "seconds", [str(NAV_MIN_UPDATE_INTERVAL_S), str(NAV_MIN_UPDATE_INTERVAL_S - 1)]
)
def test_proposing_within_the_minimum_update_interval_is_refused(
    seconds: str,
) -> None:
    # At or under it, confirms wait and the proposals in between are
    # overwritten unconfirmed.
    with pytest.raises(ConfigError, match="NAV_PROPOSE_SECONDS"):
        load_nav_config(nav_env(NAV_PROPOSE_SECONDS=seconds), CUSTODIAN_KEY)


def test_proposing_just_past_the_minimum_update_interval_is_fine() -> None:
    seconds = NAV_MIN_UPDATE_INTERVAL_S + 1
    config = load_nav_config(nav_env(NAV_PROPOSE_SECONDS=str(seconds)), CUSTODIAN_KEY)
    assert config.propose_seconds == seconds


@pytest.mark.parametrize(
    "name, bad",
    [
        ("NAV_PROPOSE_SECONDS", "900.0"),
        ("NAV_CONFIRM_SECONDS", "0"),
        ("NAV_CONFIRM_SECONDS", "thirty"),
        ("NAV_TOLERANCE_USD", "-0.01"),
        ("NAV_TOLERANCE_USD", "NaN"),
        ("NAV_TOLERANCE_USD", "five cents"),
        # Under a USDC unit: would truncate to a tolerance of 0.
        ("NAV_TOLERANCE_USD", "0.0000009"),
        ("NAV_TOLERANCE_USD", "0.0500001"),
    ],
)
def test_a_bad_nav_value_raises_and_names_its_variable(name: str, bad: str) -> None:
    with pytest.raises(ConfigError, match=name):
        load_nav_config(nav_env(**{name: bad}), CUSTODIAN_KEY)


@pytest.mark.parametrize("tolerance", ["0", "0.000001"])
def test_a_zero_or_one_unit_tolerance_is_fine(tolerance: str) -> None:
    # 0 confirms exact matches only: strict, but a valid choice.
    config = load_nav_config(nav_env(NAV_TOLERANCE_USD=tolerance), CUSTODIAN_KEY)
    assert config.tolerance_usd == Decimal(tolerance)


def test_testnet_core_against_a_remote_node_is_refused() -> None:
    """The reverse of the bot's pairing: Core is only read here and the vault
    is written, so testnet equity would be attested onto a real vault."""
    with pytest.raises(ConfigError, match="remote PROVIDER_URL"):
        load_nav_config(nav_env(HL_NETWORK="testnet"), CUSTODIAN_KEY)


def test_the_refusal_names_the_host_and_not_a_keyed_url() -> None:
    # An RPC URL may carry an API key, and this message goes to the log.
    url = "https://rpc.example.com/v2/s3cr3t"
    with pytest.raises(ConfigError) as caught:
        load_nav_config(nav_env(HL_NETWORK="testnet", PROVIDER_URL=url), CUSTODIAN_KEY)
    assert "rpc.example.com" in str(caught.value)
    assert "s3cr3t" not in str(caught.value)


def test_testnet_core_against_a_local_node_is_fine_for_a_custodian() -> None:
    config = load_nav_config(
        nav_env(HL_NETWORK="testnet", PROVIDER_URL="http://127.0.0.1:8545"),
        CUSTODIAN_KEY,
    )
    assert not config.core_network.is_mainnet


def test_mainnet_core_against_a_local_node_is_fine_for_a_custodian() -> None:
    # Refused for the bot, which trades on Core; a custodian only reads it.
    config = load_nav_config(
        nav_env(HL_NETWORK="mainnet", PROVIDER_URL="http://127.0.0.1:8545"),
        CUSTODIAN_KEY,
    )
    assert config.core_network.is_mainnet


@pytest.mark.parametrize("key", NAV_SECRET_VARS)
def test_the_role_key_is_not_stored_on_the_nav_config(key: str) -> None:
    config = load_nav_config(nav_env(key, **{key: "0xsecret3"}), key)
    assert "0xsecret3" not in repr(config)


# --- LOG_FORMAT and LOG_LEVEL ----------------------------------------------


def test_unset_log_settings_pick_by_terminal_at_info() -> None:
    assert load_log_settings({}) == LogSettings(json_logs=None, level="info")


@pytest.mark.parametrize(
    ("log_format", "json_logs"), [("json", True), ("JSON", True), ("console", False)]
)
def test_log_format_is_read_case_blind(log_format: str, json_logs: bool) -> None:
    assert load_log_settings({"LOG_FORMAT": log_format}).json_logs is json_logs


@pytest.mark.parametrize(
    ("name", "value"), [("LOG_FORMAT", "jsno"), ("LOG_LEVEL", "verbose")]
)
def test_an_unknown_log_setting_is_refused(name: str, value: str) -> None:
    # A typo must not silently change what reaches the logs.
    with pytest.raises(ConfigError, match=name):
        load_log_settings({name: value})


def test_an_empty_log_setting_means_its_default() -> None:
    # As `.env.example` leaves the optional ones.
    settings = load_log_settings({"LOG_FORMAT": "", "LOG_LEVEL": ""})
    assert settings == LogSettings(json_logs=None, level="info")


def test_the_service_tags_are_read() -> None:
    settings = load_log_settings(
        {"SERVICE_NAME": "dn-alpha", "DEPLOY_ENV": "prod", "GIT_SHA": "30b341c"}
    )
    assert (settings.service, settings.env, settings.git_sha) == (
        "dn-alpha",
        "prod",
        "30b341c",
    )


def test_empty_service_tags_mean_their_defaults() -> None:
    settings = load_log_settings({"SERVICE_NAME": "", "DEPLOY_ENV": "", "GIT_SHA": ""})
    assert settings == load_log_settings({})
    assert (settings.env, settings.git_sha) == ("dev", None)


def test_log_level_is_lowercased() -> None:
    assert load_log_settings({"LOG_LEVEL": "DEBUG"}).level == "debug"
