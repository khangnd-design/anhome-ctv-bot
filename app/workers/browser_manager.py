from __future__ import annotations

import asyncio
import os
import shutil
import sys
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import PlatformStatus


DEFAULT_PLATFORM_URLS = {
    "muse_web": "https://muse.ai",
    "zalo": "https://chat.zalo.me",
    "nhatrovn": "https://quanly.nhatrovn.vn/main/room-sale/init",
    "facebook": "https://www.facebook.com",
}


class BrowserManager:
    """Manages persistent Playwright Chromium contexts per platform."""

    def __init__(self) -> None:
        self._playwright: Any = None
        self._contexts: dict[str, Any] = {}
        self._pages: dict[str, Any] = {}
        self._lock = asyncio.Lock()
        self.nhatrovn_lock = asyncio.Lock()
        self.zalo_lock = asyncio.Lock()

    async def _ensure_playwright(self) -> Any:
        if self._playwright is None:
            from playwright.async_api import async_playwright

            self._playwright = await async_playwright().start()
        return self._playwright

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
            if ctx is None:
                profile_dir = settings.browser_profiles_dir / platform
                profile_dir.mkdir(parents=True, exist_ok=True)
                use_headless = settings.browser_headless if headless is None else headless
                launch_kwargs: dict[str, Any] = {
                    "user_data_dir": str(profile_dir),
                    "headless": use_headless,
                    "viewport": {"width": 1280, "height": 840},
                    "locale": "vi-VN",
                }
                if channel in ("chrome", "msedge") and (
                    sys.platform.startswith("linux") and not shutil.which(
                        "google-chrome" if channel == "chrome" else "microsoft-edge"
                    )
                ):
                    channel = None
                if sys.platform.startswith("linux") and os.environ.get("DISPLAY"):
                    launch_kwargs["headless"] = False
                if settings.in_docker:
                    launch_kwargs["args"] = ["--disable-dev-shm-usage", "--no-sandbox"]
                if channel in ("chrome", "msedge"):
                    try:
                        ctx = await pw.chromium.launch_persistent_context(
                            channel=channel, **launch_kwargs
                        )
                    except Exception:
                        ctx = await pw.chromium.launch_persistent_context(**launch_kwargs)
                else:
                    ctx = await pw.chromium.launch_persistent_context(**launch_kwargs)
                self._contexts[platform] = ctx

            page = self._pages.get(platform)
            if page is None or page.is_closed():
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                self._pages[platform] = page

            url = target_url or DEFAULT_PLATFORM_URLS.get(platform, "about:blank")
            if url and (page.url == "about:blank" or not page.url.startswith(url.rstrip("/"))):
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
