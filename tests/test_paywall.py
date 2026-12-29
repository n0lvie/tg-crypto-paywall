from __future__ import annotations

import asyncio
import hashlib
import hmac
from decimal import Decimal

import pytest

from paywall.db import PaywallDB
from paywall.service import PaywallService, format_units
from paywall.watchers import (
    ERC20_TRANSFER_TOPIC,
    TRON_USDT_CONTRACT,
    IncomingTransfer,
    pad_evm_address_topic,
    parse_base_usdc_logs,
    parse_toncenter_response,
    parse_trc20_usdt_response,
    verify_cryptobot_signature,
)


class FakeTelegramGateway:
    def __init__(self) -> None:
        self.invites: list[tuple[int, int]] = []
        self.messages: list[tuple[int, str]] = []
        self.removed: list[tuple[int, int]] = []

    async def create_single_use_invite(self, chat_id: int, order_id: int) -> str:
        self.invites.append((chat_id, order_id))
        return f"https://t.me/+singleuse_{order_id}"

    async def send_message(self, user_id: int, text: str) -> None:
        self.messages.append((user_id, text))

    async def remove_member(self, chat_id: int, user_id: int) -> None:
        self.removed.append((chat_id, user_id))


def test_unique_micro_amount_allocation(tmp_path):
    db = PaywallDB(str(tmp_path / "paywall.sqlite3"))
    o1 = db.create_order(user_id=101, chain="base_usdc", base_amount=Decimal("29.00"), now=1_000)
    o2 = db.create_order(user_id=102, chain="base_usdc", base_amount=Decimal("29.00"), now=1_005)
    assert o1.expected_units == 29_000_100
    assert o2.expected_units == 29_000_200
    assert format_units(o1.expected_units) == "29.0001"
    db.close()


def test_parse_base_usdc_logs():
    wallet = "0xa61c736741FA5A27f40e8F217a1B3a5C17DdA458"
    other = "0x1111111111111111111111111111111111111111"
    logs = [
        {
            "removed": False,
            "topics": [ERC20_TRANSFER_TOPIC, pad_evm_address_topic(other), pad_evm_address_topic(wallet)],
            "data": hex(29_000_100),
            "transactionHash": "0xabc123",
            "logIndex": "0x2",
            "blockNumber": "0x100",
        },
        {
            "removed": False,
            "topics": [ERC20_TRANSFER_TOPIC, pad_evm_address_topic(wallet), pad_evm_address_topic(other)],
            "data": hex(50_000_000),
            "transactionHash": "0xdef456",
            "logIndex": "0x3",
            "blockNumber": "0x101",
        },
    ]
    txs = parse_base_usdc_logs(logs, wallet)
    assert len(txs) == 1
    assert txs[0].amount_units == 29_000_100
    assert txs[0].tx_hash == "0xabc123:2"
    assert txs[0].block_ref == 256


def test_parse_trc20_usdt_and_ton():
    wallet = "TYExxz9ZWw9FGbq4qQiTTvwYdn9XzMV7xq"
    tron_payload = {
        "data": [
            {
                "transaction_id": "tx_valid",
                "to": wallet,
                "value": "29000100",
                "type": "Transfer",
                "block_timestamp": 1700000000000,
                "token_info": {"address": TRON_USDT_CONTRACT},
            },
            {
                "transaction_id": "tx_fake_token",
                "to": wallet,
                "value": "29000100",
                "type": "Transfer",
                "token_info": {"address": "TFakeTokenContract"},
            },
        ]
    }
    trc_txs = parse_trc20_usdt_response(tron_payload, wallet)
    assert len(trc_txs) == 1
    assert trc_txs[0].tx_hash == "tx_valid"
    assert trc_txs[0].amount_units == 29_000_100

    ton_payload = {
        "result": [
            {
                "utime": 1700000000,
                "transaction_id": {"hash": "ton_hash_1"},
                "in_msg": {"value": "5000000000", "message": "PW-777-1000"},
            }
        ]
    }
    ton_txs = parse_toncenter_response(ton_payload)
    assert len(ton_txs) == 1
    assert ton_txs[0].amount_units == 5_000_000
    assert ton_txs[0].memo == "PW-777-1000"


def test_reconcile_replay_protection_and_expiry_sweep(tmp_path):
    db = PaywallDB(str(tmp_path / "paywall.sqlite3"))
    tg = FakeTelegramGateway()
    svc = PaywallService(db=db, tg=tg, group_id=-100999, plan_days=30)

    order = db.create_order(user_id=505, chain="base_usdc", base_amount=Decimal("29.00"), now=10_000)
    transfer = IncomingTransfer(chain="base_usdc", tx_hash="0xpaid1:0", amount_units=order.expected_units)

    granted_1 = asyncio.run(svc.reconcile_transfers([transfer], now=10_050))
    assert len(granted_1) == 1
    assert tg.invites == [(-100999, order.id)]

    # Replay same tx_hash against a new pending order with same amount must NOT trigger second invite
    db.create_order(user_id=506, chain="base_usdc", base_amount=Decimal("29.00"), now=10_060)
    granted_2 = asyncio.run(svc.reconcile_transfers([transfer], now=10_070))
    assert granted_2 == []
    assert len(tg.invites) == 1

    # Sweep before expiry -> no kicks
    assert asyncio.run(svc.sweep_expired(now=10_050 + 10 * 86_400)) == []

    # Sweep after 30 days -> member removed and deactivated
    removed = asyncio.run(svc.sweep_expired(now=10_050 + 31 * 86_400))
    assert removed == [505]
    assert tg.removed == [(-100999, 505)]
    assert db.get_membership(505).active is False
    db.close()


def test_ton_memo_matching(tmp_path):
    db = PaywallDB(str(tmp_path / "paywall.sqlite3"))
    tg = FakeTelegramGateway()
    svc = PaywallService(db=db, tg=tg, group_id=-100888, plan_days=7)

    order = db.create_order(user_id=808, chain="ton", base_amount=Decimal("5.00"), now=2_000)
    wrong_memo = IncomingTransfer(chain="ton", tx_hash="t1", amount_units=5_000_000, memo="WRONG")
    underpaid = IncomingTransfer(chain="ton", tx_hash="t2", amount_units=4_900_000, memo=order.memo)
    valid = IncomingTransfer(chain="ton", tx_hash="t3", amount_units=5_000_000, memo=order.memo)

    granted = asyncio.run(svc.reconcile_transfers([wrong_memo, underpaid, valid], now=2_010))
    assert len(granted) == 1
    assert granted[0].user_id == 808
    db.close()


def test_cryptobot_hmac_verification():
    token = "12345:AAtesttoken"
    body = b'{"update_type":"invoice_paid","payload":{"invoice_id":42}}'
    secret = hashlib.sha256(token.encode("utf-8")).digest()
    sig = hmac.new(secret, body, hashlib.sha256).hexdigest()

    assert verify_cryptobot_signature(token, body, sig) is True
    assert verify_cryptobot_signature(token, body + b" ", sig) is False
    assert verify_cryptobot_signature(token, body, "00" * 32) is False
