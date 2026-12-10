"""
PLN Training module for the PLN Spond API service.
Independent PostgreSQL-backed routes; does not alter Spond or Steam logic.
"""
import json
import os
import logging
import urllib.error
import urllib.request
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import psycopg
from psycopg.rows import dict_row
from fastapi import APIRouter, Header, HTTPException, Body

logger = logging.getLogger("pln_training")
router = APIRouter(prefix="/training", tags=["PLN Training"])
TRAINING_TOKEN = os.getenv("PLN_TRAINING_TOKEN", "")
DATABASE_URL = os.getenv("DATABASE_URL", "")
ACADEMY_CALLBACK_URL = os.getenv("PLN_ACADEMY_CALLBACK_URL", "").strip()


def _require_training_token(provided: str | None) -> None:
    if not TRAINING_TOKEN:
        raise HTTPException(status_code=503, detail="PLN_TRAINING_TOKEN nie jest skonfigurowany w Render.")
    if not provided or not secrets.compare_digest(provided, TRAINING_TOKEN):
        raise HTTPException(status_code=401, detail="Nieprawidłowy klucz PLN Training.")


def _connect():
    if not DATABASE_URL:
        raise HTTPException(status_code=503, detail="Brak DATABASE_URL. Dodaj bazę PostgreSQL w Render i podepnij DATABASE_URL.")
    url = DATABASE_URL.replace("postgres://", "postgresql://", 1)
    try:
        return psycopg.connect(url, row_factory=dict_row, connect_timeout=8)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Nie można połączyć się z bazą PLN Training PostgreSQL.") from exc



def _send_academy_submission(payload: dict[str, Any]) -> dict[str, Any]:
    """Forward a persisted CS2 session to the WordPress Academy Bridge."""
    if not ACADEMY_CALLBACK_URL:
        logger.error("Academy callback pominięty: PLN_ACADEMY_CALLBACK_URL nie jest skonfigurowany.")
        return {"sent": False, "reason": "callback_not_configured"}

    request = urllib.request.Request(
        ACADEMY_CALLBACK_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-PLN-Training-Key": TRAINING_TOKEN},
        method="POST",
    )
    logger.info(
        "Academy callback start: exercise_key=%s duration_seconds=%s",
        payload.get("exercise_key"), payload.get("duration_seconds")
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            raw_body = response.read().decode("utf-8") or "{}"
            try:
                body = json.loads(raw_body)
            except Exception:
                # Log only a short, sanitized response preview; never log request headers or secrets.
                content_type = response.headers.get("Content-Type", "unknown")
                preview = re.sub(r"\s+", " ", raw_body[:500]).strip()
                preview = re.sub(r"(?i)(x-pln-training-key|authorization|password|token)(\s*[:=]\s*)[^\s<>&]+", r"\1\2[REDACTED]", preview)
                preview = re.sub(r"[A-Za-z0-9_-]{48,}", "[LONG_VALUE]", preview)
                logger.error(
                    "Academy callback niepoprawny JSON: HTTP %s, content_type=%s, response_preview=%s",
                    response.status, content_type, preview[:300]
                )
                return {"sent": False, "http_status": response.status, "reason": "invalid_json", "content_type": content_type}
            sent = 200 <= response.status < 300 and bool(body.get("ok"))
            if sent:
                logger.info(
                    "Academy callback OK: HTTP %s, submission_id=%s, status=%s",
                    response.status, body.get("submission_id"), body.get("status")
                )
            else:
                logger.error(
                    "Academy callback odrzucony: HTTP %s, code=%s, message=%s",
                    response.status, body.get("code"), body.get("message")
                )
            return {"sent": sent, "http_status": response.status, "academy": body}
    except urllib.error.HTTPError as exc:
        try:
            raw_detail = exc.read().decode("utf-8") or "{}"
            detail = json.loads(raw_detail)
        except Exception:
            detail = {}
        logger.error(
            "Academy callback HTTP error: HTTP %s, code=%s, message=%s",
            exc.code, detail.get("code"), detail.get("message")
        )
        return {
            "sent": False,
            "http_status": exc.code,
            "detail": detail.get("message") or detail.get("code") or "callback_error"
        }
    except Exception as exc:
        logger.exception("Academy callback exception: %s", type(exc).__name__)
        return {"sent": False, "reason": type(exc).__name__}

def _ensure_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pln_training_snapshot (
            id smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
            payload jsonb NOT NULL,
            synced_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pln_training_sessions (
            id bigserial PRIMARY KEY,
            session_uuid varchar(64) NOT NULL UNIQUE,
            steam_id64 varchar(20) NOT NULL,
            profile_id bigint NOT NULL DEFAULT 0,
            user_id bigint NOT NULL DEFAULT 0,
            team_id bigint NOT NULL DEFAULT 0,
            exercise_key varchar(100) NOT NULL,
            started_at timestamptz NOT NULL,
            ended_at timestamptz NOT NULL,
            duration_seconds integer NOT NULL DEFAULT 0,
            metrics jsonb NOT NULL DEFAULT '{}'::jsonb,
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS pln_training_sessions_steam_idx ON pln_training_sessions (steam_id64)")
    conn.execute("CREATE INDEX IF NOT EXISTS pln_training_sessions_team_idx ON pln_training_sessions (team_id)")
    conn.commit()


def _load_snapshot(conn) -> dict[str, Any]:
    row = conn.execute("SELECT payload FROM pln_training_snapshot WHERE id = 1").fetchone()
    if not row:
        return {"teams": [], "members": [], "exercises": [], "plans": [], "items": []}
    return row["payload"]


@router.get("/health")
def training_health(x_pln_training_key: str | None = Header(default=None)):
    _require_training_token(x_pln_training_key)
    with _connect() as conn:
        _ensure_schema(conn)
        row = conn.execute("SELECT synced_at FROM pln_training_snapshot WHERE id = 1").fetchone()
        return {
            "ok": True,
            "module": "pln-training",
            "database": "connected",
            "snapshot_synced_at": row["synced_at"].isoformat() if row else None,
        }


@router.post("/sync")
def training_sync(payload: dict = Body(...), x_pln_training_key: str | None = Header(default=None)):
    _require_training_token(x_pln_training_key)
    if not isinstance(payload, dict) or payload.get("schema") != "pln-academy-1.4":
        raise HTTPException(status_code=400, detail="Nieobsługiwany format synchronizacji PLN Academy.")
    for key in ("teams", "members", "exercises", "plans", "items"):
        if not isinstance(payload.get(key, []), list):
            raise HTTPException(status_code=400, detail=f"Pole {key} musi być listą.")
    if len(payload.get("members", [])) > 20000 or len(payload.get("items", [])) > 20000:
        raise HTTPException(status_code=413, detail="Snapshot przekracza dozwolony rozmiar.")
    # Validate SteamIDs before accepting the snapshot.
    for member in payload.get("members", []):
        steam = str(member.get("steam_id64", ""))
        if not re.fullmatch(r"7656119[0-9]{10}", steam):
            raise HTTPException(status_code=400, detail="Snapshot zawiera nieprawidłowy SteamID64.")
    with _connect() as conn:
        _ensure_schema(conn)
        conn.execute("""
            INSERT INTO pln_training_snapshot (id, payload, synced_at)
            VALUES (1, %s::jsonb, now())
            ON CONFLICT (id) DO UPDATE SET payload = EXCLUDED.payload, synced_at = now()
        """, (json.dumps(payload, ensure_ascii=False),))
        conn.commit()
    return {
        "ok": True,
        "synced": True,
        "counts": {key: len(payload.get(key, [])) for key in ("teams", "members", "exercises", "plans", "items")},
    }


@router.post("/auth")
def training_auth(payload: dict = Body(...), x_pln_training_key: str | None = Header(default=None)):
    _require_training_token(x_pln_training_key)
    steam = re.sub(r"\D", "", str(payload.get("steam_id64", "")))
    if not re.fullmatch(r"7656119[0-9]{10}", steam):
        raise HTTPException(status_code=400, detail="Nieprawidłowy SteamID64.")
    with _connect() as conn:
        _ensure_schema(conn)
        snapshot = _load_snapshot(conn)
    member = next((m for m in snapshot.get("members", []) if str(m.get("steam_id64")) == steam and m.get("active", True)), None)
    if not member:
        return {"authorized": False, "reason": "not_academy_member"}
    return {
        "authorized": True,
        "steam_id64": steam,
        "profile_id": int(member.get("profile_id") or 0),
        "user_id": int(member.get("user_id") or 0),
        "nickname": str(member.get("nickname") or ""),
        "teams": member.get("teams") or [],
    }


@router.get("/assignments/{steam_id64}")
def training_assignments(steam_id64: str, x_pln_training_key: str | None = Header(default=None)):
    _require_training_token(x_pln_training_key)
    steam = re.sub(r"\D", "", steam_id64)
    if not re.fullmatch(r"7656119[0-9]{10}", steam):
        raise HTTPException(status_code=400, detail="Nieprawidłowy SteamID64.")
    with _connect() as conn:
        _ensure_schema(conn)
        snapshot = _load_snapshot(conn)
    member = next((m for m in snapshot.get("members", []) if str(m.get("steam_id64")) == steam and m.get("active", True)), None)
    if not member:
        raise HTTPException(status_code=403, detail="Brak aktywnego dostępu PLN Academy.")
    user_id = int(member.get("user_id") or 0)
    team_ids = {int(t.get("team_id") or 0) for t in (member.get("teams") or [])}
    plans = {int(p.get("id") or 0): p for p in snapshot.get("plans", []) if int(p.get("team_id") or 0) in team_ids}
    exercises = {int(e.get("id") or 0): e for e in snapshot.get("exercises", [])}
    assigned = []
    for item in snapshot.get("items", []):
        assigned_user = int(item.get("assigned_user_id") or 0)
        plan_id = int(item.get("plan_id") or 0)
        if plan_id in plans and (assigned_user == 0 or assigned_user == user_id):
            assigned.append({**item, "plan": plans[plan_id], "exercise": exercises.get(int(item.get("exercise_id") or 0))})
    return {"ok": True, "assignments": assigned}


@router.post("/session")
def training_session(payload: dict = Body(...), x_pln_training_key: str | None = Header(default=None)):
    _require_training_token(x_pln_training_key)
    steam = re.sub(r"\D", "", str(payload.get("steam_id64", "")))
    session_uuid = str(payload.get("session_uuid", ""))
    exercise = re.sub(r"[^a-zA-Z0-9_-]", "", str(payload.get("exercise_key", "")))[:100]
    try:
        duration = max(0, min(86400, int(payload.get("duration_seconds", 0))))
    except (TypeError, ValueError):
        duration = 0
    if not re.fullmatch(r"7656119[0-9]{10}", steam) or not re.fullmatch(r"[a-fA-F0-9-]{16,64}", session_uuid) or not exercise or duration < 30:
        raise HTTPException(status_code=400, detail="Dane sesji są nieprawidłowe lub czas jest krótszy niż 30 sekund.")
    metrics = payload.get("metrics") or {}
    if not isinstance(metrics, dict):
        metrics = {}
    safe_metrics = {}
    for key, value in list(metrics.items())[:20]:
        safe_key = re.sub(r"[^a-zA-Z0-9_-]", "", str(key))[:40]
        if not safe_key:
            continue
        if isinstance(value, (int, float, bool)):
            safe_metrics[safe_key] = value
        elif isinstance(value, str):
            safe_metrics[safe_key] = value[:250]
    with _connect() as conn:
        _ensure_schema(conn)
        snapshot = _load_snapshot(conn)
        member = next((m for m in snapshot.get("members", []) if str(m.get("steam_id64")) == steam and m.get("active", True)), None)
        if not member:
            raise HTTPException(status_code=403, detail="Zawodnik nie ma aktywnego dostępu PLN Academy.")
        teams = member.get("teams") or []
        allowed_team_ids = [int(t.get("team_id") or 0) for t in teams]
        try:
            requested_team = int(payload.get("team_id") or 0)
        except (TypeError, ValueError):
            requested_team = 0
        team_id = requested_team if requested_team in allowed_team_ids else (allowed_team_ids[0] if allowed_team_ids else 0)
        if not team_id:
            raise HTTPException(status_code=403, detail="Zawodnik nie ma aktywnego przypisania do drużyny.")
        now = datetime.now(timezone.utc)
        started = now - timedelta(seconds=duration)
        result = conn.execute("""
            INSERT INTO pln_training_sessions
                (session_uuid, steam_id64, profile_id, user_id, team_id, exercise_key,
                 started_at, ended_at, duration_seconds, metrics)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (session_uuid) DO NOTHING
            RETURNING id
        """, (
            session_uuid, steam, int(member.get("profile_id") or 0), int(member.get("user_id") or 0),
            team_id, exercise, started, now, duration, json.dumps(safe_metrics, ensure_ascii=False)
        )).fetchone()
        conn.commit()
    callback = _send_academy_submission({
        "session_uuid": session_uuid,
        "steam_id64": steam,
        "exercise_key": exercise,
        "duration_seconds": duration,
        "team_id": team_id,
        "metrics": safe_metrics,
    })
    if not result:
        # Retry the idempotent WordPress callback when CS2/API resends a session.
        return {"accepted": True, "duplicate": True, "academy_submission": callback}
    return {
        "accepted": True, "duplicate": False, "session_id": int(result["id"]),
        "team_id": team_id, "academy_submission": callback,
    }
