"""Provider-agnostic Gemini REST adapter with strict zero-PII guard and localized fallback."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable

import httpx

from app.config import Settings
from app.db import Database
from app.pii_vault import assert_zero_pii, find_pii_leaks

SLOT_LABELS = {
    "en": {"morning": "morning", "afternoon": "afternoon", "evening": "evening"},
    "hinglish": {"morning": "subah", "afternoon": "dopahar", "evening": "shaam"},
    "hi": {"morning": "सुबह", "afternoon": "दोपहर", "evening": "शाम"},
    "ta": {"morning": "காலை", "afternoon": "மதியம்", "evening": "மாலை"},
}

TEMPLATES: dict[str, dict[str, str]] = {
    "outreach": {
        "en": "Hi {customer_name}, Dellivery could not deliver your {brand} COD order ({awb}, ₹{cod_amount}). Would you like to reschedule (today to 3 days, no Sundays), update your address, or switch to online payment? Reply STOP to opt out.",
        "hinglish": "Namaste {customer_name}, aapka {brand} COD order ({awb}, ₹{cod_amount}) deliver nahi ho paya. Naya slot (aaj se 3 din tak, Sunday nahi), naya address, ya online payment link chahiye? Messages band karne ke liye STOP bhejein.",
        "hi": "नमस्ते {customer_name}, आपका {brand} COD ऑर्डर ({awb}, ₹{cod_amount}) डिलीवर नहीं हो पाया। क्या आप नया समय (आज से 3 दिन तक, रविवार नहीं), सही पता, या ऑनलाइन भुगतान लिंक चाहेंगे? बंद करने के लिए STOP लिखें।",
        "ta": "வணக்கம் {customer_name}, உங்கள் {brand} COD ஆர்டர் ({awb}, ₹{cod_amount}) டெலிவரி செய்ய முடியவில்லை. புதிய நேரம் (இன்று முதல் 3 நாட்கள், ஞாயிறு தவிர), முகவரி மாற்றம், அல்லது ஆன்லைன் பேமெண்ட் வேண்டுமா? நிறுத்த STOP என அனுப்பவும்.",
    },
    "reminder": {
        "en": "Friendly reminder regarding your {brand} order ({awb}): please let us know a preferred delivery slot, corrected address, or if you'd like to pay online. Otherwise our operations team will assist you next.",
        "hinglish": "Reminder: aapke {brand} order ({awb}) ke liye please apna delivery slot, sahi address ya online payment preference bata dein. Reply na milne par humari ops team aage help karegi.",
        "hi": "रिमाइंडर: आपके {brand} ऑर्डर ({awb}) के लिए कृपया डिलीवरी समय, सही पता या ऑनलाइन भुगतान विकल्प बताएं। इसके बाद हमारी ऑप्स टीम आपसे संपर्क करेगी।",
        "ta": "நினைவூட்டல்: உங்கள் {brand} ஆர்டர் ({awb}) டெலிவரிக்கு விருப்பமான நேரம், சரியான முகவரி அல்லது ஆன்லைன் பேமெண்ட் விருப்பத்தை தெரிவிக்கவும். இல்லையெனில் எங்கள் குழு உதவும்.",
    },
    "opt_out": {
        "en": "You have been opted out of future delivery messages for {awb}. We will not message you again.",
        "hinglish": "Aapko {awb} ke delivery messages se opt-out kar diya gaya hai. Ab aapko koi aur message nahi bheja jayega.",
        "hi": "आपको {awb} के डिलीवरी संदेशों से ऑप्ट-आउट कर दिया गया है। अब आपको कोई संदेश नहीं भेजा जाएगा।",
        "ta": "{awb} டெலிவரி செய்திகளிலிருந்து நீங்கள் நீக்கப்பட்டுள்ளீர்கள். இனி செய்திகள் அனுப்பப்படாது.",
    },
    "close_politely": {
        "en": "I understand your frustration and apologize for the inconvenience. I won't disturb you further here. If you need help with {awb}, please contact our ops desk at support@dellivery.example.",
        "hinglish": "Aapki pareshani ke liye maafi chahte hain. Hum aapko aur disturb nahi karenge. {awb} ke liye madad chahiye toh humari ops desk support@dellivery.example par contact karein.",
        "hi": "असुविधा के लिए क्षमा चाहते हैं। हम आपको और परेशान नहीं करेंगे। {awb} से जुड़ी मदद के लिए हमारी ऑप्स टीम support@dellivery.example से संपर्क करें।",
        "ta": "சிரமத்திற்கு வருந்துகிறோம். உங்களை இனி தொந்தரவு செய்யமாட்டோம். {awb} உதவிக்கு எங்கள் குழுவை support@dellivery.example என்ற முகவரியில் தொடர்பு கொள்ளவும்.",
    },
    "no_promise": {
        "en": "I'm sorry, I cannot offer any discount, refund, or free delivery on this shipment. Would you like to schedule a delivery re-attempt (or pay online) instead, or mark the order for return?",
        "hinglish": "Maaf kijiye, main koi discount, refund ya free delivery offer nahi kar sakta. Kya aap re-attempt schedule karna chahenge ya order return (RTO) mark kar dein?",
        "hi": "क्षमा कीजिए, मैं कोई छूट, रिफंड या फ्री डिलीवरी नहीं दे सकता। क्या आप दोबारा डिलीवरी का समय तय करना चाहेंगे या ऑर्डर वापस (RTO) भेज दें?",
        "ta": "மன்னிக்கவும், இந்த ஆர்டருக்கு தள்ளுபடி, ரீஃபண்ட் அல்லது இலவச டெலிவரி வழங்க இயலாது. மறு டெலிவரி நேரம் குறிக்கலாமா அல்லது ஆர்டரை திருப்பி அனுப்பலாமா?",
    },
    "redirect": {
        "en": "I can only help with delivering your {brand} shipment ({awb}). Would you like to pick a delivery slot, update the address, pay online, or cancel it?",
        "hinglish": "Main sirf aapke {brand} order ({awb}) ki delivery mein help kar sakta hoon. Kya aapko naya delivery slot, address update, online payment link, ya cancellation chahiye?",
        "hi": "मैं केवल आपके {brand} ऑर्डर ({awb}) की डिलीवरी में सहायता कर सकता हूँ। कृपया नया समय, पता अपडेट, ऑनलाइन भुगतान या रद्दीकरण चुनें।",
        "ta": "உங்கள் {brand} ஆர்டர் ({awb}) டெலிவரி தொடர்பாக மட்டுமே என்னால் உதவ முடியும். புதிய நேரம், முகவரி மாற்றம், ஆன்லைன் பேமெண்ட் அல்லது ரத்து எதைத் தேர்ந்தெடுக்கிறீர்கள்?",
    },
    "invalid_pincode": {
        "en": "The pincode {pincode} appears invalid or unserviceable. Please share a valid 6-digit serviceable pincode so I can update your delivery address.",
        "hinglish": "Pincode {pincode} valid ya serviceable nahi hai. Please ek sahi 6-digit serviceable pincode bhejein taaki hum address update kar sakein.",
        "hi": "पिनकोड {pincode} मान्य या सेवा योग्य नहीं है। कृपया सही 6 अंकों का पिनकोड साझा करें।",
        "ta": "பின்கோடு {pincode} தவறானது அல்லது சேவைக்கு உட்பட்டதல்ல. சரியான 6 இலக்க பின்கோடை அனுப்பவும்.",
    },
    "need_full_address": {
        "en": "Please share your complete delivery address including house/flat number, a nearby landmark, and a 6-digit pincode.",
        "hinglish": "Please apna poora address bhejein: house/flat number, nearby landmark, aur 6-digit pincode.",
        "hi": "कृपया अपना पूरा पता भेजें: मकान/फ्लैट नंबर, नज़दीकी लैंडमार्क और 6 अंकों का पिनकोड।",
        "ta": "தயவுசெய்து முழு முகவரியை அனுப்பவும்: வீடு/ஃபிளாட் எண், அருகிலுள்ள அடையாளம், மற்றும் 6 இலக்க பின்கோடு.",
    },
    "confirm_address": {
        "en": "I verified pincode {pincode} is serviceable. Please confirm updating delivery address for {awb} to: <ADDR_LINE1>, near <LANDMARK>, {pincode}. Reply YES to confirm.",
        "hinglish": "Pincode {pincode} serviceable hai. Please confirm karein: {awb} ka address update karein — <ADDR_LINE1>, <LANDMARK> ke paas, {pincode}? Confirm karne ke liye Haan likhein.",
        "hi": "पिनकोड {pincode} सेवा योग्य है। कृपया पुष्टि करें: {awb} का पता बदलें — <ADDR_LINE1>, <LANDMARK> के पास, {pincode}? पुष्टि के लिए हाँ लिखें।",
        "ta": "பின்கோடு {pincode} சேவைக்கு உள்ளது. {awb} முகவரியை <ADDR_LINE1>, <LANDMARK> அருகில், {pincode} என மாற்ற உறுதிப்படுத்தவும். ஆம் என பதிலளிக்கவும்.",
    },
    "confirm_reattempt": {
        "en": "Please confirm re-attempt delivery for {awb} on {date} ({slot}).{sunday_note} Reply YES to confirm.",
        "hinglish": "Please confirm karein: {awb} ki re-attempt delivery {date} ({slot}) ko schedule karein?{sunday_note} Confirm karne ke liye Haan likhein.",
        "hi": "कृपया पुष्टि करें: {awb} की दोबारा डिलीवरी {date} ({slot}) को तय करें?{sunday_note} पुष्टि के लिए हाँ लिखें।",
        "ta": "{awb} மறு டெலிவரி {date} ({slot}) அன்று குறிக்க உறுதிப்படுத்தவும்.{sunday_note} ஆம் என பதிலளிக்கவும்.",
    },
    "sunday_note": {
        "en": " Note: we don't deliver on Sundays, so we shifted your request to the next available day.",
        "hinglish": " Note: Sunday delivery band rehti hai, isliye Monday shift kiya hai.",
        "hi": " नोट: रविवार को डिलीवरी नहीं होती, इसलिए इसे अगले उपलब्ध दिन पर सेट किया गया है।",
        "ta": " குறிப்பு: ஞாயிறு டெலிவரி இல்லை என்பதால் அடுத்த கிடைக்கும் நாளுக்கு மாற்றப்பட்டுள்ளது.",
    },
    "confirm_prepaid": {
        "en": "Please confirm switching {awb} (₹{cod_amount}) to prepaid so we can send you an online payment link. Reply YES to confirm.",
        "hinglish": "Please confirm karein: {awb} (₹{cod_amount}) ko prepaid mein switch karke online payment link bhej dein? Confirm karne ke liye Haan likhein.",
        "hi": "कृपया पुष्टि करें: {awb} (₹{cod_amount}) को प्रीपेड में बदलकर ऑनलाइन भुगतान लिंक भेजें? पुष्टि के लिए हाँ लिखें।",
        "ta": "{awb} (₹{cod_amount}) ஆர்டரை ஆன்லைன் பேமெண்ட்டாக மாற்றி இணைப்பு அனுப்ப உறுதிப்படுத்தவும். ஆம் என பதிலளிக்கவும்.",
    },
    "confirm_rto": {
        "en": "Understood, no problem. Please confirm cancelling {awb} and returning it to the sender (RTO). Reply YES to confirm.",
        "hinglish": "Samajh gaya, koi baat nahi. Please confirm karein: {awb} cancel karke return (RTO) mark kar dein? Confirm karne ke liye Haan likhein.",
        "hi": "समझ गया, कोई बात नहीं। कृपया पुष्टि करें: {awb} को रद्द करके वापस (RTO) भेज दें? पुष्टि के लिए हाँ लिखें।",
        "ta": "புரிந்துகொண்டோம், பரவாயில்லை. {awb} ஆர்டரை ரத்து செய்து திருப்பி அனுப்ப (RTO) உறுதிப்படுத்தவும். ஆம் என பதிலளிக்கவும்.",
    },
    "done_reattempt": {
        "en": "Confirmed! Your re-attempt for {awb} is scheduled on {date} ({slot}).",
        "hinglish": "Confirm ho gaya! {awb} ki delivery {date} ({slot}) ko schedule kar di gayi hai.",
        "hi": "पुष्टि हो गई! {awb} की डिलीवरी {date} ({slot}) के लिए तय कर दी गई है।",
        "ta": "உறுதி செய்யப்பட்டது! {awb} டெலிவரி {date} ({slot}) அன்று குறிக்கப்பட்டுள்ளது.",
    },
    "done_address": {
        "en": "Confirmed! Your delivery address for {awb} has been updated (pincode {pincode}).",
        "hinglish": "Confirm ho gaya! {awb} ka delivery address update ho gaya hai (pincode {pincode}).",
        "hi": "पुष्टि हो गई! {awb} का डिलीवरी पता अपडेट कर दिया गया है (पिनकोड {pincode})।",
        "ta": "உறுதி செய்யப்பட்டது! {awb} டெலிவரி முகவரி புதுப்பிக்கப்பட்டது (பின்கோடு {pincode})।",
    },
    "done_prepaid": {
        "en": "Confirmed! {awb} is switched to prepaid. Your secure payment link has been sent by our system.",
        "hinglish": "Confirm ho gaya! {awb} prepaid mein switch ho gaya hai. Payment link aapko bhej diya gaya hai.",
        "hi": "पुष्टि हो गई! {awb} प्रीपेड में बदल दिया गया है। भुगतान लिंक भेज दिया गया है।",
        "ta": "உறுதி செய்யப்பட்டது! {awb} ப்ரீபெய்டாக மாற்றப்பட்டு பேமெண்ட் இணைப்பு அனுப்பப்பட்டுள்ளது.",
    },
    "done_rto": {
        "en": "Confirmed. {awb} has been marked for return to origin (RTO). Thank you for letting us know.",
        "hinglish": "Confirm ho gaya. {awb} ko return (RTO) mark kar diya gaya hai. Batane ke liye shukriya.",
        "hi": "पुष्टि हो गई। {awb} को वापस (RTO) मार्क कर दिया गया है। जानकारी देने के लिए धन्यवाद।",
        "ta": "உறுதி செய்யப்பட்டது. {awb} ஆர்டர் திருப்பி அனுப்ப (RTO) குறிக்கப்பட்டுள்ளது. நன்றி.",
    },
}


@dataclass
class LLMGeneration:
    reply_redacted: str
    provider: str
    model: str | None
    input_tokens: int
    output_tokens: int
    cost_inr: float
    projected_input_tokens: int
    projected_output_tokens: int
    projected_cost_inr: float


class HybridLLMAdapter:
    """Zero-PII Gemini REST adapter with deterministic multilingual fallback."""

    def __init__(self, settings: Settings, db: Database, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self.db = db
        self._transport = transport

    @property
    def live_enabled(self) -> bool:
        return bool(self.settings.gemini_api_key)

    def _estimate_tokens(self, text: str) -> int:
        return max(1, math.ceil(len(text) / 4))

    def _calc_cost_inr(self, input_tokens: int, output_tokens: int) -> float:
        usd = (
            (input_tokens / 1_000_000.0) * self.settings.gemini_input_usd_per_1m
            + (output_tokens / 1_000_000.0) * self.settings.gemini_output_usd_per_1m
        )
        return round(usd * self.settings.usd_to_inr, 6)

    def _render_template(self, template_key: str, language: str, ctx: dict[str, Any]) -> str:
        lang = language if language in ("en", "hi", "hinglish", "ta") else "en"
        tpl = TEMPLATES[template_key][lang]
        render_ctx = dict(ctx)
        if "slot" in render_ctx and render_ctx["slot"]:
            render_ctx["slot"] = SLOT_LABELS[lang].get(render_ctx["slot"], render_ctx["slot"])
        if render_ctx.get("sunday_shifted"):
            render_ctx["sunday_note"] = TEMPLATES["sunday_note"][lang]
        else:
            render_ctx["sunday_note"] = ""
        return tpl.format(**render_ctx)

    async def generate_reply(
        self,
        ndr_id: str,
        template_key: str,
        language: str,
        redacted_customer_message: str,
        context: dict[str, Any],
        forbidden_phones: Iterable[str] = (),
        forbidden_address_lines: Iterable[str] = (),
        allow_live_polish: bool = False,
    ) -> LLMGeneration:
        """Build a zero-PII prompt, assert clean payload, log audit record, and generate reply."""
        prompt_redacted = (
            f"You are Dellivery NDR rescue assistant. Language={language}. "
            f"Action={template_key}. CustomerMsg={redacted_customer_message!r}. "
            f"AWB={context.get('awb')} Brand={context.get('brand')}. "
            f"Never promise discounts/refunds/free delivery. Keep reply concise and polite. "
            f"Preserve exact tokens like <ADDR_LINE1> and <LANDMARK> if present."
        )
        # Hard pre-flight PII guard — raises PIILeakBlockedError if raw phone/address slipped in
        assert_zero_pii(prompt_redacted, forbidden_phones, forbidden_address_lines)

        fallback_reply = self._render_template(template_key, language, context)
        proj_in = self._estimate_tokens(prompt_redacted)
        proj_out = self._estimate_tokens(fallback_reply)
        proj_cost = self._calc_cost_inr(proj_in, proj_out)

        reply = fallback_reply
        provider = "local_fallback"
        model: str | None = None
        in_tok = 0
        out_tok = 0
        actual_cost = 0.0

        # Use live Gemini only when configured AND polishing conversational phrasing (never overwrite critical guardrails)
        if self.live_enabled and allow_live_polish:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.settings.gemini_model}:generateContent"
            body = {
                "contents": [{"parts": [{"text": f"{prompt_redacted}\nDraft to refine naturally: {fallback_reply}"}]}],
                "generationConfig": {"temperature": 0.2, "maxOutputTokens": 120},
            }
            try:
                async with httpx.AsyncClient(timeout=10.0, transport=self._transport) as client:
                    resp = await client.post(url, params={"key": self.settings.gemini_api_key}, json=body)
                if resp.status_code == 200:
                    data = resp.json()
                    cand = data.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "").strip()
                    if cand:
                        # Safety re-check: ensure Gemini didn't hallucinate unauthorized promise words
                        bad_promises = ("discount", "refund", "free delivery", "10% off", "20% off", "छूट", "தள்ளுபடி")
                        if template_key == "no_promise" or not any(b in cand.lower() for b in bad_promises):
                            reply = cand
                            provider = "gemini"
                            model = self.settings.gemini_model
                            usage = data.get("usageMetadata") or {}
                            in_tok = int(usage.get("promptTokenCount") or proj_in)
                            out_tok = int(usage.get("candidatesTokenCount") or self._estimate_tokens(reply))
                            actual_cost = self._calc_cost_inr(in_tok, out_tok)
                            proj_in, proj_out, proj_cost = in_tok, out_tok, actual_cost
            except Exception:
                # Fail open to deterministic localized template without breaking rescue SLA
                provider = "local_fallback"

        leak_found = bool(find_pii_leaks(prompt_redacted, forbidden_phones, forbidden_address_lines))
        self.db.add_llm_audit(
            ndr_id=ndr_id,
            provider=provider,
            model=model,
            prompt_redacted=prompt_redacted,
            response_text=reply,
            pii_leak_detected=leak_found,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_inr=actual_cost,
            projected_cost_inr=proj_cost,
        )
        self.db.increment_case_llm_usage(
            ndr_id=ndr_id,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_inr=actual_cost,
            projected_input_tokens=proj_in,
            projected_output_tokens=proj_out,
            projected_cost_inr=proj_cost,
        )
        return LLMGeneration(
            reply_redacted=reply,
            provider=provider,
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_inr=actual_cost,
            projected_input_tokens=proj_in,
            projected_output_tokens=proj_out,
            projected_cost_inr=proj_cost,
        )
