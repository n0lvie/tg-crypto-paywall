from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import httpx
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .config import Settings
from .db import PaywallDB
from .service import PaywallService, format_units
from .watchers import BaseUSDCWatcher, IncomingTransfer, TonWatcher, TronTRC20Watcher

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("paywall")


class AiogramGateway:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot

    async def create_single_use_invite(self, chat_id: int, order_id: int) -> str:
        link = await self.bot.create_chat_invite_link(
            chat_id=chat_id,
            name=f"order-{order_id}",
            member_limit=1,
        )
        return link.invite_link

    async def send_message(self, user_id: int, text: str) -> None:
        await self.bot.send_message(chat_id=user_id, text=text)

    async def remove_member(self, chat_id: int, user_id: int) -> None:
        await self.bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
        await self.bot.unban_chat_member(chat_id=chat_id, user_id=user_id, only_if_banned=True)


def build_router(settings: Settings, db: PaywallDB) -> Router:
    router = Router()

    def rail_keyboard() -> InlineKeyboardMarkup:
        buttons = []
        if settings.base_usdc_wallet:
            buttons.append([InlineKeyboardButton(text="Pay with Base USDC", callback_data="buy:base_usdc")])
        if settings.trc20_usdt_wallet:
            buttons.append([InlineKeyboardButton(text="Pay with TRC20 USDT", callback_data="buy:trc20_usdt")])
        if settings.ton_wallet:
            buttons.append([InlineKeyboardButton(text="Pay with TON", callback_data="buy:ton")])
        return InlineKeyboardMarkup(inline_keyboard=buttons)

    @router.message(Command("start", "buy"))
    async def cmd_buy(msg: Message) -> None:
        await msg.answer(
            f"Private group access: ${settings.plan_price_usd} ({settings.plan_days} days).\n"
            "Select a self-custodial payment rail:",
            reply_markup=rail_keyboard(),
        )

    @router.message(Command("status"))
    async def cmd_status(msg: Message) -> None:
        if not msg.from_user:
            return
        m = db.get_membership(msg.from_user.id)
        if not m or not m.active:
            await msg.answer("No active membership. Use /buy to subscribe.")
            return
        exp = datetime.fromtimestamp(m.expires_at, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        await msg.answer(f"Active membership until {exp}.")

    @router.callback_query(F.data.startswith("buy:"))
    async def cb_create_order(cb: CallbackQuery) -> None:
        chain = cb.data.split(":", 1)[1]
        base_amt = settings.plan_price_ton if chain == "ton" else settings.plan_price_usd
        order = db.create_order(
            user_id=cb.from_user.id,
            chain=chain,
            base_amount=base_amt,
            ttl_seconds=settings.order_ttl_minutes * 60,
        )
        amt_str = format_units(order.expected_units)
        if chain == "base_usdc":
            text = (
                f"Order #{order.id} (valid {settings.order_ttl_minutes}m)\n"
                f"Network: Base (ERC-20 USDC)\n"
                f"Send EXACTLY: `{amt_str} USDC`\n"
                f"Address: `{settings.base_usdc_wallet}`"
            )
        elif chain == "trc20_usdt":
            text = (
                f"Order #{order.id} (valid {settings.order_ttl_minutes}m)\n"
                f"Network: TRON (TRC20 USDT)\n"
                f"Send EXACTLY: `{amt_str} USDT`\n"
                f"Address: `{settings.trc20_usdt_wallet}`"
            )
        else:
            text = (
                f"Order #{order.id} (valid {settings.order_ttl_minutes}m)\n"
                f"Network: TON\n"
                f"Amount: `{amt_str} TON`\n"
                f"Address: `{settings.ton_wallet}`\n"
                f"Required Comment/Memo: `{order.memo}`"
            )
        await cb.message.answer(text, parse_mode="Markdown")
        await cb.answer()

    return router


async def watcher_loop(settings: Settings, db: PaywallDB, service: PaywallService) -> None:
    base_watcher = (
        BaseUSDCWatcher(settings.base_rpc_url, settings.base_usdc_wallet)
        if settings.base_usdc_wallet
        else None
    )
    tron_watcher = (
        TronTRC20Watcher(settings.trc20_usdt_wallet, settings.trongrid_api_key)
        if settings.trc20_usdt_wallet
        else None
    )
    ton_watcher = TonWatcher(settings.ton_wallet, settings.toncenter_api_key) if settings.ton_wallet else None

    async with httpx.AsyncClient() as client:
        while True:
            try:
                transfers: list[IncomingTransfer] = []
                if base_watcher:
                    last_blk_raw = db.get_state("base_last_block")
                    from_blk = int(last_blk_raw) + 1 if last_blk_raw else None
                    base_txs, latest_blk = await base_watcher.fetch_recent(client, from_block=from_blk)
                    transfers.extend(base_txs)
                    db.set_state("base_last_block", str(latest_blk))
                if tron_watcher:
                    transfers.extend(await tron_watcher.fetch_recent(client))
                if ton_watcher:
                    transfers.extend(await ton_watcher.fetch_recent(client))

                if transfers:
                    granted = await service.reconcile_transfers(transfers)
                    if granted:
                        log.info("Granted %d membership(s)", len(granted))

                removed = await service.sweep_expired()
                if removed:
                    log.info("Revoked %d expired membership(s)", len(removed))
            except Exception:
                log.exception("Watcher iteration failed")

            await asyncio.sleep(settings.poll_interval_sec)


async def main() -> None:
    settings = Settings.from_env()
    db = PaywallDB(settings.db_path)
    bot = Bot(token=settings.bot_token)
    service = PaywallService(db=db, tg=AiogramGateway(bot), group_id=settings.private_group_id, plan_days=settings.plan_days)

    dp = Dispatcher()
    dp.include_router(build_router(settings, db))

    poll_task = asyncio.create_task(watcher_loop(settings, db, service))
    try:
        await dp.start_polling(bot)
    finally:
        poll_task.cancel()
        db.close()


if __name__ == "__main__":
    asyncio.run(main())
