"""Public Medal.tv profile clip discovery for PLN.

The profile page is rendered client-side, so this module uses Playwright/Chromium
instead of trying to parse the initial HTML response. It only visits a fixed
Medal.tv profile URL built from a validated username.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import time
from typing import Any
from urllib.parse import urlparse

# Keep Playwright's browser cache identical between Render build and runtime.
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/render/.cache/ms-playwright")

from fastapi import APIRouter, Header, HTTPException, Query

try:
    from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError
except ImportError:  # Keep the rest of the API importable if deployment is misconfigured.
    async_playwright = None
    PlaywrightTimeoutError = TimeoutError

logger = logging.getLogger("pln_medal")
router = APIRouter(prefix="/medal", tags=["Medal.tv"])

PLN_API_TOKEN = os.getenv("PLN_API_TOKEN", "").strip()
CACHE_TTL = max(60, min(86400, int(os.getenv("MEDAL_PROFILE_CACHE_TTL", "900"))))
MAX_CLIPS = 20
_PROFILE_CACHE: dict[str, tuple[float, list[dict[str, str]]]] = {}
_CACHE_LOCK = asyncio.Lock()
_BROWSER_LOCK = asyncio.Lock()
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{2,64}$")
_CLIP_PATH_RE = re.compile(r"^/games/[^/]+/(?:clip|clips)/[A-Za-z0-9_-]+/?$")


def _require_token(value: str | None) -> None:
    if not PLN_API_TOKEN:
        raise HTTPException(status_code=503, detail="PLN_API_TOKEN nie jest skonfigurowany.")
    if not value or not secrets.compare_digest(value, PLN_API_TOKEN):
        raise HTTPException(status_code=401, detail="Nieprawidłowy token API.")


def _clean_clip(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    try:
        parsed = urlparse(str(raw.get("url") or ""))
        if parsed.scheme != "https" or parsed.hostname not in {"medal.tv", "www.medal.tv"}:
            return None
        if not _CLIP_PATH_RE.fullmatch(parsed.path):
            return None
        url = f"https://medal.tv{parsed.path}"
        title = re.sub(r"\s+", " ", str(raw.get("title") or "")).strip()[:180]
        thumbnail = str(raw.get("thumbnail") or "").strip()
        thumb_parsed = urlparse(thumbnail)
        if thumb_parsed.scheme != "https" or not thumb_parsed.hostname:
            thumbnail = ""
        return {"url": url, "title": title or "Klip Medal", "thumbnail": thumbnail, "platform": "medal"}
    except Exception:
        return None


async def _scrape_profile(username: str) -> list[dict[str, str]]:
    if async_playwright is None:
        raise HTTPException(
            status_code=503,
            detail="Moduł Playwright nie jest zainstalowany. Sprawdź buildCommand Render.",
        )

    profile_url = f"https://medal.tv/u/{username}"
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    stage = "playwright_start"

    # Serialize Chromium startup to avoid multiple simultaneous browser processes
    # on the small Render instance.
    async with _BROWSER_LOCK:
        try:
            async with async_playwright() as playwright:
                stage = "chromium_launch"
                browser = await playwright.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                        "--no-zygote",
                    ],
                )
                try:
                    stage = "browser_context"
                    page = await browser.new_page(
                        viewport={"width": 1365, "height": 900},
                        user_agent=(
                            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                        ),
                    )
                    stage = "medal_navigation"
                    response = await page.goto(profile_url, wait_until="domcontentloaded", timeout=35000)
                    logger.info("Medal profile navigation for %s: status=%s url=%s", username, getattr(response, "status", None), page.url)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=10000)
                    except PlaywrightTimeoutError:
                        pass
                    await page.wait_for_timeout(3500)

                    # Profile clips may be lazy-loaded below the fold.
                    for _ in range(4):
                        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        await page.wait_for_timeout(900)

                    stage = "clip_extraction"
                    rows = await page.evaluate(r"""() => {
                      const out = [];
                      const anchors = Array.from(document.querySelectorAll('a[href]'));
                      for (const a of anchors) {
                        let u;
                        try { u = new URL(a.href, location.href); } catch (_) { continue; }
                        if (!/(^|\/)games\/[^/]+\/(clip|clips)\/[A-Za-z0-9_-]+\/?$/.test(u.pathname)) continue;
                        const card = a.closest('article, [data-testid], [class*="clip"], [class*="Clip"]') || a;
                        const img = card.querySelector('img');
                        const titleNode = card.querySelector('[title], h1, h2, h3, [class*="title"], [class*="Title"]');
                        const title = (a.getAttribute('aria-label') || a.title ||
                          (titleNode && (titleNode.getAttribute('title') || titleNode.innerText)) ||
                          (img && img.alt) || card.innerText || '').trim();
                        const thumbnail = img ? (img.currentSrc || img.src ||
                          img.getAttribute('data-src') || img.getAttribute('data-original') || '') : '';
                        out.push({url: u.href, title, thumbnail});
                      }
                      return out;
                    }""")

                    for row in rows:
                        clip = _clean_clip(row)
                        if clip and clip["url"] not in seen:
                            seen.add(clip["url"])
                            found.append(clip)
                            if len(found) >= MAX_CLIPS:
                                break

                    # Some layouts expose clip URLs in rendered markup but not as
                    # ordinary anchors; use a conservative URL-only fallback.
                    if not found:
                        html = await page.content()
                        for match in re.findall(
                            r'https?://(?:www\.)?medal\.tv/games/[^\s"<>]+?/(?:clip|clips)/[A-Za-z0-9_-]+',
                            html,
                        ):
                            clip = _clean_clip({"url": match, "title": "Klip Medal"})
                            if clip and clip["url"] not in seen:
                                seen.add(clip["url"])
                                found.append(clip)
                                if len(found) >= MAX_CLIPS:
                                    break
                finally:
                    await browser.close()
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Medal profile scrape failed for %s at stage=%s: %s: %s", username, stage, type(exc).__name__, str(exc)[:1200])
            raise HTTPException(
                status_code=502,
                detail="Nie udało się odczytać publicznego profilu Medal. Profil może być niedostępny lub Medal zmienił stronę.",
            ) from exc

    return found[:MAX_CLIPS]


@router.get("/profile-clips/{username}")
async def medal_profile_clips(
    username: str,
    x_pln_token: str | None = Header(default=None, alias="X-PLN-Token"),
    refresh: bool = Query(default=False),
):
    """Return up to 20 newest publicly visible clips from a Medal profile."""
    _require_token(x_pln_token)
    username = username.strip()
    if not _USERNAME_RE.fullmatch(username):
        raise HTTPException(status_code=400, detail="Nieprawidłowy nick profilu Medal.")

    now = time.monotonic()
    if not refresh:
        async with _CACHE_LOCK:
            cached = _PROFILE_CACHE.get(username.lower())
            if cached and cached[0] > now:
                clips = cached[1]
                return {"ok": True, "username": username, "count": len(clips), "cached": True, "clips": clips}

    clips = await _scrape_profile(username)
    async with _CACHE_LOCK:
        _PROFILE_CACHE[username.lower()] = (time.monotonic() + CACHE_TTL, clips)
    return {"ok": True, "username": username, "count": len(clips), "cached": False, "clips": clips}
