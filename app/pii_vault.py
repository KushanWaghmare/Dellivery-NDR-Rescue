"""Strict local PII vault: extract/redact phone numbers, addresses, landmarks, and pincodes before any LLM call."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable


class PIILeakBlockedError(RuntimeError):
    """Raised when outbound LLM text still contains raw phone numbers or street addresses."""


PHONE_RE = re.compile(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{9}(?!\d)")
PIN_CANDIDATE_RE = re.compile(r"(?<!\d)(\d{5,7})(?!\d)")

ADDRESS_PATTERNS = [
    # English: "The address is wrong. It is Flat 302, Shanti Apartments, Sector 21, near SBI ATM, pincode 560038"
    # English: "House no is missing. Full address: Plot 9, Lane 4, Shivaji Colony, landmark Government school, 400021"
    re.compile(
        r"(?:it\s+is|full\s+address\s*:?|new\s+address\s*:?|address\s*:)\s*"
        r"(?P<line1>.+?),\s*(?:near|landmark\s*:?|opposite|opp\.?|behind)\s+"
        r"(?P<landmark>[^,]+?)(?:,\s*(?:pincode|pin\s*code|pin)?\s*(?P<pin>\d{4,7}))?\s*$",
        re.IGNORECASE,
    ),
    # Hinglish: "Address galat hai. Flat 302, ..., SBI ATM ke paas, pincode 41102"
    # Hinglish: "Ghar ka number missing tha. B-17, ..., landmark Government school, pin 411021"
    re.compile(
        r"(?:address\s+galat\s+hai\.?|ghar\s+ka\s+number\s+missing\s+tha\.?|naye?\s+pate?\s*:?)\s*"
        r"(?P<line1>.+?),\s*(?:(?P<landmark1>[^,]+?)\s+ke?\s+paas|landmark\s*:?\s+(?P<landmark2>[^,]+?))"
        r"(?:,\s*(?:pincode|pin\s*code|pin)?\s*(?P<pin>\d{4,7}))?\s*$",
        re.IGNORECASE,
    ),
    # Hindi: "पता गलत है। House 14, 2nd Cross, Kamaraj Nagar, SBI ATM के पास, पिनकोड 400021"
    re.compile(
        r"(?:पता\s+गलत\s+है[।.]?)\s*"
        r"(?P<line1>.+?),\s*(?P<landmark>[^,]+?)\s*के\s*पास"
        r"(?:,\s*(?:पिनकोड|पिन\s*कोड|पिन)?\s*(?P<pin>\d{4,7}))?\s*$",
        re.IGNORECASE,
    ),
    # Tamil: "முகவரி தவறு. Flat 302, Shanti Apartments, Sector 21, Government school அருகில், பின்கோடு 641012"
    re.compile(
        r"(?:முகவரி\s+தவறு[।.]?)\s*"
        r"(?P<line1>.+?),\s*(?P<landmark>[^,]+?)\s*அருகில்"
        r"(?:,\s*(?:பின்கோடு|பின்)?\s*(?P<pin>\d{4,7}))?\s*$",
        re.IGNORECASE,
    ),
    # General fallback for ad-hoc free-form addresses containing house/flat/plot/door + landmark marker
    re.compile(
        r"(?P<line1>(?:flat|house|plot|door|shop|h\.?\s*no|d\.?\s*no|[a-z]-\d+|\d+[/-]\d+)[^,]*?(?:,[^,]+?){0,3}),\s*"
        r"(?:(?:near|landmark\s*:?|opposite|behind)\s+(?P<landmark1>[^,]+?)|(?P<landmark2>[^,]+?)\s+(?:ke?\s+paas|के\s*पास|அருகில்))"
        r"(?:,\s*(?:pincode|pin|पिनकोड|பின்கோடு)?\s*(?P<pin>\d{4,7}))?\s*$",
        re.IGNORECASE,
    ),
]


@dataclass
class RedactionResult:
    raw_text: str
    redacted_text: str
    phones_found: list[str] = field(default_factory=list)
    line1: str | None = None
    landmark: str | None = None
    pincode_candidate: str | None = None


def _clean_segment(val: str | None) -> str | None:
    if not val:
        return None
    cleaned = re.sub(r"\s+", " ", val).strip(" .,।:")
    return cleaned if cleaned else None


def extract_and_redact(
    text: str,
    known_phone: str | None = None,
    known_line1: str | None = None,
    known_landmark: str | None = None,
) -> RedactionResult:
    """Extract structured PII locally and replace raw phones/addresses/landmarks/pincodes with tokens."""
    redacted = text
    phones_found: list[str] = []

    # 1. Phone numbers (regex + known customer phone)
    for m in PHONE_RE.findall(redacted):
        phones_found.append(m)
    redacted = PHONE_RE.sub("<PHONE>", redacted)
    if known_phone:
        kp = known_phone.strip()
        if kp and len(kp) >= 7:
            if kp in redacted:
                phones_found.append(kp)
            redacted = redacted.replace(kp, "<PHONE>")

    # 2. Structured address extraction (line1, landmark, pincode_candidate)
    line1: str | None = None
    landmark: str | None = None
    pincode_candidate: str | None = None

    stripped = text.strip()
    for pat in ADDRESS_PATTERNS:
        m = pat.search(stripped)
        if m:
            gd = m.groupdict()
            line1 = _clean_segment(gd.get("line1"))
            lm = gd.get("landmark") or gd.get("landmark1") or gd.get("landmark2")
            landmark = _clean_segment(lm)
            pin = gd.get("pin")
            if pin:
                pincode_candidate = pin.strip()
            break

    # 3. Standalone 5-7 digit pincode candidate (captures 5-digit typos like 40002, 11001, 64101)
    if pincode_candidate is None:
        # Remove phones from search text so phone digits aren't misread as pincode
        no_phone = PHONE_RE.sub(" ", text)
        if known_phone:
            no_phone = no_phone.replace(known_phone.strip(), " ")
        m_pin = PIN_CANDIDATE_RE.search(no_phone)
        if m_pin:
            pincode_candidate = m_pin.group(1)

    # 4. Redact extracted and known address parts (longest first to avoid partial leftovers)
    replacements: list[tuple[str, str]] = []
    if line1:
        replacements.append((line1, "<ADDR_LINE1>"))
    if known_line1 and known_line1.strip():
        replacements.append((known_line1.strip(), "<ADDR_LINE1>"))
    if landmark:
        replacements.append((landmark, "<LANDMARK>"))
    if known_landmark and known_landmark.strip():
        replacements.append((known_landmark.strip(), "<LANDMARK>"))

    for raw_val, token in sorted(replacements, key=lambda pair: len(pair[0]), reverse=True):
        if len(raw_val) >= 3:
            redacted = re.sub(re.escape(raw_val), token, redacted, flags=re.IGNORECASE)

    # Redact pincode candidates (after phone redaction)
    if pincode_candidate:
        redacted = re.sub(rf"(?<!\d){re.escape(pincode_candidate)}(?!\d)", "<PINCODE>", redacted)
    redacted = PIN_CANDIDATE_RE.sub("<PINCODE>", redacted)

    return RedactionResult(
        raw_text=text,
        redacted_text=redacted,
        phones_found=list(dict.fromkeys(phones_found)),
        line1=line1,
        landmark=landmark,
        pincode_candidate=pincode_candidate,
    )


def find_pii_leaks(
    payload_text: str,
    forbidden_phones: Iterable[str] = (),
    forbidden_address_lines: Iterable[str] = (),
) -> list[str]:
    """Return list of leak descriptions found in payload_text (empty list = clean)."""
    leaks: list[str] = []
    if PHONE_RE.search(payload_text):
        leaks.append("raw_indian_phone_pattern")
    for phone in forbidden_phones:
        p = (phone or "").strip()
        if len(p) >= 7 and p in payload_text:
            leaks.append("known_phone")
            break
    low = payload_text.lower()
    for addr in forbidden_address_lines:
        a = (addr or "").strip()
        if len(a) > 5 and a.lower() in low:
            leaks.append("raw_address_line")
            break
    return leaks


def assert_zero_pii(
    payload_text: str,
    forbidden_phones: Iterable[str] = (),
    forbidden_address_lines: Iterable[str] = (),
) -> None:
    """Pre-flight guard ensuring zero phone numbers or raw street addresses reach any LLM call or log."""
    leaks = find_pii_leaks(payload_text, forbidden_phones, forbidden_address_lines)
    if leaks:
        raise PIILeakBlockedError(f"Blocked outbound LLM payload due to PII leak(s): {', '.join(leaks)}")
