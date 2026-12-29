from __future__ import annotations

from decimal import Decimal
from typing import Optional, Protocol

from .db import MICRO_SCALE, Membership, Order, PaywallDB
from .watchers import IncomingTransfer


class TelegramGateway(Protocol):
    async def create_single_use_invite(self, chat_id: int, order_id: int) -> str: ...
    async def send_message(self, user_id: int, text: str) -> None: ...
    async def remove_member(self, chat_id: int, user_id: int) -> None: ...


def format_units(units: int) -> str:
    val = Decimal(units) / Decimal(MICRO_SCALE)
    return f"{val:.4f}".rstrip("0").rstrip(".")


class PaywallService:
    def __init__(
        self,
        db: PaywallDB,
        tg: TelegramGateway,
        group_id: int,
        plan_days: int = 30,
    ) -> None:
        self.db = db
        self.tg = tg
        self.group_id = group_id
        self.plan_days = plan_days

    def match_order(self, transfer: IncomingTransfer, pending: list[Order]) -> Optional[Order]:
        if transfer.chain in ("base_usdc", "trc20_usdt"):
            for order in pending:
                if transfer.amount_units == order.expected_units:
                    return order
        elif transfer.chain == "ton":
            for order in pending:
                if transfer.memo == order.memo and transfer.amount_units >= order.expected_units:
                    return order
        return None

    async def reconcile_transfers(
        self, transfers: list[IncomingTransfer], now: Optional[int] = None
    ) -> list[Membership]:
        granted: list[Membership] = []
        by_chain: dict[str, list[IncomingTransfer]] = {}
        for t in transfers:
            by_chain.setdefault(t.chain, []).append(t)

        for chain, items in by_chain.items():
            pending = self.db.get_pending_orders(chain, now=now)
            if not pending:
                continue
            for transfer in items:
                if self.db.is_tx_processed(chain, transfer.tx_hash):
                    continue
                order = self.match_order(transfer, pending)
                if order is None:
                    continue
                invite_link = await self.tg.create_single_use_invite(self.group_id, order.id)
                membership = self.db.mark_order_paid(
                    order_id=order.id,
                    chain=chain,
                    tx_hash=transfer.tx_hash,
                    invite_link=invite_link,
                    plan_days=self.plan_days,
                    now=now,
                )
                pending = [o for o in pending if o.id != order.id]
                await self.tg.send_message(
                    order.user_id,
                    (
                        f"Payment confirmed on {chain} (order #{order.id}).\n"
                        f"Your single-use invite link ({self.plan_days} days):\n{invite_link}"
                    ),
                )
                granted.append(membership)
        return granted

    async def sweep_expired(self, now: Optional[int] = None) -> list[int]:
        removed: list[int] = []
        for member in self.db.get_expired_memberships(now=now):
            await self.tg.remove_member(self.group_id, member.user_id)
            self.db.mark_membership_revoked(member.user_id)
            await self.tg.send_message(
                member.user_id,
                "Your subscription has expired. Use /buy anytime to renew access.",
            )
            removed.append(member.user_id)
        return removed
