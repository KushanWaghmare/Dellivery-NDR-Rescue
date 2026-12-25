"""FastAPI application serving the Operator Desk SPA, REST API, and TMS webhook endpoint."""
from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent import NDRAgent
from app.config import Settings
from app.db import Database, utc_now_iso
from app.llm_adapter import HybridLLMAdapter
from app.metrics import compute_metrics
from app.nlu import IST, resolve_reattempt_date
from app.pii_vault import extract_and_redact
from app.poller import TMSPoller
from app.tms_client import BaseTMSClient, LiveTMSClient, MockTMSClient, TMSError

STATIC_DIR = Path(__file__).resolve().parent / "static"


class SimulateCustomerRequest(BaseModel):
    text: str | None = None
    trigger_no_reply: bool = False


class OperatorReplyRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)


class SpawnNDRRequest(BaseModel):
    reason_code: str = "ADDRESS_ISSUE"
    language: str = "hinglish"
    customer_name: str = "Aarav Mehta"


class ManualActionRequest(BaseModel):
    action: str  # reattempt, address_update, prepaid, rto, opt_out
    day_offset: int | None = 1
    date: str | None = None
    slot: str | None = "afternoon"
    note: str = "Operator manual action"
    line1: str | None = None
    landmark: str | None = ""
    city: str | None = None
    pincode: str | None = None
    reason: str = "Customer requested return via ops desk"


class AppServices:
    def __init__(self, settings: Settings, db: Database, tms: BaseTMSClient) -> None:
        self.settings = settings
        self.db = db
        self.tms = tms
        self.llm = HybridLLMAdapter(settings, db)
        self.agent = NDRAgent(db, tms, self.llm)
        self.poller = TMSPoller(db, tms, self.agent)


def build_app(settings: Settings | None = None, tms_override: BaseTMSClient | None = None, db_override: Database | None = None) -> FastAPI:
    cfg = settings or Settings.from_env()
    db = db_override or Database(cfg.db_path)

    if tms_override is not None:
        tms: BaseTMSClient = tms_override
    elif cfg.tms_mode == "live" and cfg.tms_api_key:
        tms = LiveTMSClient(
            base_url=cfg.tms_base_url,
            api_key=cfg.tms_api_key,
            db=db,
            rate_limit_per_min=cfg.tms_rate_limit_per_min,
        )
    else:
        tms = MockTMSClient(db=db, events_path=cfg.ndr_events_path, load_seed=True)

    services = AppServices(cfg, db, tms)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        if isinstance(services.tms, LiveTMSClient):
            await services.tms.aclose()
        if db_override is None:
            services.db.close()

    app = FastAPI(title="Dellivery NDR Rescue Pilot", version="1.0.0", lifespan=lifespan)
    app.state.services = services

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def index():
        return FileResponse(str(STATIC_DIR / "index.html"))

    @app.get("/api/health")
    async def health():
        return {
            "status": "ok",
            "tms_mode": services.tms.mode,
            "tms_configured": bool(cfg.tms_api_key) if services.tms.mode == "live" else True,
            "tms_base_url": cfg.tms_base_url,
            "rate_limit": services.tms.rate_limit_snapshot(),
            "llm_mode": "gemini" if services.llm.live_enabled else "local_fallback",
            "llm_model": cfg.gemini_model,
            "pii_leaks_detected": services.db.count_pii_leaks(),
        }

    @app.get("/api/metrics")
    async def get_metrics():
        return compute_metrics(services.db, services.settings)

    @app.post("/api/tms/sync")
    async def sync_tms(
        max_pages: int = Query(default=1, ge=1, le=5),
        per_page: int = Query(default=50, ge=1, le=50),
        auto_outreach_limit: int = Query(default=20, ge=0, le=50),
    ):
        try:
            return await services.poller.sync_open_ndrs(
                max_pages=max_pages,
                per_page=per_page,
                auto_outreach_limit=auto_outreach_limit,
            )
        except TMSError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/tms/spawn-ndr")
    async def spawn_ndr(req: SpawnNDRRequest):
        try:
            ev = await services.tms.spawn_sandbox_ndr(req.reason_code, req.language, req.customer_name)
        except TMSError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        case, _ = services.db.upsert_ndr_case(ev, source="sandbox_spawn")
        out = await services.agent.start_outreach(case["ndr_id"])
        return {"ndr_id": case["ndr_id"], "awb": case["awb"], "event": ev, "case": out["case"]}

    @app.post("/api/webhooks/tms")
    async def receive_webhook(payload: dict[str, Any]):
        try:
            return await services.poller.ingest_webhook(payload, auto_outreach=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/cases")
    async def list_cases(
        status: str | None = None,
        reason_code: str | None = None,
        language: str | None = None,
        q: str | None = None,
        limit: int = Query(default=200, ge=1, le=500),
    ):
        return {"cases": services.db.list_cases(status=status, reason_code=reason_code, language=language, q=q, limit=limit)}

    @app.get("/api/cases/{ndr_id}")
    async def get_case_detail(ndr_id: str):
        case = services.db.get_case(ndr_id)
        if case is None:
            raise HTTPException(status_code=404, detail="NDR case not found")
        return {
            "case": case,
            "messages": services.db.get_messages(ndr_id),
            "tms_writes": services.db.list_tms_writes(ndr_id),
            "llm_audits": services.db.list_llm_audits(ndr_id),
        }

    @app.get("/api/pincodes/{pincode}")
    async def lookup_pincode(pincode: str):
        try:
            return await services.tms.check_pincode(pincode)
        except TMSError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/cases/{ndr_id}/simulate-customer")
    async def simulate_customer(ndr_id: str, req: SimulateCustomerRequest):
        if services.db.get_case(ndr_id) is None:
            raise HTTPException(status_code=404, detail="NDR case not found")
        if req.trigger_no_reply:
            return await services.agent.process_no_reply_timeout(ndr_id)
        if not req.text or not req.text.strip():
            raise HTTPException(status_code=400, detail="Provide customer message text or set trigger_no_reply=true")
        try:
            return await services.agent.handle_customer_message(ndr_id, req.text.strip())
        except TMSError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/cases/{ndr_id}/takeover")
    async def takeover(ndr_id: str):
        case = services.db.get_case(ndr_id)
        if case is None:
            raise HTTPException(status_code=404, detail="NDR case not found")
        updated = services.db.update_case(ndr_id, human_takeover=True)
        services.db.add_message(
            ndr_id, "system", "Human operator took over the conversation. AI auto-replies paused.",
            "Human operator took over the conversation. AI auto-replies paused.",
            updated.get("detected_language"), "takeover",
        )
        return {"case": updated}

    @app.post("/api/cases/{ndr_id}/handback")
    async def handback(ndr_id: str):
        case = services.db.get_case(ndr_id)
        if case is None:
            raise HTTPException(status_code=404, detail="NDR case not found")
        updated = services.db.update_case(ndr_id, human_takeover=False)
        services.db.add_message(
            ndr_id, "system", "Operator handed conversation back to AI assistant.",
            "Operator handed conversation back to AI assistant.",
            updated.get("detected_language"), "handback",
        )
        return {"case": updated}

    @app.post("/api/cases/{ndr_id}/operator-reply")
    async def operator_reply(ndr_id: str, req: OperatorReplyRequest):
        case = services.db.get_case(ndr_id)
        if case is None:
            raise HTTPException(status_code=404, detail="NDR case not found")
        if case["opted_out"]:
            raise HTTPException(status_code=409, detail="Customer opted out (STOP). Outbound messaging permanently blocked.")
        red = extract_and_redact(req.text, known_phone=case.get("customer_phone"), known_line1=case.get("address_line1"))
        msg = services.db.add_message(
            ndr_id, "operator", req.text.strip(), red.redacted_text,
            case.get("detected_language"), "operator_reply",
        )
        return {"message": msg, "case": services.db.get_case(ndr_id)}

    @app.post("/api/cases/{ndr_id}/manual-action")
    async def manual_action(ndr_id: str, req: ManualActionRequest):
        case = services.db.get_case(ndr_id)
        if case is None:
            raise HTTPException(status_code=404, detail="NDR case not found")
        awb = case["awb"]

        try:
            if req.action == "reattempt":
                if req.date:
                    sched_date = req.date
                    shifted = False
                    dt = datetime.fromisoformat(req.date)
                    if dt.weekday() == 6:
                        raise HTTPException(status_code=400, detail="Sunday delivery is not allowed. Pick another day.")
                else:
                    res = resolve_reattempt_date(datetime.now(IST), req.day_offset or 1, req.slot or "afternoon")
                    sched_date = res.scheduled_date
                    shifted = res.sunday_shifted
                tms_res = await services.tms.create_reattempt(ndr_id, awb, sched_date, req.slot or "afternoon", req.note)
                payload = {"date": sched_date, "slot": req.slot or "afternoon", "sunday_shifted": shifted}
                updated = services.db.update_case(
                    ndr_id, status="rescued", resolution_action="reattempt", resolution_payload=payload,
                    staged_action=None, resolved_at=utc_now_iso(),
                )
            elif req.action == "address_update":
                if not req.line1 or not req.pincode:
                    raise HTTPException(status_code=400, detail="line1 and pincode are required")
                if not re.fullmatch(r"\d{6}", req.pincode.strip()):
                    raise HTTPException(status_code=400, detail="Pincode must be exactly 6 digits")
                pin_check = await services.tms.check_pincode(req.pincode.strip())
                if not (pin_check.get("valid") and pin_check.get("serviceable")):
                    raise HTTPException(status_code=400, detail=f"Pincode {req.pincode} is not serviceable")
                city = req.city or case.get("address_city") or ""
                tms_res = await services.tms.update_address(
                    ndr_id, awb, req.line1.strip(), (req.landmark or "").strip(), city, req.pincode.strip()
                )
                payload = {"line1": req.line1.strip(), "landmark": (req.landmark or "").strip(), "city": city, "pincode": req.pincode.strip()}
                updated = services.db.update_case(
                    ndr_id, status="rescued", resolution_action="address_update", resolution_payload=payload,
                    address_line1=payload["line1"], address_pincode=payload["pincode"],
                    staged_action=None, resolved_at=utc_now_iso(),
                )
            elif req.action == "prepaid":
                tms_res = await services.tms.switch_to_prepaid(ndr_id, awb)
                updated = services.db.update_case(
                    ndr_id, status="rescued", payment_mode="PREPAID", resolution_action="prepaid",
                    resolution_payload={"mode": "prepaid"}, staged_action=None, resolved_at=utc_now_iso(),
                )
            elif req.action == "rto":
                tms_res = await services.tms.mark_rto(ndr_id, awb, req.reason)
                updated = services.db.update_case(
                    ndr_id, status="rto_marked", resolution_action="rto",
                    resolution_payload={"reason": req.reason}, staged_action=None, resolved_at=utc_now_iso(),
                )
            elif req.action == "opt_out":
                tms_res = await services.tms.opt_out(ndr_id, awb)
                updated = services.db.update_case(
                    ndr_id, status="opted_out", opted_out=True, resolution_action="opt_out",
                    resolution_payload={"awb": awb}, staged_action=None, resolved_at=utc_now_iso(),
                )
            else:
                raise HTTPException(status_code=400, detail=f"Unknown manual action: {req.action}")
        except TMSError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        services.db.add_message(
            ndr_id, "system",
            f"Operator executed TMS write: {req.action} (Idempotency-Key={tms_res.get('_idempotency_key', 'n/a')[:12]}…)",
            f"Operator executed TMS write: {req.action}",
            updated.get("detected_language"), f"manual_{req.action}", {"tms": tms_res},
        )
        return {"action": req.action, "tms_result": tms_res, "case": updated}

    return app


app = build_app()
