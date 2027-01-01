from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from time import monotonic, time

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.database import AsyncSessionLocal
from app.db.models import BotSettings, Conversation, Lead, PlatformStatus
from app.services.llm_provider import (
    LLMService,
    MuseWebBackend,
    OllamaBackend,
    OpenAICompatibleBackend,
    OpencodeBackend,
)
from app.workers.browser_manager import browser_manager
from app.workers.facebook_worker import FacebookWorker, _find_matching_rooms
from app.workers.nhatrovn_worker import (
    NhatrovnWorker,
    format_guide_message_for_customer,
)
from app.workers.zalo_group_worker import ZaloGroupWorker
from app.workers.zalo_worker import ZaloWorker

logger = logging.getLogger(__name__)


def build_llm_service(cfg: BotSettings) -> LLMService:
    provider = (cfg.llm_provider or "muse_web").lower()
    if provider == "ollama":
        return LLMService(OllamaBackend(cfg.ollama_base_url, cfg.ollama_model))
    if provider == "opencode":
        return LLMService(
            OpencodeBackend(
                cfg.openai_base_url,
                cfg.openai_api_key,
                cfg.openai_model,
                settings.opencode_service_json or None,
            )
        )
    if provider == "openai_compatible" and cfg.openai_base_url:
        return LLMService(
            OpenAICompatibleBackend(cfg.openai_base_url, cfg.openai_api_key, cfg.openai_model)
        )
    selectors = settings.load_selectors().get("muse_web", {})
    return LLMService(MuseWebBackend(browser_manager, cfg.muse_web_url, selectors))


def uses_muse_web(cfg: BotSettings) -> bool:
    """True when build_llm_service routes this configuration to Muse Web."""
    provider = (cfg.llm_provider or "muse_web").lower()
    if provider in {"ollama", "opencode"}:
        return False
    return not (provider == "openai_compatible" and cfg.openai_base_url)


async def muse_web_blocked(session: AsyncSession, cfg: BotSettings) -> bool:
    """Muse Web jobs pause while the platform waits for manual verification."""
    if not uses_muse_web(cfg):
        return False
    muse = await session.get(PlatformStatus, "muse_web", populate_existing=True)
    return bool(muse and muse.status == "needs_attention")


@asynccontextmanager
async def _job_session(job: str):
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception as exc:  # noqa: BLE001 - isolate each scheduled task, including DB/driver failures
            logger.warning("%s failed (%s)", job, type(exc).__name__)
            try:
                await session.rollback()
            except Exception as rollback_error:  # noqa: BLE001 - a broken connection may also reject rollback
                logger.warning("%s rollback failed (%s)", job, type(rollback_error).__name__)


def _cleanup_temp_images() -> None:
    cutoff = time() - 48 * 3600
    root = settings.images_dir.resolve()
    for name in ("variants", "incoming"):
        folder = root / name
        if not folder.is_dir() or folder.resolve() != folder:
            continue
        for image in folder.iterdir():
            if image.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"} or image.is_symlink():
                continue
            try:
                if image.is_file() and image.stat().st_mtime < cutoff:
                    image.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Temporary image cleanup failed (%s)", type(exc).__name__)


class BotScheduler:
    def __init__(self) -> None:
        self.scheduler = AsyncIOScheduler()
        self.fb_worker = FacebookWorker(browser_manager)
        self.zalo_worker = ZaloWorker(browser_manager)
        self.zalo_group_worker = ZaloGroupWorker(browser_manager)
        self.nhatrovn_worker = NhatrovnWorker(browser_manager)
        self._last_fb_full_scan: float = 0.0
        self._fb_full_scan_interval: float = 45.0
        self._last_muse_blocked_log: float = 0.0

    def _log_muse_blocked(self, scope: str) -> None:
        now = monotonic()
        if now - self._last_muse_blocked_log >= 300:
            self._last_muse_blocked_log = now
            logger.warning(
                "Muse Web needs_attention; %s paused until login or /api/llm/test resets it.",
                scope,
            )

    def start(self) -> None:
        if self.scheduler.running:
            return
        self.scheduler.add_job(
            self.job_publish_posts, "interval", minutes=5, id="publish_posts", max_instances=1
        )
        self.scheduler.add_job(
            self.job_poll_messages, "interval", seconds=10, id="poll_messages",
            max_instances=1, coalesce=True,
        )
        self.scheduler.add_job(
            self.job_sync_and_followup, "interval", minutes=15, id="sync_followup", max_instances=1
        )
        self.scheduler.add_job(
            self.job_scrape_zalo_groups, "interval", minutes=1,
            id="scrape_zalo_groups", max_instances=1, coalesce=True,
        )
        self.scheduler.add_job(
            self.job_keep_alive_nhatrovn, "interval", minutes=settings.nhatrovn_keepalive_minutes,
            id="keep_alive_nhatrovn", max_instances=1, coalesce=True,
        )
        self.scheduler.add_job(
            self.job_cleanup_temp_images, "interval", hours=6, id="cleanup_temp_images", max_instances=1, coalesce=True,
        )
        self.scheduler.start()

    async def job_cleanup_temp_images(self) -> None:
        try:
            await asyncio.to_thread(_cleanup_temp_images)
        except OSError as exc:
            logger.warning("Temporary image directory unavailable (%s)", type(exc).__name__)

    def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    async def job_publish_posts(self) -> None:
        async with _job_session("job_publish_posts") as session:
            cfg = await session.get(BotSettings, 1)
            if cfg and cfg.auto_post_groups and not cfg.emergency_paused:
                await self.fb_worker.publish_due_posts(session)

    async def job_keep_alive_nhatrovn(self) -> None:
        async with _job_session("job_keep_alive_nhatrovn") as session:
            cfg = await session.get(BotSettings, 1)
            if cfg is None or cfg.emergency_paused:
                return
            await self.nhatrovn_worker.keep_alive(session)

    async def job_scrape_zalo_groups(self) -> None:
        async with _job_session("job_scrape_zalo_groups") as session:
            cfg = await session.get(BotSettings, 1)
            if cfg is None or cfg.emergency_paused or not cfg.auto_scrape_zalo_groups:
                return
            await self.zalo_group_worker.scrape_groups(session)

    async def job_poll_messages(self) -> None:
        llm = None
        async with _job_session("job_poll_messages") as session:
            cfg = await session.get(BotSettings, 1, populate_existing=True)
            if cfg is None or cfg.emergency_paused:
                return
            if await muse_web_blocked(session, cfg):
                self._log_muse_blocked("message polling")
                return
            llm = build_llm_service(cfg)
        if llm is None:
            return

        async def _poll_zalo() -> None:
            async with _job_session("job_poll_messages.zalo") as zalo_session:
                await self.zalo_worker.poll_zalo_messages(zalo_session, llm)

        async def _poll_facebook() -> None:
            if self.fb_worker.is_busy():
                return
            async with _job_session("job_poll_messages.facebook") as fb_session:
                fb_cfg = await fb_session.get(BotSettings, 1, populate_existing=True)
                if not fb_cfg or not fb_cfg.auto_reply_fb_messenger or fb_cfg.emergency_paused:
                    return
                facebook = await fb_session.get(PlatformStatus, "facebook", populate_existing=True)
                if (facebook and facebook.status == "needs_attention") or self.fb_worker.is_busy():
                    return
                if not self._last_fb_full_scan or monotonic() - self._last_fb_full_scan >= self._fb_full_scan_interval:
                    await self.fb_worker.poll_messenger_inbox(fb_session, llm)
                    self._last_fb_full_scan = monotonic()
                else:
                    await self.fb_worker.poll_messenger_inbox(fb_session, llm, include_secondary=False)

        await asyncio.gather(_poll_zalo(), _poll_facebook())

    async def job_sync_and_followup(self) -> None:
        async with _job_session("job_sync_and_followup") as session:
            cfg = await session.get(BotSettings, 1)
            if cfg is None or cfg.emergency_paused:
                return
            await self.nhatrovn_worker.submit_approved_leads(session)
            await self.nhatrovn_worker.sync_lead_statuses(session)

            if cfg.auto_notify_coordinator:
                unnotified = (
                    await session.execute(
                        select(Lead).where(
                            Lead.nhatrovn_status == "submitted",
                            Lead.coordinator_notified_at.is_(None),
                        )
                    )
                ).scalars().all()
                for lead in unnotified:
                    await self.zalo_worker.notify_coordinator(session, lead)

            if cfg.auto_notify_guide_to_customer:
                assigned_guides = (
                    await session.execute(
                        select(Lead).where(
                            Lead.guide_phone != "",
                            Lead.guide_notified_customer_at.is_(None),
                        )
                    )
                ).scalars().all()
                for lead in assigned_guides:
                    if lead.conversation_id:
                        conv = await session.get(Conversation, lead.conversation_id)
                        if conv and conv.channel == "zalo":
                            guide_msg = format_guide_message_for_customer(lead)
                            if await self.zalo_worker.send_direct_message(session, conv.customer_name, guide_msg):
                                lead.guide_notified_customer_at = datetime.now()
                                await session.commit()

            if cfg.auto_followup:
                if await muse_web_blocked(session, cfg):
                    self._log_muse_blocked("follow-up generation")
                else:
                    due_followups = (
                        await session.execute(
                            select(Lead).where(
                                Lead.nhatrovn_status == "viewed_not_closed",
                                Lead.followup_sent_at.is_(None),
                                Lead.followup_scheduled_at <= datetime.now(),
                            )
                        )
                    ).scalars().all()
                    llm = build_llm_service(cfg)
                    for lead in due_followups:
                        rooms = await _find_matching_rooms(session, lead.preferred_area, lead.budget_vnd)
                        msg = await llm.generate_followup(
                            lead.customer_name,
                            lead.preferred_area,
                            rooms,
                            result_feedback=lead.result_feedback,
                        )
                        if lead.conversation_id:
                            conv = await session.get(Conversation, lead.conversation_id)
                            if conv and conv.channel == "zalo":
                                if await self.zalo_worker.send_direct_message(session, conv.customer_name, msg):
                                    lead.followup_sent_at = datetime.now()
                                    await session.commit()


bot_scheduler = BotScheduler()
