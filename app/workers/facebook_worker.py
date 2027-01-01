from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit
from uuid import uuid4

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout
from playwright.async_api import expect
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import (
    BotSettings,
    Conversation,
    Lead,
    Message,
    MessengerThreadScan,
    PlatformStatus,
    PostQueue,
    Room,
)
from app.services.caption_processor import create_unique_image_variant
from app.services.group_router import (
    classify_fb_group,
    clean_scraped_group_title,
    load_group_meta,
    summarize_group_buckets,
)
from app.services.llm_provider import LLMService, ManualInterventionRequired
from app.services.rental_trigger import matches_rental_trigger, split_trigger_keywords
from app.services.room_context import get_passive_room_context
from app.services.room_matcher import rank_matching_rooms
from app.workers.browser_manager import BrowserManager, update_platform_status
from app.workers.messenger_dom import (
    FIND_REQUEST_ACCEPT,
    READ_PROFILE_RELATIONSHIP,
    READ_THREAD,
    SCAN_THREADS,
)

logger = logging.getLogger(__name__)
MESSENGER_URL = re.compile(r"https://(?:web\.|www\.)?facebook\.com/messages/.*", re.IGNORECASE)


def _thread_id(url: str) -> str:
    if not MESSENGER_URL.fullmatch(url):
        return ""
    match = re.fullmatch(
        r"/messages/(?:(?:archived|requests|filtered)/)?(?:e2ee/)?t/([\w.-]+)/?", urlsplit(url).path
    )
    return match[1] if match else ""


class _StopMessenger(Exception):
    """Stop the whole poll when the account or operator needs attention."""


def _facebook_profile_key(url: str) -> str:
    """Validate a profile destination before opening a tab or trusting a redirect."""
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in {"facebook.com", "www.facebook.com", "web.facebook.com", "m.facebook.com"}
            or parsed.username or parsed.password or parsed.port not in {None, 443}
        ):
            return ""
        if parsed.path == "/profile.php":
            identity = parse_qs(parsed.query).get("id", [""])[0]
            return identity if re.fullmatch(r"\d+", identity) else ""
        identity = parsed.path.strip("/").casefold()
        if not re.fullmatch(r"[\w.-]+", identity) or identity in {
            "messages", "help", "groups", "settings", "marketplace", "watch", "gaming",
            "login", "checkpoint", "captcha", "recover", "privacy", "policies", "notifications",
            "friends", "me", "home", "home.php", "search", "pages", "events", "share",
            "reel", "reels", "story", "stories", "photo", "photos", "l.php", "profile.php",
        }:
            return ""
        return identity
    except ValueError:
        return ""


GROUP_URL = re.compile(
    r"https://(?:(?:www|m|web)\.)?facebook\.com/groups/([\w-][\w.-]*)/?(?:[?#].*)?",
    re.IGNORECASE,
)


_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")


def _normalize_reply_words(text: str) -> list[str]:
    return _ZERO_WIDTH_RE.sub("", text or "").split()


async def human_type(locator, text: str) -> None:
    await locator.click()
    page = getattr(locator, "page", None)
    chunks = text.split("\n")
    for idx, chunk in enumerate(chunks):
        if idx > 0:
            await locator.press("Shift+Enter")
        if chunk:
            if page is not None and hasattr(page, "keyboard"):
                await page.keyboard.insert_text(chunk)
            else:
                await locator.type(chunk, delay=random.randint(4, 10))
    await asyncio.sleep(0.15)


async def _find_matching_rooms(
    session: AsyncSession, area: str = "", budget_vnd: int = 0, query_text: str = ""
) -> list[dict]:
    stmt = select(Room).where(Room.status == "available").order_by(Room.created_at.desc(), Room.id.desc())
    rooms = list((await session.scalars(stmt)).all())
    return rank_matching_rooms(rooms, query_text=query_text, area=area, budget_vnd=budget_vnd)


MAX_AUTO_JOINS_PER_DAY = 6


class FacebookWorker:
    def __init__(self, manager: BrowserManager) -> None:
        self.manager = manager
        self._publish_lock = asyncio.Lock()
        self._auto_join_history: list[date] = []
        self._profile_relationship_cache: dict[tuple[str, str], tuple[bool, float]] = {}

    def _can_auto_join_today(self) -> bool:
        return self._auto_join_history.count(date.today()) < MAX_AUTO_JOINS_PER_DAY

    def _record_auto_join(self) -> None:
        today = date.today()
        self._auto_join_history = [d for d in self._auto_join_history if d == today]
        self._auto_join_history.append(today)

    def is_busy(self) -> bool:
        return self._publish_lock.locked()

    async def publish_due_posts(self, session: AsyncSession) -> int:
        async with self._publish_lock:
            cfg = await session.get(BotSettings, 1, populate_existing=True)
            if not cfg or not cfg.auto_post_groups or cfg.emergency_paused:
                return 0
            item = await session.scalar(
                select(PostQueue)
                .where(PostQueue.status == "approved", PostQueue.scheduled_at <= datetime.now())
                .order_by(PostQueue.scheduled_at, PostQueue.id)
                .limit(1)
            )
            if item is None:
                return 0
            ok, _ = await self._publish_single_post(session, item, cfg, require_auto_post=True)
            return int(ok)

    async def sync_target_group_names(self, session: AsyncSession, max_groups: int = 250) -> dict[str, Any]:
        """Refresh unknown or polluted cached Facebook group titles."""
        async with self._publish_lock:
            cfg = await session.get(BotSettings, 1, populate_existing=True)
            if cfg is None:
                return {"ok": False, "updated": 0, "total": 0, "remaining": 0, "message": "Chưa có cấu hình bot."}
            urls: list[str] = json.loads(cfg.target_fb_groups_json or "[]")
            try:
                cached_names = json.loads(cfg.target_fb_group_meta_json or "{}")
            except json.JSONDecodeError:
                cached_names = {}
            cached_names = (
                {str(k): str(v) for k, v in cached_names.items()} if isinstance(cached_names, dict) else {}
            )
            meta = load_group_meta(cfg.target_fb_group_meta_json)
            cfg.target_fb_group_meta_json = json.dumps(meta, ensure_ascii=False)
            unknown_urls = [
                url for url in urls if classify_fb_group(url, cached_names.get(url, "")).bucket == "unknown"
            ][:max_groups]
            if not unknown_urls:
                await session.commit()
                return {
                    "ok": True,
                    "updated": 0,
                    "total": len(urls),
                    "remaining": 0,
                    "message": f"Đã lưu {len(urls)} nhóm — tất cả nhóm đã có tên.",
                    "summary": summarize_group_buckets(urls, meta),
                }

            selectors = settings.load_selectors().get("facebook_group", {})
            channel = cfg.fb_browser_channel or "chrome"
            updated = 0
            for url in unknown_urls:
                page = await self.manager.get_page("facebook", url, channel=channel)
                if await self.manager.detect_login_wall(
                    page, selectors.get("login_wall_indicators", [])
                ) or re.search(r"/(checkpoint|captcha|login)(?:[/?#]|$)", page.url, re.IGNORECASE):
                    msg = "Facebook yêu cầu đăng nhập hoặc xác minh. Đã dừng quét tên nhóm."
                    await update_platform_status(session, "facebook", "needs_attention", msg)
                    cfg.target_fb_group_meta_json = json.dumps(meta, ensure_ascii=False)
                    await session.commit()
                    return {
                        "ok": False,
                        "updated": updated,
                        "message": msg,
                        "summary": summarize_group_buckets(urls, {**cached_names, **meta}),
                    }

                title = ""
                try:
                    h1 = page.locator("h1").first
                    if await h1.count() > 0:
                        title = clean_scraped_group_title(await h1.inner_text(timeout=1500))
                except PlaywrightError as exc:
                    logger.warning("Không đọc được tiêu đề nhóm Facebook (%s)", type(exc).__name__)
                    title = ""
                if not title:
                    try:
                        title = clean_scraped_group_title(await page.title())
                    except PlaywrightError as exc:
                        logger.warning("Không đọc được tên trang Facebook (%s)", type(exc).__name__)
                        title = ""
                if title:
                    meta[url] = title
                    updated += 1
                    if updated % 10 == 0:
                        cfg.target_fb_group_meta_json = json.dumps(meta, ensure_ascii=False)
                        await session.commit()
                await asyncio.sleep(0.6)

            cfg.target_fb_group_meta_json = json.dumps(meta, ensure_ascii=False)
            summary = summarize_group_buckets(urls, {**cached_names, **meta})
            remaining = int(summary.get("unknown", 0))
            msg = f"Đã lưu {len(urls)} nhóm, cập nhật tên {updated} nhóm (còn {remaining} nhóm chưa rõ tên)."
            await update_platform_status(session, "facebook", "ready", msg)
            await session.commit()
            return {
                "ok": True,
                "total": len(urls),
                "updated": updated,
                "remaining": remaining,
                "message": msg,
                "summary": summary,
            }

    async def publish_post_by_id(
        self, session: AsyncSession, post_id: int, dry_run: bool = False
    ) -> tuple[bool, str | dict]:
        async with self._publish_lock:
            cfg = await session.get(BotSettings, 1, populate_existing=True)
            item = await session.get(PostQueue, post_id, populate_existing=True)
            if not cfg or not item:
                return False, "Không tìm thấy cấu hình hoặc bài đăng."
            return await self._publish_single_post(session, item, cfg, dry_run=dry_run)

    async def _publish_single_post(
        self, session: AsyncSession, due_item: PostQueue, cfg: BotSettings, dry_run: bool = False,
        require_auto_post: bool = False,
    ) -> tuple[bool, str | dict]:
        channel = cfg.fb_browser_channel or "chrome"
        report = {
            "post_id": due_item.id,
            "dry_run": dry_run,
            "channel": channel,
            "group_verified": False,
            "login_wall": None,
            "composer_trigger": False,
            "dialog_open": False,
            "composer_textbox": False,
            "composer_photo_input": None,
            "photo_input_enabled": None,
            "image_count": 0,
            "variant_count": 0,
            "uploaded_count": 0,
            "caption_filled": False,
            "composer_submit": False,
            "submit_visible": False,
            "submit_enabled": False,
            "submit_ready": False,
            "clicked_submit": False,
        }

        def failure(message: str) -> tuple[bool, str | dict]:
            if dry_run:
                return False, {**report, "message": message}
            return False, message

        if cfg.emergency_paused:
            return failure("Bot đang tạm dừng khẩn cấp.")
        if due_item.status not in {"pending_approval", "approved", "failed"} or due_item.posted_at:
            return failure("Bài đã đăng hoặc bị bỏ qua.")
        if dry_run and cfg.auto_post_groups and due_item.status == "approved":
            return failure("Tắt đăng nhóm tự động trước khi thử bài đã duyệt để tránh gửi theo lịch.")
        if not dry_run:
            platform = await session.get(PlatformStatus, "facebook")
            if platform and platform.status == "needs_attention":
                return False, platform.message
            today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            posted = await session.scalar(
                select(func.count(PostQueue.id)).where(PostQueue.status == "posted", PostQueue.posted_at >= today)
            )
            if (posted or 0) >= cfg.max_posts_per_day:
                due_item.error_message = "Đã đạt giới hạn bài đăng trong ngày."
                await session.commit()
                return False, due_item.error_message

        selectors = settings.load_selectors().get("facebook_group", {})
        page = None
        submission_started = False
        check_group = "Chưa xác nhận kết quả. Kiểm tra bài trong nhóm trước khi thử lại."

        async def blocked() -> bool:
            if page is None:
                return False
            return await self.manager.detect_login_wall(page, selectors.get("login_wall_indicators", [])) or bool(
                re.search(r"/(checkpoint|captcha|login)(?:[/?#]|$)", page.url, re.IGNORECASE)
            )

        async def request_login() -> tuple[bool, str | dict]:
            message = "Facebook yêu cầu đăng nhập hoặc xác minh. Mở trình duyệt đăng nhập để xử lý thủ công."
            if dry_run:
                report["login_wall"] = True
                return failure(message)
            # A challenge after clicking Post leaves the result unknown. Do not resubmit on the next tick.
            if submission_started:
                due_item.status = "pending_approval"
            due_item.error_message = check_group if submission_started else message
            await update_platform_status(session, "facebook", "needs_attention", message)
            return False, message

        async def defer_join(message: str) -> tuple[bool, str]:
            due_item.status = "approved"
            due_item.scheduled_at = datetime.now() + timedelta(hours=24)
            due_item.error_message = message
            await session.commit()
            return False, message

        step = "mở nhóm"
        try:
            target = GROUP_URL.fullmatch(due_item.target_group_url)
            if not target:
                raise ValueError("Cần liên kết đến một nhóm Facebook cụ thể để đăng tự động.")
            page = await self.manager.get_page("facebook", due_item.target_group_url, channel=channel)
            if await blocked():
                return await request_login()
            report["login_wall"] = False
            current = GROUP_URL.fullmatch(page.url)
            if not current or current[1].lower() != target[1].lower():
                raise ValueError("Trang đang mở không khớp với nhóm đích. Kiểm tra liên kết nhóm.")
            report["group_verified"] = True

            step = "mở trình soạn bài"
            trigger = page.locator(selectors["composer_trigger"])
            if dry_run:
                # Only a known composer opener is clickable, even if a selector is misconfigured.
                opener = re.compile(r"^(Bạn viết gì đi|Write something)[. …]*$", re.IGNORECASE)
                trigger = trigger.and_(page.get_by_role("button", name=opener))
            trigger = trigger.filter(visible=True)
            try:
                await trigger.first.wait_for(state="visible", timeout=3000)
            except PlaywrightTimeout:
                if await blocked():
                    return await request_login()
                # Ignore suggestions embedded in posts and unrelated dialogs.
                controls = page.locator('button:visible, [role="button"]:visible').and_(
                    page.locator(':not([role="article"] *, article *, [role="dialog"] *, [role="feed"] *)')
                )
                pending = controls.and_(page.locator(selectors["pending_join_indicator"]))
                join = controls.and_(page.locator(selectors["join_group_button"])).and_(
                    page.get_by_role("button", name=re.compile(r"^(Tham gia nhóm|Join group)$", re.IGNORECASE))
                )
                await session.refresh(cfg)
                await session.refresh(due_item)
                platform = await session.get(PlatformStatus, "facebook", populate_existing=True)
                current = GROUP_URL.fullmatch(page.url)
                updated = GROUP_URL.fullmatch(due_item.target_group_url)
                if (not current or not updated or current[1].lower() != target[1].lower()
                        or updated[1].lower() != target[1].lower()):
                    return failure("Trang đang mở không khớp với nhóm đích.")
                if (cfg.emergency_paused or due_item.posted_at
                        or due_item.status not in {"approved", "pending_approval", "failed"}
                        or (require_auto_post and (not cfg.auto_post_groups or due_item.status != "approved"))
                        or (not dry_run and platform and platform.status == "needs_attention")):
                    return failure("Đã dừng trước khi tham gia nhóm.")
                if await pending.first.is_visible():
                    if dry_run:
                        return failure("Đang chờ admin nhóm duyệt tham gia. Chưa thể đăng bài.")
                    return await defer_join("Đang chờ admin nhóm duyệt tham gia — đã dời lịch +24h.")
                if not await trigger.count() and await join.count() == 1:
                    if dry_run:
                        return failure("Chưa tham gia nhóm này (chế độ test không tự bấm Tham gia nhóm).")
                    if not self._can_auto_join_today():
                        return await defer_join(
                            f"Đã đạt giới hạn tự tham gia nhóm hôm nay ({MAX_AUTO_JOINS_PER_DAY} nhóm/ngày) — dời lịch +24h."
                        )
                    if await blocked():
                        return await request_login()
                    if await page.locator('div[role="dialog"]:visible').count():
                        return failure("Có hộp thoại đang mở. Đã dừng trước khi tham gia nhóm.")
                    current = GROUP_URL.fullmatch(page.url)
                    if not current or current[1].lower() != target[1].lower():
                        return failure("Đã chuyển khỏi nhóm đích. Đã dừng tham gia nhóm.")
                    step = "tham gia nhóm"
                    await join.click(timeout=5000)
                    self._record_auto_join()
                    await asyncio.sleep(1)
                    if await blocked():
                        return await request_login()
                    if await page.locator('div[role="dialog"]:visible').count():
                        try:
                            await page.keyboard.press("Escape")
                        except PlaywrightError as exc:
                            logger.warning("Could not close group questions (%s)", type(exc).__name__)
                    await session.refresh(due_item)
                    if due_item.status in {"posted", "skipped"} or due_item.posted_at:
                        return failure("Bài đã được xử lý trong lúc tham gia nhóm.")
                    return await defer_join("Đã bấm Tham gia nhóm — dời lịch đăng sau 24h.")
            step = "chuẩn bị ảnh"
            variant_paths = []
            image_paths = json.loads(due_item.image_paths_json or "[]")
            report["image_count"] = len(image_paths)
            for raw_path in image_paths:
                path = Path(raw_path)
                if path.is_file():
                    variant = await asyncio.to_thread(
                        create_unique_image_variant, path, settings.images_dir / "variants"
                    )
                    variant_paths.append(str(variant))
            report["variant_count"] = len(variant_paths)
            if dry_run and len(variant_paths) != len(image_paths):
                return failure("Thiếu tệp ảnh đính kèm. Hãy kiểm tra lại ảnh gốc.")
            if image_paths and not variant_paths:
                raise FileNotFoundError("Không tìm thấy ảnh đã đính kèm.")

            step = "mở trình soạn bài"
            await trigger.first.click(timeout=10000)
            report["composer_trigger"] = True
            if await blocked():
                return await request_login()
            textbox = page.locator(selectors["composer_textbox"]).first
            photo_input = page.locator(selectors["composer_photo_input"]).first
            if dry_run:
                step = "kiểm tra hộp thoại"
                await page.locator('div[role="dialog"]:visible').first.wait_for(state="visible", timeout=8000)
                report["dialog_open"] = True
                step = "kiểm tra ô nhập nội dung"
                await textbox.wait_for(state="visible", timeout=8000)
                report["composer_textbox"] = await textbox.is_editable()
                if not report["composer_textbox"]:
                    return failure("Ô nhập nội dung đang bị khóa.")
                if (await textbox.inner_text()).strip():
                    return failure("Có nội dung sẵn trong trình soạn. Đã dừng để giữ nguyên bản nháp.")
                step = "kiểm tra ô tải ảnh"
                if variant_paths:
                    # Facebook keeps this input hidden even when uploads are available.
                    await photo_input.wait_for(state="attached", timeout=8000)
                report["composer_photo_input"] = await photo_input.count() > 0
                if report["composer_photo_input"]:
                    report["photo_input_enabled"] = await photo_input.is_enabled(timeout=1000)
                    if variant_paths and not report["photo_input_enabled"]:
                        return failure("Ô tải ảnh đang bị vô hiệu hóa.")
            if variant_paths:
                step = "tải ảnh"
                await photo_input.set_input_files(variant_paths, timeout=15000)
                report["composer_photo_input"] = True
                report["uploaded_count"] = len(variant_paths)
            step = "nhập nội dung"
            if dry_run:
                # Fill multiline text without sending Enter or a submit shortcut.
                await textbox.fill(due_item.caption_to_post, timeout=10000)
                actual = (await textbox.inner_text()).split()
                report["caption_filled"] = bool(actual) and actual == due_item.caption_to_post.split()
                if not report["caption_filled"]:
                    return failure("Nội dung trong trình soạn chưa khớp với bài trong hàng đợi.")
            else:
                await human_type(textbox, due_item.caption_to_post)
            if await blocked():
                return await request_login()
            current = GROUP_URL.fullmatch(page.url)
            if not current or current[1].lower() != target[1].lower():
                raise ValueError("Đã chuyển khỏi nhóm đích. Bot đã dừng đăng.")
            if dry_run:
                step = "kiểm tra nút Đăng"
                submit = page.locator(selectors["composer_submit"]).first
                # Facebook can enable the control asynchronously after processing attachments.
                for _ in range(40 if variant_paths else 8):
                    report["composer_submit"] = await submit.count() > 0
                    report["submit_visible"] = await submit.is_visible()
                    report["submit_enabled"] = report["submit_visible"] and await submit.is_enabled(timeout=1000)
                    if report["submit_enabled"]:
                        break
                    await asyncio.sleep(0.25)
                if await blocked():
                    return await request_login()
                if not report["submit_visible"]:
                    return failure("Không thấy nút Đăng trong trình soạn.")
                if not report["submit_enabled"]:
                    return failure("Nút Đăng đang bị vô hiệu hóa.")
                report["submit_ready"] = True
                return True, {**report, "message": "Nút Đăng đã sẵn sàng. Chưa gửi bài."}

            # A pause or manual action during a long upload must take effect before submission.
            await session.refresh(cfg)
            await session.refresh(due_item)
            if (
                cfg.emergency_paused
                or due_item.status in {"posted", "skipped"}
                or (require_auto_post and not cfg.auto_post_groups)
            ):
                return False, "Đã dừng trước khi gửi bài."
            submit = page.locator(selectors["composer_submit"]).first
            for _ in range(60):
                report["composer_submit"] = await submit.count() > 0
                report["submit_visible"] = await submit.is_visible()
                report["submit_enabled"] = report["submit_visible"] and await submit.is_enabled(timeout=1000)
                if report["submit_enabled"]:
                    break
                await asyncio.sleep(0.25)
            if await blocked():
                return await request_login()
            if not report["submit_visible"]:
                return failure("Không thấy nút Đăng trong trình soạn.")
            if not report["submit_enabled"]:
                return failure("Nút Đăng đang bị vô hiệu hóa.")
            report["submit_ready"] = True
            submission_started = True
            await submit.click(timeout=30000)
            if await blocked():
                return await request_login()
            try:
                await textbox.wait_for(state="hidden", timeout=30000)
            except PlaywrightTimeout:
                dialog_text = ""
                try:
                    dialog_text = " | ".join(
                        text.strip()
                        for text in await page.locator("div[role='dialog']:visible").all_inner_texts()
                        if text.strip()
                    )
                except Exception as exc:
                    logger.warning("Không đọc được nội dung hộp thoại sau khi bấm Đăng (%s)", type(exc).__name__)
                screenshot_path = settings.data_dir / "logs" / f"publish-timeout-{due_item.id}.png"
                try:
                    await page.screenshot(path=str(screenshot_path), full_page=False, timeout=10000)
                    logger.warning("Đã lưu ảnh chụp lỗi đăng bài: %s", screenshot_path)
                except Exception as exc:
                    logger.warning("Không chụp được màn hình lỗi đăng bài (%s)", type(exc).__name__)
                logger.warning(
                    "Hộp thoại soạn bài chưa đóng sau khi bấm Đăng (post=%s): %s",
                    due_item.id,
                    dialog_text[:1000],
                )
                lowered = dialog_text.lower()
                if any(
                    marker in lowered
                    for marker in ("giới hạn tần suất", "limit how often", "thử lại sau", "try again later")
                ):
                    raise RuntimeError(
                        "Facebook đang giới hạn tần suất đăng bài — vui lòng thử lại sau."
                    ) from None
                raise RuntimeError(
                    f"Trình soạn bài chưa đóng sau khi bấm Đăng. Nội dung hộp thoại: {dialog_text[:500]!r}"
                ) from None
            if await blocked():
                return await request_login()
        except Exception as exc:
            if await blocked():
                return await request_login()
            if dry_run:
                detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                return failure(f"Lỗi khi {step} ({detail}).")
            due_item.status = "failed"
            due_item.error_message = (
                str(exc)
                if not submission_started or str(exc).startswith("Facebook đang giới hạn tần suất")
                else f"{check_group} {exc}"
            )
            await session.commit()
            return False, due_item.error_message

        due_item.status = "posted"
        due_item.posted_at = datetime.now()
        due_item.error_message = ""
        await update_platform_status(session, "facebook", "ready", "Đã gửi bài lên nhóm Facebook.")
        return True, "Đã gửi bài lên nhóm Facebook."

    async def _messenger_guard(self, session, cfg, page, selectors) -> None:
        if page is not None and (
            re.search(r"/(login|checkpoint|captcha|recover)(?:[./?#]|$)", page.url, re.IGNORECASE)
            or await self.manager.detect_login_wall(page, selectors["login_wall_indicators"])
        ):
            reason = "Messenger yêu cầu đăng nhập hoặc xác minh thủ công."
            await update_platform_status(session, "facebook", "needs_attention", reason)
            raise _StopMessenger(reason)
        if page is not None and not MESSENGER_URL.fullmatch(page.url):
            raise _StopMessenger("Trang đang mở không phải Messenger.")
        await session.refresh(cfg)
        if cfg.emergency_paused or not cfg.auto_reply_fb_messenger:
            raise _StopMessenger("Bot tạm dừng hoặc tự động tư vấn Messenger đang tắt.")
        platform = await session.get(PlatformStatus, "facebook", populate_existing=True)
        if platform and platform.status == "needs_attention":
            raise _StopMessenger("Facebook cần xác minh thủ công.")

    async def _open_messenger_requests_menu(self, session, cfg, page, s, log) -> bool | None:
        """None permits the legacy URL only when no sidebar settings button exists."""
        tabs = page.locator(f"{s['requests_known_tab']}, {s['requests_spam_tab']}")
        if await tabs.first.is_visible():
            return True
        buttons = page.locator(s["settings_menu"])
        button = None
        fallback_button = None
        for index in range(await buttons.count()):
            candidate = buttons.nth(index)
            box = await candidate.bounding_box()
            if not box or not (0 <= box["x"] < 440 and 0 <= box["y"] < 160):
                continue
            if box["y"] >= 40:
                button = candidate
                break
            if fallback_button is None:
                fallback_button = candidate
        if button is None:
            button = fallback_button
        if button is None:
            return None
        step = "button"
        try:
            await self._messenger_guard(session, cfg, page, s)
            await button.click(timeout=3000)
            step = "menu_item"
            item = page.locator(s["requests_menu_item"]).first
            await item.wait_for(state="visible", timeout=3000)
            href = await item.get_attribute("href")
            if href is not None:
                target = urljoin(page.url, href)
                if not MESSENGER_URL.fullmatch(target) or not re.fullmatch(
                    r"/messages/(?:requests/)?(?:t/?)?", urlsplit(target).path
                ):
                    log("Tin nhắn đang chờ · Đích menu không hợp lệ. Đã dừng thư mục.")
                    return False
            await self._messenger_guard(session, cfg, page, s)
            step = "tabs"
            await item.click(timeout=3000)
            await tabs.first.wait_for(state="visible", timeout=4000)
            await self._messenger_guard(session, cfg, page, s)
            return True
        except PlaywrightTimeout:
            await self._messenger_guard(session, cfg, page, s)
            log(f"Tin nhắn đang chờ · Có menu cài đặt nhưng không mở được mục Requests ({step}). Đã dừng thư mục.")
            return False

    async def _select_messenger_request_tab(self, page, s, *, is_spam: bool, in_page: bool) -> bool:
        tab = page.locator(s["requests_spam_tab" if is_spam else "requests_known_tab"]).first
        if not await tab.is_visible():
            return not is_spam  # The legacy Requests page defaults to You may know.
        if (
            (await tab.get_attribute("aria-selected")) == "true"
            or (await tab.get_attribute("aria-pressed")) == "true"
        ):
            return True
        href = await tab.get_attribute("href")
        if href is not None:
            target = urljoin(page.url, href)
            folder = "(?:requests|filtered)" if is_spam else "requests"
            path = r"/messages/t/?" if in_page else rf"/messages/{folder}/(?:t/?)?"
            # Folder controls must never navigate to archives or a customer thread.
            if not MESSENGER_URL.fullmatch(target) or not re.fullmatch(path, urlsplit(target).path):
                return False
        await tab.click(timeout=3000)
        await asyncio.sleep(0.5)
        return True

    async def poll_messenger_inbox(
        self,
        session: AsyncSession,
        llm: LLMService,
        trace: list[str] | None = None,
        *,
        dry_run: bool = False,
        include_secondary: bool = True,
    ) -> int:
        """Scan unread and bounded recent/retry lists. Diagnostics never open a thread."""

        def log(message: str) -> None:
            logger.info("[Messenger] %s", message)
            if trace is not None:
                trace.append(message)

        replied = 0
        async with self._publish_lock:
            cfg = await session.get(BotSettings, 1, populate_existing=True)
            if cfg is None:
                log("Thiếu cấu hình bot.")
                return 0
            s = settings.load_selectors()["facebook_messenger"]
            requests_url = s["requests_url"]
            seen = set()
            page = None
            requests_in_page = None
            retries = list(await session.scalars(
                select(MessengerThreadScan).where(
                    MessengerThreadScan.status == "pending_unreplied", MessengerThreadScan.attempts < 3,
                ).order_by(MessengerThreadScan.updated_at).limit(15)
            ))
            folders = [("Chưa đọc", s["url"], False, False)]
            if include_secondary or any(not r.is_request for r in retries):
                folders.append(("Tất cả", s["url"], False, False))
            if include_secondary or any(r.is_request and not r.is_spam for r in retries):
                folders.append((
                    "Tin nhắn đang chờ · Có thể bạn biết",
                    requests_url,
                    True,
                    False,
                ))
            if include_secondary or any(r.is_request and r.is_spam for r in retries):
                folders.append((
                    "Tin nhắn đang chờ · Spam",
                    s["filtered_requests_url"],
                    True,
                    True,
                ))
            try:
                for folder, url, is_request, is_spam in folders:
                    is_all = folder == "Tất cả"
                    folder_retries = [
                        retry for retry in retries
                        if retry.is_request == is_request and retry.is_spam == is_spam
                    ] if is_all or is_request else []
                    await self._messenger_guard(session, cfg, page, s)
                    all_visible = False
                    if is_all:
                        if page is None:
                            raise _StopMessenger("Chưa mở được danh sách Messenger.")
                        all_tab = page.locator(s["all_tab"]).filter(visible=True).first
                        all_visible = await all_tab.is_visible()
                        if all_visible:
                            href = await all_tab.get_attribute("href")
                            if href is not None:
                                target = urljoin(page.url, href)
                                if not MESSENGER_URL.fullmatch(target) or not re.fullmatch(
                                    r"/messages/(?:e2ee/)?t/?", urlsplit(target).path,
                                ):
                                    log("Tất cả · Đích tab không hợp lệ. Đã bỏ qua.")
                                    all_visible = False
                        if all_visible:
                            await all_tab.click(timeout=3000)
                            await self._messenger_guard(session, cfg, page, s)
                        elif not folder_retries:
                            continue
                    if is_request and requests_in_page is not False:
                        opened = await self._open_messenger_requests_menu(session, cfg, page, s, log)
                        if opened is False or (opened is None and requests_in_page is True):
                            log(f"{folder} · Không khôi phục được menu Requests. Đã dừng thư mục.")
                            break
                        requests_in_page = opened is True
                    if not is_all and (not is_request or not requests_in_page):
                        page = await self.manager.get_page(
                            "facebook",
                            requests_url if is_spam else url,
                            channel=cfg.fb_browser_channel or "chrome",
                        )
                        if not is_request and page is not None:
                            req_tabs = page.locator(
                                f"{s['requests_known_tab']}, {s['requests_spam_tab']}"
                            )
                            try:
                                if await req_tabs.first.is_visible():
                                    await page.goto(
                                        url, wait_until="domcontentloaded", timeout=30000
                                    )
                            except PlaywrightError:
                                pass
                    if page is None:
                        raise _StopMessenger("Không mở được trang Messenger. Đã dừng quét.")
                    await self._messenger_guard(session, cfg, page, s)
                    if is_request and await page.locator(s["unavailable_page"]).first.is_visible():
                        log(f"{folder} · Trang này không hiển thị. Đã dừng thư mục Requests.")
                        break
                    current_path = urlsplit(page.url).path
                    if is_request and not requests_in_page:
                        folder_ok = bool(re.match(r"^/messages/requests(?:/|$)", current_path))
                    else:
                        folder_ok = current_path.startswith(("/messages/t", "/messages/e2ee/t"))
                    if not folder_ok:
                        log(f"{folder} · Không xác nhận được thư mục sau chuyển hướng.")
                        continue
                    if is_request:
                        allowed_folder = "(?:requests|filtered)" if is_spam else "requests"
                        selected = await self._select_messenger_request_tab(
                            page, s, is_spam=is_spam, in_page=bool(requests_in_page)
                        )
                        if not selected and requests_in_page:
                            log(f"{folder} · Không xác nhận được tab Requests. Đã bỏ qua.")
                            continue
                        if not selected and is_spam:
                            page = await self.manager.get_page(
                                "facebook", url, channel=cfg.fb_browser_channel or "chrome"
                            )
                        await self._messenger_guard(session, cfg, page, s)
                        if await page.locator(s["unavailable_page"]).first.is_visible():
                            log(f"{folder} · Trang này không hiển thị. Đã dừng thư mục Requests.")
                            break
                        if not requests_in_page and not re.match(
                            rf"^/messages/{allowed_folder}(?:/|$)", urlsplit(page.url).path
                        ):
                            log(f"{folder} · Không xác nhận được mục con sau chuyển hướng.")
                            continue
                    unread_tab_active = is_request
                    if not is_request and not is_all:
                        unread_tab_sel = s.get(
                            "unread_tab",
                            "nav [role='tab']:text-is('Chưa đọc'), nav [role='tab']:text-is('Unread'), "
                            "nav [role='button']:text-is('Chưa đọc'), nav [role='button']:text-is('Unread'), "
                            "nav button:text-is('Chưa đọc'), nav button:text-is('Unread'), "
                            "[role='navigation'] [role='tab']:text-is('Chưa đọc'), "
                            "[role='navigation'] [role='tab']:text-is('Unread'), "
                            "[role='navigation'] [role='button']:text-is('Chưa đọc'), "
                            "[role='navigation'] [role='button']:text-is('Unread'), "
                            "[role='navigation'] button:text-is('Chưa đọc'), "
                            "[role='navigation'] button:text-is('Unread')",
                        )
                        tab_loc = page.locator(unread_tab_sel).first
                        tab_visible = False
                        try:
                            tab_visible = await tab_loc.is_visible(timeout=800)
                        except PlaywrightError:
                            tab_visible = False
                        if not tab_visible:
                            fallback_tabs = page.locator(
                                "[role='tab']:text-is('Chưa đọc'), [role='tab']:text-is('Unread'), "
                                "[role='button']:text-is('Chưa đọc'), [role='button']:text-is('Unread')"
                            )
                            try:
                                for idx in range(min(await fallback_tabs.count(), 4)):
                                    cand = fallback_tabs.nth(idx)
                                    if not await cand.is_visible(timeout=300):
                                        continue
                                    box = await cand.bounding_box()
                                    if box and box["x"] < 480:
                                        tab_loc = cand
                                        tab_visible = True
                                        break
                            except PlaywrightError:
                                tab_visible = False
                        if tab_visible:
                            selected = (
                                (await tab_loc.get_attribute("aria-selected")) == "true"
                                or (await tab_loc.get_attribute("aria-pressed")) == "true"
                            )
                            if not selected:
                                await tab_loc.click(timeout=3000)
                                await asyncio.sleep(0.8)
                                await self._messenger_guard(session, cfg, page, s)
                            unread_tab_active = (
                                (await tab_loc.get_attribute("aria-selected")) == "true"
                                or (await tab_loc.get_attribute("aria-pressed")) == "true"
                                or await tab_loc.is_visible(timeout=300)
                            )
                    links = page.locator(s["thread_link"])
                    try:
                        if not folder_retries:
                            await links.first.wait_for(state="attached", timeout=4000)
                    except PlaywrightTimeout:
                        await self._messenger_guard(session, cfg, page, s)
                        log(f"{folder} · Không có hội thoại chưa đọc.")
                        continue
                    await self._messenger_guard(session, cfg, page, s)
                    scan_args = {
                        "s": s, "unreadTabActive": unread_tab_active, "isRequest": is_request,
                        "allowRead": is_all, "limit": 15 if is_request else 8 if is_all else 0,
                    }
                    pending = [] if is_all and not all_visible else await links.evaluate_all(
                        SCAN_THREADS, {**scan_args, "open": None}
                    )
                    log(f"{folder} · {len(pending)} hội thoại cần kiểm tra.")
                    if dry_run:
                        continue
                    if is_all or is_request:
                        pending.extend({
                            "href": retry.thread_url, "name": retry.customer_name, "preview": retry.preview,
                            "retry": True,
                        } for retry in folder_retries)
                    opened_count = 0
                    for entry in pending:
                        if is_request and opened_count >= 15:
                            break
                        key = _thread_id(entry["href"])
                        if not key or key in seen or urlsplit(entry["href"]).path.startswith("/messages/archived/"):
                            continue
                        preview_hash = hashlib.sha256(entry["preview"].encode()).hexdigest()
                        scan_state = await session.get(MessengerThreadScan, (key, preview_hash))
                        if scan_state and scan_state.status == "done" and entry.get("unread") and not is_all:
                            # An explicit new unread marker may have the same preview as an old
                            # message. Recheck native IDs and fingerprints before replying.
                            scan_state.status = "pending_unreplied"
                            scan_state.attempts = 0
                            scan_state.reply_fingerprint = ""
                        if scan_state and (scan_state.status != "pending_unreplied" or scan_state.attempts >= 3):
                            continue
                        seen.add(key)
                        await self._messenger_guard(session, cfg, page, s)
                        if is_request and requests_in_page:
                            if await self._open_messenger_requests_menu(session, cfg, page, s, log) is not True:
                                log(f"{folder} · Không khôi phục được sidebar Requests. Đã dừng tab.")
                                break
                            if not await self._select_messenger_request_tab(page, s, is_spam=is_spam, in_page=True):
                                log(f"{folder} · Không khôi phục được tab Requests. Đã dừng tab.")
                                break
                            await self._messenger_guard(session, cfg, page, s)
                            links = page.locator(s["thread_link"])
                        if scan_state is None:
                            scan_state = MessengerThreadScan(
                                thread_id=key, preview_hash=preview_hash, thread_url=entry["href"],
                                customer_name=entry["name"], preview=entry["preview"],
                                is_request=is_request, is_spam=is_spam, attempts=0,
                            )
                            session.add(scan_state)
                        scan_state.attempts += 1
                        # Commit before opening. Facebook immediately marks the thread read.
                        await session.commit()
                        opened = await links.evaluate_all(
                            SCAN_THREADS, {**scan_args, "open": entry,
                                           "allowRead": is_all or bool(entry.get("retry")),
                                           "limit": 0 if entry.get("retry") else scan_args["limit"]},
                        )
                        if not opened:
                            present = await links.evaluate_all(
                                "(links, href) => links.some(a => a.href === href && a.getClientRects().length)",
                                entry["href"],
                            )
                            if entry.get("retry") and present:
                                # On retry, preview text may have updated (e.g., unread label removed).
                                # Click the matching thread link directly if same href and customer name.
                                opened = await links.evaluate_all(
                                    """(links, {href, name}) => {
                                        const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
                                        for (const a of links) {
                                            if (!visible(a) || a.href !== href) continue;
                                            const title = a.querySelector('strong, [dir=auto]') || a;
                                            const liveName = (title.innerText || '').trim().split('\\n')[0].trim();
                                            if (liveName.toLowerCase() === (name || '').toLowerCase()) {
                                                a.click();
                                                return true;
                                            }
                                        }
                                        return false;
                                    }""",
                                    {"href": entry["href"], "name": entry["name"]},
                                )
                            if not opened and (not entry.get("retry") or present):
                                log("Bỏ qua danh sách vừa thay đổi.")
                                continue
                            if not opened:
                                # Only stored, validated Messenger URLs may bypass the list on retry.
                                page = await self.manager.get_page(
                                    "facebook", entry["href"], channel=cfg.fb_browser_channel or "chrome",
                                )
                        opened_count += 1
                        await self._messenger_guard(session, cfg, page, s)
                        try:
                            await page.wait_for_url(
                                lambda u, target=key: _thread_id(u) == target,
                                timeout=4500,
                                wait_until="commit",
                            )
                            pane = page.locator(f":is({s['thread_pane']}):visible")
                            await pane.locator(s["message_list"]).first.wait_for(
                                state="visible", timeout=4500
                            )
                            await self._messenger_guard(session, cfg, page, s)
                            replied += await self._consult_messenger_thread(
                                session,
                                cfg,
                                llm,
                                page,
                                pane,
                                s,
                                key,
                                entry["name"],
                                is_request,
                                log,
                                dry_run=dry_run,
                                scan_state=scan_state,
                                recovery=is_all or (is_request and not entry.get("unread")),
                            )
                            await session.commit()
                        except (PlaywrightTimeout, TimeoutError) as exc:
                            await session.rollback()
                            await self._messenger_guard(session, cfg, page, s)
                            log(
                                f"Bỏ qua hội thoại vì chờ quá lâu ({type(exc).__name__}: {exc})."
                            )
            except _StopMessenger as exc:
                log(str(exc))
            except ManualInterventionRequired as exc:
                await update_platform_status(session, "muse_web", "needs_attention", str(exc))
                log("Muse cần xác minh thủ công.")
            except (PlaywrightError, OSError, RuntimeError, ValueError) as exc:
                await session.rollback()
                logger.warning("[Messenger] Dừng quét vì %s: %s", type(exc).__name__, exc)
                log(f"Đã dừng quét Messenger vì lỗi {type(exc).__name__}.")
        return replied

    async def _verify_profile_non_friend(
        self, session, cfg, page, s, profile_url: str, key: str, expected_name: str = ""
    ) -> bool | None:
        identity = _facebook_profile_key(profile_url)
        if not identity or not hasattr(page, "context"):
            return None
        await self._messenger_guard(session, cfg, page, s)
        cache_key = (key, identity)
        cached = self._profile_relationship_cache.get(cache_key)
        if cached and cached[1] > monotonic():
            return cached[0]
        probe = None
        try:
            probe = await page.context.new_page()
            await probe.goto(profile_url, wait_until="domcontentloaded", timeout=20000)
            if (
                re.search(r"/(checkpoint|captcha|login|recover)(?:[/?#]|$)", probe.url, re.IGNORECASE)
                or await self.manager.detect_login_wall(probe, s["login_wall_indicators"])
            ):
                await update_platform_status(
                    session, "facebook", "needs_attention", "Facebook yêu cầu đăng nhập hoặc xác minh trang cá nhân."
                )
                return None
            loaded_key = _facebook_profile_key(probe.url)
            if not loaded_key or (loaded_key != identity and not expected_name):
                logger.info(
                    "[Messenger] Bỏ qua trang cá nhân chuyển hướng không khớp (%s -> %s).",
                    identity,
                    probe.url,
                )
                return None
            result = await probe.wait_for_function(
                READ_PROFILE_RELATIONSHIP, arg=(loaded_key != identity), timeout=9000
            )
            try:
                probe_data = await result.json_value()
            finally:
                await result.dispose()
            relationship = probe_data.get("relationship") if isinstance(probe_data, dict) else probe_data
            headings = (
                [str(h).strip() for h in (probe_data.get("headings") or []) if str(h).strip()]
                if isinstance(probe_data, dict)
                else []
            )
            # A redirect or checkpoint can occur while the profile controls load.
            final_key = _facebook_profile_key(probe.url)
            if (
                not final_key
                or await self.manager.detect_login_wall(probe, s["login_wall_indicators"])
            ):
                return None
            if final_key != identity:
                # Facebook commonly redirects numeric UIDs (/6155...) to a vanity username (/name).
                # Accept the redirect only when a visible profile heading matches the thread name.
                exp = " ".join((expected_name or "").casefold().split())

                def _matches_expected(candidate: str) -> bool:
                    got = re.sub(
                        r"\s*(?:tài khoản đã xác minh|verified account|verified)\s*$",
                        "",
                        " ".join(candidate.casefold().split()),
                        flags=re.IGNORECASE,
                    ).strip()
                    return bool(exp and got) and (got == exp or got.startswith(f"{exp} ("))

                if not any(_matches_expected(h) for h in headings):
                    logger.info(
                        "[Messenger] Không khớp tên trang cá nhân sau chuyển hướng (%r != %s, url=%s).",
                        headings,
                        expected_name,
                        probe.url,
                    )
                    return None
            await self._messenger_guard(session, cfg, page, s)
            is_non_friend = relationship == "non_friend"
            if len(self._profile_relationship_cache) >= 256:
                self._profile_relationship_cache.pop(next(iter(self._profile_relationship_cache)))
            # Session cache is bounded and expires so later friendship changes are rechecked.
            self._profile_relationship_cache[cache_key] = (is_non_friend, monotonic() + 300)
            return is_non_friend
        except (PlaywrightError, OSError, RuntimeError, ValueError) as exc:
            logger.warning(
                "[Messenger] Không xác minh được trang cá nhân (%s).", type(exc).__name__,
            )
            return None
        finally:
            if probe is not None:
                try:
                    await probe.close()
                except (PlaywrightError, OSError, RuntimeError) as exc:
                    logger.warning("[Messenger] Không đóng được tab xác minh (%s).", type(exc).__name__)

    async def _consult_messenger_thread(
        self, session, cfg, llm, page, pane, s, key, expected_name, request, log, *,
        dry_run=False, scan_state=None, recovery=False,
    ) -> int:
        if dry_run:
            log("Dry-Run không chấp nhận yêu cầu hoặc gửi tin nhắn.")
            return 0
        if _thread_id(page.url) != key or await pane.count() != 1:
            log("Bỏ qua vì chưa xác nhận được hội thoại.")
            return 0
        args = {"s": s, "request": request, "tag": False, "key": key}
        accepted_batch = json.loads(scan_state.accepted_batch_json) if scan_state and scan_state.accepted_batch_json else None
        if accepted_batch and scan_state and scan_state.is_request:
            # Accepted requests can move into Chats before a retry. Reuse evidence
            # only for the same thread and exact batch, still rejecting friends/groups.
            args["request"] = True
            args["acceptedRequest"] = True
        batch = await pane.evaluate(READ_THREAD, {**args, "tag": True})
        if accepted_batch and batch != accepted_batch:
            args.pop("acceptedRequest", None)
            batch = await pane.evaluate(READ_THREAD, {**args, "tag": True})
        if (
            batch.get("reason") == "chưa xác nhận được trạng thái chưa kết bạn"
            and "/messages/e2ee/" in page.url
        ):
            await asyncio.sleep(1.5)
            batch = await pane.evaluate(READ_THREAD, {**args, "tag": True})
        if "reason" in batch:
            if scan_state and batch["reason"] in {
                "nhóm chat", "bạn bè",
                "tin cuối do mình gửi hoặc không rõ người gửi",
            }:
                scan_state.status = "done"
            log(f"Bỏ qua · {batch['reason']}.")
            return 0
        if not expected_name or batch["name"].casefold() != expected_name.casefold():
            log("Tên trên danh sách và khung chat không khớp.")
            return 0
        conv = (
            await session.scalars(
                select(Conversation).where(
                    Conversation.channel == "fb_messenger", Conversation.external_user_id == key
                )
            )
        ).one_or_none()
        if conv and conv.bot_paused:
            if scan_state:
                scan_state.status = "done"
            log("Hội thoại do người thật tiếp quản.")
            return 0
        latest = batch["text"]
        if not matches_rental_trigger(
            latest,
            has_incoming_image=bool(batch["images"]),
            is_non_friend=True,
            is_existing_customer=conv is not None and not recovery,
            custom_keywords=split_trigger_keywords(cfg.rental_trigger_keywords),
            trigger_enabled=cfg.rental_trigger_enabled,
        ):
            if scan_state:
                scan_state.status = "done"
            log("Bỏ qua tin ngoài chủ đề thuê trọ.")
            return 0

        if batch.get("needs_profile_check"):
            profile_url = batch["profile_url"]
            is_non_friend = await self._verify_profile_non_friend(
                session, cfg, page, s, profile_url, key, expected_name=batch["name"]
            )
            if is_non_friend is False:
                if scan_state:
                    scan_state.status = "done"
                log("Bỏ qua · bạn bè (xác minh trang cá nhân).")
                return 0
            if is_non_friend is not True:
                log("Bỏ qua · chưa xác nhận được trạng thái chưa kết bạn (xác minh trang cá nhân).")
                return 0
            args["verifiedProfileUrl"] = profile_url
            batch.pop("needs_profile_check")
            batch.pop("profile_url")
            if _thread_id(page.url) != key or await pane.evaluate(READ_THREAD, {**args, "tag": True}) != batch:
                log("Hội thoại thay đổi trong lúc xác minh trang cá nhân. Đã dừng.")
                return 0

        paths = []
        # Older rows may load lazily. Prefer the newest native message ID across scans.
        native_id = batch["ids"][-1]
        digest = hashlib.sha256((native_id or json.dumps([batch["ids"], latest])).encode())
        if batch["images"]:
            folder = settings.images_dir / "incoming"
            folder.mkdir(parents=True, exist_ok=True)
            images = pane.locator('img[data-bot-incoming-img="1"]')
            for i in range(len(batch["images"])):
                path = folder / f"{uuid4().hex}.png"
                screenshot = await images.nth(i).screenshot(path=path, timeout=4000)
                paths.append(str(path))
                if not native_id:
                    digest.update(screenshot)
            latest = latest or "[Khách gửi ảnh căn phòng / ảnh chụp màn hình bài đăng]"
        fingerprint = digest.hexdigest()
        recent = []
        received = None
        if conv:
            recent = (
                await session.scalars(
                    select(Message)
                    .where(Message.conversation_id == conv.id)
                    .order_by(Message.id.desc())
                    .limit(8)
                )
            ).all()
            previous = next((msg for msg in recent if msg.role == "user"), None)
            handled = await session.scalar(select(Message).where(
                Message.conversation_id == conv.id, Message.source_fingerprint == fingerprint,
            ).limit(1))
            if handled is not None and scan_state and scan_state.reply_fingerprint == fingerprint:
                received = handled
            if (handled is not None and received is None) or (
                previous and not previous.source_fingerprint and previous.content == latest
            ):
                for file in paths:
                    Path(file).unlink(missing_ok=True)
                log("Bỏ qua tin đã xử lý.")
                if scan_state:
                    scan_state.status = "done"
                return 0
        # Consent changes the request's state. All customer/topic/deduplication gates
        # must run before touching Messenger's Accept control.
        box = pane.locator(f":is({s['message_input']}):visible")
        box_count = await box.count()
        has_draft = await pane.locator(s["message_input"]).evaluate_all(
            "boxes => boxes.some(el => (el.value || el.textContent || '').replace(/[\\u200b\\u200c\\u200d\\ufeff]/g, '').trim())"
        )
        if box_count > 1 or has_draft:
            log("Không xác định được ô trả lời hoặc đang có bản nháp.")
            return 0
        if not box_count or not await box.is_editable():
            if not request:
                log("Không có ô trả lời khả dụng.")
                return 0
            # With the trigger filter on, only accept requests with rental intent.
            # With it off (reply-all mode), accept and answer every customer request.
            if not matches_rental_trigger(
                latest, has_incoming_image=bool(batch["images"]), is_non_friend=True,
                custom_keywords=split_trigger_keywords(cfg.rental_trigger_keywords),
                trigger_enabled=cfg.rental_trigger_enabled,
            ):
                log("Không Chấp nhận yêu cầu ngoài chủ đề thuê trọ.")
                return 0
            handle = await pane.evaluate_handle(FIND_REQUEST_ACCEPT, s)
            try:
                accept = handle.as_element()
                if accept is None or not await accept.is_enabled():
                    log("Ô nhập đang khóa nhưng không có duy nhất nút Chấp nhận khả dụng ngoài vùng tin nhắn.")
                    return 0
                await self._messenger_guard(session, cfg, page, s)
                if conv:
                    await session.refresh(conv)
                    if conv.bot_paused:
                        log("Người thật đã tiếp quản trước khi Chấp nhận.")
                        return 0
                if _thread_id(page.url) != key or await pane.evaluate(READ_THREAD, args) != batch:
                    log("Hội thoại thay đổi trước khi Chấp nhận. Đã dừng.")
                    return 0
                # Resolve to the same DOM element again so a rerender cannot swap in Delete.
                current = await pane.evaluate_handle(FIND_REQUEST_ACCEPT, s)
                try:
                    if not await accept.evaluate("(el, current) => el.isConnected && el === current", current):
                        log("Nút Chấp nhận thay đổi trước khi bấm. Đã dừng.")
                        return 0
                finally:
                    await current.dispose()
                if await pane.locator(s["message_input"]).evaluate_all(
                    "boxes => boxes.some(el => (el.value || el.textContent || '').trim())"
                ):
                    log("Có bản nháp trước khi Chấp nhận. Đã dừng.")
                    return 0
                await accept.click(timeout=3000)
                args["acceptedRequest"] = True
                if scan_state:
                    scan_state.accepted_batch_json = json.dumps(batch, ensure_ascii=False)
                    await session.commit()
                await expect(box).to_be_editable(timeout=5000)
            except (PlaywrightError, AssertionError):
                log("Không thể Chấp nhận hoặc ô nhập vẫn bị khóa sau khi Chấp nhận. Đã dừng hội thoại.")
                return 0
            finally:
                await handle.dispose()
            await self._messenger_guard(session, cfg, page, s)
            if (
                _thread_id(page.url) != key
                or await pane.count() != 1
                or await pane.evaluate(READ_THREAD, args) != batch
                or await box.count() != 1
                or (await box.inner_text()).strip()
            ):
                log("Hội thoại hoặc ô nhập thay đổi sau khi Chấp nhận. Đã dừng tư vấn.")
                return 0
        history = [{"role": msg.role, "content": msg.content} for msg in reversed(recent) if msg is not received]
        rooms = await _find_matching_rooms(session, query_text=latest)
        await self._messenger_guard(session, cfg, page, s)
        if _thread_id(page.url) != key or await pane.evaluate(READ_THREAD, args) != batch:
            log("Hội thoại thay đổi trước khi tư vấn.")
            return 0
        room_context = await get_passive_room_context(session, self.manager, conv, latest, rooms, paths, llm)
        result = await llm.consult_customer(history, rooms, latest, image_paths=paths, room_context=room_context)
        if not result.reply_messages and not result.needs_human_handoff:
            log("AI chưa có câu trả lời. Giữ hội thoại để thử lại.")
            return 0
        await self._messenger_guard(session, cfg, page, s)
        current_batch = await pane.evaluate(READ_THREAD, args)
        if _thread_id(page.url) != key or current_batch != batch:
            if (
                scan_state
                and _thread_id(page.url) == key
                and isinstance(current_batch, dict)
                and "reason" not in current_batch
                and not current_batch.get("needs_profile_check")
                and current_batch.get("name") == batch.get("name")
                and str(current_batch.get("text", "")).startswith(str(batch.get("text", "")))
            ):
                # Customer added a follow-up message while AI was generating; keep retry budget.
                scan_state.attempts = max(0, scan_state.attempts - 1)
                await session.commit()
            log("Hội thoại thay đổi trong lúc chờ AI. Đã dừng trả lời.")
            return 0
        if conv:
            await session.refresh(conv)
            if conv.bot_paused:
                log("Người thật đã tiếp quản trong lúc chờ AI.")
                return 0
        else:
            conv = Conversation(channel="fb_messenger", external_user_id=key, customer_name=batch["name"])
            if room_context:
                conv.room_context_json = json.dumps(room_context, ensure_ascii=False)
            session.add(conv)
            await session.flush()
        conv.last_message_at = datetime.now()
        if received is None:
            session.add(
                Message(conversation_id=conv.id, role="user", content=latest, source_fingerprint=fingerprint)
            )
        if result.extracted_phone:
            await _upsert_lead_from_consultation(
                session, cfg, conv, result, matched_room=(rooms[0] if rooms else None)
            )
        elif (
            result.extracted_viewing_date or result.extracted_viewing_time or result.extracted_exact_location
        ):
            # A follow-up can provide just a time. Never attach it to another conversation.
            lead = await session.scalar(
                select(Lead).where(Lead.conversation_id == conv.id).order_by(Lead.id.desc()).limit(1)
            )
            if lead is not None:
                _update_lead_details(lead, result)
        if result.needs_human_handoff:
            conv.bot_paused = True
            conv.handoff_reason = result.handoff_reason or "AI yêu cầu người thật tiếp quản"
            log("Đã chuyển hội thoại cho người thật.")
        # Persist the received batch while retries are still safe. The intent to send
        # is committed immediately before Enter so an uncertain send is never repeated.
        if scan_state:
            scan_state.reply_fingerprint = fingerprint
            if result.needs_human_handoff:
                scan_state.status = "done"
        await session.commit()
        replies = result.reply_messages[:1] if result.needs_human_handoff else result.reply_messages
        sent = 0

        def _thread_still_safe_for_reply(live_batch: Any, sent_count: int) -> bool:
            if live_batch == batch:
                return True
            # After reply #1 is sent, Facebook renders our outgoing bubble as the newest row,
            # so READ_THREAD returns the outgoing reason while still rejecting friend/group/new-incoming.
            if sent_count > 0 and live_batch == {
                "reason": "tin cuối do mình gửi hoặc không rõ người gửi"
            }:
                return True
            return False

        for reply in replies:
            if sent > 0:
                await asyncio.sleep(0.35)
            await self._messenger_guard(session, cfg, page, s)
            if (
                _thread_id(page.url) != key
                or not _thread_still_safe_for_reply(await pane.evaluate(READ_THREAD, args), sent)
                or bool(_normalize_reply_words(await box.inner_text()))
            ):
                log("Đã dừng vì khung chat thay đổi hoặc có bản nháp.")
                break
            await human_type(box, reply)
            await self._messenger_guard(session, cfg, page, s)
            await session.refresh(conv)
            typed_text = await box.inner_text()
            reply_words = _normalize_reply_words(reply)
            typed_words = _normalize_reply_words(typed_text)
            if (
                (conv.bot_paused and not result.needs_human_handoff)
                or _thread_id(page.url) != key
                or not _thread_still_safe_for_reply(await pane.evaluate(READ_THREAD, args), sent)
                or typed_words != reply_words
            ):
                # Clear our own unsent text so subsequent polls are not permanently blocked by has_draft.
                norm_typed = " ".join(typed_words).casefold()
                norm_reply = " ".join(reply_words).casefold()
                if _thread_id(page.url) == key and norm_typed and (
                    norm_reply.startswith(norm_typed)
                    or typed_words == reply_words
                    or set(typed_words).issubset(set(reply_words))
                ):
                    try:
                        await box.click(timeout=1000)
                        await page.keyboard.press("Control+A")
                        await page.keyboard.press("Backspace")
                    except PlaywrightError:
                        pass
                log("Đã dừng trước khi gửi vì hội thoại hoặc nội dung thay đổi.")
                break
            if scan_state:
                scan_state.status = "send_uncertain"
                scan_state.reply_fingerprint = ""
                await session.commit()
            await box.press("Enter")
            if scan_state:
                scan_state.status = "done"
            session.add(Message(conversation_id=conv.id, role="assistant", content=reply))
            await session.commit()
            sent += 1
        log(f"Đã gửi {sent} tin tư vấn.")
        if (
            sent > 0
            and sent == len(replies)
            and not result.needs_human_handoff
            and result.image_paths
        ):
            images_sent = await self._send_messenger_images(
                session, cfg, page, pane, box, s, key, args, batch, conv,
                result.image_paths, prior_text_sent=sent, log=log,
            )
            if images_sent:
                log(f"Đã gửi {images_sent} ảnh phòng.")
        return int(sent > 0)

    async def _send_messenger_images(
        self,
        session: AsyncSession,
        cfg: BotSettings,
        page,
        pane,
        box,
        s: dict,
        key: str,
        args: dict,
        batch: dict[str, Any],
        conv: Conversation,
        image_paths: list[str],
        prior_text_sent: int = 0,
        log=None,
    ) -> int:
        _log = log or (lambda _m: None)
        root = settings.images_dir.resolve()
        allowed = {".jpg", ".jpeg", ".png", ".webp"}
        files: list[str] = []
        for raw in image_paths or []:
            try:
                path = Path(str(raw)).resolve()
                path.relative_to(root)
            except (OSError, ValueError, RuntimeError):
                continue
            if path.suffix.lower() in allowed and path.is_file() and str(path) not in files:
                files.append(str(path))
        files = files[:6]
        if not files:
            _log("Không có tệp ảnh phòng hợp lệ để gửi.")
            return 0
        file_input = pane.locator(
            s.get("message_file_input", "input[type='file'][accept*='image'], input[type='file']")
        )
        if await file_input.count() == 0:
            _log("Không tìm thấy ô chọn ảnh trong Messenger.")
            return 0
        preview_sel = s.get("message_attachment_preview", "img[src^='blob:']")
        outgoing_reason = {"reason": "tin cuối do mình gửi hoặc không rõ người gửi"}

        async def _clear_preview() -> None:
            remove = pane.locator(
                "[role='button'][aria-label^='Gỡ file đính kèm'], "
                "[role='button'][aria-label*='Remove attachment' i], "
                "[role='button'][aria-label*='attachment' i][aria-label*='Gỡ' i]"
            )
            try:
                for _ in range(12):
                    if await remove.count() == 0:
                        break
                    await remove.first.click(timeout=1500)
                    await asyncio.sleep(0.2)
            except PlaywrightError:
                pass
            try:
                if await pane.locator(preview_sel).count() > 0:
                    await page.keyboard.press("Escape")
            except PlaywrightError:
                pass

        async def _thread_safe(images_done: int) -> bool:
            if _thread_id(page.url) != key:
                return False
            live_batch = await pane.evaluate(READ_THREAD, args)
            if live_batch == batch:
                return True
            return images_done + prior_text_sent > 0 and live_batch == outgoing_reason

        try:
            is_multiple = bool(await file_input.first.evaluate("el => Boolean(el.multiple)"))
        except PlaywrightError:
            is_multiple = False
        batches = [files] if is_multiple else [[path] for path in files]
        sent_images = 0
        for batch_files in batches:
            await self._messenger_guard(session, cfg, page, s)
            await session.refresh(conv)
            if conv.bot_paused:
                _log("Người thật đã tiếp quản, dừng gửi ảnh.")
                break
            if bool(_normalize_reply_words(await box.inner_text())):
                _log("Có bản nháp trong ô nhập, dừng gửi ảnh.")
                break
            if not await _thread_safe(sent_images):
                _log("Hội thoại thay đổi trước khi gửi ảnh. Đã dừng.")
                break
            target = file_input.first
            try:
                await target.set_input_files(batch_files)
                await pane.locator(preview_sel).first.wait_for(state="visible", timeout=8000)
            except PlaywrightError:
                _log("Không đính kèm hoặc không thấy bản xem trước ảnh. Bỏ gửi ảnh.")
                await _clear_preview()
                break
            await asyncio.sleep(min(3.0, 1.0 + 0.35 * len(batch_files)))
            await self._messenger_guard(session, cfg, page, s)
            await session.refresh(conv)
            if (
                conv.bot_paused
                or bool(_normalize_reply_words(await box.inner_text()))
                or not await _thread_safe(sent_images)
            ):
                _log("Đã dừng trước khi gửi ảnh vì hội thoại thay đổi hoặc có bản nháp.")
                await _clear_preview()
                break
            try:
                await box.click(timeout=2000)
            except PlaywrightError:
                pass
            await box.press("Enter")
            deadline = monotonic() + 10.0
            cleared = False
            while monotonic() < deadline:
                await asyncio.sleep(0.4)
                try:
                    if await pane.locator(preview_sel).count() == 0:
                        cleared = True
                        break
                except PlaywrightError:
                    cleared = True
                    break
            if not cleared:
                _log("Bản xem trước ảnh vẫn còn, có thể ảnh chưa gửi được. Dừng gửi ảnh.")
                await _clear_preview()
                break
            sent_images += len(batch_files)
            session.add(
                Message(
                    conversation_id=conv.id,
                    role="assistant",
                    content=f"[Đã gửi {len(batch_files)} ảnh phòng]",
                )
            )
            await session.commit()
            if len(batches) > 1:
                await asyncio.sleep(0.8)
        return sent_images


async def _upsert_lead_from_consultation(
    session: AsyncSession,
    cfg: BotSettings,
    conv: Conversation,
    result,
    matched_room: dict | None = None,
) -> Lead:
    existing = (
        await session.execute(
            select(Lead).where(Lead.customer_phone == result.extracted_phone)
            .order_by(Lead.created_at.desc(), Lead.id.desc()).limit(1)
        )
    ).scalar_one_or_none()

    matched_address = (matched_room.get("exact_address") or "").strip() if matched_room else ""
    matched_district = (matched_room.get("district") or "").strip() if matched_room else ""
    matched_price = int(matched_room.get("price_vnd") or 0) if matched_room else 0

    if existing is None:
        location = result.extracted_exact_location.strip() or matched_address
        lead_source = "Zalo" if conv.channel == "zalo" else "Facebook"
        lead = Lead(
            conversation_id=conv.id,
            customer_name=conv.customer_name,
            customer_phone=result.extracted_phone,
            viewing_date=getattr(result, "extracted_viewing_date", ""),
            viewing_time=result.extracted_viewing_time,
            preferred_area=result.extracted_area or matched_district or location,
            room_summary=location,
            budget_vnd=result.extracted_budget or matched_price,
            lead_source=lead_source,
            occupants_count=getattr(result, "extracted_occupants", 0) or 2,
            vehicles_count=getattr(result, "extracted_vehicles", 0) or 2,
            move_in_timeline=getattr(result, "extracted_move_in_timeline", "") or "Xem xong mới chọn",
            pet_status=getattr(result, "extracted_pet_status", "") or "Chưa biết",
            nhatrovn_status="approved" if cfg.auto_submit_nhatrovn else "pending_approval",
        )
        session.add(lead)
        return lead

    _update_lead_details(existing, result)
    if not existing.room_summary and matched_address:
        existing.room_summary = matched_address
    if not existing.preferred_area and matched_district:
        existing.preferred_area = matched_district
    if not existing.budget_vnd and matched_price:
        existing.budget_vnd = matched_price
    return existing


def _update_lead_details(existing: Lead, result) -> None:
    location = result.extracted_exact_location.strip()
    if getattr(result, "extracted_viewing_date", ""):
        existing.viewing_date = result.extracted_viewing_date
    if result.extracted_viewing_time:
        existing.viewing_time = result.extracted_viewing_time
    if result.extracted_area:
        existing.preferred_area = result.extracted_area
    if location:
        if not existing.preferred_area or existing.preferred_area == existing.room_summary:
            existing.preferred_area = location
        existing.room_summary = location
    if result.extracted_budget:
        existing.budget_vnd = result.extracted_budget
    if getattr(result, "extracted_occupants", 0):
        existing.occupants_count = result.extracted_occupants
    if getattr(result, "extracted_vehicles", 0):
        existing.vehicles_count = result.extracted_vehicles
    if getattr(result, "extracted_move_in_timeline", ""):
        existing.move_in_timeline = result.extracted_move_in_timeline
    if getattr(result, "extracted_pet_status", ""):
        existing.pet_status = result.extracted_pet_status
