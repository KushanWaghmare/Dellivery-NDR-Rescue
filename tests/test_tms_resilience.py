"""Tests for TMS client resilience: 5xx retries, 429 Retry-After, rate limiter, and idempotency."""
from __future__ import annotations

import asyncio
import time
import httpx
import pytest

from app.db import Database
from app.tms_client import AsyncRateLimiter, LiveTMSClient, MockTMSClient


def test_5xx_retry_reuses_identical_idempotency_key():
    asyncio.run(_run_5xx_retry())


async def _run_5xx_retry():
    db = Database(":memory:")
    seen_keys: list[str] = []
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        seen_keys.append(request.headers.get("Idempotency-Key", ""))
        if call_count < 3:
            return httpx.Response(503, json={"error": "transient"})
        return httpx.Response(200, json={"awb": "DLV1", "status": "REATTEMPT_SCHEDULED"})

    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    client = LiveTMSClient(
        base_url="https://mock.local",
        api_key="k",
        db=db,
        transport=httpx.MockTransport(handler),
        sleep_fn=fake_sleep,
        backoff_base=0.5,
    )
    res1 = await client.create_reattempt("NDR1", "DLV1", "2026-12-22", "morning", "confirmed")
    assert call_count == 3
    assert len(set(seen_keys)) == 1 and seen_keys[0] != ""
    assert sleeps == [0.5, 1.0]
    assert res1["_deduplicated"] is False

    # Calling again with identical params suppresses network call completely
    res2 = await client.create_reattempt("NDR1", "DLV1", "2026-12-22", "morning", "confirmed")
    assert call_count == 3
    assert res2["_deduplicated"] is True
    await client.aclose()
    db.close()


def test_429_honors_retry_after_header():
    asyncio.run(_run_429_retry())


async def _run_429_retry():
    db = Database(":memory:")
    calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "3"}, json={"error": "rate_limit"})
        return httpx.Response(200, json={"pincode": "110016", "valid": True, "serviceable": True})

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    client = LiveTMSClient(
        base_url="https://mock.local",
        api_key="k",
        db=db,
        transport=httpx.MockTransport(handler),
        sleep_fn=fake_sleep,
    )
    data = await client.check_pincode("110016")
    assert data["serviceable"] is True
    assert calls == 2
    assert sleeps == [3.0]
    await client.aclose()
    db.close()


def test_rate_limiter_enforces_window_cap():
    asyncio.run(_run_rate_limiter())


async def _run_rate_limiter():
    limiter = AsyncRateLimiter(max_per_minute=2, window_seconds=0.15)
    t0 = time.monotonic()
    await limiter.acquire()
    await limiter.acquire()
    await limiter.acquire()
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.14
    assert limiter.snapshot()["limit_per_min"] == 2


def test_mock_tms_pincode_and_idempotency():
    asyncio.run(_run_mock_tms())


async def _run_mock_tms():
    db = Database(":memory:")
    mock = MockTMSClient(db=db, load_seed=False)
    assert await mock.check_pincode("110016") == {"pincode": "110016", "valid": True, "serviceable": True}
    assert await mock.check_pincode("40002") == {"pincode": "40002", "valid": False, "serviceable": False}
    assert await mock.check_pincode("999999") == {"pincode": "999999", "valid": True, "serviceable": False}

    r1 = await mock.create_reattempt("NDR9", "DLV9", "2026-12-22", "afternoon", "ok")
    r2 = await mock.create_reattempt("NDR9", "DLV9", "2026-12-22", "afternoon", "ok")
    assert r1["_deduplicated"] is False
    assert r2["_deduplicated"] is True
    assert mock.write_counts["reattempt"] == 1
    db.close()
