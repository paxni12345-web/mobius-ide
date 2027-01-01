"""Concurrent budget/credits, single-settle, reaper, and Stripe webhooks (specs 14, 19, 22)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import stripe
from fastapi.testclient import TestClient

from mobius.api.app import create_app
from mobius.errors import InsufficientCredits
from mobius.store import billing as billing_store
from mobius.store import budget as budget_store
from mobius.store import tasks as tasks_store
from tests.conftest import create_user_with_session, make_settings


async def test_50_coroutines_2_roots_no_negative_credits_no_double_settle_no_deadlock(
    pg_pools: Any,
) -> None:
    """Spec 22: 50 coroutines across 2 root tasks of the same user."""
    admin_pool, api_pool, worker_pool = pg_pools
    user, _ = await create_user_with_session(
        api_pool, admin_pool, "u1", "u1@test.local", credits=250
    )
    r1 = await tasks_store.create(admin_pool, user.id, "root 1", token_budget=10000)
    r2 = await tasks_store.create(admin_pool, user.id, "root 2", token_budget=10000)

    async def _worker_attempt(idx: int) -> bool:
        root_id = r1.id if idx % 2 == 0 else r2.id
        try:
            res_id = await budget_store.reserve(
                worker_pool, user.id, root_id, tokens=100, credits=10
            )
        except InsufficientCredits:
            return False
        if res_id is None:
            return False
        # Call settle TWICE concurrently to guarantee atomic single-deduct!
        s1, s2 = await asyncio.gather(
            budget_store.settle(
                worker_pool, res_id, user.id, root_id, actual_tokens=80, actual_credits=10
            ),
            budget_store.settle(
                worker_pool, res_id, user.id, root_id, actual_tokens=80, actual_credits=10
            ),
        )
        assert (s1 and not s2) or (s2 and not s1)
        return True

    outcomes = await asyncio.gather(*[_worker_attempt(i) for i in range(50)])
    bal = await billing_store.get_balance(admin_pool, user.id)
    assert bal >= 0
    succeeded = sum(1 for o in outcomes if o)
    assert succeeded == 25
    assert bal == 0


async def test_expired_reservation_reaper_charges_tokens_not_user_credits(pg_pools: Any) -> None:
    admin_pool, api_pool, worker_pool = pg_pools
    user, _ = await create_user_with_session(
        api_pool, admin_pool, "u1", "u1@test.local", credits=500
    )
    root = await tasks_store.create(admin_pool, user.id, "root expire", token_budget=10000)

    res_id = await budget_store.reserve(worker_pool, user.id, root.id, tokens=300, credits=50)
    assert res_id is not None
    async with admin_pool.acquire() as conn:
        await conn.execute(
            "UPDATE reservations SET expires_at = now() - interval '1 minute' WHERE id = $1",
            res_id,
        )

    reaped = await budget_store.reap_expired_reservations(worker_pool)
    assert reaped == 1
    assert await billing_store.get_balance(admin_pool, user.id) == 500
    assert (await tasks_store.get(admin_pool, root.id)).tokens_used == 300
    async with admin_pool.acquire() as conn:
        alerts = await conn.fetchval(
            "SELECT count(*) FROM audit_log WHERE action = 'expired_reservation'"
        )
    assert int(alerts) >= 1


async def test_duplicate_stripe_webhook_credits_once_and_refund_shortfall_suspends(
    pg_pools: Any,
    tmp_path: Any,
) -> None:
    admin_pool, api_pool, _ = pg_pools
    settings = make_settings(tmp_path)
    user, _ = await create_user_with_session(api_pool, admin_pool, "u1", "u1@test.local", credits=0)
    wh_secret = settings.stripe_webhook_secret.get_secret_value()

    def _signed_header(payload: bytes) -> str:
        ts = int(time.time())
        signed_payload = f"{ts}.".encode() + payload
        sig = stripe.WebhookSignature._compute_signature(signed_payload.decode("utf-8"), wh_secret)
        return f"t={ts},v1={sig}"

    app = create_app(settings, run_migrations=False)
    with TestClient(app) as client:
        topup_evt = json.dumps(
            {
                "id": "evt_topup_1",
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "id": "cs_test_unique_1",
                        "payment_status": "paid",
                        "metadata": {"user_id": str(user.id), "pack": "price_starter"},
                    }
                },
            }
        ).encode("utf-8")
        hdr = {"stripe-signature": _signed_header(topup_evt), "content-type": "application/json"}
        r1 = client.post("/webhooks/stripe", content=topup_evt, headers=hdr)
        r2 = client.post("/webhooks/stripe", content=topup_evt, headers=hdr)
        assert r1.status_code == 200 and r1.json()["applied"] is True
        assert r2.status_code == 200 and r2.json()["applied"] is False
        assert await billing_store.get_balance(admin_pool, user.id) == 10000

        # Refund exceeding balance suspends user and clamps balance to 0.
        refund_evt = json.dumps(
            {
                "id": "evt_refund_big",
                "type": "charge.refunded",
                "data": {
                    "object": {
                        "id": "ch_1",
                        "metadata": {"user_id": str(user.id), "credits": "20000"},
                    }
                },
            }
        ).encode("utf-8")
        r3 = client.post(
            "/webhooks/stripe",
            content=refund_evt,
            headers={
                "stripe-signature": _signed_header(refund_evt),
                "content-type": "application/json",
            },
        )
        assert r3.status_code == 200 and r3.json()["applied"] is True
        assert await billing_store.get_balance(admin_pool, user.id) == 0
        async with admin_pool.acquire() as conn:
            disabled = await conn.fetchval("SELECT disabled FROM users WHERE id = $1", user.id)
        assert disabled is True
