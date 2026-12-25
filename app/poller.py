"""TMS paginated NDR feed poller and deduplicated webhook ingestion."""
from __future__ import annotations

from typing import Any

from app.agent import NDRAgent
from app.db import Database
from app.tms_client import BaseTMSClient


class TMSPoller:
    def __init__(self, db: Database, tms: BaseTMSClient, agent: NDRAgent) -> None:
        self.db = db
        self.tms = tms
        self.agent = agent

    async def sync_open_ndrs(
        self,
        max_pages: int = 2,
        per_page: int = 50,
        auto_outreach_limit: int = 25,
    ) -> dict[str, Any]:
        """Poll GET /v1/ndr?status=open safely within rate-limit budget and upsert new cases."""
        pages_fetched = 0
        seen = 0
        inserted = 0
        outreach_sent = 0
        new_ids: list[str] = []
        page = 1

        while pages_fetched < max_pages:
            resp = await self.tms.list_ndrs(status="open", page=page, per_page=per_page)
            pages_fetched += 1
            items = resp.get("data") or []
            for ev in items:
                seen += 1
                case, is_new = self.db.upsert_ndr_case(ev, source="poll")
                if is_new:
                    inserted += 1
                    new_ids.append(case["ndr_id"])
            next_page = resp.get("next_page")
            if not next_page or not items:
                break
            page = int(next_page)

        for ndr_id in new_ids[: max(0, auto_outreach_limit)]:
            res = await self.agent.start_outreach(ndr_id)
            if not res.get("skipped"):
                outreach_sent += 1

        return {
            "pages_fetched": pages_fetched,
            "events_seen": seen,
            "new_cases_inserted": inserted,
            "outreach_sent": outreach_sent,
            "tms_mode": self.tms.mode,
            "rate_limit": self.tms.rate_limit_snapshot(),
        }

    async def ingest_webhook(self, payload: dict[str, Any], auto_outreach: bool = True) -> dict[str, Any]:
        """Handle ndr.created webhook idempotently (webhooks drop events, so poller remains primary)."""
        event = payload.get("data") if isinstance(payload.get("data"), dict) and "ndr_id" in payload["data"] else payload
        if "ndr_id" not in event or "awb" not in event or "reason_code" not in event:
            raise ValueError("Webhook payload missing required fields: ndr_id, awb, reason_code")

        case, is_new = self.db.upsert_ndr_case(event, source="webhook")
        outreach_sent = False
        if is_new and auto_outreach:
            res = await self.agent.start_outreach(case["ndr_id"])
            outreach_sent = not res.get("skipped", False)
            case = res["case"]
        return {"ndr_id": case["ndr_id"], "deduplicated": not is_new, "outreach_sent": outreach_sent, "case": case}
