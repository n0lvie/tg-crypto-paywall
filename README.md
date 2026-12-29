# tg-crypto-paywall

Minimal, self-custodial Telegram paid-channel/group bot built with Python 3, `aiogram 3`, `httpx`, and SQLite.

Accepts direct on-chain **Base USDC**, **TRON TRC20 USDT**, and **TON** directly to your own wallets — **no custodial payment processor, no platform fees, no KYC lockups**.

> **Why self-custodial first?** Custodial Telegram payment bots (like `@CryptoBot`) reserve the right to freeze incoming funds pending AML/KYC verification (`help.crypt.bot/faq`). Watching your own wallets via RPC/indexers eliminates third-party custody risk. An optional HMAC-verified `@CryptoBot` webhook adapter is still included for clients who explicitly request it.

## Architecture

```
Buyer (/buy) -> Order created with unique micro-amount tag (e.g. 29.0042 USDC) or TON memo
                     |
Watcher Loop (Base RPC eth_getLogs / TronGrid TRC20 / Toncenter)
                     |
Reconciler (replay-protected tx_hash ledger in SQLite WAL)
                     |
Telegram Bot API -> createChatInviteLink(member_limit=1) -> DM buyer
                     |
Expiry Sweeper -> banChatMember + unbanChatMember when expires_at passes
```

## Quickstart

```bash
python -m venv .venv && source .venv/bin/activate  # or .venv\Scripts\activate on Windows
pip install -r requirements.txt
cp .env.example .env  # fill BOT_TOKEN, PRIVATE_GROUP_ID, and your wallet addresses
python -m paywall.bot
```

## Docker

```bash
docker build -t tg-crypto-paywall .
docker run --rm --env-file .env -v "$(pwd)/data:/app/data" tg-crypto-paywall
```

## Run Tests

```bash
pytest -v
```

## Key Design Decisions

- **Deterministic micro-amount matching (Base USDC & TRC20 USDT):** Each pending order gets a unique 4-decimal sub-cent tag (`+0.0001` to `+0.0999`) so concurrent buyers paying the same wallet address match unambiguously without deploying HD sweeping contracts.
- **Replay protection:** `processed_txs(chain, tx_hash)` has a `PRIMARY KEY` constraint so re-polled blocks never double-issue invite links.
- **Clean dependency seam:** `TelegramGateway` decouples `aiogram` from `PaywallService`, allowing full offline unit tests for reconciliation, invite issuance, and expiry sweeps.
