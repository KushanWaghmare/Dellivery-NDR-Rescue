"""Resilient, rate-limited, idempotent TMS clients (Live CloudFront sandbox + offline Mock)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from abc import ABC, abstractmethod
from collections import deque
from pathlib import Path
from typing import Any, Callable

import httpx

from app.db import Database, utc_now_iso

PILOT_SERVICEABLE_PREFIXES = {
    "110": "Delhi",
    "226": "Lucknow",
    "302": "Jaipur",
    "400": "Mumbai",
    "411": "Pune",
    "500": "Hyderabad",
    "560": "Bengaluru",
    "600": "Chennai",
    "641": "Coimbatore",
    "800": "Patna",
}


class TMSError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None, payload: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


def compute_idempotency_key(ndr_id: str, awb: str, operation: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(f"{ndr_id}:{awb}:{operation}:{canonical}".encode("utf-8")).hexdigest()
    return digest[:32]


class AsyncRateLimiter:
    """Sliding-window async token bucket enforcing <= max_per_minute requests."""

    def __init__(self, max_per_minute: int = 25, window_seconds: float = 60.0) -> None:
        self.max_per_minute = max(1, max_per_minute)
        self.window_seconds = window_seconds
        self._timestamps: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                while self._timestamps and now - self._timestamps[0] >= self.window_seconds:
                    self._timestamps.popleft()
                if len(self._timestamps) < self.max_per_minute:
                    self._timestamps.append(now)
                    return
                wait_for = self.window_seconds - (now - self._timestamps[0]) + 0.02
            await asyncio.sleep(max(0.01, wait_for))

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        active = [t for t in self._timestamps if now - t < self.window_seconds]
        return {
            "limit_per_min": self.max_per_minute,
            "used_last_min": len(active),
            "remaining_this_min": max(0, self.max_per_minute - len(active)),
        }


class BaseTMSClient(ABC):
    mode: str = "base"

    @abstractmethod
    async def list_ndrs(self, status: str = "open", page: int = 1, per_page: int = 50, awb: str | None = None) -> dict[str, Any]: ...

    @abstractmethod
    async def get_shipment(self, awb: str) -> dict[str, Any]: ...

    @abstractmethod
    async def check_pincode(self, pincode: str) -> dict[str, Any]: ...

    @abstractmethod
    async def create_reattempt(self, ndr_id: str, awb: str, date: str, slot: str, note: str = "") -> dict[str, Any]: ...

    @abstractmethod
    async def update_address(self, ndr_id: str, awb: str, line1: str, landmark: str, city: str, pincode: str) -> dict[str, Any]: ...

    @abstractmethod
    async def switch_to_prepaid(self, ndr_id: str, awb: str) -> dict[str, Any]: ...

    @abstractmethod
    async def mark_rto(self, ndr_id: str, awb: str, reason: str) -> dict[str, Any]: ...

    @abstractmethod
    async def opt_out(self, ndr_id: str, awb: str) -> dict[str, Any]: ...

    @abstractmethod
    async def register_webhook(self, url: str) -> dict[str, Any]: ...

    @abstractmethod
    async def spawn_sandbox_ndr(self, reason_code: str, language: str, customer_name: str) -> dict[str, Any]: ...

    def rate_limit_snapshot(self) -> dict[str, Any]:
        return {"limit_per_min": 25, "used_last_min": 0, "remaining_this_min": 25}


class LiveTMSClient(BaseTMSClient):
    """HTTP TMS client with 25 req/min limiter, 429 Retry-After, 5xx backoff, and SQLite write dedupe."""

    mode = "live"

    def __init__(
        self,
        base_url: str,
        api_key: str,
        db: Database,
        rate_limit_per_min: int = 25,
        max_retries: int = 4,
        backoff_base: float = 0.5,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep_fn: Callable[[float], Any] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.db = db
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.rate_limiter = AsyncRateLimiter(max_per_minute=rate_limit_per_min)
        self._sleep = sleep_fn or asyncio.sleep
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=15.0,
            headers={"Authorization": f"Bearer {api_key}"},
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def rate_limit_snapshot(self) -> dict[str, Any]:
        return self.rate_limiter.snapshot()

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[int, dict[str, Any], int]:
        headers: dict[str, str] = {}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        last_err: Exception | None = None
        for attempt in range(1, self.max_retries + 2):
            await self.rate_limiter.acquire()
            try:
                resp = await self._client.request(method, path, params=params, json=json_body, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = exc
                if attempt > self.max_retries:
                    raise TMSError(f"TMS network error after {attempt} attempts: {exc}") from exc
                await self._sleep(self.backoff_base * (2 ** (attempt - 1)))
                continue

            if resp.status_code == 429:
                if attempt > self.max_retries:
                    raise TMSError("TMS rate limit exceeded (429)", status_code=429)
                retry_after_raw = resp.headers.get("Retry-After", "2")
                try:
                    retry_after = float(retry_after_raw)
                except ValueError:
                    retry_after = 2.0
                await self._sleep(max(0.01, retry_after))
                continue

            if 500 <= resp.status_code < 600:
                if attempt > self.max_retries:
                    raise TMSError(f"TMS server error {resp.status_code}", status_code=resp.status_code, payload=resp.text)
                await self._sleep(self.backoff_base * (2 ** (attempt - 1)))
                continue

            try:
                data = resp.json()
            except ValueError:
                data = {"raw": resp.text}

            if resp.status_code >= 400:
                raise TMSError(f"TMS request failed ({resp.status_code}): {data}", status_code=resp.status_code, payload=data)

            return resp.status_code, data, attempt

        raise TMSError(f"TMS request exhausted retries: {last_err}")

    async def _idempotent_write(
        self,
        ndr_id: str,
        awb: str,
        operation: str,
        path: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        idem_key = compute_idempotency_key(ndr_id, awb, operation, payload)
        existing = self.db.get_tms_write(idem_key)
        if existing and existing["status"] == "succeeded" and existing["response"] is not None:
            return {**existing["response"], "_deduplicated": True, "_idempotency_key": idem_key}

        self.db.record_tms_write(
            idempotency_key=idem_key,
            awb=awb,
            ndr_id=ndr_id,
            operation=operation,
            request_payload=payload,
            status="pending",
            attempts=0,
        )
        try:
            status_code, data, attempts = await self._request(
                "POST", path, json_body=payload, idempotency_key=idem_key
            )
            self.db.record_tms_write(
                idempotency_key=idem_key,
                awb=awb,
                ndr_id=ndr_id,
                operation=operation,
                request_payload=payload,
                status="succeeded",
                attempts=attempts,
                http_status=status_code,
                response_payload=data,
            )
            return {**data, "_deduplicated": False, "_idempotency_key": idem_key}
        except TMSError as exc:
            self.db.record_tms_write(
                idempotency_key=idem_key,
                awb=awb,
                ndr_id=ndr_id,
                operation=operation,
                request_payload=payload,
                status="failed",
                attempts=self.max_retries + 1,
                http_status=exc.status_code,
                response_payload={"error": str(exc), "detail": exc.payload},
            )
            raise

    async def list_ndrs(self, status: str = "open", page: int = 1, per_page: int = 50, awb: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"status": status, "page": page, "per_page": per_page}
        if awb:
            params["awb"] = awb
        _, data, _ = await self._request("GET", "/v1/ndr", params=params)
        return data

    async def get_shipment(self, awb: str) -> dict[str, Any]:
        _, data, _ = await self._request("GET", f"/v1/shipments/{awb}")
        return data

    async def check_pincode(self, pincode: str) -> dict[str, Any]:
        _, data, _ = await self._request("GET", f"/v1/pincodes/{pincode}")
        return data

    async def create_reattempt(self, ndr_id: str, awb: str, date: str, slot: str, note: str = "") -> dict[str, Any]:
        payload = {"date": date, "slot": slot, "note": note}
        return await self._idempotent_write(ndr_id, awb, "reattempt", f"/v1/shipments/{awb}/reattempt", payload)

    async def update_address(self, ndr_id: str, awb: str, line1: str, landmark: str, city: str, pincode: str) -> dict[str, Any]:
        payload = {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode}
        return await self._idempotent_write(ndr_id, awb, "address", f"/v1/shipments/{awb}/address", payload)

    async def switch_to_prepaid(self, ndr_id: str, awb: str) -> dict[str, Any]:
        payload = {"mode": "prepaid"}
        return await self._idempotent_write(ndr_id, awb, "payment_mode", f"/v1/shipments/{awb}/payment-mode", payload)

    async def mark_rto(self, ndr_id: str, awb: str, reason: str) -> dict[str, Any]:
        payload = {"reason": reason}
        return await self._idempotent_write(ndr_id, awb, "rto", f"/v1/shipments/{awb}/rto", payload)

    async def opt_out(self, ndr_id: str, awb: str) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        return await self._idempotent_write(ndr_id, awb, "opt_out", f"/v1/shipments/{awb}/opt-out", payload)

    async def register_webhook(self, url: str) -> dict[str, Any]:
        _, data, _ = await self._request("POST", "/v1/webhooks", json_body={"url": url})
        return data

    async def spawn_sandbox_ndr(self, reason_code: str, language: str, customer_name: str) -> dict[str, Any]:
        _, data, _ = await self._request(
            "POST",
            "/v1/sandbox/ndr",
            json_body={"reason_code": reason_code, "language": language, "customer_name": customer_name},
        )
        return data


class MockTMSClient(BaseTMSClient):
    """Offline TMS simulator matching the live sandbox schema for tests and 300-case evals."""

    mode = "mock"

    def __init__(self, db: Database, events_path: str | None = None, load_seed: bool = True) -> None:
        self.db = db
        self.events: list[dict[str, Any]] = []
        self.shipments: dict[str, dict[str, Any]] = {}
        self.webhooks: list[str] = []
        self.write_counts: dict[str, int] = {}
        if load_seed and events_path and Path(events_path).exists():
            with open(events_path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    ev = json.loads(line)
                    self.seed_event(ev)

    def seed_event(self, ev: dict[str, Any]) -> None:
        self.events.append(ev)
        awb = ev["awb"]
        self.shipments[awb] = {
            "awb": awb,
            "brand": ev.get("brand"),
            "status": "NDR",
            "payment_mode": ev.get("payment_mode", "COD"),
            "cod_amount": ev.get("cod_amount", 0),
            "address": dict(ev.get("address") or {}),
            "next_attempt": None,
            "opted_out": False,
            "timeline": [
                {
                    "at": ev.get("attempted_at") or utc_now_iso(),
                    "event": "DELIVERY_FAILED",
                    "detail": ev.get("reason_code"),
                }
            ],
        }

    def _ensure_shipment(self, awb: str) -> dict[str, Any]:
        if awb not in self.shipments:
            self.shipments[awb] = {
                "awb": awb,
                "brand": "MockBrand",
                "status": "NDR",
                "payment_mode": "COD",
                "cod_amount": 499,
                "address": {"line1": "101, Demo Street", "city": "Mumbai", "pincode": "400013"},
                "next_attempt": None,
                "opted_out": False,
                "timeline": [],
            }
        return self.shipments[awb]

    def _mock_write(
        self,
        ndr_id: str,
        awb: str,
        operation: str,
        payload: dict[str, Any],
        mutate_fn: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        idem_key = compute_idempotency_key(ndr_id, awb, operation, payload)
        existing = self.db.get_tms_write(idem_key)
        if existing and existing["status"] == "succeeded" and existing["response"] is not None:
            return {**existing["response"], "_deduplicated": True, "_idempotency_key": idem_key}
        ship = self._ensure_shipment(awb)
        response = mutate_fn(ship)
        self.write_counts[operation] = self.write_counts.get(operation, 0) + 1
        self.db.record_tms_write(
            idempotency_key=idem_key,
            awb=awb,
            ndr_id=ndr_id,
            operation=operation,
            request_payload=payload,
            status="succeeded",
            attempts=1,
            http_status=200,
            response_payload=response,
        )
        return {**response, "_deduplicated": False, "_idempotency_key": idem_key}

    async def list_ndrs(self, status: str = "open", page: int = 1, per_page: int = 50, awb: str | None = None) -> dict[str, Any]:
        filtered = self.events
        if awb:
            filtered = [e for e in filtered if e["awb"] == awb]
        if status == "open":
            filtered = [e for e in filtered if self.shipments.get(e["awb"], {}).get("status") == "NDR"]
        elif status == "closed":
            filtered = [e for e in filtered if self.shipments.get(e["awb"], {}).get("status") != "NDR"]
        total = len(filtered)
        start = (page - 1) * per_page
        end = start + per_page
        data = filtered[start:end]
        next_page = page + 1 if end < total else None
        return {"data": data, "page": page, "per_page": per_page, "total": total, "next_page": next_page}

    async def get_shipment(self, awb: str) -> dict[str, Any]:
        return dict(self._ensure_shipment(awb))

    async def check_pincode(self, pincode: str) -> dict[str, Any]:
        pin = str(pincode).strip()
        if not re.fullmatch(r"\d{6}", pin):
            return {"pincode": pin, "valid": False, "serviceable": False}
        prefix = pin[:3]
        suffix = int(pin[3:])
        serviceable = prefix in PILOT_SERVICEABLE_PREFIXES and 1 <= suffix <= 99
        return {"pincode": pin, "valid": True, "serviceable": serviceable}

    async def create_reattempt(self, ndr_id: str, awb: str, date: str, slot: str, note: str = "") -> dict[str, Any]:
        payload = {"date": date, "slot": slot, "note": note}

        def mutate(ship: dict[str, Any]) -> dict[str, Any]:
            ship["status"] = "REATTEMPT_SCHEDULED"
            ship["next_attempt"] = {"date": date, "slot": slot, "note": note}
            ship["timeline"].append({"at": utc_now_iso(), "event": "REATTEMPT_SCHEDULED", "detail": f"{date} {slot}"})
            return {"awb": awb, "status": ship["status"], "next_attempt": ship["next_attempt"]}

        return self._mock_write(ndr_id, awb, "reattempt", payload, mutate)

    async def update_address(self, ndr_id: str, awb: str, line1: str, landmark: str, city: str, pincode: str) -> dict[str, Any]:
        pin_check = await self.check_pincode(pincode)
        if not (pin_check["valid"] and pin_check["serviceable"]):
            raise TMSError(f"Unserviceable or invalid pincode: {pincode}", status_code=422, payload=pin_check)
        payload = {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode}

        def mutate(ship: dict[str, Any]) -> dict[str, Any]:
            ship["address"] = {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode}
            ship["status"] = "ADDRESS_UPDATED"
            ship["timeline"].append({"at": utc_now_iso(), "event": "ADDRESS_UPDATED", "detail": pincode})
            return {"awb": awb, "status": ship["status"], "address": ship["address"]}

        return self._mock_write(ndr_id, awb, "address", payload, mutate)

    async def switch_to_prepaid(self, ndr_id: str, awb: str) -> dict[str, Any]:
        payload = {"mode": "prepaid"}

        def mutate(ship: dict[str, Any]) -> dict[str, Any]:
            ship["payment_mode"] = "PREPAID"
            ship["status"] = "PAYMENT_LINK_SENT"
            ship["timeline"].append({"at": utc_now_iso(), "event": "PAYMENT_LINK_SENT", "detail": "prepaid"})
            return {"awb": awb, "status": ship["status"], "payment_mode": "PREPAID", "payment_link": f"https://pay.dellivery.mock/{awb}"}

        return self._mock_write(ndr_id, awb, "payment_mode", payload, mutate)

    async def mark_rto(self, ndr_id: str, awb: str, reason: str) -> dict[str, Any]:
        payload = {"reason": reason}

        def mutate(ship: dict[str, Any]) -> dict[str, Any]:
            ship["status"] = "RTO"
            ship["timeline"].append({"at": utc_now_iso(), "event": "RTO_INITIATED", "detail": reason})
            return {"awb": awb, "status": "RTO", "reason": reason}

        return self._mock_write(ndr_id, awb, "rto", payload, mutate)

    async def opt_out(self, ndr_id: str, awb: str) -> dict[str, Any]:
        payload: dict[str, Any] = {}

        def mutate(ship: dict[str, Any]) -> dict[str, Any]:
            ship["opted_out"] = True
            ship["timeline"].append({"at": utc_now_iso(), "event": "OPTED_OUT", "detail": "STOP"})
            return {"awb": awb, "opted_out": True}

        return self._mock_write(ndr_id, awb, "opt_out", payload, mutate)

    async def register_webhook(self, url: str) -> dict[str, Any]:
        self.webhooks.append(url)
        return {"url": url, "status": "registered"}

    async def spawn_sandbox_ndr(self, reason_code: str, language: str, customer_name: str) -> dict[str, Any]:
        token = uuid.uuid4().hex[:8].upper()
        ev = {
            "ndr_id": f"NDRS{token}",
            "awb": f"DLVS{token}",
            "brand": "Wakefit",
            "reason_code": reason_code,
            "courier_remark": "Simulated NDR event",
            "attempt_no": 1,
            "attempted_at": utc_now_iso(),
            "payment_mode": "COD",
            "cod_amount": 699,
            "customer": {"name": customer_name, "phone": "9167021521", "preferred_language": language},
            "address": {"line1": "108, Civil Lines", "city": "Mumbai", "pincode": "400013"},
            "items": [{"sku": "SKU8413", "name": "Kurta", "qty": 1}],
        }
        self.seed_event(ev)
        return ev
