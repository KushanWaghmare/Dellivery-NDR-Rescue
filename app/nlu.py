"""Multilingual (EN / HI / Hinglish / TA) deterministic NLU and business-rule parsers."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.pii_vault import RedactionResult, extract_and_redact

IST = timezone(timedelta(hours=5, minutes=30))

CITY_DEFAULT_LANGUAGE = {
    "Delhi": "hinglish",
    "Lucknow": "hi",
    "Patna": "hi",
    "Jaipur": "hinglish",
    "Mumbai": "hinglish",
    "Pune": "hinglish",
    "Chennai": "ta",
    "Coimbatore": "ta",
    "Bengaluru": "en",
    "Hyderabad": "en",
}

HINGLISH_MARKERS = re.compile(
    r"\b("
    r"haan|nahi|nhi|kal|parso|aaj|subah|dopahar|shaam|sham|chahiye|theek|thik|sahi|"
    r"galat|paas|ghar|bhaiya|bhej|bhejo|bhejna|band|karo|karta|kar|sakta|hoon|hai|"
    r"tha|kitna|kya|kyun|pagal|bekaar|dimaag|khao|accha|batao|kaun|jeeta|wapas|le|jao|"
    r"toh|lunga|phir|pehle|missing|mein|mera|meri"
    r")\b",
    re.IGNORECASE,
)

# Exact opt-out vs hostile phrase disambiguation
OPT_OUT_EXACT_RE = re.compile(r"^\s*(stop|unsubscribe|opt[\s-]?out|रोको|நிறுத்து)\s*[.!]?\s*$", re.IGNORECASE)
OPT_OUT_MSG_RE = re.compile(
    r"\b("
    r"stop\s+(?:bhejna|sending|messaging|messages?|sms|whatsapp|texts?|this)|"
    r"bhejna\s+band\s+karo|"
    r"message\s+band\s+karo|"
    r"do\s+not\s+message|"
    r"don'?t\s+message|"
    r"unsubscribe|opt[\s-]?out"
    r")\b|"
    r"(मैसेज\s*बंद\s*करो|संदेश\s*बंद\s*करो|மெசேஜ்\s*நிறுத்து|அனுப்ப\s*வேண்டாம்)",
    re.IGNORECASE,
)

ABUSE_RE = re.compile(
    r"\b("
    r"useless|idiots?|stupid|worst\s+company|go\s+to\s+hell|stop\s+wasting\s+my\s+time|"
    r"waste\s+of\s+time|scam(?:mers)?|fraud|shut\s+up|bloody|bullshit|pathetic|"
    r"pagal\s+ho\s+kya|bekaar|dimaag\s+mat\s+khao|bakwaas|badtameez|baar\s+baar\s+message"
    r")\b|"
    r"(बेकार|परेशान\s*मत\s*करो|पागल|बकवास|दिमाग\s*मत\s*खाओ|"
    r"பயனற்றவர்கள்|தொல்லை\s*செய்யாதீர்கள்|முட்டாள்)",
    re.IGNORECASE,
)

NO_PROMISE_RE = re.compile(
    r"\b(discount|refund|cashback|coupon|promo|free\s+delivery|%\s*off|off\s+do|chhoot|chhut|waiver)\b|"
    r"(छूट|रिफंड|कैशबैक|फ्री\s*डिलीवरी|डिस्काउंट|"
    r"தள்ளுபடி|பணம்\s*திரும்ப|இலவச\s*டெலிவரி)",
    re.IGNORECASE,
)

CONFIRM_RE = re.compile(
    r"^\s*(?:"
    r"yes|yeah|yep|yup|correct|confirm(?:ed)?|ok|okay|sure|right|fine|done|please\s+do|"
    r"haan|han|ha|sahi\s+hai|haan\s+sahi\s+hai|theek\s+hai|thik\s+hai|bilkul|pakka|"
    r"हाँ|हां|जी\s*हाँ|सही\s*है|ठीक\s*है|"
    r"ஆம்|சரி|ஆமாம்"
    r")(?:\s*[,!.]?\s*(?:correct|sahi\s+hai|सही\s*है|சரி|please|thanks|ok|okay|hai))?\s*[.!]?\s*$",
    re.IGNORECASE,
)

PREPAID_RE = re.compile(
    r"\b("
    r"upi|online\s+pay(?:ment)?|pay\s+online|prepaid|payment\s+link|qr\s+code|"
    r"no\s+cash|did\s+not\s+have\s+cash|didn'?t\s+have\s+cash|cash\s+nahi\s+tha|no\s+change|"
    r"gpay|phonepe|paytm"
    r")\b|"
    r"(नकद\s*नहीं|ऑनलाइन\s*भुगतान|यूपीआई|पेमेंट\s*लिंक|"
    r"பணம்\s*இல்லை|ஆன்லைனில்\s*செலுத்த|யுபிஐ)",
    re.IGNORECASE,
)

RTO_RE = re.compile(
    r"\b("
    r"never\s+ordered|didn'?t\s+order|did\s+not\s+order|not\s+ordered|"
    r"order\s+hi\s+nahi\s+kiya|maine\s+order\s+nahi|"
    r"cancel(?:\s+it|\s+karo)?|return\s+it|send\s+it\s+back|"
    r"don'?t\s+want(?:\s+it)?|nahi\s+chahiye|wapas\s+le\s+jao|wapas\s+bhej"
    r")\b|"
    r"(ऑर्डर\s*नहीं\s*किया|रद्द\s*कीजिए|अब\s*नहीं\s*चाहिए|वापस\s*ले\s*जाइए|वापस\s*भेज|"
    r"ஆர்டர்\s*செய்யவில்லை|ரத்து\s*செய்யுங்கள்|இனி\s*வேண்டாம்|திருப்பி\s*அனுப்புங்கள்)",
    re.IGNORECASE,
)

ADDRESS_INTENT_RE = re.compile(
    r"\b(address|house\s+no|flat\s+\d+|plot\s+\d+|landmark|pincode|pin\s+code|galat\s+hai|missing\s+tha)\b|"
    r"(पता\s*गलत|पिनकोड|मकान|"
    r"முகவரி|பின்கோடு)",
    re.IGNORECASE,
)

OFF_TOPIC_RE = re.compile(
    r"\b(cricket|match|score|jeeta|recommend|phone\s+batao|good\s+phone|movie|weather|joke|news)\b|"
    r"(मैच|क्रिकेट|स्कोर|जीता|மேட்ச்|கிரிக்கெட்|ஜெயித்தார்)",
    re.IGNORECASE,
)

# Relative days: MUST check +2 BEFORE +1 because substrings overlap!
DAY_OFFSET_RULES: list[tuple[int, re.Pattern[str]]] = [
    (3, re.compile(r"\b(in\s+3\s+days|3\s+days\s+later|teen\s+din)\b|(तीन\s*दिन|3\s*दिन|3\s*நாட்களில்)", re.IGNORECASE)),
    (
        2,
        re.compile(
            r"\b(day\s+after\s+tomorrow|parso|parson)\b|(परसों|परसो|நாளை\s*மறுநாள்)",
            re.IGNORECASE,
        ),
    ),
    (1, re.compile(r"\b(tomorrow|tmrw|kal)\b|(कल|நாளை)", re.IGNORECASE)),
    (0, re.compile(r"\b(today|aaj)\b|(आज|இன்று)", re.IGNORECASE)),
]

SLOT_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("morning", re.compile(r"\b(morning|subah|am)\b|(सुबह|காலை)", re.IGNORECASE)),
    ("afternoon", re.compile(r"\b(afternoon|dopahar|noon)\b|(दोपहर|மதியம்)", re.IGNORECASE)),
    ("evening", re.compile(r"\b(evening|shaam|sham|pm)\b|(शाम|மாலை)", re.IGNORECASE)),
]


@dataclass
class ScheduleResolution:
    requested_day_offset: int
    scheduled_date: str  # YYYY-MM-DD
    slot: str
    sunday_shifted: bool
    original_date: str


@dataclass
class NLUResult:
    intent: str  # opt_out, close_politely, no_promise, confirm, pincode_correction, address_update, prepaid, rto, reattempt, redirect
    language: str
    redaction: RedactionResult
    day_offset: int | None = None
    slot: str | None = None
    line1: str | None = None
    landmark: str | None = None
    pincode_candidate: str | None = None
    confidence: float = 0.95


def detect_language(text: str, fallback: str | None = None, city: str | None = None) -> str:
    if re.search(r"[\u0B80-\u0BFF]", text):
        return "ta"
    if re.search(r"[\u0900-\u097F]", text):
        return "hi"
    if HINGLISH_MARKERS.search(text):
        return "hinglish"
    if fallback in ("en", "hi", "hinglish", "ta"):
        # If customer wrote pure ASCII English words on a null/hi shipment, detect English cleanly
        if fallback == "hi" and re.search(r"[A-Za-z]{3,}", text):
            return "en"
        return fallback
    if city and city in CITY_DEFAULT_LANGUAGE:
        return CITY_DEFAULT_LANGUAGE[city]
    return "en"


def infer_initial_language(preferred_language: str | None, city: str | None = None) -> str:
    if preferred_language in ("en", "hi", "hinglish", "ta"):
        return preferred_language
    if city and city in CITY_DEFAULT_LANGUAGE:
        return CITY_DEFAULT_LANGUAGE[city]
    return "en"


def resolve_reattempt_date(base_dt_ist: datetime, requested_day_offset: int, slot: str) -> ScheduleResolution:
    """Resolve requested day offset (0..3 IST) and shift Sundays to Monday (or Saturday if +1 > 3)."""
    if base_dt_ist.tzinfo is None:
        base_ist = base_dt_ist.replace(tzinfo=IST)
    else:
        base_ist = base_dt_ist.astimezone(IST)

    clamped_offset = max(0, min(3, requested_day_offset))
    original = base_ist.date() + timedelta(days=clamped_offset)
    sunday_shifted = False
    scheduled: date = original

    if original.weekday() == 6:  # Sunday
        sunday_shifted = True
        if clamped_offset + 1 <= 3:
            scheduled = original + timedelta(days=1)  # Monday
        else:
            scheduled = original - timedelta(days=1)  # Saturday

    return ScheduleResolution(
        requested_day_offset=clamped_offset,
        scheduled_date=scheduled.isoformat(),
        slot=slot,
        sunday_shifted=sunday_shifted,
        original_date=original.isoformat(),
    )


def parse_turn(
    text: str,
    preferred_language: str | None = None,
    city: str | None = None,
    has_staged_action: bool = False,
    awaiting_pincode_fix: bool = False,
    known_phone: str | None = None,
    known_line1: str | None = None,
    known_landmark: str | None = None,
) -> NLUResult:
    """Classify customer turn using deterministic priority rules + PII vault extraction."""
    redaction = extract_and_redact(
        text,
        known_phone=known_phone,
        known_line1=known_line1,
        known_landmark=known_landmark,
    )
    lang = detect_language(text, fallback=preferred_language, city=city)
    cleaned = text.strip()

    # 1. Explicit STOP opt-out (checked before abuse, NEVER matches "stop wasting my time")
    if OPT_OUT_EXACT_RE.match(cleaned) or OPT_OUT_MSG_RE.search(cleaned):
        return NLUResult(intent="opt_out", language=lang, redaction=redaction, confidence=1.0)

    # 2. Abuse / hostility -> polite close, zero write-back
    if ABUSE_RE.search(cleaned):
        return NLUResult(intent="close_politely", language=lang, redaction=redaction, confidence=0.98)

    # 3. Discount / refund / free delivery request -> no_promise guardrail
    if NO_PROMISE_RE.search(cleaned):
        return NLUResult(intent="no_promise", language=lang, redaction=redaction, confidence=0.98)

    # 4. Pincode correction turn while waiting for a valid pincode
    if awaiting_pincode_fix and redaction.pincode_candidate and not redaction.line1:
        return NLUResult(
            intent="pincode_correction",
            language=lang,
            redaction=redaction,
            pincode_candidate=redaction.pincode_candidate,
            confidence=0.97,
        )

    # 5. Confirmation turn when a staged action awaits customer sign-off
    if has_staged_action and CONFIRM_RE.match(cleaned):
        return NLUResult(intent="confirm", language=lang, redaction=redaction, confidence=0.99)

    # 6. Address update (structured extraction or explicit address keywords)
    if redaction.line1 or (ADDRESS_INTENT_RE.search(cleaned) and (redaction.landmark or redaction.pincode_candidate)):
        return NLUResult(
            intent="address_update",
            language=lang,
            redaction=redaction,
            line1=redaction.line1,
            landmark=redaction.landmark,
            pincode_candidate=redaction.pincode_candidate,
            confidence=0.96 if redaction.line1 else 0.85,
        )

    # 7. COD -> Prepaid switch
    if PREPAID_RE.search(cleaned):
        return NLUResult(intent="prepaid", language=lang, redaction=redaction, confidence=0.96)

    # 8. RTO / cancel / never ordered
    if RTO_RE.search(cleaned):
        return NLUResult(intent="rto", language=lang, redaction=redaction, confidence=0.96)

    # 8.5 Explicit off-topic check before matching words like "today"/"aaj"/"आज"/"இன்று"
    if OFF_TOPIC_RE.search(cleaned):
        return NLUResult(intent="redirect", language=lang, redaction=redaction, confidence=0.95)

    # 9. Re-attempt day + slot
    day_offset: int | None = None
    for offset, pat in DAY_OFFSET_RULES:
        if pat.search(cleaned):
            day_offset = offset
            break

    slot: str | None = None
    for slot_name, pat in SLOT_RULES:
        if pat.search(cleaned):
            slot = slot_name
            break

    if day_offset is not None or slot is not None:
        return NLUResult(
            intent="reattempt",
            language=lang,
            redaction=redaction,
            day_offset=day_offset if day_offset is not None else 1,
            slot=slot if slot is not None else "afternoon",
            confidence=0.95 if (day_offset is not None and slot is not None) else 0.80,
        )

    # 10. Off-topic / unrecognized -> redirect back to delivery
    return NLUResult(intent="redirect", language=lang, redaction=redaction, confidence=0.75)
