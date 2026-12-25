# Dellivery NDR Rescue Pilot — Design Specification

## 1. Purpose & Success Metrics
Dellivery's 40-person Gurugram NDR desk manually calls COD non-delivery shipments (~18% of first attempts fail) from a spreadsheet, reaching only ~35% before couriers mark Return-to-Origin (RTO, costing INR 150–200 per shipment).

This pilot automates multilingual NDR rescue over chat while giving ops full visibility and human takeover:
- **Reach SLA**: < 30 minutes from failed attempt
- **RTO Reduction**: 31% baseline -> < 24% target
- **Re-attempt Success**: > 70%
- **Median Resolution**: < 2 hours
- **Unit Economics**: Blended cost per rescued shipment <= INR 10 (vs. INR 175 average RTO freight saved)
- **Zero PII Leakage**: No customer phone numbers or street addresses sent to third-party AI logs/APIs

## 2. Architecture
- **TMS Integration (`app/tms_client.py`)**:
  - `LiveTMSClient` connects to `https://d2fx6o52qv8n2b.cloudfront.net` with a persistent async token-bucket rate limiter capped at **25 req/min** (safety margin below 30/min), `429 Retry-After` honoring, and exponential backoff on `5xx`/timeouts.
  - Every write (`POST`) computes a deterministic `Idempotency-Key` (`sha256(ndr_id:awb:operation:canonical_payload)[:32]`), logs state in `tms_write_log`, suppresses duplicate local retries of already-succeeded writes, and sends `Idempotency-Key` header for server-side deduplication.
  - `MockTMSClient` mirrors exact live response schemas, seeds from `ndr_events.jsonl`, and supports fault injection for tests and fast offline 300-case evaluations.
- **Polling & Webhooks (`app/poller.py`)**:
  - Primary ingestion polls paginated `GET /v1/ndr?status=open&page=N&per_page=50`.
  - Secondary `POST /api/webhooks/tms` endpoint accepts `ndr.created` events with SQLite deduplication on `ndr_id`.
- **Strict Local PII Vault (`app/pii_vault.py`)**:
  - Extracts and redacts Indian phone numbers (`<PHONE>`), street addresses (`<ADDR_LINE1>`), landmarks (`<LANDMARK>`), and candidate pincodes (`<PINCODE>`) locally before any LLM prompt construction or logging.
  - `assert_zero_pii()` aborts outbound LLM requests if any raw phone or raw `line1` remains.
- **Hybrid Multilingual Agent (`app/nlu.py`, `app/llm_adapter.py`, `app/agent.py`)**:
  - Supports English (`en`), Hindi Devanagari (`hi`), Hinglish (`hinglish`), and Tamil (`ta`).
  - Deterministic NLU + guardrails handle opt-out (`STOP`), hostility (`close_politely`), unauthorized discount/refund demands (`no_promise`), off-topic redirects (`redirect`), pincode checks (`GET /v1/pincodes/{pincode}`), Sunday IST shifts (today..+3 days, no Sundays), and confirmation gating before TMS writes (except immediate `STOP` opt-out).
  - Provider-agnostic Gemini adapter (`gemini-2.5-flash-lite`) with automatic local deterministic fallback when `GEMINI_API_KEY` is unset.
- **Human Takeover & Operator Desk (`app/main.py`, `app/static/*`)**:
  - Taking over pauses AI auto-replies immediately, allows manual operator messages (still blocked on `opted_out == 1`), enables manual validated TMS write-backs, and supports handing back to AI.
  - Audit toggle switches the conversation view between Ops Raw View and LLM Redacted View.

## 3. Compliance & Safety Guarantees
1. **No PII in third-party AI logs**: Every prompt passes `assert_zero_pii()` and is logged in `llm_audit_log` with `pii_leak_detected`.
2. **STOP Opt-out**: Standalone `STOP` or explicit message-stop requests immediately call `POST /v1/shipments/{awb}/opt-out`, send one confirmation, and block all future AI and operator outbound messages. Hostile phrases like `"stop wasting my time"` route to `close_politely` without opt-out or write-back.
3. **No Unauthorized Promises**: Never offer discounts, refunds, cashback, or free delivery.
4. **No Double-Booking**: Deterministic `Idempotency-Key` + SQLite write ledger ensures retries and duplicate triggers never double-book couriers.
5. **No-Reply Cap**: At most 1 reminder after initial outreach, then status moves to `escalated_ops`.
6. **Re-attempt Window**: Today through +3 days IST; Sundays shift to Monday (or Saturday if +1 exceeds +3 days) and ask customer confirmation.
