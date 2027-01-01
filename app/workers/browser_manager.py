from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import sys
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import PlatformStatus

logger = logging.getLogger(__name__)

DEFAULT_PLATFORM_URLS = {
    "muse_web": "https://muse.ai",
    "zalo": "https://chat.zalo.me",
    "nhatrovn": "https://quanly.nhatrovn.vn/main/room-sale/init",
    "facebook": "https://www.facebook.com",
}

_FB_HOSTS = {"facebook.com", "www.facebook.com", "web.facebook.com"}


def _base_domain(hostname: str) -> str:
    host = (hostname or "").strip().lower().rstrip(".")
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def _same_app_destination(platform: str, current_url: str, target_url: str) -> bool:
    """Avoid full SPA reloads when already inside the target web app."""
    if not current_url or current_url == "about:blank" or not target_url:
        return False
    if current_url.startswith(target_url.rstrip("/")):
        return True
    try:
        cur = urlsplit(current_url)
        tgt = urlsplit(target_url)
    except ValueError:
        return False
    if cur.scheme != tgt.scheme or not cur.hostname or not tgt.hostname:
        return False
    cur_host = cur.hostname.lower()
    tgt_host = tgt.hostname.lower()
    if platform == "muse_web":
        return cur_host == tgt_host or _base_domain(cur_host) == _base_domain(tgt_host)
    if platform == "facebook":
        if (
            tgt_host in _FB_HOSTS
            and cur_host in _FB_HOSTS
            and re.fullmatch(r"/messages/t/?", tgt.path)
            and re.match(r"^/messages/(?:e2ee/)?t(?:/|$)", cur.path)
        ):
            return True
    if platform == "zalo":
        if cur_host in {"chat.zalo.me", "id.zalo.me"} and tgt_host in {"chat.zalo.me", "id.zalo.me"}:
            return True
    return False


class BrowserManager:
    """Manages persistent Playwright Chromium contexts per platform."""

    def __init__(self) -> None:
        self._playwright: Any = None
        self._contexts: dict[str, Any] = {}
        self._pages: dict[str, Any] = {}
        self._lock = asyncio.Lock()
        self.nhatrovn_lock = asyncio.Lock()
        self.zalo_lock = asyncio.Lock()
        self.muse_lock = asyncio.Lock()
        self.muse_turn_count: int = 0
        self.muse_needs_reset: bool = False

    async def _ensure_playwright(self) -> Any:
        if self._playwright is None:
            from playwright.async_api import async_playwright

            self._playwright = await async_playwright().start()
        return self._playwright

    def active_count(self) -> int:
        return sum(not page.is_closed() for page in self._pages.values())

    async def _launch_context(self, pw: Any, platform: str, headless: bool | None, channel: str | None) -> Any:
        profile_dir = settings.browser_profiles_dir / platform
        profile_dir.mkdir(parents=True, exist_ok=True)
        args = [
            "--disable-gpu", "--disable-extensions", "--disable-background-networking",
            "--disable-renderer-backgrounding", "--disable-background-timer-throttling",
            "--disable-ipc-flooding-protection", "--no-first-run", "--no-default-browser-check",
            "--metrics-recording-only", "--mute-audio", "--disable-component-update",
        ]
        if settings.in_docker:
            args.extend(["--disable-dev-shm-usage", "--no-sandbox"])
        linux = sys.platform.startswith("linux")
        use_headless = settings.browser_headless if headless is None else headless
        kwargs: dict[str, Any] = {
            "user_data_dir": str(profile_dir), "args": args,
            "headless": False if linux and os.environ.get("DISPLAY") else use_headless,
            "viewport": {"width": 1280, "height": 840}, "locale": "vi-VN",
        }
        if channel in ("chrome", "msedge"):
            binary = "google-chrome" if channel == "chrome" else "microsoft-edge"
            if not linux or shutil.which(binary):
                try:
                    return await pw.chromium.launch_persistent_context(channel=channel, **kwargs)
                except (PlaywrightError, OSError):
                    logger.warning("Cannot launch %s for %s, using bundled Chromium", channel, platform)
        return await pw.chromium.launch_persistent_context(**kwargs)

    @staticmethod
    async def _trim_extra_pages(ctx: Any, keep_page: Any) -> None:
        for tab in list(ctx.pages):
            if tab is keep_page or tab.is_closed():
                continue
            try:
                await asyncio.wait_for(tab.close(), timeout=3)
            except (PlaywrightError, TimeoutError):
                logger.warning("Could not close an extra browser tab")

    async def get_page(
        self,
        platform: str,
        target_url: str | None = None,
        headless: bool | None = None,
        channel: str | None = None,
    ) -> Any:
        async with self._lock:
            pw = await self._ensure_playwright()
            ctx = self._contexts.get(platform)
            page = self._pages.get(platform)
            if ctx is not None and (page is None or page.is_closed()):
                try:
                    page = next((tab for tab in ctx.pages if not tab.is_closed()), None) or await ctx.new_page()
                except (PlaywrightError, OSError):
                    # Context was closed manually by the user; relaunch cleanly.
                    await self.close_platform(platform)
                    ctx = None
            if ctx is None:
                ctx = await self._launch_context(pw, platform, headless, channel)
                self._contexts[platform] = ctx
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            if page is None:
                raise RuntimeError(f"No browser page available for {platform}")
            self._pages[platform] = page
            await self._trim_extra_pages(ctx, page)
            url = target_url or DEFAULT_PLATFORM_URLS.get(platform, "about:blank")
            if url and not _same_app_destination(platform, page.url, url):
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            return page

    async def open_login_session(
        self, platform: str, url: str | None = None, channel: str | None = None
    ) -> str:
        """Open a visible browser window so the user can log in once manually."""
        # Close existing headless context if any so we can relaunch headed
        await self.close_platform(platform)
        target = url or DEFAULT_PLATFORM_URLS.get(platform, "https://www.google.com")
        await self.get_page(platform, target_url=target, headless=False, channel=channel)
        return target

    async def detect_login_wall(self, page: Any, indicators: list[str]) -> bool:
        if not indicators:
            return False
        try:
            combined = page.locator(indicators[0])
            for selector in indicators[1:]:
                combined = combined.or_(page.locator(selector))
            return bool(await combined.filter(visible=True).first.is_visible())
        except Exception:
            pass
        for selector in indicators:
            try:
                if await page.locator(selector).first.is_visible(timeout=500):
                    return True
            except Exception:
                continue
        return False

    async def close_platform(self, platform: str) -> None:
        ctx = self._contexts.pop(platform, None)
        self._pages.pop(platform, None)
        if platform == "muse_web":
            self.muse_turn_count = 0
            self.muse_needs_reset = False
        if ctx is not None:
            try:
                await ctx.close()
            except Exception:
                pass

    async def close_all(self) -> None:
        for platform in list(self._contexts.keys()):
            await self.close_platform(platform)
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None


async def update_platform_status(
    session: AsyncSession, platform: str, status: str, message: str
) -> None:
    record = await session.get(PlatformStatus, platform)
    if record is None:
        record = PlatformStatus(platform=platform, status=status, message=message)
        session.add(record)
    else:
        record.status = status
        record.message = message
        record.updated_at = datetime.now()
    await session.commit()


browser_manager = BrowserManager()
