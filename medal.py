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


def _urls_from_payload(value: Any) -> list[dict[str, str]]:
    """Find Medal clip URLs in arbitrary nested API/HTML JSON payloads."""
    results: list[dict[str, str]] = []

    def walk(node: Any, inherited_title: str = "", inherited_thumbnail: str = "") -> None:
        if isinstance(node, dict):
            title = inherited_title
            thumbnail = inherited_thumbnail
            for key in ("title", "name", "description"):
                candidate = node.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    title = candidate.strip()[:180]
                    break
            for key in (
                "contentThumbnail", "thumbnail", "thumbnailUrl", "thumbnail_url",
                "previewImage", "preview_image", "imageUrl", "image_url", "coverUrl",
            ):
                candidate = node.get(key)
                if isinstance(candidate, str) and candidate.startswith("https://"):
                    thumbnail = candidate
                    break

            for key, child in node.items():
                if isinstance(child, str) and (key.lower() in {
                    "url", "shareurl", "share_url", "clipurl", "clip_url",
                    "permalink", "link", "href", "canonicalurl",
                } or "/games/" in child):
                    results.append({"url": child, "title": title, "thumbnail": thumbnail})
                else:
                    walk(child, title, thumbnail)
        elif isinstance(node, list):
            for child in node:
                walk(child, inherited_title, inherited_thumbnail)
        elif isinstance(node, str) and ("/games/" in node or r"\/games\/" in node):
            # Some API responses serialize nested state as a JSON string.
            normalized_node = node.replace(r"\/", "/")
            for match in re.findall(
                r"(?:https://(?:www\.)?medal\.tv)?/games/[^\s\"'<>\\]+?/(?:clip|clips)/[A-Za-z0-9_-]+",
                normalized_node,
            ):
                results.append({"url": match if match.startswith("https://") else "https://medal.tv" + match,
                                "title": inherited_title, "thumbnail": inherited_thumbnail})

    walk(value)
    return results


async def _scrape_profile(username: str) -> list[dict[str, str]]:
    """Read the public Videos feed, including lazy-loaded pages, within a bounded time."""
    if async_playwright is None:
        raise HTTPException(status_code=503, detail="Moduł Playwright nie jest zainstalowany. Sprawdź buildCommand Render.")

    profile_url = f"https://medal.tv/u/{username}"
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    api_candidates: list[dict[str, str]] = []
    captured_json = 0
    captured_responses = 0
    response_tasks: set[asyncio.Task] = set()
    stage = "playwright_start"

    def add_candidates(rows: list[dict[str, str]]) -> None:
        for row in rows:
            clip = _clean_clip(row)
            if clip and clip["url"] not in seen:
                seen.add(clip["url"])
                found.append(clip)
                if len(found) >= MAX_CLIPS:
                    return

    async def capture_response(response: Any) -> None:
        nonlocal captured_json, captured_responses
        try:
            request_url = response.url
            if "medal.tv" not in request_url and "medal" not in request_url.lower():
                return
            captured_responses += 1
            content_type = (response.headers.get("content-type") or "").lower()
            if "json" not in content_type:
                return
            body = await response.text()
            if not body or len(body) > 8_000_000:
                return
            captured_json += 1
            try:
                import json
                payload = json.loads(body)
            except Exception:
                payload = body
            api_candidates.extend(_urls_from_payload(payload))
        except Exception:
            return

    async with _BROWSER_LOCK:
        browser = None
        try:
            async with async_playwright() as playwright:
                stage = "chromium_launch"
                browser = await playwright.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--no-zygote"],
                )
                stage = "browser_context"
                context = await browser.new_context(
                    viewport={"width": 1440, "height": 1100},
                    user_agent=("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
                    locale="en-US",
                )
                page = await context.new_page()
                # Avoid waiting on heavy media; clip metadata and thumbnail URLs are in API/DOM data.
                async def filter_heavy_assets(route: Any) -> None:
                    if route.request.resource_type in {"media", "font"}:
                        await route.abort()
                    else:
                        await route.continue_()
                await page.route("**/*", filter_heavy_assets)

                def schedule_response_capture(response: Any) -> None:
                    task = asyncio.create_task(capture_response(response))
                    response_tasks.add(task)
                    task.add_done_callback(response_tasks.discard)
                page.on("response", schedule_response_capture)

                stage = "medal_navigation"
                response = await page.goto(profile_url, wait_until="domcontentloaded", timeout=20000)
                logger.info("Medal profile navigation for %s: status=%s url=%s", username,
                            getattr(response, "status", None), page.url)
                await page.wait_for_timeout(2400)

                # The Videos control is rendered as a tab/link/button depending on viewport.
                # Find it by accessible text first, then inspect hrefs and click the matching node.
                stage = "videos_tab_navigation"
                videos_tab_clicked = False
                try:
                    videos_tab_clicked = await page.evaluate(r"""() => {
                      const visible = (el) => {
                        const r = el.getBoundingClientRect();
                        const s = getComputedStyle(el);
                        return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
                      };
                      const nodes = Array.from(document.querySelectorAll(
                        'a,button,[role="tab"],[role="button"],[role="link"],[aria-label],[data-testid]'
                      ));
                      const norm = (v) => (v || '').replace(/\s+/g, ' ').trim().toLowerCase();
                      const target = nodes.find((el) => {
                        if (!visible(el)) return false;
                        const label = norm(el.innerText || el.textContent || el.getAttribute('aria-label') || el.getAttribute('title'));
                        const href = el.getAttribute('href') || '';
                        return label === 'videos' || /^videos\s*\(\d+\)$/.test(label) || label === 'clips' || /\/(?:videos|clips)(?:[/?#]|$)/i.test(href);
                      });
                      if (!target) return false;
                      target.click();
                      return true;
                    }""")
                except Exception as exc:
                    logger.debug("Medal Videos DOM click failed for %s: %s", username, str(exc)[:200])

                if not videos_tab_clicked:
                    # Playwright's text locator also sees accessible text nested inside buttons.
                    for label in ("Videos", "Clips"):
                        try:
                            locator = page.get_by_text(label, exact=True).last
                            if await locator.count() and await locator.is_visible():
                                await locator.click(timeout=2500)
                                videos_tab_clicked = True
                                break
                        except Exception:
                            pass

                if videos_tab_clicked:
                    logger.info("Medal Videos tab activated for %s.", username)
                    await page.wait_for_timeout(1800)
                else:
                    logger.warning("Medal Videos tab control not detected for %s; scraping visible profile feed and API data.", username)

                # Keep collecting response JSON while scrolling the page AND its nested feed container.
                stage = "videos_feed_scroll"
                for _ in range(8):
                    await page.evaluate(r"""() => {
                      const candidates = [document.scrollingElement, ...document.querySelectorAll('*')];
                      let best = null, bestScore = 0;
                      for (const el of candidates) {
                        if (!el) continue;
                        const max = el.scrollHeight - el.clientHeight;
                        if (max < 160) continue;
                        const score = max * Math.max(1, el.clientWidth);
                        if (score > bestScore) { best = el; bestScore = score; }
                      }
                      if (best) best.scrollTop = Math.min(best.scrollTop + Math.max(best.clientHeight * 0.82, 650), best.scrollHeight);
                      window.scrollBy(0, Math.max(window.innerHeight * 0.7, 500));
                    }""")
                    await page.wait_for_timeout(550)
                    add_candidates(api_candidates)
                    if len(found) >= MAX_CLIPS:
                        break

                # Allow response listeners to finish, but never let one slow API response stall the request.
                if response_tasks:
                    try:
                        await asyncio.wait_for(asyncio.gather(*list(response_tasks), return_exceptions=True), timeout=1.5)
                    except asyncio.TimeoutError:
                        pass
                add_candidates(api_candidates)

                stage = "dom_extraction"
                rows = await page.evaluate(r"""() => {
                  const out = [];
                  const re = /(?:^|\/)games\/[^/]+\/(?:clip|clips)\/[A-Za-z0-9_-]+\/?$/i;
                  const nodes = Array.from(document.querySelectorAll('a[href],[data-href],[data-url],[data-clip-url],[data-clip-id]'));
                  for (const el of nodes) {
                    const rawValues = [el.href, el.getAttribute('href'), el.getAttribute('data-href'),
                      el.getAttribute('data-url'), el.getAttribute('data-clip-url')].filter(Boolean);
                    for (const raw of rawValues) {
                      let u; try { u = new URL(raw, location.href); } catch (_) { continue; }
                      if (!re.test(u.pathname)) continue;
                      const card = el.closest('article,[data-testid],[class*="clip"],[class*="Clip"]') || el;
                      const img = card.querySelector('img');
                      const titleNode = card.querySelector('[title],h1,h2,h3,[class*="title"],[class*="Title"]');
                      out.push({url:u.href, title:(el.getAttribute('aria-label') || el.title ||
                        (titleNode && (titleNode.getAttribute('title') || titleNode.innerText)) ||
                        (img && img.alt) || card.innerText || '').trim(),
                        thumbnail:img ? (img.currentSrc || img.src || img.getAttribute('data-src') || '') : ''});
                    }
                  }
                  const html = document.documentElement.innerHTML.replace(/\\\//g, '/');
                  const matches = html.match(/(?:https?:\/\/(?:www\.)?medal\.tv)?\/games\/[^\s"'<>]+?\/(?:clip|clips)\/[A-Za-z0-9_-]+/gi) || [];
                  for (const raw of matches) {
                    const normalized = raw;
                    out.push({url:normalized.startsWith('http') ? normalized : 'https://medal.tv' + normalized,
                      title:'Klip Medal',thumbnail:''});
                  }
                  return out;
                }""")
                add_candidates(rows)

                # Inline Next/React state can contain feed items not represented as links.
                if len(found) < MAX_CLIPS:
                    try:
                        scripts = await page.locator("script").all_text_contents(timeout=2500)
                        for script_text in scripts:
                            if "/games/" in script_text:
                                add_candidates(_urls_from_payload(script_text))
                                if len(found) >= MAX_CLIPS:
                                    break
                    except Exception:
                        pass

                logger.info(
                    "Medal extraction for %s: videos_tab=%s clips=%d api_json=%d responses=%d api_candidates=%d page_url=%s page_title=%r",
                    username, videos_tab_clicked, len(found), captured_json, captured_responses,
                    len(api_candidates), page.url, await page.title(),
                )
                await context.close()
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Medal profile scrape failed for %s at stage=%s: %s: %s",
                             username, stage, type(exc).__name__, str(exc)[:1000])
            raise HTTPException(status_code=502,
                                detail="Nie udało się odczytać publicznego profilu Medal. Spróbuj ponownie za chwilę.") from exc
        finally:
            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass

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
