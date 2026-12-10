"""
PLN Training module for the PLN Spond API service.
Independent PostgreSQL-backed routes; does not alter Spond or Steam logic.
"""
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import psycopg
from psycopg.rows import dict_row
from fastapi import APIRouter, Header, HTTPException, Body

router = APIRouter(prefix="/training", tags=["PLN Training"])
TRAINING_TOKEN = os.getenv("PLN_TRAINING_TOKEN", "")
DATABASE_URL = os.getenv("DATABASE_URL", "")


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
    # Delivery state for WordPress-initiated polling. Safe for existing databases.
    conn.execute("ALTER TABLE pln_training_sessions ADD COLUMN IF NOT EXISTS academy_synced_at timestamptz")
    conn.execute("ALTER TABLE pln_training_sessions ADD COLUMN IF NOT EXISTS academy_attempts integer NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE pln_training_sessions ADD COLUMN IF NOT EXISTS academy_last_error text")
    conn.execute("CREATE INDEX IF NOT EXISTS pln_training_sessions_steam_idx ON pln_training_sessions (steam_id64)")
    conn.execute("CREATE INDEX IF NOT EXISTS pln_training_sessions_team_idx ON pln_training_sessions (team_id)")
    conn.commit()


def _load_snapshot(conn) -> dict[str, Any]:
    row = conn.execute("SELECT payload FROM pln_training_snapshot WHERE id = 1").fetchone()
    if not row:
        return {"teams": [], "members": [], "exercises": [], "plans": [], "items": [], "submissions": []}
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
    for key in ("teams", "members", "exercises", "plans", "items", "submissions"):
        if not isinstance(payload.get(key, []), list):
            raise HTTPException(status_code=400, detail=f"Pole {key} musi być listą.")
    if len(payload.get("members", [])) > 20000 or len(payload.get("items", [])) > 20000 or len(payload.get("submissions", [])) > 50000:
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
        "counts": {key: len(payload.get(key, [])) for key in ("teams", "members", "exercises", "plans", "items", "submissions")},
    }


@router.get("/academy/pending-sessions")
def academy_pending_sessions(
    limit: int = 50,
    x_pln_training_key: str | None = Header(default=None),
):
    """WordPress polls Render for completed CS2 sessions; no inbound WP callback required."""
    _require_training_token(x_pln_training_key)
    safe_limit = max(1, min(100, int(limit or 50)))
    with _connect() as conn:
        _ensure_schema(conn)
        rows = conn.execute("""
            SELECT session_uuid, steam_id64, exercise_key, duration_seconds, team_id,
                   metrics, created_at, academy_attempts
            FROM pln_training_sessions
            WHERE academy_synced_at IS NULL AND academy_attempts < 10
            ORDER BY id ASC
            LIMIT %s
        """, (safe_limit,)).fetchall()
    sessions = []
    for row in rows:
        item = dict(row)
        if hasattr(item.get("created_at"), "isoformat"):
            item["created_at"] = item["created_at"].isoformat()
        sessions.append(item)
    return {"ok": True, "sessions": sessions, "count": len(sessions)}


@router.post("/academy/ack")
def academy_acknowledge(payload: dict = Body(...), x_pln_training_key: str | None = Header(default=None)):
    """WordPress acknowledges processing; failed items are retried up to ten times."""
    _require_training_token(x_pln_training_key)
    session_uuid = str(payload.get("session_uuid", "")).strip()
    success = bool(payload.get("success"))
    message = str(payload.get("message", ""))[:500]
    if not re.fullmatch(r"[a-fA-F0-9-]{16,64}", session_uuid):
        raise HTTPException(status_code=400, detail="Nieprawidłowy session_uuid.")
    with _connect() as conn:
        _ensure_schema(conn)
        if success:
            result = conn.execute("""
                UPDATE pln_training_sessions
                SET academy_synced_at = now(), academy_attempts = academy_attempts + 1,
                    academy_last_error = NULL
                WHERE session_uuid = %s
                RETURNING session_uuid
            """, (session_uuid,)).fetchone()
        else:
            result = conn.execute("""
                UPDATE pln_training_sessions
                SET academy_attempts = academy_attempts + 1, academy_last_error = %s
                WHERE session_uuid = %s
                RETURNING session_uuid
            """, (message or "WordPress nie utworzył zgłoszenia.", session_uuid)).fetchone()
    if not result:
        raise HTTPException(status_code=404, detail="Nie znaleziono sesji.")
    return {"ok": True, "acknowledged": success}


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


@router.get("/teams")
def training_teams(x_pln_training_key: str | None = Header(default=None)):
    """Team visual assets used to build the PLN Panorama Workshop addon."""
    _require_training_token(x_pln_training_key)
    with _connect() as conn:
        _ensure_schema(conn)
        snapshot = _load_snapshot(conn)
    teams = []
    for team in snapshot.get("teams", []):
        teams.append({
            "team_id": int(team.get("team_id") or 0),
            "team_key": str(team.get("team_key") or ""),
            "name": str(team.get("name") or ""),
            "accent_color": str(team.get("accent_color") or "#c6a86a"),
            "avatar_url": str(team.get("avatar_url") or ""),
            "background_url": str(team.get("background_url") or ""),
        })
    return {"ok": True, "teams": teams, "count": len(teams)}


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


@router.get("/profile/{steam_id64}")
def training_profile(steam_id64: str, x_pln_training_key: str | None = Header(default=None)):
    """Compact player-specific Academy dashboard data for the CS2 in-game menu."""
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
    team_by_id = {int(t.get("team_id") or 0): t for t in snapshot.get("teams", [])}
    primary_team_id = int(member.get("primary_team_id") or 0)
    primary_team = team_by_id.get(primary_team_id) if primary_team_id else None
    if primary_team and primary_team_id not in team_ids:
        primary_team = None
    if primary_team:
        primary_team = {
            "team_id": primary_team_id,
            "team_key": str(primary_team.get("team_key") or ""),
            "name": str(primary_team.get("name") or ""),
            "accent_color": str(primary_team.get("accent_color") or "#c6a86a"),
            "avatar_url": str(primary_team.get("avatar_url") or ""),
            "background_url": str(primary_team.get("background_url") or ""),
        }
    plans = {int(p.get("id") or 0): p for p in snapshot.get("plans", []) if int(p.get("team_id") or 0) in team_ids}
    exercises = {int(e.get("id") or 0): e for e in snapshot.get("exercises", [])}
    items_by_id = {int(i.get("id") or 0): i for i in snapshot.get("items", [])}

    # Keep the same points rule as PLN Academy's member panel: sum points for
    # every approved submission belonging to this user and one of their teams.
    approved_submissions = [
        sub for sub in snapshot.get("submissions", [])
        if int(sub.get("user_id") or 0) == user_id
        and str(sub.get("status") or "") == "approved"
        and int(items_by_id.get(int(sub.get("item_id") or 0), {}).get("plan_id") or 0) in plans
    ]
    points_total = sum(
        int(items_by_id.get(int(sub.get("item_id") or 0), {}).get("points") or 0)
        for sub in approved_submissions
    )

    latest_by_item = {}
    for sub in snapshot.get("submissions", []):
        if int(sub.get("user_id") or 0) != user_id:
            continue
        item_id = int(sub.get("item_id") or 0)
        if item_id not in items_by_id:
            continue
        plan_id = int(items_by_id[item_id].get("plan_id") or 0)
        if plan_id not in plans:
            continue
        previous = latest_by_item.get(item_id)
        if previous is None or int(sub.get("id") or 0) > int(previous.get("id") or 0):
            latest_by_item[item_id] = sub

    completed, awaiting, todo = [], [], []
    for item in snapshot.get("items", []):
        item_id = int(item.get("id") or 0)
        plan_id = int(item.get("plan_id") or 0)
        assigned_user = int(item.get("assigned_user_id") or 0)
        if plan_id not in plans or (assigned_user not in (0, user_id)):
            continue
        plan = plans[plan_id]
        latest = latest_by_item.get(item_id)
        status = str(latest.get("status") or "todo") if latest else "todo"
        exercise = exercises.get(int(item.get("exercise_id") or 0))
        due_at = item.get("due_at") or plan.get("ends_at")
        task = {
            "id": item_id,
            "title": str(item.get("title") or (exercise or {}).get("title") or "Zadanie Academy"),
            "plan_title": str(plan.get("title") or "Plan Academy"),
            "points": int(item.get("points") or 0),
            "due_at": due_at,
            "status": status,
        }
        if status == "approved":
            completed.append(task)
        elif status == "submitted":
            awaiting.append(task)
        else:
            todo.append(task)

    def _deadline_sort(task):
        value = task.get("due_at")
        return (value is None or value == "", str(value or "9999"))

    todo.sort(key=_deadline_sort)
    awaiting.sort(key=_deadline_sort)
    completed.sort(key=lambda task: str(task.get("title") or "").casefold())
    return {
        "ok": True,
        "nickname": str(member.get("nickname") or "Zawodniku"),
        "primary_team": primary_team,
        "points_total": points_total,
        "completed_count": len(approved_submissions),
        "awaiting_count": len(awaiting),
        "todo_count": len(todo),
        "completed": completed,
        "awaiting": awaiting,
        "todo": todo,
    }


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
    # Academy delivery is pull-based: WordPress polls this persisted queue.
    # This avoids InfinityFree's inbound anti-bot challenge on REST callbacks.
    if not result:
        return {"accepted": True, "duplicate": True, "academy_submission": {"queued": True}}
    return {
        "accepted": True, "duplicate": False, "session_id": int(result["id"]),
        "team_id": team_id, "academy_submission": {"queued": True},
    }
