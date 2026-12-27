import asyncio
import aiohttp
import logging
import os
import re
from urllib.parse import quote
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from fastapi import FastAPI, Body, Header, HTTPException, Query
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
CACHE_TTL_POSTS = 120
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
            if method == "get_messages":
                client.messages = None
            if method == "get_posts":
                # Biblioteka Spond przechowuje ostatnią listę postów w kliencie.
                # Czyścimy ją przed pobraniem, aby filtr grupy nie użył starego wyniku.
                client.posts = None
            if method == "create_comment":
                post_id, comment_payload = str(args[0]), dict(args[1])
                async with client.clientsession.post(
                    f"{client.api_url}posts/{post_id}/comments",
                    headers=client.auth_headers,
                    json=comment_payload,
                ) as response:
                    if response.status == 429:
                        raise HTTPException(status_code=429, detail="Spond ograniczył liczbę żądań.", headers={"Retry-After": response.headers.get("Retry-After", "60")})
                    if not response.ok:
                        detail = (await response.text())[:300]
                        raise HTTPException(status_code=response.status if 400 <= response.status < 500 else 502, detail=f"Spond comment HTTP {response.status}: {detail}")
                    try:
                        return await response.json()
                    except Exception:
                        return {"ok": True, "status": response.status}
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


async def fetch_event_direct(client: Any, event_id: str) -> Any:
    """Pobierz wydarzenie bezpośrednio po ID, bez wyszukiwania w client.events."""
    if not event_id:
        raise HTTPException(status_code=400, detail="Brak event_id.")

    # Zapewnij uwierzytelnienie klienta; pobrana lista nie jest źródłem
    # szczegółów wydarzenia, bo może nie zawierać danego ID.
    await client.get_events(include_scheduled=True, max_events=500)

    url = f"{client.api_url}sponds/{event_id}"
    async with client.clientsession.get(
        url,
        headers=client.auth_headers,
        params={"includeComments": "true"},
    ) as response:
        if response.status == 404:
            raise HTTPException(
                status_code=404,
                detail=(
                    "Spond nie udostępnia tego wydarzenia kontu API. "
                    "Może ono nie istnieć albo konto nie ma do niego dostępu."
                ),
            )
        if response.status == 429:
            retry_after = response.headers.get("Retry-After", "60")
            raise HTTPException(
                status_code=429,
                detail="Spond ograniczył liczbę żądań. Spróbuj ponownie później.",
                headers={"Retry-After": str(retry_after)},
            )
        if not response.ok:
            body = await response.text()
            raise HTTPException(
                status_code=response.status if 400 <= response.status < 500 else 502,
                detail=f"Spond zwrócił błąd HTTP {response.status}: {body[:300]}",
            )
        return await response.json()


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
                # regardless of group/filter. Clear it to avoid returning a
                # list previously fetched for a different query.
                client.events = None
            elif method == "get_posts":
                # Posts are also cached on the client without group scoping.
                if hasattr(client, "posts"):
                    client.posts = None
            elif method == "get_messages":
                # Chat list is cached by the SDK; refresh it on cache expiry.
                if hasattr(client, "messages"):
                    client.messages = None
            if method == "get_event":
                # W starszej wersji biblioteki get_event() szuka tylko w cache
                # client.events i rzuca KeyError, gdy nie ma tam danego ID.
                result = await fetch_event_direct(client, str(args[0]))
            elif method == "get_posts" and not hasattr(client, "get_posts"):
                # Kompatybilność ze starszym wydaniem pakietu spond:
                # ten sam endpoint grupowy pobieramy przez sesję uwierzytelnionego klienta.
                if not client.groups:
                    await client.get_groups()
                params = {
                    "type": "PLAIN",
                    "max": str(kwargs.get("max_posts", 50)),
                    "includeComments": str(kwargs.get("include_comments", True)).lower(),
                }
                if kwargs.get("group_id"):
                    params["groupId"] = str(kwargs["group_id"])
                async with client.clientsession.get(
                    f"{client.api_url}posts/", headers=client.auth_headers, params=params
                ) as response:
                    if response.status == 429:
                        raise HTTPException(status_code=429, detail="Spond ograniczył liczbę żądań.", headers={"Retry-After": response.headers.get("Retry-After", "60")})
                    if not response.ok:
                        detail = (await response.text())[:300]
                        raise HTTPException(status_code=response.status if 400 <= response.status < 500 else 502, detail=f"Spond posts HTTP {response.status}: {detail}")
                    result = await response.json()
            else:
                result = await getattr(client, method)(*args, **kwargs)
        except HTTPException:
            raise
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
    version="0.5.0",
    lifespan=lifespan,
)

# PLN Training is an isolated module. It uses its own PostgreSQL tables and
# token, without modifying Spond or Steam handlers.
from training import router as training_router
app.include_router(training_router)

# PLN Medal.tv profile importer. Uses the same PLN_API_TOKEN as Spond/Steam.
from medal import router as medal_router
app.include_router(medal_router)


@app.get("/")
async def root():
    return {"service": "PLN Spond API", "status": "online", "docs": "/docs", "health": "/health"}


@app.get("/health")
async def health():
    return {"status": "ok", "service": "pln-spond-api"}


@app.get("/connection")
async def connection(x_pln_token: str | None = Header(default=None)):
    """Sprawdź rzeczywiste połączenie z kontem Spond i zwróć nazwę konta."""
    require_token(x_pln_token)
    try:
        # get_groups wymusza uwierzytelnienie Spond; wynik jest współdzielony
        # z endpointem /groups przez ten sam krótki cache.
        await cached_request("groups", CACHE_TTL_GROUPS, "get_groups")
        return {"ok": True, "connected": True, "username": SPOND_USERNAME}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd w GET /connection.")
        raise HTTPException(status_code=502, detail=f"Nie udało się uwierzytelnić konta Spond: {type(exc).__name__}. Szczegóły w logach Render.") from exc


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
        if group_id:
            data = await cached_request(cache_key, CACHE_TTL_EVENTS, "get_events", group_id=group_id)
        else:
            data = await cached_request(cache_key, CACHE_TTL_EVENTS, "get_events")
        return {"items": data or []}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd w GET /events.")
        raise HTTPException(status_code=502, detail=f"Błąd Spond: {type(exc).__name__}. Szczegóły w logach Render.") from exc



def _person_name(value: Any) -> str:
    """Return a readable Spond first/last name from a person-like object."""
    if isinstance(value, dict):
        first = (
            value.get("firstName") or value.get("first_name")
            or value.get("givenName") or value.get("given_name")
        )
        last = (
            value.get("lastName") or value.get("last_name")
            or value.get("familyName") or value.get("family_name")
        )
        full = " ".join(str(part).strip() for part in (first, last) if part)
        if full.strip():
            return full.strip()
        for key in ("name", "displayName", "display_name", "fullName", "full_name"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    return ""


def _member_lookup(members: Any) -> dict[str, str]:
    """Index Spond members by member ID and, crucially, nested profile ID."""
    result: dict[str, str] = {}
    if isinstance(members, dict):
        members = members.get("members") or members.get("items") or []
    if not isinstance(members, list):
        return result

    member_id_keys = ("id", "memberId", "member_id", "spondId", "spond_id")
    profile_id_keys = ("id", "profileId", "profile_id", "fromProfileId")
    profile_keys = ("profile", "person", "user", "spondProfile", "spond_profile")

    for member in members:
        if not isinstance(member, dict):
            continue

        # Spond group members commonly store firstName/lastName inside profile.
        people = [member]
        for key in profile_keys:
            nested = member.get(key)
            if isinstance(nested, dict):
                people.append(nested)

        name = ""
        for person in people:
            name = _person_name(person)
            if name:
                break
        if not name:
            continue

        # Keep both the member ID and profile ID: post comments use fromProfileId.
        for key in member_id_keys:
            value = member.get(key)
            if value is not None and str(value).strip():
                result[str(value).strip()] = name

        for person in people[1:]:
            for key in profile_id_keys:
                value = person.get(key)
                if value is not None and str(value).strip():
                    result[str(value).strip()] = name

        # Some API/library versions expose profileId directly on the member.
        for key in ("profileId", "profile_id", "fromProfileId"):
            value = member.get(key)
            if value is not None and str(value).strip():
                result[str(value).strip()] = name

    return result


def _resolve_comment_author(comment: dict[str, Any], member_map: dict[str, str]) -> str:
    """Resolve comment author from embedded person data or Spond member ID."""
    # Spond comments identify their author with fromProfileId (not memberId).
    profile_id = comment.get("fromProfileId") or comment.get("from_profile_id")
    if profile_id is not None and str(profile_id).strip() in member_map:
        return member_map[str(profile_id).strip()]
    # First inspect fields that explicitly describe the author/creator.
    author_keys = (
        "author", "createdBy", "created_by", "creator", "user",
        "member", "profile", "sender", "person",
    )
    for key in author_keys:
        value = comment.get(key)
        if isinstance(value, dict):
            name = _person_name(value)
            if name:
                return name
            for id_key in (
                "memberId", "member_id", "spondMemberId", "spond_member_id",
                "userId", "user_id", "profileId", "profile_id", "fromProfileId", "from_profile_id", "id",
            ):
                candidate = value.get(id_key)
                if candidate is not None and str(candidate).strip() in member_map:
                    return member_map[str(candidate).strip()]
        elif isinstance(value, str) and value.strip() in member_map:
            return member_map[value.strip()]

    # Then look for explicit author ID fields at the comment root.
    for key in (
        "authorId", "author_id", "createdById", "created_by_id",
        "memberId", "member_id", "spondMemberId", "spond_member_id",
        "userId", "user_id", "profileId", "profile_id", "fromProfileId", "from_profile_id",
    ):
        candidate = comment.get(key)
        if candidate is not None and str(candidate).strip() in member_map:
            return member_map[str(candidate).strip()]

    # Some Spond responses nest author data one level deeper.
    def walk(value: Any, depth: int = 0) -> str:
        if depth > 4:
            return ""
        if isinstance(value, dict):
            name = _person_name(value)
            if name:
                return name
            for key in (
                "authorId", "author_id", "createdById", "created_by_id",
                "memberId", "member_id", "spondMemberId", "spond_member_id",
                "userId", "user_id", "profileId", "profile_id", "fromProfileId", "from_profile_id",
            ):
                candidate = value.get(key)
                if candidate is not None and str(candidate).strip() in member_map:
                    return member_map[str(candidate).strip()]
            for key, child in value.items():
                if key in ("id", "postId", "eventId", "commentId"):
                    continue
                found = walk(child, depth + 1)
                if found:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = walk(child, depth + 1)
                if found:
                    return found
        return ""
    return walk(comment)


def _enrich_comments(value: Any, member_map: dict[str, str]) -> Any:
    """Recursively add stable author fields to Spond comment objects."""
    if isinstance(value, list):
        return [_enrich_comments(item, member_map) for item in value]
    if not isinstance(value, dict):
        return value

    enriched = {key: _enrich_comments(item, member_map) for key, item in value.items()}
    # Only enrich objects that look like comments, not every nested Spond object.
    looks_like_comment = any(
        key in value for key in (
            "commentId", "comment_id", "createdAt", "created_at",
            "text", "message", "content", "body",
        )
    )
    if looks_like_comment:
        author = _resolve_comment_author(value, member_map)
        if author:
            enriched["authorName"] = author
            enriched["author_name"] = author
            if isinstance(value.get("author"), dict):
                enriched["author"] = {
                    **value["author"],
                    "name": author,
                    "displayName": author,
                }
    return enriched


@app.get("/posts")
async def posts(
    x_pln_token: str | None = Header(default=None),
    group_id: str = Query(..., description="Identyfikator grupy Spond"),
    max_posts: int = Query(default=50, ge=1, le=100),
):
    """Pobierz wpisy z tablicy wskazanej grupy Spond."""
    require_token(x_pln_token)
    try:
        data = await cached_request(
            f"posts:{group_id}:{max_posts}",
            CACHE_TTL_POSTS,
            "get_posts",
            group_id=group_id,
            max_posts=max_posts,
            include_comments=True,
        )

        # Pobierz członków tej samej grupy i połącz identyfikatory autora
        # komentarza z imieniem i nazwiskiem zwracanym przez Spond.
        group = await cached_request(
            f"group:{group_id}", CACHE_TTL_MEMBERS, "get_group", group_id
        )
        members_data = group.get("members", []) if isinstance(group, dict) else []
        member_map = _member_lookup(members_data)
        enriched = _enrich_comments(data or [], member_map)
        return {"items": enriched, "members_indexed": len(member_map)}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd w GET /posts (group_id=%s).", group_id)
        raise HTTPException(status_code=502, detail=f"Błąd pobierania postów Spond: {type(exc).__name__}. Szczegóły w logach Render.") from exc


@app.get("/chats")
async def chats(
    x_pln_token: str | None = Header(default=None),
    max_chats: int = Query(default=100, ge=1, le=200),
):
    """Pobierz listę rozmów prywatnych i grupowych z konta Spond."""
    require_token(x_pln_token)
    try:
        data = await cached_request(f"chats:{max_chats}", 15, "get_messages", max_chats=max_chats)
        return {"items": data or []}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd pobierania czatów Spond.")
        raise HTTPException(status_code=502, detail=f"Nie udało się pobrać czatów Spond: {type(exc).__name__}. Szczegóły w logach Render.") from exc


@app.post("/chats/message")
async def send_chat_message(
    payload: dict[str, Any] = Body(...),
    x_pln_token: str | None = Header(default=None),
):
    """Wyślij wiadomość tekstową do istniejącej rozmowy Spond."""
    require_token(x_pln_token)
    chat_id = str(payload.get("chat_id", payload.get("chatId", ""))).strip()
    message_text = str(payload.get("text", "")).strip()
    if not chat_id or not message_text:
        raise HTTPException(status_code=400, detail="Wymagane: chat_id i text.")
    if len(message_text) > 4000:
        raise HTTPException(status_code=400, detail="Wiadomość może mieć maksymalnie 4000 znaków.")
    try:
        # Sprawdź, czy rozmowa należy do zalogowanego konta Spond.
        chats_data = await cached_request("chats:100", 15, "get_messages", max_chats=100)
        if not isinstance(chats_data, list) or not any(
            isinstance(item, dict) and str(item.get("id", item.get("chatId", item.get("chat_id", "")))) == chat_id
            for item in chats_data
        ):
            raise HTTPException(status_code=404, detail="Nie znaleziono rozmowy na koncie Spond.")
        result = await spond_request("send_message", message_text, chat_id=chat_id)
        async with _cache_lock:
            for key in list(_cache):
                if key.startswith("chats:"):
                    _cache.pop(key, None)
        return {"ok": True, "item": result}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd wysyłania wiadomości Spond (chat_id=%s).", chat_id)
        raise HTTPException(status_code=502, detail=f"Nie udało się wysłać wiadomości Spond: {type(exc).__name__}.") from exc


@app.post("/comments")
async def create_comment(
    payload: dict = Body(...),
    x_pln_token: str | None = Header(default=None),
):
    """Opublikuj komentarz pod postem Spond."""
    require_token(x_pln_token)
    post_id = str(payload.get("post_id", "")).strip()
    group_id = str(payload.get("group_id", "")).strip()
    text = str(payload.get("text", "")).strip()
    if not post_id or not group_id or not text:
        raise HTTPException(status_code=400, detail="Wymagane: post_id, group_id i text.")
    if len(text) > 5000:
        raise HTTPException(status_code=400, detail="Komentarz może mieć maksymalnie 5000 znaków.")
    try:
        # Ogranicz możliwość komentowania posta spoza wybranej grupy.
        posts_data = await cached_request(
            f"posts:{group_id}:50", CACHE_TTL_POSTS, "get_posts",
            group_id=group_id, max_posts=50, include_comments=True,
        )
        raw_items = posts_data.get("items", posts_data.get("posts", posts_data)) if isinstance(posts_data, dict) else posts_data
        if not isinstance(raw_items, list) or not any(isinstance(item, dict) and str(item.get("id", "")) == post_id for item in raw_items):
            raise HTTPException(status_code=404, detail="Nie znaleziono posta w wybranej grupie Spond.")

        result = await spond_request("create_comment", post_id, {"text": text, "notifications": {"mentions": []}})
        async with _cache_lock:
            _cache.pop(f"posts:{group_id}:50", None)
        return {"ok": True, "item": result}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd publikowania komentarza Spond (post_id=%s).", post_id)
        raise HTTPException(status_code=502, detail=f"Nie udało się opublikować komentarza w Spond: {type(exc).__name__}.") from exc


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


@app.get("/attendance")
async def attendance(
    x_pln_token: str | None = Header(default=None),
    event_id: str = Query(..., description="Identyfikator wydarzenia Spond"),
):
    require_token(x_pln_token)
    try:
        event = await cached_request(f"attendance:{event_id}", CACHE_TTL_ATTENDANCE, "get_event", event_id)
        return {"item": event}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Błąd w GET /attendance.")
        raise HTTPException(status_code=502, detail=f"Błąd Spond: {type(exc).__name__}. Szczegóły w logach Render.") from exc

@app.post("/response")
async def change_response(
    payload: dict[str, Any],
    x_pln_token: str | None = Header(default=None),
):
    """Zmień odpowiedź uczestnika wydarzenia Spond."""
    require_token(x_pln_token)

    event_id = str(payload.get("event_id", "")).strip()
    member_id = str(payload.get("member_id", "")).strip()
    accepted = payload.get("accepted")
    group_id = str(payload.get("group_id", "")).strip()

    if not event_id or not member_id or not isinstance(accepted, bool):
        raise HTTPException(
            status_code=400,
            detail="Wymagane: event_id, member_id i accepted (boolean).",
        )

    try:
        result = await spond_request(
            "change_response",
            event_id,
            member_id,
            {"accepted": "true" if accepted else "false"},
        )

        # Usuń nieaktualne dane wydarzenia i listy odpowiedzi,
        # aby po zmianie statusu panel od razu pobrał świeży stan.
        async with _cache_lock:
            _cache.pop(f"attendance:{event_id}", None)
            _cache.pop(f"events:{group_id or 'all'}", None)

        return {"ok": True, "item": result}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(
            "Błąd podczas zmiany odpowiedzi Spond (event_id=%s, member_id=%s).",
            event_id,
            member_id,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Nie udało się zmienić odpowiedzi Spond: {type(exc).__name__}.",
        ) from exc


# ---------------------------------------------------------------------------
# PLN Steam Inventory proxy
# WOK is the primary provider; direct Steam is a fallback only.
# WOK's compatibility endpoint with parse=0 returns the raw Steam inventory
# structure, allowing us to reuse the existing item normalizer without prices.
# ---------------------------------------------------------------------------
_WOK_API_KEY = os.getenv("WOK_API_KEY", "").strip()
_WOK_BASE_URL = os.getenv("WOK_BASE_URL", "https://woksteamapi.com").rstrip("/")
_STEAM_CACHE: dict[str, tuple[float, Any]] = {}
_STEAM_LOCK = asyncio.Lock()
_STEAM_INVENTORY_COOLDOWN_UNTIL = 0.0
# Keep inventory and static CS2 metadata for 30 days by default.
# A deliberate refresh request bypasses both local and WOK inventory caches.
_STEAM_CACHE_INVENTORY_TTL = max(3600, int(os.getenv("STEAM_INVENTORY_CACHE_TTL", "2592000")))
# Public CS2 item metadata (Polish names + rarity/color), cached locally.
_CS2_META_URL = os.getenv("CS2_METADATA_URL", "https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/skins_not_grouped.json").strip()
_CS2_META_PL_URL = os.getenv("CS2_METADATA_PL_URL", "").strip()
_CS2_META_CACHE: dict[str, Any] = {"expires": 0.0, "by_name": {}}
_CS2_META_LOCK = asyncio.Lock()
_CS2_META_TTL = max(3600, int(os.getenv("CS2_METADATA_CACHE_TTL", "2592000")))


def _steam_retry_after(response: Any, fallback: int) -> int:
    value = response.headers.get("Retry-After") if response is not None else None
    if value:
        try:
            return max(1, min(86400, int(value)))
        except (TypeError, ValueError):
            try:
                retry_at = parsedate_to_datetime(value)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                return max(1, min(86400, int((retry_at - datetime.now(timezone.utc)).total_seconds())))
            except Exception:
                pass
    return fallback


def _steam_check_cooldown() -> None:
    remaining = int(_STEAM_INVENTORY_COOLDOWN_UNTIL - time.monotonic())
    if remaining > 0:
        raise HTTPException(
            status_code=429,
            detail=f"Steam tymczasowo ograniczył zapytania. Następna próba za około {max(1, (remaining + 59) // 60)} min.",
            headers={"Retry-After": str(remaining)},
        )


def _normalize_steam_inventory(data: Any, steam_id: str, source: str) -> dict[str, Any]:
    if not isinstance(data, dict) or not isinstance(data.get("assets"), list):
        raise ValueError("Źródło nie zwróciło surowej listy assets.")
    assets = data.get("assets") or []
    descriptions = data.get("descriptions") or []
    desc_map = {
        f"{d.get('classid', '')}_{d.get('instanceid', '0')}": d
        for d in descriptions if isinstance(d, dict)
    }
    items: list[dict[str, Any]] = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        desc_key = f"{asset.get('classid', '')}_{asset.get('instanceid', '0')}"
        desc = desc_map.get(desc_key)
        if not desc or not desc.get("market_hash_name") or not desc.get("icon_url"):
            continue
        icon_path = quote(str(desc["icon_url"]).lstrip("/"), safe="/")
        rarity_tag = next((tag for tag in (desc.get("tags") or [])
                           if isinstance(tag, dict) and str(tag.get("category", "")).lower() == "rarity"), {})
        rarity_name = str(rarity_tag.get("localized_name") or rarity_tag.get("name") or "")
        rarity_color = str(rarity_tag.get("color") or "")
        if not re.fullmatch(r"[0-9a-fA-F]{6}", rarity_color):
            rarity_fallbacks = {
                "consumer grade": "b0c3d9", "industrial grade": "5e98d9",
                "mil-spec grade": "4b69ff", "restricted": "8847ff",
                "classified": "d32ce6", "covert": "eb4b4b", "contraband": "e4ae39",
                "konsumencka": "b0c3d9", "przemysłowa": "5e98d9",
                "wojskowa": "4b69ff", "ograniczona": "8847ff", "poufna": "d32ce6",
                "tajna": "eb4b4b", "ukryta": "eb4b4b", "kontrabanda": "e4ae39",
            }
            rarity_color = rarity_fallbacks.get(rarity_name.lower(), "b0c3d9")
        try:
            amount = max(1, int(asset.get("amount", 1) or 1))
        except (TypeError, ValueError):
            amount = 1
        items.append({
            "name": str(desc["market_hash_name"]),
            "display_name": str(desc.get("name") or desc["market_hash_name"]),
            "type": str(desc.get("type") or "Przedmiot CS2"),
            "icon": f"https://community.cloudflare.steamstatic.com/economy/image/{icon_path}/160fx160f",
            "marketable": bool(desc.get("marketable")),
            "tradable": bool(desc.get("tradable")),
            "rarity": rarity_name,
            "rarity_color": rarity_color.lower(),
            "classid": str(asset.get("classid", "")),
            "instanceid": str(asset.get("instanceid", "0")),
            "amount": amount,
        })
    return {
        "items": items,
        "count": len(items),
        "updated": int(time.time()),
        "steam_id": steam_id,
        "error": "",
        "source": source,
    }


def _cs2_market_base_name(value: Any) -> tuple[str, str]:
    raw = str(value or "").strip()
    wear_map = {"factory new":"Prosto z fabryki", "minimal wear":"Lekkie zużycie", "field-tested":"Po testach bojowych", "well-worn":"Mocne zużycie", "battle-scarred":"Po ciężkich walkach"}
    match = re.search(r"\s*\((Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)\s*$", raw, re.I)
    wear_pl = wear_map.get(match.group(1).lower(), "") if match else ""
    if match: raw = raw[:match.start()].strip()
    return re.sub(r"\s+", " ", raw.lower().replace("™", "").replace("®", "")), wear_pl


def _cs2_market_key(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold().replace("™", "").replace("®", "")


def _cs2_metadata_entries(payload: Any) -> dict[str, dict[str, Any]]:
    """Index catalogue rows by exact Steam market name and a base-name fallback."""
    result: dict[str, dict[str, Any]] = {}
    def visit(node: Any) -> None:
        if isinstance(node, dict):
            rarity = node.get("rarity") if isinstance(node.get("rarity"), dict) else {}
            market_name = node.get("market_hash_name") or node.get("market_hashname")
            original = node.get("name_original") or market_name or node.get("name")
            localized = node.get("name") or node.get("localized_name")
            color = str(rarity.get("color") or node.get("rarity_color") or "").strip().lstrip("#")
            entry = {"display_name": str(localized or original or "").strip(), "rarity": str(rarity.get("name") or node.get("rarity_name") or "").strip(), "rarity_color": color.lower() if re.fullmatch(r"[0-9a-fA-F]{6}", color) else "", "type": str(node.get("type") or "").strip()}
            if market_name:
                exact_key = _cs2_market_key(market_name)
                if exact_key: result["market:" + exact_key] = entry
            for candidate in (original, localized, market_name):
                if candidate:
                    base_key, _ = _cs2_market_base_name(candidate)
                    if base_key: result.setdefault("base:" + base_key, entry)
            for child in node.values():
                if isinstance(child, (dict, list)): visit(child)
        elif isinstance(node, list):
            for child in node: visit(child)
    visit(payload)
    return result


async def _get_cs2_metadata(force_refresh: bool = False) -> dict[str, dict[str, Any]]:
    now = time.monotonic()
    if not force_refresh and _CS2_META_CACHE.get("expires", 0) > now: return _CS2_META_CACHE.get("by_name", {})
    async with _CS2_META_LOCK:
        if not force_refresh and _CS2_META_CACHE.get("expires", 0) > time.monotonic(): return _CS2_META_CACHE.get("by_name", {})
        try:
            timeout = aiohttp.ClientTimeout(total=20, connect=8)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(_CS2_META_URL, headers={"Accept":"application/json"}) as response:
                    if response.status != 200: raise RuntimeError(f"CS2 metadata HTTP {response.status}")
                    payload = await response.json(content_type=None)
            mapping = _cs2_metadata_entries(payload)
            if not mapping: raise RuntimeError("Katalog CS2 nie zawiera rozpoznawalnych wpisów")
            # Optional Polish fork: localized names override EN, while rarity
            # and HEX colors remain sourced from the upstream game catalogue.
            if _CS2_META_PL_URL:
                try:
                    async with session.get(_CS2_META_PL_URL, headers={"Accept":"application/json"}) as response:
                        if response.status != 200: raise RuntimeError(f"PL catalogue HTTP {response.status}")
                        pl_payload = await response.json(content_type=None)
                    pl_mapping = _cs2_metadata_entries(pl_payload)
                    for key, pl_entry in pl_mapping.items():
                        merged = dict(mapping.get(key, {}))
                        if pl_entry.get("display_name"): merged["display_name"] = pl_entry["display_name"]
                        if pl_entry.get("type"): merged["type"] = pl_entry["type"]
                        mapping[key] = merged
                    logger.info("Dołączono polskie nazwy katalogowe CS2: %s wpisów.", len(pl_mapping))
                except Exception as pl_exc:
                    logger.warning("Polski katalog CS2 niedostępny; pozostają nazwy bazowe: %s", pl_exc)
            _CS2_META_CACHE["by_name"] = mapping
            _CS2_META_CACHE["expires"] = time.monotonic() + _CS2_META_TTL
            logger.info("Załadowano katalog metadanych CS2: %s wpisów.", len(mapping))
        except Exception as exc:
            logger.warning("Nie udało się odświeżyć polskiej bazy metadanych CS2: %s", exc)
            _CS2_META_CACHE["expires"] = time.monotonic() + 900
        return _CS2_META_CACHE.get("by_name", {})


def _translate_cs2_type(value: Any) -> str:
    raw = str(value or "").strip()
    mapping = {"weapon":"Broń", "rifle":"Karabin", "sniper rifle":"Karabin snajperski", "pistol":"Pistolet", "smg":"Pistolet maszynowy", "shotgun":"Strzelba", "knife":"Nóż", "gloves":"Rękawice", "sticker":"Naklejka", "graffiti":"Graffiti", "agent":"Agent", "container":"Skrzynia", "case":"Skrzynia", "music kit":"Zestaw muzyczny", "patch":"Naszywka", "collectible":"Przedmiot kolekcjonerski", "charm":"Zawieszka", "key":"Klucz"}
    return mapping.get(raw.lower(), raw or "Przedmiot CS2")


def _canonical_cs2_rarity_color(rarity: Any, supplied_color: Any = "") -> str:
    """Return canonical CS2 rarity HEX, overriding inconsistent source colors."""
    key = str(rarity or "").strip().casefold()
    # English game rarity names and Polish localized equivalents/aliases.
    canonical = {
        "covert": "eb4b4b", "tajna": "eb4b4b", "ukryta": "eb4b4b",
        "classified": "d32ce6", "poufna": "d32ce6",
        "restricted": "8847ff", "ograniczona": "8847ff",
        "mil-spec grade": "4b69ff", "mil spec grade": "4b69ff",
        "mil-spec": "4b69ff", "mil spec": "4b69ff", "wojskowa": "4b69ff",
    }
    if key in canonical:
        return canonical[key]
    # Some sources append a descriptor around the rarity label.
    for label, color in canonical.items():
        if re.search(r"(?<![a-ząćęłńóśźż])" + re.escape(label) + r"(?![a-ząćęłńóśźż])", key):
            return color
    color = str(supplied_color or "").strip().lstrip("#").lower()
    return color if re.fullmatch(r"[0-9a-f]{6}", color) else "b0c3d9"


async def _normalize_wok_inventory(data: Any, steam_id: str, force_metadata_refresh: bool = False) -> dict[str, Any]:
    if not isinstance(data, dict): raise ValueError("WOK nie zwrócił obiektu JSON.")
    status = str(data.get("status") or "").lower()
    if status not in {"ok", "empty"}:
        detail = str(data.get("error") or data.get("detail") or status or "brak statusu")
        raise RuntimeError(f"WOK inventory status={status or 'unknown'}: {detail[:180]}")
    rows = data.get("items") or []
    if not isinstance(rows, list): raise ValueError("WOK zwrócił nieprawidłową listę items.")
    metadata = await _get_cs2_metadata(force_refresh=force_metadata_refresh)
    items: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict): continue
        name = str(row.get("markethashname") or row.get("marketname") or row.get("name") or "").strip()
        if not name: continue
        base_key, wear_pl = _cs2_market_base_name(name)
        meta = metadata.get("market:" + _cs2_market_key(name)) or metadata.get("base:" + base_key, {})
        localized = str(row.get("localized_name") or row.get("display_name_pl") or meta.get("display_name") or "").strip()
        display_name = localized + (f" ({wear_pl})" if wear_pl else "") if localized else str(row.get("marketname") or row.get("name") or name)
        icon_value = str(row.get("icon_url") or row.get("image_url") or row.get("icon") or row.get("image") or "").strip()
        icon_url = icon_value if icon_value.startswith(("https://", "http://")) else ""
        if icon_value and not icon_url:
            icon_url = f"https://community.cloudflare.steamstatic.com/economy/image/{quote(icon_value.lstrip('/'), safe='/')}/160fx160f"
        try: amount = max(1, int(row.get("count", row.get("amount", 1)) or 1))
        except (TypeError, ValueError): amount = 1
        rarity = str(row.get("rarity") or meta.get("rarity") or "").strip()
        rarity_color = _canonical_cs2_rarity_color(
            rarity, row.get("rarity_color") or meta.get("rarity_color") or ""
        )
        items.append({"name":name,"display_name":display_name,"type":_translate_cs2_type(row.get("type") or meta.get("type")),"icon":icon_url,"marketable":bool(row.get("marketable",False)),"tradable":bool(row.get("tradable",False)),"rarity":rarity,"rarity_color":rarity_color.lower(),"classid":str(row.get("classid") or ""),"instanceid":str(row.get("instanceid") or "0"),"amount":amount})
    return {"items":items,"count":len(items),"updated":int(time.time()),"steam_id":steam_id,"error":"","source":"wok","wok_status":status,"total_items":int(data.get("items_total") or sum(item["amount"] for item in items))}


async def _wok_get_inventory(steam_id: str, force_refresh: bool = False) -> dict[str, Any]:
    if not _WOK_API_KEY:
        raise RuntimeError("Brak WOK_API_KEY w zmiennych środowiskowych Render.")
    # Current WOK contract: normalized grouped items in `items`; parse=0 is
    # not a supported raw-assets mode for this endpoint.
    url = f"{_WOK_BASE_URL}/v1/inventory"
    params = {
        "steam_id": steam_id,
        "game": "cs2",
        "top": "0",
    }
    if force_refresh:
        params["no_cache"] = "1"
    timeout = aiohttp.ClientTimeout(total=35, connect=10)
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {_WOK_API_KEY}",
        "User-Agent": "PLN-Steam-Inventory/1.3.5",
    }
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async with session.get(url, params=params) as response:
            if response.status != 200:
                body = (await response.text())[:300]
                retry_after = response.headers.get("Retry-After")
                suffix = f" (Retry-After: {retry_after})" if retry_after else ""
                raise RuntimeError(f"WOK HTTP {response.status}{suffix}: {body}")
            try:
                data = await response.json(content_type=None)
            except Exception as exc:
                raise RuntimeError("WOK zwrócił nieprawidłowy JSON.") from exc
            return await _normalize_wok_inventory(data, steam_id, force_metadata_refresh=force_refresh)


async def _steam_get_json_locked(url: str, params: dict[str, str] | None = None) -> Any:
    """Caller must hold _STEAM_LOCK. Used only for fallback inventory requests."""
    global _STEAM_INVENTORY_COOLDOWN_UNTIL
    _steam_check_cooldown()
    timeout = aiohttp.ClientTimeout(total=25, connect=10)
    headers = {
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (compatible; PLN-Steam-Inventory/1.3.5)",
    }
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async with session.get(url, params=params) as response:
            if response.status == 429:
                cooldown = _steam_retry_after(response, 300)
                _STEAM_INVENTORY_COOLDOWN_UNTIL = time.monotonic() + cooldown
                logger.warning("Steam HTTP 429 (fallback inventory); wstrzymuję pobieranie na %s s.", cooldown)
                raise RuntimeError(f"Steam HTTP 429; ponowna próba za {cooldown} s.")
            if response.status == 403:
                raise RuntimeError("Steam odrzucił dostęp — ekwipunek może być prywatny.")
            if response.status != 200:
                body = (await response.text())[:220]
                raise RuntimeError(f"Steam HTTP {response.status}: {body}")
            try:
                return await response.json(content_type=None)
            except Exception as exc:
                raise RuntimeError("Steam zwrócił nieprawidłowy JSON.") from exc


async def _steam_fallback_inventory(steam_id: str) -> dict[str, Any]:
    base_url = f"https://steamcommunity.com/inventory/{steam_id}/730/2"
    assets: list[dict[str, Any]] = []
    descriptions: list[dict[str, Any]] = []
    last_assetid = ""
    for _page in range(5):
        params = {"l": "polish", "count": "2000"}
        if last_assetid:
            params["start_assetid"] = last_assetid
        data = await _steam_get_json_locked(base_url, params)
        if not isinstance(data, dict) or "assets" not in data:
            raise RuntimeError("Steam nie zwrócił prawidłowych danych ekwipunku.")
        assets.extend(data.get("assets") or [])
        descriptions.extend(data.get("descriptions") or [])
        if not data.get("more_items") or not data.get("last_assetid"):
            break
        last_assetid = str(data["last_assetid"])
    return _normalize_steam_inventory({"assets": assets, "descriptions": descriptions}, steam_id, "steam")


@app.get("/steam/inventory/{steam_id}")
async def steam_inventory(
    steam_id: str,
    x_pln_token: str | None = Header(default=None),
    refresh: bool = Query(default=False, description="Wymuś ponowne pobranie ekwipunku i metadanych"),
):
    """Fetch CS2 inventory: WOK primary, direct Steam fallback, stale cache last."""
    require_token(x_pln_token)
    if not re.fullmatch(r"7656119[0-9]{10}", steam_id):
        raise HTTPException(status_code=400, detail="Nieprawidłowy SteamID64.")
    cache_key = f"steam:inventory:{steam_id}"
    now = time.monotonic()
    cached = _STEAM_CACHE.get(cache_key)
    if not refresh and cached and cached[0] > now:
        return cached[1]

    async with _STEAM_LOCK:
        now = time.monotonic()
        cached = _STEAM_CACHE.get(cache_key)
        if not refresh and cached and cached[0] > now:
            return cached[1]
        stale_result = cached[1] if cached else None

        wok_error = ""
        try:
            result = await _wok_get_inventory(steam_id, force_refresh=refresh)
            _STEAM_CACHE[cache_key] = (time.monotonic() + _STEAM_CACHE_INVENTORY_TTL, result)
            logger.info("Ekwipunek %s pobrany przez WOK (%s przedmiotów).", steam_id, result["count"])
            return result
        except Exception as exc:
            wok_error = f"WOK: {type(exc).__name__}: {str(exc)[:220]}"
            logger.warning("WOK nie pobrał ekwipunku %s; uruchamiam fallback Steam. Powód: %s", steam_id, wok_error)

        try:
            result = await _steam_fallback_inventory(steam_id)
            result["fallback_reason"] = wok_error
            _STEAM_CACHE[cache_key] = (time.monotonic() + _STEAM_CACHE_INVENTORY_TTL, result)
            logger.info("Ekwipunek %s pobrany awaryjnie bezpośrednio ze Steam (%s przedmiotów).", steam_id, result["count"])
            return result
        except Exception as steam_exc:
            logger.warning("Nie udało się pobrać ekwipunku %s ani przez WOK, ani Steam: %s", steam_id, steam_exc)
            if stale_result is not None:
                stale = dict(stale_result)
                stale["stale"] = True
                stale["fallback_reason"] = f"{wok_error}; Steam: {str(steam_exc)[:180]}"
                return stale
            raise HTTPException(
                status_code=502,
                detail=f"Nie udało się pobrać ekwipunku przez WOK ani Steam. {wok_error}; Steam: {str(steam_exc)[:180]}",
            ) from steam_exc


@app.post("/steam/prices")
async def steam_prices(
    payload: dict[str, Any] = Body(default={}),
    x_pln_token: str | None = Header(default=None),
):
    """Compatibility endpoint for older WordPress plugin versions; no price providers are queried."""
    require_token(x_pln_token)
    return {
        "prices": {},
        "price_labels": {},
        "price_sources": {},
        "checked": 0,
        "currency": "EUR",
        "rate_limited": False,
        "fallback_configured": False,
        "disabled": True,
        "message": "Pobieranie cen rynkowych jest wyłączone. Ekwipunek nadal jest pobierany bez zmian.",
    }
