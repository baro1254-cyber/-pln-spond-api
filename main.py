import asyncio
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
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

# One authenticated Spond client per Render worker. The library keeps its
# bearer token on the client instance, so recreating it for every request
# causes unnecessary logins and can trigger Spond's HTTP 429 rate limit.
_spond_client: Any | None = None
_spond_lock = asyncio.Lock()
_cache_lock = asyncio.Lock()
_cache: dict[str, tuple[float, Any]] = {}
_rate_limited_until = 0.0

# Cache lifetimes in seconds. The API is read-only, so short-lived caching
# reduces upstream traffic while keeping attendance reasonably fresh.
CACHE_TTL_GROUPS = 300
CACHE_TTL_EVENTS = 60
CACHE_TTL_MEMBERS = 180
CACHE_TTL_ATTENDANCE = 20
DEFAULT_RATE_LIMIT_COOLDOWN = 60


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


def _exception_status(exc: Exception) -> int | None:
    status = getattr(exc, "status", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    return status if isinstance(status, int) else None


def _retry_after_seconds(exc: Exception) -> int:
    headers = getattr(exc, "headers", None) or {}
    value = headers.get("Retry-After") or headers.get("retry-after")
    if value:
        try:
            return max(1, min(int(value), 900))
        except (TypeError, ValueError):
            try:
                retry_at = parsedate_to_datetime(value)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                return max(1, min(int((retry_at - datetime.now(timezone.utc)).total_seconds()), 900))
            except Exception:
                pass
    return DEFAULT_RATE_LIMIT_COOLDOWN


def _check_rate_limit_cooldown() -> None:
    remaining = int(_rate_limited_until - time.monotonic())
    if remaining > 0:
        raise HTTPException(
            status_code=429,
            detail=f"Spond ograniczył liczbę żądań. Spróbuj ponownie za około {remaining} s.",
            headers={"Retry-After": str(remaining)},
        )


async def _get_client():
    global _spond_client
    require_spond_credentials()
    if _spond_client is None or getattr(_spond_client, "clientsession", None) is None or _spond_client.clientsession.closed:
        _spond_client = spond.Spond(username=SPOND_USERNAME, password=SPOND_PASSWORD)
        logger.info("Utworzono współdzieloną sesję klienta Spond.")
    return _spond_client


async def spond_request(method: str, *args: Any, **kwargs: Any):
    """Run an upstream request using one persistent, serialized Spond client."""
    global _rate_limited_until, _spond_client
    async with _spond_lock:
        _check_rate_limit_cooldown()
        client = await _get_client()
        try:
            # get_event() resolves an event from the client's event cache.
            if method == "get_event":
                if not client.events:
                    await client.get_events(include_scheduled=True, max_events=500)
            fn = getattr(client, method)
            return await fn(*args, **kwargs)
        except Exception as exc:
            status = _exception_status(exc)
            # aiohttp ContentTypeError from Spond's login response can carry
            # status=429 even though the body is HTML rather than JSON.
            if status == 429 or "429" in str(exc):
                cooldown = _retry_after_seconds(exc)
                _rate_limited_until = time.monotonic() + cooldown
                logger.warning(
                    "Spond zwrócił HTTP 429. Wstrzymuję kolejne żądania na %s s; bez automatycznych ponowień.",
                    cooldown,
                )
                raise HTTPException(
                    status_code=429,
                    detail=f"Spond ograniczył liczbę żądań. API PLN wstrzymało kolejne próby na {cooldown} s.",
                    headers={"Retry-After": str(cooldown)},
                ) from exc
            # If authentication is rejected, discard the token/client so the
            # next request can create a clean session. Do not retry in-place.
            if status in (401, 403):
                logger.warning("Spond odrzucił autoryzację (HTTP %s); resetuję klienta.", status)
                session = getattr(client, "clientsession", None)
                if session is not None and not session.closed:
                    await session.close()
                _spond_client = None
            raise


async def cached_request(key: str, ttl: int, method: str, *args: Any, **kwargs: Any):
    now = time.monotonic()
    async with _cache_lock:
        cached = _cache.get(key)
        if cached and cached[0] > now:
            return cached[1]

    # Serialize cache misses through the Spond client lock. Recheck after
    # acquiring it so concurrent requests do not all fetch the same resource.
    async with _spond_lock:
        now = time.monotonic()
        async with _cache_lock:
            cached = _cache.get(key)
            if cached and cached[0] > now:
                return cached[1]
        _check_rate_limit_cooldown()
        client = await _get_client()
        try:
            if method == "get_group" and not client.groups:
                await client.get_groups()
            elif method == "get_events":
                # The library keeps only one event-list cache on the client,
                # regardless of group/filter. Clear it before fetching, and
                # explicitly request scheduled events plus a large result set;
                # otherwise the library defaults can omit future events.
                client.events = None
            elif method == "get_event":
                # get_event() is a lookup in the cached list, not a direct
                # API fetch. Refresh the list on an attendance-cache miss.
                client.events = None
                await client.get_events(include_scheduled=True, max_events=500)
            result = await getattr(client, method)(*args, **kwargs)
        except Exception as exc:
            status = _exception_status(exc)
            if status == 429 or "429" in str(exc):
                global _rate_limited_until
                cooldown = _retry_after_seconds(exc)
                _rate_limited_until = time.monotonic() + cooldown
                logger.warning("Spond HTTP 429; chłodzenie przez %s s.", cooldown)
                raise HTTPException(
                    status_code=429,
                    detail=f"Spond ograniczył liczbę żądań. Spróbuj ponownie za {cooldown} s.",
                    headers={"Retry-After": str(cooldown)},
                ) from exc
            if status in (401, 403):
                global _spond_client
                logger.warning("Spond odrzucił autoryzację (HTTP %s); resetuję klienta.", status)
                session = getattr(client, "clientsession", None)
                if session is not None and not session.closed:
                    await session.close()
                _spond_client = None
            raise
        async with _cache_lock:
            _cache[key] = (time.monotonic() + ttl, result)
        return result


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    global _spond_client
    if _spond_client is not None:
        session = getattr(_spond_client, "clientsession", None)
        if session is not None and not session.closed:
            await session.close()
        _spond_client = None
        logger.info("Zamknięto współdzieloną sesję klienta Spond.")


app = FastAPI(
    title="PLN Spond API",
    description="Prywatny most API pomiędzy WordPress PLN a kontem Spond.",
    version="0.1.3",
    lifespan=lifespan,
)


@app.get("/")
async def root():
    return {"service": "PLN Spond API", "status": "online", "docs": "/docs", "health": "/health"}


@app.get("/health")
async def health():
    return {"status": "ok", "service": "pln-spond-api"}




@app.get("/connection")
async def connection(x_pln_token: str | None = Header(default=None)):
    """Returns the configured Spond login identifier, never its password."""
    require_token(x_pln_token)
    return {"username": SPOND_USERNAME}


@app.get("/groups")
async def groups(x_pln_token: str | None = Header(default=None)):
    require_token(x_pln_token)
    try:
        data = await cached_request("groups", CACHE_TTL_GROUPS, "get_groups")
        return {"items": data or []}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd w GET /groups.")
        raise HTTPException(status_code=502, detail=f"Błąd Spond: {type(exc).__name__}. Szczegóły w logach Render.") from exc


@app.get("/events")
async def events(
    x_pln_token: str | None = Header(default=None),
    group_id: str | None = Query(default=None, description="Opcjonalny identyfikator grupy Spond"),
):
    require_token(x_pln_token)
    try:
        cache_key = f"events:{group_id or 'all'}"
        # Always include scheduled events and raise the upstream cap. The
        # default Spond-library query can return only a partial calendar.
        event_args = {"include_scheduled": True, "max_events": 500}
        if group_id:
            event_args["group_id"] = group_id
        data = await cached_request(cache_key, CACHE_TTL_EVENTS, "get_events", **event_args)
        items = data or []
        logger.info("Pobrano %s wydarzeń Spond (group_id=%s).", len(items), group_id or "all")
        return {"items": items}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd w GET /events.")
        raise HTTPException(status_code=502, detail=f"Błąd Spond: {type(exc).__name__}. Szczegóły w logach Render.") from exc


@app.get("/members")
async def members(
    x_pln_token: str | None = Header(default=None),
    group_id: str = Query(..., description="Identyfikator grupy Spond"),
):
    require_token(x_pln_token)
    try:
        group = await cached_request(f"group:{group_id}", CACHE_TTL_MEMBERS, "get_group", group_id)
        return {"items": group.get("members", []) if isinstance(group, dict) else []}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd w GET /members.")
        raise HTTPException(status_code=502, detail=f"Błąd Spond: {type(exc).__name__}. Szczegóły w logach Render.") from exc


def _find_event_by_id(payload: Any, event_id: str, depth: int = 0) -> dict[str, Any] | None:
    """Find an event in the complete Spond event response without relying on
    the optional get_event() convenience method of a particular library version."""
    if depth > 12:
        return None
    if isinstance(payload, dict):
        if str(payload.get("id", "")) == event_id and any(
            key in payload for key in ("heading", "startTimestamp", "recipients", "responses", "type")
        ):
            return payload
        for value in payload.values():
            found = _find_event_by_id(value, event_id, depth + 1)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _find_event_by_id(value, event_id, depth + 1)
            if found is not None:
                return found
    return None


@app.get("/attendance")
async def attendance(
    x_pln_token: str | None = Header(default=None),
    event_id: str = Query(..., description="Identyfikator wydarzenia Spond"),
):
    require_token(x_pln_token)
    try:
        # get_event() is only a convenience lookup against an internal cache and
        # is absent/behaves differently in some spond package versions. Fetch
        # the event list through the same supported method as /events, then
        # locate the exact event ID. This preserves the complete responses and
        # member objects returned by Spond instead of producing HTTP 502.
        events_data = await cached_request(
            f"attendance-source:{event_id}", CACHE_TTL_ATTENDANCE,
            "get_events", include_scheduled=True, max_events=500,
        )
        event = _find_event_by_id(events_data, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Nie znaleziono wydarzenia w danych zwróconych przez Spond.")
        return {"item": event}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd w GET /attendance dla event_id=%s.", event_id)
        raise HTTPException(status_code=502, detail=f"Błąd Spond: {type(exc).__name__}. Szczegóły w logach Render.") from exc

@app.post("/response")
async def change_response(
    payload: dict[str, Any],
    x_pln_token: str | None = Header(default=None),
):
    """Change one Spond member's response; WordPress enforces PLN roles."""
    require_token(x_pln_token)
    event_id = str(payload.get("event_id", "")).strip()
    member_id = str(payload.get("member_id", "")).strip()
    accepted = payload.get("accepted")
    if not event_id or not member_id or not isinstance(accepted, bool):
        raise HTTPException(status_code=400, detail="Wymagane: event_id, member_id i accepted (boolean).")
    try:
        result = await spond_request(
            "change_response", event_id, member_id, {"accepted": "true" if accepted else "false"}
        )
        async with _cache_lock:
            _cache.pop(f"attendance:{event_id}", None)
            _cache.pop(f"attendance-source:{event_id}", None)
            _cache.pop(f"events:{payload.get('group_id') or 'all'}", None)
        return {"ok": True, "item": result}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd podczas zmiany odpowiedzi Spond.")
        raise HTTPException(status_code=502, detail=f"Nie udało się zmienić odpowiedzi Spond: {type(exc).__name__}.") from exc
