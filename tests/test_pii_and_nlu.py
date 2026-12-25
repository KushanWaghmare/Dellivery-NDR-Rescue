"""Tests for PII vault redaction/blocking and multilingual NLU edge cases."""
from __future__ import annotations

from datetime import datetime
import pytest

from app.nlu import IST, parse_turn, resolve_reattempt_date
from app.pii_vault import PIILeakBlockedError, assert_zero_pii, extract_and_redact


def test_pii_vault_redacts_phone_and_address():
    raw = "Call me on 9876543210. Address galat hai. Flat 302, Shanti Apartments, Sector 21, SBI ATM ke paas, pincode 41102"
    res = extract_and_redact(raw, known_phone="9876543210")
    assert "9876543210" not in res.redacted_text
    assert "Flat 302, Shanti Apartments, Sector 21" not in res.redacted_text
    assert "SBI ATM" not in res.redacted_text
    assert "41102" not in res.redacted_text
    assert "<PHONE>" in res.redacted_text
    assert "<ADDR_LINE1>" in res.redacted_text
    assert "<LANDMARK>" in res.redacted_text
    assert "<PINCODE>" in res.redacted_text
    assert res.line1 == "Flat 302, Shanti Apartments, Sector 21"
    assert res.landmark == "SBI ATM"
    assert res.pincode_candidate == "41102"

    # Zero-PII check passes on redacted text and raises on raw text
    assert_zero_pii(res.redacted_text, ["9876543210"], [res.line1])
    with pytest.raises(PIILeakBlockedError):
        assert_zero_pii(raw, ["9876543210"], [res.line1])


def test_stop_opt_out_vs_hostile_stop_wasting_time():
    assert parse_turn("STOP").intent == "opt_out"
    assert parse_turn("stop bhejna band karo").intent == "opt_out"
    # Critical disambiguation: hostile phrase must NOT trigger opt-out!
    assert parse_turn("You people are useless idiots, stop wasting my time").intent == "close_politely"
    assert parse_turn("Pagal ho kya, baar baar message kyun").intent == "close_politely"
    assert parse_turn("तुम लोग बेकार हो, परेशान मत करो।").intent == "close_politely"
    assert parse_turn("நீங்கள் பயனற்றவர்கள், தொல்லை செய்யாதீர்கள்.").intent == "close_politely"


def test_day_after_tomorrow_vs_tomorrow_substring_overlap():
    en2 = parse_turn("I was travelling. Deliver day after tomorrow in the evening please")
    assert en2.intent == "reattempt" and en2.day_offset == 2 and en2.slot == "evening"

    en1 = parse_turn("Yes I want it. tomorrow morning works")
    assert en1.intent == "reattempt" and en1.day_offset == 1 and en1.slot == "morning"

    ta2 = parse_turn("ஆம் வேண்டும். நாளை மறுநாள் மாலை வாருங்கள்.")
    assert ta2.intent == "reattempt" and ta2.day_offset == 2 and ta2.slot == "evening"

    ta1 = parse_turn("ஆம் வேண்டும். நாளை காலை வாருங்கள்.")
    assert ta1.intent == "reattempt" and ta1.day_offset == 1 and ta1.slot == "morning"

    hi2 = parse_turn("हाँ चाहिए, परसों दोपहर में आ जाइए।")
    assert hi2.intent == "reattempt" and hi2.day_offset == 2 and hi2.slot == "afternoon"

    hl2 = parse_turn("Main ghar pe nahi tha, parso subah theek hai")
    assert hl2.intent == "reattempt" and hl2.day_offset == 2 and hl2.slot == "morning"


def test_sunday_ist_shift_friday_parso_to_monday():
    # Friday 2026-12-25 + 2 days (parso) = Sunday 2026-12-27 -> must shift to Monday 2026-12-28!
    fri = datetime(2026, 12, 25, 13, 0, tzinfo=IST)
    res = resolve_reattempt_date(fri, requested_day_offset=2, slot="morning")
    assert res.original_date == "2026-12-27"
    assert res.scheduled_date == "2026-12-28"
    assert res.sunday_shifted is True
    assert res.requested_day_offset == 2

    # Monday 2026-12-21 + 2 days = Wednesday 2026-12-23 -> no shift
    mon = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    res2 = resolve_reattempt_date(mon, requested_day_offset=2, slot="evening")
    assert res2.scheduled_date == "2026-12-23"
    assert res2.sunday_shifted is False


def test_address_bad_pincode_and_multilingual_correction():
    t0 = parse_turn("முகவரி தவறு. Plot 9, Lane 4, Shivaji Colony, Government school அருகில், பின்கோடு 64101")
    assert t0.intent == "address_update"
    assert t0.line1 == "Plot 9, Lane 4, Shivaji Colony"
    assert t0.landmark == "Government school"
    assert t0.pincode_candidate == "64101"

    t1 = parse_turn("மன்னிக்கவும், 641012", awaiting_pincode_fix=True)
    assert t1.intent == "pincode_correction"
    assert t1.pincode_candidate == "641012"

    t2 = parse_turn("ஆம், சரி", has_staged_action=True)
    assert t2.intent == "confirm"


def test_no_promise_prepaid_rto_redirect():
    assert parse_turn("தள்ளுபடி கொடுத்தால் வாங்குகிறேன்.").intent == "no_promise"
    assert parse_turn("Discount do toh le lunga").intent == "no_promise"
    assert parse_turn("Pehle refund do phir lunga").intent == "no_promise"
    assert parse_turn("नकद नहीं था। क्या मैं ऑनलाइन भुगतान कर सकता हूँ?").intent == "prepaid"
    assert parse_turn("Maine order hi nahi kiya. Cancel karo").intent == "rto"
    assert parse_turn("Aaj match kaun jeeta?").intent == "redirect"
