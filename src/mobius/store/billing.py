"""Billing, credit balances, ledger accounting, and Stripe idempotency."""

from __future__ import annotations

import math
from uuid import UUID

import asyncpg

from mobius.store.db import PoolOrConn, acquire_conn
from mobius.types import LedgerEntry


async def get_balance(pool: PoolOrConn, user_id: UUID) -> int:
    """Return user's current credit balance."""
    async with acquire_conn(pool) as conn:
        val = await conn.fetchval(
            "SELECT credits FROM balances WHERE user_id = $1",
            user_id,
        )
    return int(val or 0)


async def list_ledger(pool: PoolOrConn, user_id: UUID, limit: int = 100) -> list[LedgerEntry]:
    """List recent ledger entries for user_id."""
    async with acquire_conn(pool) as conn:
        rows = await conn.fetch(
            """
            SELECT id, user_id, delta, kind, ref, ts
            FROM ledger
            WHERE user_id = $1
            ORDER BY ts DESC, id DESC
            LIMIT $2
            """,
            user_id,
            limit,
        )
    return [
        LedgerEntry(
            id=int(r["id"]),
            user_id=r["user_id"],
            delta=int(r["delta"]),
            kind=str(r["kind"]),
            ref=str(r["ref"]),
            ts=r["ts"],
        )
        for r in rows
    ]


def calculate_credits(
    model: str,
    input_tokens: int,
    output_tokens: int,
    model_prices: dict[str, dict[str, int]],
) -> int:
    """Compute integer credit cost from configured per-1k-token prices."""
    if not model_prices:
        return 0
    price = model_prices.get(model) or model_prices.get("default")
    if price is None:
        return 0
    in_rate = max(0, int(price.get("input_per_1k", 0)))
    out_rate = max(0, int(price.get("output_per_1k", 0)))
    total = (max(0, input_tokens) * in_rate + max(0, output_tokens) * out_rate) / 1000.0
    if total <= 0:
        return 0
    return int(math.ceil(total))


async def apply_stripe_credit(
    pool: PoolOrConn,
    user_id: UUID,
    credits: int,
    session_id: str,
) -> bool:
    """Idempotently credit a user after verified Stripe checkout payment."""
    if credits <= 0:
        return False
    async with acquire_conn(pool) as conn:
        applied = await conn.fetchval(
            "SELECT webhook_apply_credit($1, $2, 'stripe_topup', $3)",
            user_id,
            credits,
            session_id,
        )
    return bool(applied)


async def apply_stripe_refund_or_dispute(
    pool: PoolOrConn,
    user_id: UUID,
    credits: int,
    event_id: str,
) -> bool:
    """Debit refunded/disputed credits; shortfall clamps to 0 and suspends user."""
    if credits <= 0:
        return False
    async with acquire_conn(pool) as conn:
        applied = await conn.fetchval(
            "SELECT webhook_apply_credit($1, $2, 'stripe_refund', $3)",
            user_id,
            -credits,
            event_id,
        )
        if applied:
            # Cancel non-terminal tasks if refund shortfall disabled the user.
            disabled = await conn.fetchval("SELECT disabled FROM users WHERE id = $1", user_id)
            if disabled:
                await conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'CANCELLED', lease_owner = NULL, lease_until = NULL
                    WHERE user_id = $1
                      AND status NOT IN ('DONE', 'FAILED', 'CANCELLED')
                    """,
                    user_id,
                )
    return bool(applied)


async def record_usage_charge(
    pool: asyncpg.Pool,
    user_id: UUID,
    credits: int,
    kind: str,
    ref: str,
) -> int:
    """Charge web_search or sandbox_time credits to ledger, clamped so balance stays >= 0."""
    if credits <= 0:
        return 0
    async with pool.acquire() as conn, conn.transaction():
        bal_row = await conn.fetchrow(
            "SELECT credits FROM balances WHERE user_id = $1 FOR UPDATE",
            user_id,
        )
        if bal_row is None:
            return 0
        balance = int(bal_row["credits"])
        deduct = min(balance, credits)
        inserted = await conn.fetchval(
            """
            INSERT INTO ledger (user_id, delta, kind, ref)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (ref) DO NOTHING
            RETURNING id
            """,
            user_id,
            -deduct,
            kind,
            ref,
        )
        if inserted is None:
            return 0
        if deduct > 0:
            await conn.execute(
                "UPDATE balances SET credits = credits - $2 WHERE user_id = $1",
                user_id,
                deduct,
            )
        return deduct
