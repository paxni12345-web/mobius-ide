"""Cross-worker token budget and credit reservation store (spec 14, 19, 22).

Strict lock ordering everywhere to prevent deadlocks:
  1. balances
  2. tasks (root row)
  3. reservations
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import asyncpg

from mobius.errors import InsufficientCredits, RateLimited

RESERVATION_TTL_MINUTES = 20


async def reserve(
    pool: asyncpg.Pool,
    user_id: UUID,
    root_id: UUID,
    tokens: int,
    credits: int,
    *,
    daily_credit_cap: int = 0,
) -> UUID | None:
    """Atomically reserve tokens (per root task) and credits (per user across all tasks)."""
    tokens = max(0, tokens)
    credits = max(0, credits)
    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=RESERVATION_TTL_MINUTES)

    async with pool.acquire() as conn, conn.transaction():
        # 1. Lock balances row first.
        bal_row = await conn.fetchrow(
            "SELECT credits FROM balances WHERE user_id = $1 FOR UPDATE",
            user_id,
        )
        balance = int(bal_row["credits"]) if bal_row is not None else 0

        # 2. Lock root task row second.
        root_row = await conn.fetchrow(
            "SELECT token_budget, tokens_used FROM tasks WHERE id = $1 FOR UPDATE",
            root_id,
        )
        if root_row is None:
            return None

        # 3. Inspect unsettled unexpired reservations.
        user_reserved_credits = int(
            await conn.fetchval(
                """
                SELECT COALESCE(sum(credits), 0)
                FROM reservations
                WHERE user_id = $1 AND settled_at IS NULL AND expires_at > $2
                """,
                user_id,
                now,
            )
            or 0
        )
        available_credits = balance - user_reserved_credits
        if credits > available_credits:
            raise InsufficientCredits(
                f"Insufficient credits: need {credits}, available {max(0, available_credits)}"
            )

        if daily_credit_cap > 0:
            day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            today_spent = int(
                await conn.fetchval(
                    """
                    SELECT COALESCE(sum(-delta), 0)
                    FROM ledger
                    WHERE user_id = $1 AND delta < 0 AND ts >= $2
                    """,
                    user_id,
                    day_start,
                )
                or 0
            )
            if today_spent + user_reserved_credits + credits > daily_credit_cap:
                raise RateLimited("Daily credit cap exceeded")

        token_budget = root_row["token_budget"]
        tokens_used = int(root_row["tokens_used"])
        root_reserved_tokens = int(
            await conn.fetchval(
                """
                SELECT COALESCE(sum(tokens), 0)
                FROM reservations
                WHERE root_id = $1 AND settled_at IS NULL AND expires_at > $2
                """,
                root_id,
                now,
            )
            or 0
        )
        if token_budget is not None and (
            tokens_used + root_reserved_tokens + tokens > int(token_budget)
        ):
            return None

        reservation_id = uuid4()
        await conn.execute(
            """
            INSERT INTO reservations (id, root_id, user_id, tokens, credits, expires_at, settled_at)
            VALUES ($1, $2, $3, $4, $5, $6, NULL)
            """,
            reservation_id,
            root_id,
            user_id,
            tokens,
            credits,
            expires_at,
        )
        return reservation_id


async def settle(
    pool: asyncpg.Pool,
    reservation_id: UUID,
    user_id: UUID,
    root_id: UUID,
    actual_tokens: int,
    actual_credits: int,
) -> bool:
    """Atomically settle a reservation once; never double-deducts or drives credits negative."""
    actual_tokens = max(0, actual_tokens)
    actual_credits = max(0, actual_credits)

    async with pool.acquire() as conn, conn.transaction():
        # 1. Lock balances row first.
        bal_row = await conn.fetchrow(
            "SELECT credits FROM balances WHERE user_id = $1 FOR UPDATE",
            user_id,
        )
        balance = int(bal_row["credits"]) if bal_row is not None else 0

        # 2. Lock root task row second.
        await conn.fetchrow(
            "SELECT id FROM tasks WHERE id = $1 FOR UPDATE",
            root_id,
        )

        # 3. Atomic single-settle guard on reservations.
        settled = await conn.fetchrow(
            """
            UPDATE reservations
            SET settled_at = now()
            WHERE id = $1 AND settled_at IS NULL
            RETURNING user_id, root_id, tokens, credits
            """,
            reservation_id,
        )
        if settled is None:
            return False

        await conn.execute(
            "UPDATE tasks SET tokens_used = tokens_used + $2 WHERE id = $1",
            root_id,
            actual_tokens,
        )

        deduct = min(balance, actual_credits)
        if bal_row is not None and deduct > 0:
            await conn.execute(
                "UPDATE balances SET credits = credits - $2 WHERE user_id = $1",
                user_id,
                deduct,
            )
            await conn.execute(
                """
                INSERT INTO ledger (user_id, delta, kind, ref)
                VALUES ($1, $2, 'llm_usage', $3)
                ON CONFLICT (ref) DO NOTHING
                """,
                user_id,
                -deduct,
                f"res:{reservation_id}",
            )

        if actual_credits > balance:
            overage = actual_credits - balance
            await conn.execute(
                """
                INSERT INTO audit_log (actor, action, target)
                VALUES ('system', 'credit_overage', $1)
                """,
                f"user={user_id} reservation={reservation_id} overage={overage}",
            )

        return True


async def reap_expired_reservations(pool: asyncpg.Pool) -> int:
    """Expire stale reservations: charge root tokens_used, not user credits, alert admin."""
    now = datetime.now(UTC)
    count = 0
    async with pool.acquire() as conn:
        candidates = await conn.fetch(
            """
            SELECT id, user_id, root_id
            FROM reservations
            WHERE settled_at IS NULL AND expires_at <= $1
            ORDER BY user_id, root_id, id
            LIMIT 200
            """,
            now,
        )
        for row in candidates:
            res_id: UUID = row["id"]
            user_id: UUID = row["user_id"]
            root_id: UUID = row["root_id"]
            async with conn.transaction():
                # Keep lock order consistent: balances -> tasks -> reservations.
                await conn.fetchrow(
                    "SELECT user_id FROM balances WHERE user_id = $1 FOR UPDATE",
                    user_id,
                )
                await conn.fetchrow(
                    "SELECT id FROM tasks WHERE id = $1 FOR UPDATE",
                    root_id,
                )
                expired = await conn.fetchrow(
                    """
                    UPDATE reservations
                    SET settled_at = now()
                    WHERE id = $1 AND settled_at IS NULL AND expires_at <= $2
                    RETURNING tokens
                    """,
                    res_id,
                    now,
                )
                if expired is None:
                    continue
                tokens = int(expired["tokens"])
                await conn.execute(
                    "UPDATE tasks SET tokens_used = tokens_used + $2 WHERE id = $1",
                    root_id,
                    tokens,
                )
                await conn.execute(
                    """
                    INSERT INTO audit_log (actor, action, target)
                    VALUES ('system', 'expired_reservation', $1)
                    """,
                    f"user={user_id} root={root_id} reservation={res_id} tokens={tokens}",
                )
                count += 1
    return count
