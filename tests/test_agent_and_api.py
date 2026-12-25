"""Integration tests for FastAPI endpoints, human takeover, STOP opt-out lock, webhooks, and manual TMS actions."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.main import build_app
from app.tms_client import MockTMSClient


def _make_client():
    db = Database(":memory:")
    tms = MockTMSClient(db=db, load_seed=False)
    settings = Settings(tms_mode="mock", tms_api_key="", gemini_api_key="", db_path=":memory:")
    app = build_app(settings=settings, tms_override=tms, db_override=db)
    return TestClient(app), db, tms


def test_webhook_dedup_and_full_api_lifecycle():
    client, db, tms = _make_client()

    # 1. Spawn webhook twice -> second call is deduplicated
    payload = {
        "ndr_id": "NDRWH01",
        "awb": "DLVWH01",
        "brand": "boAt",
        "reason_code": "ADDRESS_ISSUE",
        "courier_remark": "Pincode mismatch",
        "attempt_no": 1,
        "attempted_at": "2026-12-21T06:00:00Z",
        "payment_mode": "COD",
        "cod_amount": 899,
        "customer": {"name": "Riya Verma", "phone": "9811122233", "preferred_language": "hinglish"},
        "address": {"line1": "12 Old Rd", "city": "Delhi", "pincode": "110011"},
        "items": [{"sku": "SKU1", "name": "Earbuds", "qty": 1}],
    }
    r1 = client.post("/api/webhooks/tms", json=payload)
    r2 = client.post("/api/webhooks/tms", json=payload)
    assert r1.status_code == 200 and r1.json()["deduplicated"] is False and r1.json()["outreach_sent"] is True
    assert r2.status_code == 200 and r2.json()["deduplicated"] is True

    # 2. Takeover pauses AI auto-replies
    assert client.post("/api/cases/NDRWH01/takeover").status_code == 200
    sim = client.post("/api/cases/NDRWH01/simulate-customer", json={"text": "kal subah bhej do"})
    assert sim.status_code == 200 and sim.json()["action"] == "paused_human_takeover"

    # 3. Operator reply works while not opted out
    op = client.post("/api/cases/NDRWH01/operator-reply", json={"text": "Sure, I can help you directly. Call 9811122233?"})
    assert op.status_code == 200
    assert "<PHONE>" in op.json()["message"]["redacted_text"]

    # 4. Hand back to AI resumes auto-replies
    assert client.post("/api/cases/NDRWH01/handback").status_code == 200
    sim2 = client.post("/api/cases/NDRWH01/simulate-customer", json={"text": "Cash nahi tha, UPI link bhej do"})
    assert sim2.status_code == 200 and sim2.json()["action"] == "confirm_prepaid"
    sim3 = client.post("/api/cases/NDRWH01/simulate-customer", json={"text": "Haan sahi hai"})
    assert sim3.status_code == 200 and sim3.json()["action"] == "prepaid"

    # 5. Manual opt-out permanently blocks operator replies (HTTP 409)
    man = client.post("/api/cases/NDRWH01/manual-action", json={"action": "opt_out"})
    assert man.status_code == 200 and man.json()["case"]["opted_out"] is True
    blocked = client.post("/api/cases/NDRWH01/operator-reply", json={"text": "Follow up message"})
    assert blocked.status_code == 409

    # 6. Metrics & PII zero-leak check
    m = client.get("/api/metrics").json()
    assert m["counts"]["total_cases"] == 1
    assert m["kpis"]["pii_leaks_detected"] == 0
    assert client.get("/api/pincodes/110016").json()["serviceable"] is True
    db.close()


def test_manual_address_validation_rejects_bad_pincode():
    client, db, _tms = _make_client()
    spawn = client.post("/api/tms/spawn-ndr", json={"reason_code": "ADDRESS_ISSUE", "language": "en", "customer_name": "Kiran"})
    assert spawn.status_code == 200
    ndr_id = spawn.json()["ndr_id"]

    bad = client.post(f"/api/cases/{ndr_id}/manual-action", json={
        "action": "address_update", "line1": "Flat 101", "landmark": "SBI ATM", "pincode": "40002"
    })
    assert bad.status_code == 400

    good = client.post(f"/api/cases/{ndr_id}/manual-action", json={
        "action": "address_update", "line1": "Flat 101", "landmark": "SBI ATM", "pincode": "400021"
    })
    assert good.status_code == 200
    assert good.json()["case"]["status"] == "rescued"
    db.close()
