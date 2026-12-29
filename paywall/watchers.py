from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from typing import Any, Optional

import httpx

BASE_USDC_CONTRACT = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
ERC20_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
TRON_USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"


@dataclass(frozen=True)
class IncomingTransfer:
    chain: str  # "base_usdc" | "trc20_usdt" | "ton"
    tx_hash: str
    amount_units: int  # 6-decimal atomic units (USDC/USDT micro-units; TON scaled to 1e6)
    memo: str = ""
    block_ref: int = 0


def pad_evm_address_topic(address: str) -> str:
    clean = address.lower().removeprefix("0x")
    if len(clean) != 40:
        raise ValueError(f"Invalid EVM address: {address}")
    return "0x" + ("0" * 24) + clean


def parse_base_usdc_logs(logs: list[dict[str, Any]], expected_to: str) -> list[IncomingTransfer]:
    expected_topic = pad_evm_address_topic(expected_to)
    transfers: list[IncomingTransfer] = []
    for log in logs:
        if log.get("removed"):
            continue
        topics = [t.lower() for t in log.get("topics", [])]
        if len(topics) < 3 or topics[0] != ERC20_TRANSFER_TOPIC or topics[2] != expected_topic:
            continue
        raw_data = log.get("data", "0x0")
        amount = int(raw_data, 16)
        tx_hash = str(log.get("transactionHash", "")).lower()
        log_idx = int(str(log.get("logIndex", "0x0")), 16)
        block_num = int(str(log.get("blockNumber", "0x0")), 16)
        if tx_hash and amount > 0:
            transfers.append(
                IncomingTransfer(
                    chain="base_usdc",
                    tx_hash=f"{tx_hash}:{log_idx}",
                    amount_units=amount,
                    block_ref=block_num,
                )
            )
    return transfers


def parse_trc20_usdt_response(payload: dict[str, Any], expected_to: str) -> list[IncomingTransfer]:
    transfers: list[IncomingTransfer] = []
    for item in payload.get("data", []):
        token_info = item.get("token_info") or {}
        if token_info.get("address") != TRON_USDT_CONTRACT:
            continue
        if item.get("to") != expected_to:
            continue
        if item.get("type") not in (None, "Transfer"):
            continue
        tx_hash = str(item.get("transaction_id", "")).lower()
        amount = int(str(item.get("value", "0")))
        if tx_hash and amount > 0:
            transfers.append(
                IncomingTransfer(
                    chain="trc20_usdt",
                    tx_hash=tx_hash,
                    amount_units=amount,
                    block_ref=int(item.get("block_timestamp", 0)),
                )
            )
    return transfers


def parse_toncenter_response(payload: dict[str, Any]) -> list[IncomingTransfer]:
    transfers: list[IncomingTransfer] = []
    for tx in payload.get("result", []):
        in_msg = tx.get("in_msg") or {}
        nanotons = int(str(in_msg.get("value", "0")))
        if nanotons <= 0:
            continue
        tx_id = tx.get("transaction_id") or {}
        tx_hash = str(tx_id.get("hash", ""))
        memo = str(in_msg.get("message", "") or "").strip()
        if tx_hash:
            # Convert nanotons (1e9) to 1e6 micro-TON units for uniform comparison
            transfers.append(
                IncomingTransfer(
                    chain="ton",
                    tx_hash=tx_hash,
                    amount_units=nanotons // 1_000,
                    memo=memo,
                    block_ref=int(tx.get("utime", 0)),
                )
            )
    return transfers


def verify_cryptobot_signature(api_token: str, raw_body: bytes, signature_header: str) -> bool:
    """Optional @CryptoBot Crypto Pay webhook verifier (HMAC-SHA256 with SHA256(token) secret).

    Note: @CryptoBot is custodial and reserves AML deposit locks / KYC refunds.
    Prefer the self-custodial Base USDC / TRC20 USDT / TON watchers above.
    """
    secret = hashlib.sha256(api_token.encode("utf-8")).digest()
    expected = hmac.new(secret, raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header.strip().lower())


class BaseUSDCWatcher:
    def __init__(self, rpc_url: str, wallet: str, lookback_blocks: int = 120) -> None:
        self.rpc_url = rpc_url
        self.wallet = wallet
        self.lookback_blocks = lookback_blocks

    async def fetch_recent(
        self, client: httpx.AsyncClient, from_block: Optional[int] = None
    ) -> tuple[list[IncomingTransfer], int]:
        tip_resp = await client.post(
            self.rpc_url,
            json={"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []},
            timeout=12.0,
        )
        tip_resp.raise_for_status()
        latest = int(tip_resp.json()["result"], 16)
        start = max(0, latest - self.lookback_blocks) if from_block is None else max(0, from_block)
        logs_resp = await client.post(
            self.rpc_url,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "eth_getLogs",
                "params": [
                    {
                        "fromBlock": hex(start),
                        "toBlock": hex(latest),
                        "address": BASE_USDC_CONTRACT,
                        "topics": [ERC20_TRANSFER_TOPIC, None, pad_evm_address_topic(self.wallet)],
                    }
                ],
            },
            timeout=15.0,
        )
        logs_resp.raise_for_status()
        logs = logs_resp.json().get("result", [])
        return parse_base_usdc_logs(logs, self.wallet), latest


class TronTRC20Watcher:
    def __init__(self, wallet: str, api_key: str = "") -> None:
        self.wallet = wallet
        self.api_key = api_key

    async def fetch_recent(self, client: httpx.AsyncClient) -> list[IncomingTransfer]:
        headers = {"TRON-PRO-API-KEY": self.api_key} if self.api_key else {}
        url = f"https://api.trongrid.io/v1/accounts/{self.wallet}/transactions/trc20"
        resp = await client.get(
            url,
            params={"only_confirmed": "true", "only_to": "true", "limit": "50"},
            headers=headers,
            timeout=15.0,
        )
        resp.raise_for_status()
        return parse_trc20_usdt_response(resp.json(), self.wallet)


class TonWatcher:
    def __init__(self, wallet: str, api_key: str = "") -> None:
        self.wallet = wallet
        self.api_key = api_key

    async def fetch_recent(self, client: httpx.AsyncClient) -> list[IncomingTransfer]:
        headers = {"X-API-Key": self.api_key} if self.api_key else {}
        resp = await client.get(
            "https://toncenter.com/api/v2/getTransactions",
            params={"address": self.wallet, "limit": "30"},
            headers=headers,
            timeout=15.0,
        )
        resp.raise_for_status()
        return parse_toncenter_response(resp.json())
