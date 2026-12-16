# AGENTS.md

Rules for anyone changing this repo, human or AI agent.

The repo holds the alpha bot for a **delta-neutral BTC basis strategy**: a
USDC-denominated IPOR Fusion Plasma Vault on HyperEVM, long spot wrapped BTC
hedged 1:1 by a short BTC perp on Hyper Core. Two custodian processes attest
the Core account's equity to the vault as its NAV.

## Status

Frozen prototype, not maintained: no fixes, no dependency updates (README,
"Status"). Its successor is
[ipor-fusion-alpha-delta-neutral-hl-example](https://github.com/IPOR-Labs/ipor-fusion-alpha-delta-neutral-hl-example).

- Do not add features, fix bugs or raise dependency versions here unless the
  maintainers ask for exactly that.
- New work on the strategy belongs in the successor.

## Commands

```bash
uv sync
uv run ruff format ./ ; uv run ruff check ./
uv run pyright
uv run pytest -m 'not fork' < /dev/null
```

- These are the checks CI runs (`.github/workflows/checks.yml`).
- The fork suite (`uv run pytest`) needs Docker and `FORK_PROVIDER_URL`
  (`docs/DEVELOPMENT.md`, "Test suites"). It runs only locally.
- Give pytest `< /dev/null`: a command that reads stdin with none attached
  waits forever.

## Safety

- Never read, print or commit `.env` or any key. Only `.env.example` is
  committed (README, "Secrets").
- Never run `main.py` or `vault_admin.py` against a real RPC endpoint or the
  Hyperliquid API unless the operator explicitly asks: both sign
  transactions that move funds.
- `tests/test_core_venue_mainnet.py` sends a real order to Hyperliquid. It
  is opt-in; do not enable it on your own.

## Where the rules are

Read these before a change; they are not repeated here.

- `README.md`, "Implementation policy": HyperEVM through the `ipor_fusion`
  SDK, Hyper Core through `hyperliquid-python-sdk`, neither reimplemented.
- `README.md`, "Terminology": venue, venue position; no unqualified
  "position".
- `docs/DEVELOPMENT.md`: module map, design rules, extension points,
  testing (including how the fork differs from mainnet).
- `docs/SETUP.md`: the strategy, the processes, configuration, operation,
  risks and limits.
- `docs/EXTENDING.md`: designs for what the code leaves out.

A change to code the guides or the README describe updates them in the same
commit.

## Public repo

Treat everything here as public: code, docs, commit messages, PR texts and
review threads. Nothing internal to the maintainers' organization goes into
any of them – ticket numbers, internal hostnames and infrastructure, internal
docs.

## Conventions

- Conventional Commits, terse messages.
- No AI-agent attribution in commit messages or PR texts
  (`Co-Authored-By` trailers, "Generated with ..." lines).
