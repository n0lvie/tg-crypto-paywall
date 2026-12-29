from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Settings:
    bot_token: str
    private_group_id: int
    db_path: str = "data/paywall.sqlite3"
    base_usdc_wallet: str = ""
    base_rpc_url: str = "https://mainnet.base.org"
    trc20_usdt_wallet: str = ""
    trongrid_api_key: str = ""
    ton_wallet: str = ""
    toncenter_api_key: str = ""
    plan_price_usd: Decimal = Decimal("29.00")
    plan_price_ton: Decimal = Decimal("5.00")
    plan_days: int = 30
    order_ttl_minutes: int = 45
    poll_interval_sec: int = 20
    optional_cryptobot_token: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            bot_token=os.environ["BOT_TOKEN"].strip(),
            private_group_id=int(os.environ["PRIVATE_GROUP_ID"]),
            db_path=os.getenv("DB_PATH", "data/paywall.sqlite3"),
            base_usdc_wallet=os.getenv("BASE_USDC_WALLET", "").strip(),
            base_rpc_url=os.getenv("BASE_RPC_URL", "https://mainnet.base.org").strip(),
            trc20_usdt_wallet=os.getenv("TRC20_USDT_WALLET", "").strip(),
            trongrid_api_key=os.getenv("TRONGRID_API_KEY", "").strip(),
            ton_wallet=os.getenv("TON_WALLET", "").strip(),
            toncenter_api_key=os.getenv("TONCENTER_API_KEY", "").strip(),
            plan_price_usd=Decimal(os.getenv("PLAN_PRICE_USD", "29.00")),
            plan_price_ton=Decimal(os.getenv("PLAN_PRICE_TON", "5.00")),
            plan_days=int(os.getenv("PLAN_DAYS", "30")),
            order_ttl_minutes=int(os.getenv("ORDER_TTL_MINUTES", "45")),
            poll_interval_sec=int(os.getenv("POLL_INTERVAL_SEC", "20")),
            optional_cryptobot_token=os.getenv("OPTIONAL_CRYPTOBOT_TOKEN", "").strip(),
        )
