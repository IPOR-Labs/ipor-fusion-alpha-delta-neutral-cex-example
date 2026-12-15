"""Shared constants for the test sandbox."""

from web3 import Web3

# anvil's well-known dev account #0 — the one canonical throwaway key for
# every sandbox path; pre-funded with gas token by anvil on forks.
TEST_PRIVATE_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
TEST_WALLET = Web3.to_checksum_address("0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266")

# Morpho Blue core: holds several million USDC + dozens of UBTC across its
# markets — the account the fork fixtures impersonate to fund themselves.
# A sandbox detail rather than a chain fact: only the fixtures name it, and
# impersonation has no meaning off a fork.
WHALE = Web3.to_checksum_address("0x68e37dE8d93d3496ae143F2E900490f6280C57cD")

# anvil's dev accounts #1 and #2, the NAV attestation custodians in the fork
# tests: real keys, so proposals and confirmations are signed as on mainnet.
PROPOSER_PRIVATE_KEY = (
    "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
)
PROPOSER = Web3.to_checksum_address("0x70997970C51812dc3A010C7d01b50e0d17dc79C8")
CONFIRMER_PRIVATE_KEY = (
    "0x5de4111afa1a4b94908f83103eb1f1706367c2e68ca870fc3fb9a804cdab365a"
)
CONFIRMER = Web3.to_checksum_address("0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC")
