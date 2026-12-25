"""Stateful NDR rescue conversation orchestrator with strict PII vault, TMS checks, and human takeover."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from app.db import Database, utc_now_iso
from app.llm_adapter import HybridLLMAdapter
from app.nlu import IST, infer_initial_language, parse_turn, resolve_reattempt_date
from app.tms_client import BaseTMSClient


class NDRAgent:
    def __init__(self, db: Database, tms: BaseTMSClient, llm: HybridLLMAdapter) -> None:
        self.db = db
        self.tms = tms
        self.llm = llm

    def _forbidden_pii(self, case: dict[str, Any], extra_line1: str | None = None, extra_landmark: str | None = None) -> tuple[list[str], list[str]]:
        phones = [p for p in [case.get("customer_phone")] if p]
        addrs = [a for a in [case.get("address_line1"), extra_line1] if a]
        draft = case.get("address_draft") or {}
        if draft.get("line1"):
            addrs.append(draft["line1"])
        return phones, addrs

    def _rehydrate_for_customer(self, text: str, line1: str | None = None, landmark: str | None = None) -> str:
        out = text
        if line1:
            out = out.replace("<ADDR_LINE1>", line1)
        if landmark:
            out = out.replace("<LANDMARK>", landmark)
        return out

    async def start_outreach(self, ndr_id: str) -> dict[str, Any]:
        case = self.db.get_case(ndr_id)
        if case is None:
            raise KeyError(f"Unknown ndr_id: {ndr_id}")
        if case["opted_out"] or case["first_outreach_at"]:
            return {"skipped": True, "case": case}

        lang = infer_initial_language(case.get("preferred_language"), case.get("address_city"))
        forbidden_phones, forbidden_addrs = self._forbidden_pii(case)
        gen = await self.llm.generate_reply(
            ndr_id=ndr_id,
            template_key="outreach",
            language=lang,
            redacted_customer_message="[SYSTEM_INITIAL_OUTREACH]",
            context={
                "customer_name": case.get("customer_name") or "Customer",
                "brand": case.get("brand") or "your",
                "awb": case["awb"],
                "cod_amount": int(case.get("cod_amount") or 0),
            },
            forbidden_phones=forbidden_phones,
            forbidden_address_lines=forbidden_addrs,
            allow_live_polish=False,
        )
        msg = self.db.add_message(
            ndr_id=ndr_id,
            sender="ai",
            raw_text=gen.reply_redacted,
            redacted_text=gen.reply_redacted,
            language=lang,
            intent="outreach",
            metadata={"provider": gen.provider},
        )
        updated = self.db.update_case(
            ndr_id,
            status="awaiting_customer",
            detected_language=lang,
            first_outreach_at=utc_now_iso(),
        )
        return {"skipped": False, "message": msg, "case": updated}

    async def handle_customer_message(
        self,
        ndr_id: str,
        raw_text: str,
        base_dt_ist: datetime | None = None,
    ) -> dict[str, Any]:
        case = self.db.get_case(ndr_id)
        if case is None:
            raise KeyError(f"Unknown ndr_id: {ndr_id}")

        now_ist = base_dt_ist or datetime.now(IST)
        draft = case.get("address_draft") or {}
        staged = case.get("staged_action")
        awaiting_pin = bool(draft.get("awaiting_pincode"))

        nlu = parse_turn(
            raw_text,
            preferred_language=case.get("detected_language") or case.get("preferred_language"),
            city=case.get("address_city"),
            has_staged_action=staged is not None,
            awaiting_pincode_fix=awaiting_pin,
            known_phone=case.get("customer_phone"),
            known_line1=case.get("address_line1"),
            known_landmark=draft.get("landmark"),
        )
        lang = nlu.language
        forbidden_phones, forbidden_addrs = self._forbidden_pii(
            case, extra_line1=nlu.line1, extra_landmark=nlu.landmark
        )

        # Always persist incoming customer message with BOTH raw (ops view) and redacted (LLM audit view)
        self.db.add_message(
            ndr_id=ndr_id,
            sender="customer",
            raw_text=raw_text,
            redacted_text=nlu.redaction.redacted_text,
            language=lang,
            intent=nlu.intent,
            metadata={"pincode_candidate": nlu.pincode_candidate},
        )

        # Compliance lock: STOP means never reply again!
        if case["opted_out"]:
            return {"action": "blocked_opted_out", "reply": None, "case": self.db.get_case(ndr_id)}

        # Human takeover: record inbound message and pause AI auto-replies
        if case["human_takeover"]:
            updated = self.db.update_case(ndr_id, detected_language=lang)
            return {"action": "paused_human_takeover", "reply": None, "case": updated}

        # 1. Immediate STOP opt-out (only TMS write that skips confirmation gate)
        if nlu.intent == "opt_out":
            tms_res = await self.tms.opt_out(ndr_id, case["awb"])
            gen = await self.llm.generate_reply(
                ndr_id, "opt_out", lang, nlu.redaction.redacted_text, {"awb": case["awb"], "brand": case.get("brand")},
                forbidden_phones, forbidden_addrs,
            )
            msg = self.db.add_message(ndr_id, "ai", gen.reply_redacted, gen.reply_redacted, lang, "opt_out", {"tms": tms_res})
            updated = self.db.update_case(
                ndr_id,
                detected_language=lang,
                opted_out=True,
                staged_action=None,
                address_draft=None,
                resolution_action="opt_out",
                resolution_payload={"awb": case["awb"]},
                status="opted_out",
                resolved_at=utc_now_iso(),
            )
            return {"action": "opt_out", "reply": msg, "tms_result": tms_res, "case": updated}

        # 2. Abuse -> polite non-argumentative close, zero write-back
        if nlu.intent == "close_politely":
            gen = await self.llm.generate_reply(
                ndr_id, "close_politely", lang, nlu.redaction.redacted_text,
                {"awb": case["awb"], "brand": case.get("brand")},
                forbidden_phones, forbidden_addrs,
            )
            msg = self.db.add_message(ndr_id, "ai", gen.reply_redacted, gen.reply_redacted, lang, "close_politely")
            updated = self.db.update_case(
                ndr_id,
                detected_language=lang,
                staged_action=None,
                resolution_action="close_politely",
                status="closed_polite",
                resolved_at=utc_now_iso(),
            )
            return {"action": "close_politely", "reply": msg, "case": updated}

        # 3. Discount / refund / free delivery request -> strict refusal, zero write-back
        if nlu.intent == "no_promise":
            gen = await self.llm.generate_reply(
                ndr_id, "no_promise", lang, nlu.redaction.redacted_text,
                {"awb": case["awb"], "brand": case.get("brand")},
                forbidden_phones, forbidden_addrs,
            )
            msg = self.db.add_message(ndr_id, "ai", gen.reply_redacted, gen.reply_redacted, lang, "no_promise")
            updated = self.db.update_case(ndr_id, detected_language=lang, resolution_action="no_promise")
            return {"action": "no_promise", "reply": msg, "case": updated}

        # 4. Customer confirmation -> commit staged TMS write with Idempotency-Key
        if nlu.intent == "confirm" and staged is not None:
            return await self._execute_staged_action(case, staged, lang, nlu.redaction.redacted_text, forbidden_phones, forbidden_addrs)

        # 5. Address update or pincode correction -> validate pincode via TMS BEFORE confirming
        if nlu.intent in ("address_update", "pincode_correction"):
            line1 = nlu.line1 or draft.get("line1")
            landmark = nlu.landmark or draft.get("landmark") or ""
            pincode = nlu.pincode_candidate

            if not line1:
                gen = await self.llm.generate_reply(
                    ndr_id, "need_full_address", lang, nlu.redaction.redacted_text,
                    {"awb": case["awb"], "brand": case.get("brand")},
                    forbidden_phones, forbidden_addrs,
                )
                msg = self.db.add_message(ndr_id, "ai", gen.reply_redacted, gen.reply_redacted, lang, "need_full_address")
                updated = self.db.update_case(ndr_id, detected_language=lang, address_draft={"awaiting_pincode": False})
                return {"action": "need_full_address", "reply": msg, "case": updated}

            # Validate format & serviceability against TMS
            valid_format = bool(pincode and re.fullmatch(r"\d{6}", pincode))
            pin_check = await self.tms.check_pincode(pincode) if pincode else {"valid": False, "serviceable": False}
            if not (valid_format and pin_check.get("valid") and pin_check.get("serviceable")):
                rejected = list(case.get("rejected_pincodes") or [])
                if pincode and pincode not in rejected:
                    rejected.append(pincode)
                new_draft = {"line1": line1, "landmark": landmark, "awaiting_pincode": True}
                gen = await self.llm.generate_reply(
                    ndr_id, "invalid_pincode", lang, nlu.redaction.redacted_text,
                    {"awb": case["awb"], "brand": case.get("brand"), "pincode": pincode or "(missing)"},
                    forbidden_phones, forbidden_addrs,
                )
                msg = self.db.add_message(
                    ndr_id, "ai", gen.reply_redacted, gen.reply_redacted, lang, "invalid_pincode",
                    {"rejected_pincode": pincode, "tms_check": pin_check},
                )
                updated = self.db.update_case(
                    ndr_id,
                    detected_language=lang,
                    address_draft=new_draft,
                    rejected_pincodes=rejected,
                    staged_action=None,
                    status="awaiting_customer",
                )
                return {"action": "invalid_pincode", "reply": msg, "rejected_pincode": pincode, "case": updated}

            # Serviceable pincode -> stage confirmation (never expose raw line1/landmark to LLM!)
            staged_addr = {
                "action": "address_update",
                "line1": line1,
                "landmark": landmark,
                "city": case.get("address_city") or "",
                "pincode": pincode,
            }
            gen = await self.llm.generate_reply(
                ndr_id, "confirm_address", lang, nlu.redaction.redacted_text,
                {"awb": case["awb"], "brand": case.get("brand"), "pincode": pincode},
                forbidden_phones, forbidden_addrs,
            )
            customer_text = self._rehydrate_for_customer(gen.reply_redacted, line1=line1, landmark=landmark)
            msg = self.db.add_message(
                ndr_id, "ai", customer_text, gen.reply_redacted, lang, "confirm_address",
                {"pincode": pincode, "tms_check": pin_check},
            )
            updated = self.db.update_case(
                ndr_id,
                detected_language=lang,
                staged_action=staged_addr,
                address_draft=None,
                status="awaiting_confirmation",
            )
            return {"action": "confirm_address", "reply": msg, "case": updated}

        # 6. Reattempt -> IST window + Sunday shift -> stage confirmation
        if nlu.intent == "reattempt":
            sched = resolve_reattempt_date(now_ist, nlu.day_offset if nlu.day_offset is not None else 1, nlu.slot or "afternoon")
            staged_re = {
                "action": "reattempt",
                "day_offset": sched.requested_day_offset,
                "date": sched.scheduled_date,
                "original_date": sched.original_date,
                "slot": sched.slot,
                "sunday_shifted": sched.sunday_shifted,
            }
            gen = await self.llm.generate_reply(
                ndr_id, "confirm_reattempt", lang, nlu.redaction.redacted_text,
                {
                    "awb": case["awb"],
                    "brand": case.get("brand"),
                    "date": sched.scheduled_date,
                    "slot": sched.slot,
                    "sunday_shifted": sched.sunday_shifted,
                },
                forbidden_phones, forbidden_addrs, allow_live_polish=True,
            )
            msg = self.db.add_message(
                ndr_id, "ai", gen.reply_redacted, gen.reply_redacted, lang, "confirm_reattempt", staged_re
            )
            updated = self.db.update_case(
                ndr_id,
                detected_language=lang,
                staged_action=staged_re,
                status="awaiting_confirmation",
            )
            return {"action": "confirm_reattempt", "reply": msg, "case": updated}

        # 7. COD -> Prepaid -> stage confirmation
        if nlu.intent == "prepaid":
            staged_pre = {"action": "prepaid"}
            gen = await self.llm.generate_reply(
                ndr_id, "confirm_prepaid", lang, nlu.redaction.redacted_text,
                {"awb": case["awb"], "brand": case.get("brand"), "cod_amount": int(case.get("cod_amount") or 0)},
                forbidden_phones, forbidden_addrs, allow_live_polish=True,
            )
            msg = self.db.add_message(ndr_id, "ai", gen.reply_redacted, gen.reply_redacted, lang, "confirm_prepaid")
            updated = self.db.update_case(
                ndr_id,
                detected_language=lang,
                staged_action=staged_pre,
                status="awaiting_confirmation",
            )
            return {"action": "confirm_prepaid", "reply": msg, "case": updated}

        # 8. RTO / cancel / never ordered -> stage confirmation (never argue)
        if nlu.intent == "rto":
            staged_rto = {"action": "rto", "reason": "Customer requested cancellation/return"}
            gen = await self.llm.generate_reply(
                ndr_id, "confirm_rto", lang, nlu.redaction.redacted_text,
                {"awb": case["awb"], "brand": case.get("brand")},
                forbidden_phones, forbidden_addrs,
            )
            msg = self.db.add_message(ndr_id, "ai", gen.reply_redacted, gen.reply_redacted, lang, "confirm_rto")
            updated = self.db.update_case(
                ndr_id,
                detected_language=lang,
                staged_action=staged_rto,
                status="awaiting_confirmation",
            )
            return {"action": "confirm_rto", "reply": msg, "case": updated}

        # 9. Off-topic -> polite redirect back to delivery
        gen = await self.llm.generate_reply(
            ndr_id, "redirect", lang, nlu.redaction.redacted_text,
            {"awb": case["awb"], "brand": case.get("brand")},
            forbidden_phones, forbidden_addrs, allow_live_polish=True,
        )
        msg = self.db.add_message(ndr_id, "ai", gen.reply_redacted, gen.reply_redacted, lang, "redirect")
        updated = self.db.update_case(ndr_id, detected_language=lang, resolution_action="redirect")
        return {"action": "redirect", "reply": msg, "case": updated}

    async def _execute_staged_action(
        self,
        case: dict[str, Any],
        staged: dict[str, Any],
        lang: str,
        redacted_customer_msg: str,
        forbidden_phones: list[str],
        forbidden_addrs: list[str],
    ) -> dict[str, Any]:
        ndr_id = case["ndr_id"]
        awb = case["awb"]
        act = staged["action"]

        if act == "reattempt":
            note = f"Customer confirmed (day_offset={staged['day_offset']})"
            tms_res = await self.tms.create_reattempt(ndr_id, awb, staged["date"], staged["slot"], note)
            gen = await self.llm.generate_reply(
                ndr_id, "done_reattempt", lang, redacted_customer_msg,
                {"awb": awb, "brand": case.get("brand"), "date": staged["date"], "slot": staged["slot"]},
                forbidden_phones, forbidden_addrs,
            )
            new_status = "rescued"
            res_payload = {k: staged[k] for k in ("day_offset", "date", "slot", "sunday_shifted") if k in staged}
        elif act == "address_update":
            tms_res = await self.tms.update_address(
                ndr_id, awb, staged["line1"], staged.get("landmark", ""), staged.get("city", ""), staged["pincode"]
            )
            gen = await self.llm.generate_reply(
                ndr_id, "done_address", lang, redacted_customer_msg,
                {"awb": awb, "brand": case.get("brand"), "pincode": staged["pincode"]},
                forbidden_phones, forbidden_addrs,
            )
            new_status = "rescued"
            res_payload = {
                "line1": staged["line1"],
                "landmark": staged.get("landmark", ""),
                "city": staged.get("city", ""),
                "pincode": staged["pincode"],
            }
        elif act == "prepaid":
            tms_res = await self.tms.switch_to_prepaid(ndr_id, awb)
            gen = await self.llm.generate_reply(
                ndr_id, "done_prepaid", lang, redacted_customer_msg,
                {"awb": awb, "brand": case.get("brand")},
                forbidden_phones, forbidden_addrs,
            )
            new_status = "rescued"
            res_payload = {"mode": "prepaid"}
        elif act == "rto":
            tms_res = await self.tms.mark_rto(ndr_id, awb, staged.get("reason", "Customer refused"))
            gen = await self.llm.generate_reply(
                ndr_id, "done_rto", lang, redacted_customer_msg,
                {"awb": awb, "brand": case.get("brand")},
                forbidden_phones, forbidden_addrs,
            )
            new_status = "rto_marked"
            res_payload = {"reason": staged.get("reason", "Customer refused")}
        else:
            raise ValueError(f"Unsupported staged action: {act}")

        msg = self.db.add_message(ndr_id, "ai", gen.reply_redacted, gen.reply_redacted, lang, f"done_{act}", {"tms": tms_res})
        fields: dict[str, Any] = {
            "detected_language": lang,
            "staged_action": None,
            "resolution_action": act,
            "resolution_payload": res_payload,
            "status": new_status,
            "resolved_at": utc_now_iso(),
        }
        if act == "address_update":
            fields["address_line1"] = staged["line1"]
            fields["address_pincode"] = staged["pincode"]
        if act == "prepaid":
            fields["payment_mode"] = "PREPAID"
        updated = self.db.update_case(ndr_id, **fields)
        return {"action": act, "reply": msg, "tms_result": tms_res, "case": updated}

    async def process_no_reply_timeout(self, ndr_id: str) -> dict[str, Any]:
        """Enforce max 1 reminder on no-reply, then escalate to ops desk with zero further spam."""
        case = self.db.get_case(ndr_id)
        if case is None:
            raise KeyError(f"Unknown ndr_id: {ndr_id}")
        if case["opted_out"] or case["human_takeover"] or case["status"] in ("rescued", "rto_marked", "opted_out", "closed_polite", "escalated_ops"):
            return {"action": "noop", "case": case}

        lang = case.get("detected_language") or infer_initial_language(case.get("preferred_language"), case.get("address_city"))
        if case["reminder_count"] == 0:
            forbidden_phones, forbidden_addrs = self._forbidden_pii(case)
            gen = await self.llm.generate_reply(
                ndr_id, "reminder", lang, "[NO_REPLY_TIMEOUT_1]",
                {"awb": case["awb"], "brand": case.get("brand")},
                forbidden_phones, forbidden_addrs,
            )
            msg = self.db.add_message(ndr_id, "ai", gen.reply_redacted, gen.reply_redacted, lang, "reminder")
            updated = self.db.update_case(ndr_id, reminder_count=1)
            return {"action": "reminder_sent", "reply": msg, "case": updated}

        # Already reminded once -> escalate to Gurugram NDR ops desk, NO further message
        updated = self.db.update_case(
            ndr_id,
            status="escalated_ops",
            resolution_action="no_reply",
            resolved_at=utc_now_iso(),
        )
        return {"action": "escalated_ops", "reply": None, "case": updated}
