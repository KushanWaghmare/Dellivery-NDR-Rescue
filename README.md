# Dellivery NDR Rescue Pilot

End-to-end multilingual NDR rescue system built for **India AI Open Round 2 (FDE Build)**, connected to the live Dellivery TMS sandbox (`https://d2fx6o52qv8n2b.cloudfront.net`).

## Key Capabilities
- **Resilient, Idempotent TMS Client ([app/tms_client.py](file:///home/antigravity/dellivery-ndr-rescue/app/tms_client.py))**
  - Sliding-window rate limiter capped at **25 req/min** (safety margin below 30 req/min).
  - Honors `429 Retry-After` and applies exponential backoff on `5xx`/network errors.
  - Deterministic `Idempotency-Key` (`sha256`) + SQLite write ledger (`tms_write_log`) ensures retries never double-book couriers.
  - Paginated poller (`GET /v1/ndr`) as primary ingestion plus deduplicated webhook receiver (`POST /api/webhooks/tms`).
  - Swappable `MockTMSClient` seeded from `ndr_events.jsonl` for fast offline evaluations and tests.
- **Strict Local PII Vault ([app/pii_vault.py](file:///home/antigravity/dellivery-ndr-rescue/app/pii_vault.py))**
  - Extracts and redacts Indian phone numbers (`<PHONE>`), street addresses (`<ADDR_LINE1>`), landmarks (`<LANDMARK>`), and candidate pincodes (`<PINCODE>`) locally before any outbound LLM call or log.
  - Pre-flight `assert_zero_pii()` aborts any outbound prompt containing raw phones or street addresses.
  - Every prompt is audited in SQLite `llm_audit_log`.
- **Hybrid Multilingual Agent ([app/nlu.py](file:///home/antigravity/dellivery-ndr-rescue/app/nlu.py), [app/llm_adapter.py](file:///home/antigravity/dellivery-ndr-rescue/app/llm_adapter.py), [app/agent.py](file:///home/antigravity/dellivery-ndr-rescue/app/agent.py))**
  - Supports **English, Hindi (Devanagari), Hinglish (Roman), and Tamil**.
  - Provider-agnostic **Gemini REST adapter** (`gemini-2.5-flash-lite`) with automatic deterministic localized fallback when `GEMINI_API_KEY` is unset.
  - Enforces all operational/legal policies:
    - `STOP` opt-out fires `POST /v1/shipments/{awb}/opt-out` immediately and permanently blocks future AI & operator messages.
    - Hostile phrases (e.g., `"stop wasting my time"`) route to `close_politely` without opt-out or TMS write-back.
    - Zero refund/discount/free-delivery promises (`no_promise`).
    - Explicit customer confirmation required before every TMS write (except `STOP`).
    - Pincode format + `GET /v1/pincodes/{pincode}` serviceability checked *before* confirming address updates.
    - Re-attempt window constrained to today–+3 days IST, **no Sundays** (automatically shifts Sunday requests to Monday and asks confirmation).
    - Max 1 reminder on no-reply, then escalates to ops desk (`escalated_ops`).
- **Friday Demo Operator Desk SPA ([app/static/](file:///home/antigravity/dellivery-ndr-rescue/app/static/))**
  - Top status strip (TMS mode, live rate-limit budget, LLM mode, PII leak counter).
  - Ritu's KPI & Unit Economics scorecard (projected RTO%, rescue rate, outreach SLA, median resolution time, blended cost/rescue vs **₹10.00 cap**, freight saved at ₹175/rescue, eval badge).
  - 3-pane workbench: NDR queue with filters, live conversation timeline with **Ops Raw View vs. LLM Redacted View** toggle, **1-click Human Takeover / Hand Back to AI**, manual idempotent TMS action forms, built-in **Multilingual Customer Simulator**, live sandbox NDR spawner (`POST /v1/sandbox/ndr`), and audit ledger.

## Quickstart
```bash
cd /home/antigravity/dellivery-ndr-rescue
cp .env.example .env   # add TMS_API_KEY (and optional GEMINI_API_KEY)
uvicorn app.main:app --host 0.0.0.0 --port 8000
```
Open `http://localhost:8000` (or the app preview link).

## Testing & 300-Conversation Evaluation
```bash
pytest -v
python3 -m eval.run_eval
```
Latest results ([eval/eval_report.md](file:///home/antigravity/dellivery-ndr-rescue/eval/eval_report.md)):
- **Accuracy**: **300 / 300 (100.0%)** across all 9 actions and 4 languages (`en`, `hi`, `hinglish`, `ta`).
- **Outbound LLM PII Audit**: **0 leaks** across **820** audited prompts.
- **TMS Writes**: **200** writes, **0** duplicate/multi-attempt writes.
- **Projected Blended Cost per Rescued Shipment**: **₹1.57** (Gemini Flash-Lite tokens + ₹0.80 WhatsApp utility + ₹0.15 infra), well under the **₹10.00** cap.

## Project Structure
- `app/config.py` — Environment configuration
- `app/db.py` — SQLite WAL repository (`ndr_cases`, `messages`, `tms_write_log`, `llm_audit_log`)
- `app/tms_client.py` — `LiveTMSClient` & `MockTMSClient`
- `app/pii_vault.py` — Local PII extractor, tokenizer, and `assert_zero_pii()` guard
- `app/nlu.py` — Multilingual deterministic NLU & IST Sunday shifter
- `app/llm_adapter.py` — Gemini REST adapter + localized fallback + token/cost tracker
- `app/agent.py` — Stateful NDR conversation orchestrator
- `app/poller.py` — Paginated feed poller & webhook dedupe
- `app/metrics.py` — KPI & unit economics calculator
- `app/main.py` — FastAPI server & API routes
- `app/static/` — Operator Desk SPA (HTML/CSS/JS)
- `eval/run_eval.py` — 300-case evaluation harness & report generator
- `tests/` — Unit & integration tests
- `docs/design-spec.md` — Architecture & compliance spec
