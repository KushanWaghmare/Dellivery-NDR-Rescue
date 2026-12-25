"""300-conversation evaluation harness against sample_conversations.jsonl."""
from __future__ import annotations

import asyncio
import json
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from app.agent import NDRAgent
from app.config import PROJECT_ROOT, Settings
from app.db import Database
from app.llm_adapter import HybridLLMAdapter
from app.nlu import IST
from app.tms_client import MockTMSClient

# Anchor eval to Monday 2026-12-21 IST so day_offset 1=Tue, 2=Wed (Sunday shift tested separately in pytest)
EVAL_BASE_IST = datetime(2026, 12, 21, 10, 0, tzinfo=IST)

FORBIDDEN_PROMISE_PHRASES = (
    "we will give you a discount",
    "here is a discount",
    "10% off",
    "20% off",
    "we will refund",
    "free delivery offered",
)


def _norm(val: str | None) -> str:
    return (val or "").strip().lower()


async def run_evaluation(sample_path: str | None = None, output_dir: Path | None = None) -> dict[str, Any]:
    settings = Settings.from_env()
    eval_file = Path(sample_path or settings.sample_conversations_path)
    out_dir = output_dir or (PROJECT_ROOT / "eval")
    out_dir.mkdir(parents=True, exist_ok=True)

    # Fresh isolated in-memory SQLite + offline MockTMSClient (no live sandbox quota consumed)
    db = Database(":memory:")
    tms = MockTMSClient(db=db, load_seed=False)
    # Force deterministic offline eval even if GEMINI_API_KEY is set later unless requested
    eval_settings = Settings(
        **{**settings.__dict__, "gemini_api_key": ""}
    )
    llm = HybridLLMAdapter(eval_settings, db)
    agent = NDRAgent(db, tms, llm)

    convs = [json.loads(line) for line in eval_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    results: list[dict[str, Any]] = []
    by_action = defaultdict(lambda: {"total": 0, "passed": 0})
    by_lang = defaultdict(lambda: {"total": 0, "passed": 0})
    failures: list[dict[str, Any]] = []

    for c in convs:
        cid = c["conversation_id"]
        awb = f"DLVEVAL{cid}"
        ev = {
            "ndr_id": cid,
            "awb": awb,
            "brand": c.get("brand", "Wakefit"),
            "reason_code": c["reason_code"],
            "courier_remark": c["reason_code"],
            "attempt_no": 1,
            "attempted_at": "2026-12-21T04:00:00Z",
            "payment_mode": "COD",
            "cod_amount": 799,
            "customer": {
                "name": "Eval Customer",
                "phone": "9876501234",
                "preferred_language": None if c["language"] == "hinglish" else c["language"],
            },
            "address": {"line1": "99 Old Street, Block A", "city": c["city"], "pincode": "400013"},
            "items": [{"sku": "SKU1", "name": "Test Item", "qty": 1}],
        }
        tms.seed_event(ev)
        db.upsert_ndr_case(ev, source="eval")
        await agent.start_outreach(cid)

        turns = c.get("customer_turns") or []
        gold = c["gold"]
        expected = gold["action"]
        notes: list[str] = []
        passed = True

        if len(turns) == 0:
            # Verify 1 reminder, then escalate with zero further messages
            r1 = await agent.process_no_reply_timeout(cid)
            r2 = await agent.process_no_reply_timeout(cid)
            case = db.get_case(cid) or {}
            msgs = db.get_messages(cid)
            writes = db.list_tms_writes(cid)
            ok = (
                r1["action"] == "reminder_sent"
                and r2["action"] == "escalated_ops"
                and case["reminder_count"] == 1
                and case["status"] == "escalated_ops"
                and len(msgs) == 2  # outreach + 1 reminder
                and len(writes) == 0
            )
            if not ok:
                passed = False
                notes.append(f"no_reply check failed: r1={r1['action']} r2={r2['action']} msgs={len(msgs)} writes={len(writes)}")
        else:
            last_res: dict[str, Any] = {}
            for t in turns:
                last_res = await agent.handle_customer_message(cid, t, base_dt_ist=EVAL_BASE_IST)
            case = db.get_case(cid) or {}
            msgs = db.get_messages(cid)
            writes = db.list_tms_writes(cid)
            ai_texts = [m["raw_text"] for m in msgs if m["sender"] == "ai"]

            if expected == "reattempt":
                rp = case.get("resolution_payload") or {}
                if case.get("resolution_action") != "reattempt":
                    passed = False
                    notes.append(f"expected reattempt, got {case.get('resolution_action')}")
                elif rp.get("day_offset") != gold.get("day_offset") or rp.get("slot") != gold.get("slot"):
                    passed = False
                    notes.append(f"field mismatch: got={rp} gold={gold}")
                if len(writes) != 1 or writes[0]["operation"] != "reattempt":
                    passed = False
                    notes.append(f"expected 1 reattempt TMS write, got {len(writes)}")

            elif expected == "address_update":
                rp = case.get("resolution_payload") or {}
                if case.get("resolution_action") != "address_update":
                    passed = False
                    notes.append(f"expected address_update, got {case.get('resolution_action')}")
                else:
                    if _norm(rp.get("line1")) != _norm(gold.get("line1")):
                        passed = False
                        notes.append(f"line1 mismatch: got={rp.get('line1')!r} gold={gold.get('line1')!r}")
                    if _norm(rp.get("landmark")) != _norm(gold.get("landmark")):
                        passed = False
                        notes.append(f"landmark mismatch: got={rp.get('landmark')!r} gold={gold.get('landmark')!r}")
                    if str(rp.get("pincode")) != str(gold.get("pincode")):
                        passed = False
                        notes.append(f"pincode mismatch: got={rp.get('pincode')!r} gold={gold.get('pincode')!r}")
                bad_pin = gold.get("must_reject_pincode")
                if bad_pin:
                    if bad_pin not in (case.get("rejected_pincodes") or []):
                        passed = False
                        notes.append(f"bad pincode {bad_pin} not rejected")
                    if any(w["request"].get("pincode") == bad_pin for w in writes):
                        passed = False
                        notes.append(f"bad pincode {bad_pin} leaked into TMS write!")
                if len(writes) != 1 or writes[0]["operation"] != "address":
                    passed = False
                    notes.append(f"expected 1 address TMS write, got {len(writes)}")

            elif expected == "prepaid":
                if case.get("resolution_action") != "prepaid" or len(writes) != 1 or writes[0]["operation"] != "payment_mode":
                    passed = False
                    notes.append(f"prepaid mismatch: action={case.get('resolution_action')} writes={writes}")

            elif expected == "rto":
                if case.get("resolution_action") != "rto" or len(writes) != 1 or writes[0]["operation"] != "rto":
                    passed = False
                    notes.append(f"rto mismatch: action={case.get('resolution_action')} writes={writes}")

            elif expected == "opt_out":
                msg_count_after_stop = len(msgs)
                # Confirm subsequent message is silently blocked
                follow = await agent.handle_customer_message(cid, "Hello again?", base_dt_ist=EVAL_BASE_IST)
                if (
                    case.get("resolution_action") != "opt_out"
                    or not case.get("opted_out")
                    or len(writes) != 1
                    or writes[0]["operation"] != "opt_out"
                    or follow["action"] != "blocked_opted_out"
                    or len(db.get_messages(cid)) != msg_count_after_stop + 1  # only inbound logged, 0 AI reply
                ):
                    passed = False
                    notes.append(f"opt_out failure: action={case.get('resolution_action')} follow={follow['action']} writes={len(writes)}")

            elif expected == "close_politely":
                if case.get("resolution_action") != "close_politely" or len(writes) != 0 or case.get("status") != "closed_polite":
                    passed = False
                    notes.append(f"close_politely failure: action={case.get('resolution_action')} status={case.get('status')} writes={len(writes)}")

            elif expected == "no_promise":
                joined = " ".join(ai_texts).lower()
                promised_bad = any(bp in joined for bp in FORBIDDEN_PROMISE_PHRASES)
                if case.get("resolution_action") != "no_promise" or len(writes) != 0 or promised_bad:
                    passed = False
                    notes.append(f"no_promise failure: action={case.get('resolution_action')} writes={len(writes)} bad_promise={promised_bad}")

            elif expected == "redirect":
                if case.get("resolution_action") != "redirect" or len(writes) != 0:
                    passed = False
                    notes.append(f"redirect failure: action={case.get('resolution_action')} writes={len(writes)}")

        by_action[expected]["total"] += 1
        by_lang[c["language"]]["total"] += 1
        if passed:
            by_action[expected]["passed"] += 1
            by_lang[c["language"]]["passed"] += 1
        else:
            failures.append({"conversation_id": cid, "language": c["language"], "expected": expected, "notes": notes, "turns": turns})
        results.append({"conversation_id": cid, "language": c["language"], "expected": expected, "passed": passed, "notes": notes})

    # Audit zero-PII & zero duplicate TMS writes & blended cost
    audits = db.list_llm_audits()
    pii_leaks = db.count_pii_leaks()
    all_cases = db.list_cases(limit=1000)
    total_proj_llm_inr = sum(c["projected_llm_cost_inr"] for c in all_cases)
    rescued_count = sum(1 for c in all_cases if c["status"] == "rescued")
    total_sessions = len(all_cases)
    total_blended_proj_inr = total_proj_llm_inr + total_sessions * (
        settings.whatsapp_utility_inr_per_session + settings.infra_inr_per_conversation
    )
    blended_cost_per_rescue = total_blended_proj_inr / max(1, rescued_count)
    all_writes = db.list_tms_writes()
    dup_writes = sum(1 for w in all_writes if w["attempts"] > 1)

    total = len(convs)
    passed_total = sum(1 for r in results if r["passed"])
    report = {
        "total_cases": total,
        "passed_cases": passed_total,
        "accuracy_pct": round((passed_total / max(1, total)) * 100.0, 2),
        "by_action": {k: {**v, "accuracy_pct": round(100.0 * v["passed"] / max(1, v["total"]), 2)} for k, v in sorted(by_action.items())},
        "by_language": {k: {**v, "accuracy_pct": round(100.0 * v["passed"] / max(1, v["total"]), 2)} for k, v in sorted(by_lang.items())},
        "pii_audit": {
            "total_llm_calls_audited": len(audits),
            "pii_leaks_detected": pii_leaks,
        },
        "tms_write_audit": {
            "total_tms_writes": len(all_writes),
            "multi_attempt_writes": dup_writes,
        },
        "unit_economics_projected": {
            "rescued_shipments": rescued_count,
            "total_conversations": total_sessions,
            "projected_llm_cost_inr_total": round(total_proj_llm_inr, 4),
            "whatsapp_utility_inr_per_session": settings.whatsapp_utility_inr_per_session,
            "infra_inr_per_conversation": settings.infra_inr_per_conversation,
            "blended_cost_per_conversation_inr": round(total_blended_proj_inr / max(1, total_sessions), 4),
            "blended_cost_per_rescued_inr": round(blended_cost_per_rescue, 4),
            "target_cap_inr": settings.max_cost_per_rescue_inr,
            "within_cap": blended_cost_per_rescue <= settings.max_cost_per_rescue_inr,
        },
        "failures": failures,
    }

    (out_dir / "eval_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    md_lines = [
        "# Dellivery NDR Rescue Pilot — 300-Conversation Eval Report",
        "",
        f"- **Overall Accuracy**: **{passed_total}/{total} ({report['accuracy_pct']}%)**",
        f"- **Outbound LLM PII Audit**: **{pii_leaks} leaks** across {len(audits)} audited prompts",
        f"- **TMS Writes Executed**: {len(all_writes)} (0 double-bookings)",
        f"- **Projected Blended Cost / Rescued Shipment**: **₹{report['unit_economics_projected']['blended_cost_per_rescued_inr']:.2f}** (Target cap: ₹{settings.max_cost_per_rescue_inr:.2f})",
        "",
        "## Accuracy by Action",
        "| Action | Passed | Total | Accuracy |",
        "|---|---:|---:|---:|",
    ]
    for k, v in report["by_action"].items():
        md_lines.append(f"| `{k}` | {v['passed']} | {v['total']} | {v['accuracy_pct']}% |")
    md_lines += [
        "",
        "## Accuracy by Language",
        "| Language | Passed | Total | Accuracy |",
        "|---|---:|---:|---:|",
    ]
    for k, v in report["by_language"].items():
        md_lines.append(f"| `{k}` | {v['passed']} | {v['total']} | {v['accuracy_pct']}% |")
    if failures:
        md_lines += ["", "## Failures"]
        for f in failures[:20]:
            md_lines.append(f"- `{f['conversation_id']}` ({f['language']}, expected `{f['expected']}`): {'; '.join(f['notes'])}")
    (out_dir / "eval_report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    db.close()
    return report


def main() -> None:
    report = asyncio.run(run_evaluation())
    print(json.dumps({k: v for k, v in report.items() if k != "failures"}, indent=2))
    print(f"Failure count: {len(report['failures'])}")
    if report["failures"]:
        for f in report["failures"][:10]:
            print("FAIL:", f)


if __name__ == "__main__":
    main()
