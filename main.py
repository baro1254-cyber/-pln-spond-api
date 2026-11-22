import logging
import os
import secrets
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query
from spond import spond

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [PLN-SPOND] %(message)s",
)
logger = logging.getLogger("pln_spond_api")

PLN_API_TOKEN = os.getenv("PLN_API_TOKEN", "")
SPOND_USERNAME = os.getenv("SPOND_USERNAME", "")
SPOND_PASSWORD = os.getenv("SPOND_PASSWORD", "")


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield


app = FastAPI(
    title="PLN Spond API",
    description="Prywatny most API pomiędzy WordPress PLN a kontem Spond.",
    version="0.1.2",
    lifespan=lifespan,
)


def require_token(x_pln_token: str | None) -> None:
    if not PLN_API_TOKEN:
        raise HTTPException(status_code=503, detail="PLN_API_TOKEN nie jest skonfigurowany.")
    if not x_pln_token or not secrets.compare_digest(x_pln_token, PLN_API_TOKEN):
        raise HTTPException(status_code=401, detail="Nieprawidłowy token API.")


def require_spond_credentials() -> None:
    if not SPOND_USERNAME or not SPOND_PASSWORD:
        raise HTTPException(
            status_code=503,
            detail="Brakuje SPOND_USERNAME lub SPOND_PASSWORD w zmiennych Render.",
        )


async def spond_request(method: str, *args: Any, **kwargs: Any):
    """Wykonuje pojedyncze żądanie Spond i zawsze zamyka sesję HTTP."""
    require_spond_credentials()
    client = spond.Spond(username=SPOND_USERNAME, password=SPOND_PASSWORD)
    try:
        # get_event() looks up an event in the client's cached event list.
        # Populate that cache first so this endpoint works on a fresh client.
        if method == "get_event":
            await client.get_events(include_scheduled=True, max_events=500)
        fn = getattr(client, method)
        return await fn(*args, **kwargs)
    finally:
        session = getattr(client, "clientsession", None)
        if session is not None and not session.closed:
            await session.close()


@app.get("/")
async def root():
    return {"service": "PLN Spond API", "status": "online", "docs": "/docs", "health": "/health"}


@app.get("/health")
async def health():
    return {"status": "ok", "service": "pln-spond-api"}


@app.get("/groups")
async def groups(x_pln_token: str | None = Header(default=None)):
    require_token(x_pln_token)
    try:
        data = await spond_request("get_groups")
        return {"items": data or []}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd w GET /groups — szczegóły wyjątku poniżej.")
        raise HTTPException(
            status_code=502,
            detail=f"Błąd Spond: {type(exc).__name__}. Szczegóły zapisano w logach Render.",
        ) from exc


@app.get("/events")
async def events(
    x_pln_token: str | None = Header(default=None),
    group_id: str | None = Query(default=None, description="Opcjonalny identyfikator grupy Spond"),
):
    require_token(x_pln_token)
    try:
        if group_id:
            data = await spond_request("get_events", group_id=group_id)
        else:
            data = await spond_request("get_events")
        return {"items": data or []}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd w GET /events — szczegóły wyjątku poniżej.")
        raise HTTPException(
            status_code=502,
            detail=f"Błąd Spond: {type(exc).__name__}. Szczegóły zapisano w logach Render.",
        ) from exc


@app.get("/members")
async def members(
    x_pln_token: str | None = Header(default=None),
    group_id: str = Query(..., description="Identyfikator grupy Spond"),
):
    require_token(x_pln_token)
    try:
        group = await spond_request("get_group", group_id)
        return {"items": group.get("members", []) if isinstance(group, dict) else []}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd w GET /members — szczegóły wyjątku poniżej.")
        raise HTTPException(
            status_code=502,
            detail=f"Błąd Spond: {type(exc).__name__}. Szczegóły zapisano w logach Render.",
        ) from exc


@app.get("/attendance")
async def attendance(
    x_pln_token: str | None = Header(default=None),
    event_id: str = Query(..., description="Identyfikator wydarzenia Spond"),
):
    require_token(x_pln_token)
    try:
        event = await spond_request("get_event", event_id)
        return {"item": event}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd w GET /attendance — szczegóły wyjątku poniżej.")
        raise HTTPException(
            status_code=502,
            detail=f"Błąd Spond: {type(exc).__name__}. Szczegóły zapisano w logach Render.",
        ) from exc
