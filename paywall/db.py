from __future__ import annotations

import os
import sqlite3
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

MICRO_SCALE = 1_000_000  # 6-decimal atomic units for USDC/USDT/TON-scaled comparison


@dataclass(frozen=True)
class Order:
    id: int
    user_id: int
    chain: str  # "base_usdc" | "trc20_usdt" | "ton"
    expected_units: int
    memo: str
    status: str  # "pending" | "paid" | "expired"
    created_at: int
    expires_at: int
    tx_hash: Optional[str] = None
    invite_link: Optional[str] = None


@dataclass(frozen=True)
class Membership:
    user_id: int
    order_id: int
    invite_link: str
    expires_at: int
    active: bool


class PaywallDB:
    def __init__(self, db_path: str) -> None:
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                chain TEXT NOT NULL,
                expected_units INTEGER NOT NULL,
                memo TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                tx_hash TEXT,
                invite_link TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_orders_pending
                ON orders(chain, status, expires_at);

            CREATE TABLE IF NOT EXISTS processed_txs (
                chain TEXT NOT NULL,
                tx_hash TEXT NOT NULL,
                order_id INTEGER NOT NULL,
                processed_at INTEGER NOT NULL,
                PRIMARY KEY (chain, tx_hash),
                FOREIGN KEY (order_id) REFERENCES orders(id)
            );

            CREATE TABLE IF NOT EXISTS memberships (
                user_id INTEGER PRIMARY KEY,
                order_id INTEGER NOT NULL,
                invite_link TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY (order_id) REFERENCES orders(id)
            );

            CREATE TABLE IF NOT EXISTS kv_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def get_state(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO kv_state(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    def expire_stale_orders(self, now: Optional[int] = None) -> int:
        ts = now if now is not None else int(time.time())
        cur = self.conn.execute(
            "UPDATE orders SET status = 'expired' WHERE status = 'pending' AND expires_at < ?",
            (ts,),
        )
        self.conn.commit()
        return cur.rowcount

    def create_order(
        self,
        user_id: int,
        chain: str,
        base_amount: Decimal,
        ttl_seconds: int = 2700,
        now: Optional[int] = None,
    ) -> Order:
        ts = now if now is not None else int(time.time())
        self.expire_stale_orders(ts)

        base_units = int((base_amount * Decimal(MICRO_SCALE)).to_integral_value())
        if chain in ("base_usdc", "trc20_usdt"):
            # Allocate a unique sub-cent tag (+0.0001..+0.0999 USDC/USDT = +100..+99900 micro units)
            used = {
                row["expected_units"]
                for row in self.conn.execute(
                    "SELECT expected_units FROM orders WHERE chain = ? AND status = 'pending'",
                    (chain,),
                )
            }
            expected_units = None
            for offset in range(100, 100_000, 100):
                candidate = base_units + offset
                if candidate not in used:
                    expected_units = candidate
                    break
            if expected_units is None:
                raise RuntimeError(f"No free invoice tag slots available for {chain}")
            memo = f"PW-{user_id}-{ts % 100000}"
        else:
            # TON matches via exact order memo comment + minimum amount
            expected_units = base_units
            memo = f"PW-{user_id}-{ts}"

        expires_at = ts + ttl_seconds
        cur = self.conn.execute(
            """
            INSERT INTO orders(user_id, chain, expected_units, memo, status, created_at, expires_at)
            VALUES (?, ?, ?, ?, 'pending', ?, ?)
            """,
            (user_id, chain, expected_units, memo, ts, expires_at),
        )
        self.conn.commit()
        return Order(
            id=int(cur.lastrowid),
            user_id=user_id,
            chain=chain,
            expected_units=expected_units,
            memo=memo,
            status="pending",
            created_at=ts,
            expires_at=expires_at,
        )

    def get_pending_orders(self, chain: str, now: Optional[int] = None) -> list[Order]:
        ts = now if now is not None else int(time.time())
        rows = self.conn.execute(
            """
            SELECT * FROM orders
            WHERE chain = ? AND status = 'pending' AND expires_at >= ?
            ORDER BY id ASC
            """,
            (chain, ts),
        ).fetchall()
        return [Order(**dict(r)) for r in rows]

    def is_tx_processed(self, chain: str, tx_hash: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM processed_txs WHERE chain = ? AND tx_hash = ?",
            (chain, tx_hash.lower()),
        ).fetchone()
        return row is not None

    def mark_order_paid(
        self,
        order_id: int,
        chain: str,
        tx_hash: str,
        invite_link: str,
        plan_days: int,
        now: Optional[int] = None,
    ) -> Membership:
        ts = now if now is not None else int(time.time())
        row = self.conn.execute("SELECT user_id, status FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None or row["status"] != "pending":
            raise ValueError(f"Order {order_id} is not pending")

        user_id = int(row["user_id"])
        existing = self.conn.execute(
            "SELECT expires_at FROM memberships WHERE user_id = ? AND active = 1",
            (user_id,),
        ).fetchone()
        base_expiry = max(ts, int(existing["expires_at"])) if existing else ts
        new_expiry = base_expiry + plan_days * 86_400

        with self.conn:
            self.conn.execute(
                "INSERT INTO processed_txs(chain, tx_hash, order_id, processed_at) VALUES (?, ?, ?, ?)",
                (chain, tx_hash.lower(), order_id, ts),
            )
            self.conn.execute(
                "UPDATE orders SET status = 'paid', tx_hash = ?, invite_link = ? WHERE id = ?",
                (tx_hash.lower(), invite_link, order_id),
            )
            self.conn.execute(
                """
                INSERT INTO memberships(user_id, order_id, invite_link, expires_at, active)
                VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(user_id) DO UPDATE SET
                    order_id = excluded.order_id,
                    invite_link = excluded.invite_link,
                    expires_at = excluded.expires_at,
                    active = 1
                """,
                (user_id, order_id, invite_link, new_expiry),
            )

        return Membership(
            user_id=user_id,
            order_id=order_id,
            invite_link=invite_link,
            expires_at=new_expiry,
            active=True,
        )

    def get_membership(self, user_id: int) -> Optional[Membership]:
        row = self.conn.execute("SELECT * FROM memberships WHERE user_id = ?", (user_id,)).fetchone()
        if not row:
            return None
        return Membership(
            user_id=int(row["user_id"]),
            order_id=int(row["order_id"]),
            invite_link=row["invite_link"],
            expires_at=int(row["expires_at"]),
            active=bool(row["active"]),
        )

    def get_expired_memberships(self, now: Optional[int] = None) -> list[Membership]:
        ts = now if now is not None else int(time.time())
        rows = self.conn.execute(
            "SELECT * FROM memberships WHERE active = 1 AND expires_at <= ?",
            (ts,),
        ).fetchall()
        return [
            Membership(
                user_id=int(r["user_id"]),
                order_id=int(r["order_id"]),
                invite_link=r["invite_link"],
                expires_at=int(r["expires_at"]),
                active=True,
            )
            for r in rows
        ]

    def mark_membership_revoked(self, user_id: int) -> None:
        self.conn.execute("UPDATE memberships SET active = 0 WHERE user_id = ?", (user_id,))
        self.conn.commit()
