"""Runtime configuration loaded from environment and optional .env file."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env", override=False)


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return float(raw)


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


@dataclass(frozen=True)
class Settings:
    tms_mode: str = "live"
    tms_base_url: str = "https://d2fx6o52qv8n2b.cloudfront.net"
    tms_api_key: str = ""
    tms_tenant_name: str = "dellivery-ndr-pilot"
    tms_rate_limit_per_min: int = 25

    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash-lite"

    db_path: str = str(PROJECT_ROOT / "ndr_rescue.db")
    ndr_events_path: str = "/home/antigravity/upload/ndr_events.jsonl"
    sample_conversations_path: str = "/home/antigravity/upload/sample_conversations.jsonl"

    usd_to_inr: float = 86.0
    gemini_input_usd_per_1m: float = 0.10
    gemini_output_usd_per_1m: float = 0.40
    whatsapp_utility_inr_per_session: float = 0.80
    infra_inr_per_conversation: float = 0.15
    avg_rto_savings_inr: float = 175.0
    max_cost_per_rescue_inr: float = 10.0
    baseline_rto_pct: float = 31.0

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            tms_mode=os.getenv("TMS_MODE", "live").strip().lower(),
            tms_base_url=os.getenv("TMS_BASE_URL", "https://d2fx6o52qv8n2b.cloudfront.net").rstrip("/"),
            tms_api_key=os.getenv("TMS_API_KEY", "").strip(),
            tms_tenant_name=os.getenv("TMS_TENANT_NAME", "dellivery-ndr-pilot").strip(),
            tms_rate_limit_per_min=_int_env("TMS_RATE_LIMIT_PER_MIN", 25),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash-lite").strip(),
            db_path=os.getenv("DB_PATH", str(PROJECT_ROOT / "ndr_rescue.db")).strip(),
            ndr_events_path=os.getenv("NDR_EVENTS_PATH", "/home/antigravity/upload/ndr_events.jsonl").strip(),
            sample_conversations_path=os.getenv(
                "SAMPLE_CONVERSATIONS_PATH", "/home/antigravity/upload/sample_conversations.jsonl"
            ).strip(),
            usd_to_inr=_float_env("USD_TO_INR", 86.0),
            gemini_input_usd_per_1m=_float_env("GEMINI_INPUT_USD_PER_1M", 0.10),
            gemini_output_usd_per_1m=_float_env("GEMINI_OUTPUT_USD_PER_1M", 0.40),
            whatsapp_utility_inr_per_session=_float_env("WHATSAPP_UTILITY_INR_PER_SESSION", 0.80),
            infra_inr_per_conversation=_float_env("INFRA_INR_PER_CONVERSATION", 0.15),
            avg_rto_savings_inr=_float_env("AVG_RTO_SAVINGS_INR", 175.0),
            max_cost_per_rescue_inr=_float_env("MAX_COST_PER_RESCUE_INR", 10.0),
            baseline_rto_pct=_float_env("BASELINE_RTO_PCT", 31.0),
        )
