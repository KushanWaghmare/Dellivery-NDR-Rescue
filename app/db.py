"""SQLite persistence layer for NDR cases, conversations, TMS write ledger, and LLM PII audit log."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class Database:
    """Thread-safe SQLite repository with WAL mode enabled."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS ndr_cases (
                    ndr_id TEXT PRIMARY KEY,
                    awb TEXT NOT NULL,
                    brand TEXT,
                    reason_code TEXT NOT NULL,
                    courier_remark TEXT,
                    attempt_no INTEGER DEFAULT 1,
                    attempted_at TEXT,
                    payment_mode TEXT DEFAULT 'COD',
                    cod_amount REAL DEFAULT 0,
                    customer_name TEXT,
                    customer_phone TEXT,
                    preferred_language TEXT,
                    detected_language TEXT,
                    address_line1 TEXT,
                    address_city TEXT,
                    address_pincode TEXT,
                    items_json TEXT DEFAULT '[]',
                    source TEXT DEFAULT 'poll',
                    status TEXT DEFAULT 'new',
                    staged_action_json TEXT,
                    address_draft_json TEXT,
                    rejected_pincodes_json TEXT DEFAULT '[]',
                    resolution_action TEXT,
                    resolution_payload_json TEXT,
                    reminder_count INTEGER DEFAULT 0,
                    human_takeover INTEGER DEFAULT 0,
                    opted_out INTEGER DEFAULT 0,
                    first_outreach_at TEXT,
                    resolved_at TEXT,
                    input_tokens INTEGER DEFAULT 0,
                    output_tokens INTEGER DEFAULT 0,
                    projected_input_tokens INTEGER DEFAULT 0,
                    projected_output_tokens INTEGER DEFAULT 0,
                    llm_cost_inr REAL DEFAULT 0,
                    projected_llm_cost_inr REAL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_ndr_cases_awb ON ndr_cases(awb);
                CREATE INDEX IF NOT EXISTS idx_ndr_cases_status ON ndr_cases(status);

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ndr_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    redacted_text TEXT NOT NULL,
                    language TEXT,
                    intent TEXT,
                    metadata_json TEXT DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (ndr_id) REFERENCES ndr_cases(ndr_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_messages_ndr_id ON messages(ndr_id);

                CREATE TABLE IF NOT EXISTS tms_write_log (
                    idempotency_key TEXT PRIMARY KEY,
                    awb TEXT NOT NULL,
                    ndr_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    response_json TEXT,
                    http_status INTEGER,
                    status TEXT NOT NULL,
                    attempts INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_tms_write_ndr ON tms_write_log(ndr_id);
                CREATE INDEX IF NOT EXISTS idx_tms_write_awb ON tms_write_log(awb);

                CREATE TABLE IF NOT EXISTS llm_audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ndr_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT,
                    prompt_redacted TEXT NOT NULL,
                    response_text TEXT NOT NULL,
                    pii_leak_detected INTEGER DEFAULT 0,
                    input_tokens INTEGER DEFAULT 0,
                    output_tokens INTEGER DEFAULT 0,
                    cost_inr REAL DEFAULT 0,
                    projected_cost_inr REAL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_llm_audit_ndr ON llm_audit_log(ndr_id);
                """
            )
            self._conn.commit()

    def _row_to_case(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        d["items"] = json.loads(d.get("items_json") or "[]")
        d["staged_action"] = json.loads(d["staged_action_json"]) if d.get("staged_action_json") else None
        d["address_draft"] = json.loads(d["address_draft_json"]) if d.get("address_draft_json") else None
        d["rejected_pincodes"] = json.loads(d.get("rejected_pincodes_json") or "[]")
        d["resolution_payload"] = (
            json.loads(d["resolution_payload_json"]) if d.get("resolution_payload_json") else None
        )
        d["human_takeover"] = bool(d.get("human_takeover"))
        d["opted_out"] = bool(d.get("opted_out"))
        return d

    def upsert_ndr_case(self, event: dict[str, Any], source: str = "poll") -> tuple[dict[str, Any], bool]:
        """Insert or update an NDR event without overwriting active conversation state.

        Returns (case_dict, is_new).
        """
        ndr_id = event["ndr_id"]
        now = utc_now_iso()
        customer = event.get("customer") or {}
        address = event.get("address") or {}
        items_json = json.dumps(event.get("items") or [], ensure_ascii=False)

        with self._lock:
            existing = self._conn.execute("SELECT ndr_id FROM ndr_cases WHERE ndr_id = ?", (ndr_id,)).fetchone()
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO ndr_cases (
                        ndr_id, awb, brand, reason_code, courier_remark, attempt_no, attempted_at,
                        payment_mode, cod_amount, customer_name, customer_phone, preferred_language,
                        detected_language, address_line1, address_city, address_pincode, items_json,
                        source, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?)
                    """,
                    (
                        ndr_id,
                        event["awb"],
                        event.get("brand"),
                        event["reason_code"],
                        event.get("courier_remark"),
                        int(event.get("attempt_no", 1)),
                        event.get("attempted_at"),
                        event.get("payment_mode", "COD"),
                        float(event.get("cod_amount", 0)),
                        customer.get("name"),
                        customer.get("phone"),
                        customer.get("preferred_language"),
                        customer.get("preferred_language"),
                        address.get("line1"),
                        address.get("city"),
                        address.get("pincode"),
                        items_json,
                        source,
                        now,
                        now,
                    ),
                )
                self._conn.commit()
                is_new = True
            else:
                self._conn.execute(
                    """
                    UPDATE ndr_cases
                    SET courier_remark = COALESCE(?, courier_remark),
                        attempt_no = COALESCE(?, attempt_no),
                        attempted_at = COALESCE(?, attempted_at),
                        updated_at = ?
                    WHERE ndr_id = ?
                    """,
                    (
                        event.get("courier_remark"),
                        int(event.get("attempt_no", 1)),
                        event.get("attempted_at"),
                        now,
                        ndr_id,
                    ),
                )
                self._conn.commit()
                is_new = False
            row = self._conn.execute("SELECT * FROM ndr_cases WHERE ndr_id = ?", (ndr_id,)).fetchone()
            return self._row_to_case(row) or {}, is_new

    def get_case(self, ndr_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM ndr_cases WHERE ndr_id = ?", (ndr_id,)).fetchone()
            return self._row_to_case(row)

    def get_case_by_awb(self, awb: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ndr_cases WHERE awb = ? ORDER BY updated_at DESC LIMIT 1", (awb,)
            ).fetchone()
            return self._row_to_case(row)

    def list_cases(
        self,
        status: str | None = None,
        reason_code: str | None = None,
        language: str | None = None,
        q: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            if status == "active":
                clauses.append("status IN ('new', 'awaiting_customer', 'awaiting_confirmation', 'escalated_ops')")
            else:
                clauses.append("status = ?")
                params.append(status)
        if reason_code and reason_code != "all":
            clauses.append("reason_code = ?")
            params.append(reason_code)
        if language and language != "all":
            clauses.append("COALESCE(detected_language, preferred_language, 'en') = ?")
            params.append(language)
        if q:
            like = f"%{q.strip()}%"
            clauses.append(
                "(ndr_id LIKE ? OR awb LIKE ? OR customer_name LIKE ? OR brand LIKE ? OR address_city LIKE ?)"
            )
            params.extend([like, like, like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM ndr_cases
            {where}
            ORDER BY
                CASE WHEN source = 'sandbox_spawn' THEN 0 ELSE 1 END,
                updated_at DESC
            LIMIT ?
        """
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [self._row_to_case(r) for r in rows if r is not None]

    def update_case(self, ndr_id: str, **fields: Any) -> dict[str, Any]:
        if not fields:
            case = self.get_case(ndr_id)
            if case is None:
                raise KeyError(f"Unknown ndr_id: {ndr_id}")
            return case
        column_map: dict[str, Any] = {}
        for k, v in fields.items():
            if k == "staged_action":
                column_map["staged_action_json"] = json.dumps(v, ensure_ascii=False) if v is not None else None
            elif k == "address_draft":
                column_map["address_draft_json"] = json.dumps(v, ensure_ascii=False) if v is not None else None
            elif k == "rejected_pincodes":
                column_map["rejected_pincodes_json"] = json.dumps(v, ensure_ascii=False)
            elif k == "resolution_payload":
                column_map["resolution_payload_json"] = json.dumps(v, ensure_ascii=False) if v is not None else None
            elif k in ("human_takeover", "opted_out"):
                column_map[k] = 1 if v else 0
            else:
                column_map[k] = v
        column_map["updated_at"] = utc_now_iso()
        assignments = ", ".join(f"{col} = ?" for col in column_map)
        values = list(column_map.values()) + [ndr_id]
        with self._lock:
            self._conn.execute(f"UPDATE ndr_cases SET {assignments} WHERE ndr_id = ?", values)
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM ndr_cases WHERE ndr_id = ?", (ndr_id,)).fetchone()
            case = self._row_to_case(row)
            if case is None:
                raise KeyError(f"Unknown ndr_id: {ndr_id}")
            return case

    def increment_case_llm_usage(
        self,
        ndr_id: str,
        input_tokens: int,
        output_tokens: int,
        cost_inr: float,
        projected_input_tokens: int,
        projected_output_tokens: int,
        projected_cost_inr: float,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE ndr_cases
                SET input_tokens = input_tokens + ?,
                    output_tokens = output_tokens + ?,
                    llm_cost_inr = llm_cost_inr + ?,
                    projected_input_tokens = projected_input_tokens + ?,
                    projected_output_tokens = projected_output_tokens + ?,
                    projected_llm_cost_inr = projected_llm_cost_inr + ?,
                    updated_at = ?
                WHERE ndr_id = ?
                """,
                (
                    input_tokens,
                    output_tokens,
                    cost_inr,
                    projected_input_tokens,
                    projected_output_tokens,
                    projected_cost_inr,
                    utc_now_iso(),
                    ndr_id,
                ),
            )
            self._conn.commit()

    def add_message(
        self,
        ndr_id: str,
        sender: str,
        raw_text: str,
        redacted_text: str,
        language: str | None = None,
        intent: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        meta_json = json.dumps(metadata or {}, ensure_ascii=False)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO messages (ndr_id, sender, raw_text, redacted_text, language, intent, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (ndr_id, sender, raw_text, redacted_text, language, intent, meta_json, now),
            )
            self._conn.commit()
            msg_id = cur.lastrowid
        return {
            "id": msg_id,
            "ndr_id": ndr_id,
            "sender": sender,
            "raw_text": raw_text,
            "redacted_text": redacted_text,
            "language": language,
            "intent": intent,
            "metadata": metadata or {},
            "created_at": now,
        }

    def get_messages(self, ndr_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE ndr_id = ? ORDER BY id ASC", (ndr_id,)
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["metadata"] = json.loads(d.pop("metadata_json") or "{}")
                out.append(d)
            return out

    def get_tms_write(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tms_write_log WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if row is None:
                return None
            d = dict(row)
            d["request"] = json.loads(d.pop("request_json") or "{}")
            d["response"] = json.loads(d.pop("response_json")) if d.get("response_json") else None
            return d

    def record_tms_write(
        self,
        idempotency_key: str,
        awb: str,
        ndr_id: str,
        operation: str,
        request_payload: dict[str, Any],
        status: str,
        attempts: int,
        http_status: int | None = None,
        response_payload: dict[str, Any] | None = None,
    ) -> None:
        now = utc_now_iso()
        req_json = json.dumps(request_payload, sort_keys=True, ensure_ascii=False)
        res_json = json.dumps(response_payload, ensure_ascii=False) if response_payload is not None else None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tms_write_log (
                    idempotency_key, awb, ndr_id, operation, request_json, response_json,
                    http_status, status, attempts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    response_json = excluded.response_json,
                    http_status = excluded.http_status,
                    status = excluded.status,
                    attempts = excluded.attempts,
                    updated_at = excluded.updated_at
                """,
                (idempotency_key, awb, ndr_id, operation, req_json, res_json, http_status, status, attempts, now, now),
            )
            self._conn.commit()

    def list_tms_writes(self, ndr_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if ndr_id:
                rows = self._conn.execute(
                    "SELECT * FROM tms_write_log WHERE ndr_id = ? ORDER BY created_at ASC", (ndr_id,)
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM tms_write_log ORDER BY created_at DESC LIMIT 200").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["request"] = json.loads(d.pop("request_json") or "{}")
                d["response"] = json.loads(d.pop("response_json")) if d.get("response_json") else None
                out.append(d)
            return out

    def add_llm_audit(
        self,
        ndr_id: str,
        provider: str,
        model: str | None,
        prompt_redacted: str,
        response_text: str,
        pii_leak_detected: bool,
        input_tokens: int,
        output_tokens: int,
        cost_inr: float,
        projected_cost_inr: float,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO llm_audit_log (
                    ndr_id, provider, model, prompt_redacted, response_text, pii_leak_detected,
                    input_tokens, output_tokens, cost_inr, projected_cost_inr, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ndr_id,
                    provider,
                    model,
                    prompt_redacted,
                    response_text,
                    1 if pii_leak_detected else 0,
                    input_tokens,
                    output_tokens,
                    cost_inr,
                    projected_cost_inr,
                    utc_now_iso(),
                ),
            )
            self._conn.commit()

    def list_llm_audits(self, ndr_id: str | None = None, limit: int = 5000) -> list[dict[str, Any]]:
        with self._lock:
            if ndr_id:
                rows = self._conn.execute(
                    "SELECT * FROM llm_audit_log WHERE ndr_id = ? ORDER BY id ASC", (ndr_id,)
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM llm_audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["pii_leak_detected"] = bool(d.get("pii_leak_detected"))
                out.append(d)
            return out

    def count_pii_leaks(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM llm_audit_log WHERE pii_leak_detected = 1").fetchone()
            return int(row[0]) if row else 0
