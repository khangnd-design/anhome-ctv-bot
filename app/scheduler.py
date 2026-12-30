from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from time import monotonic

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from playwright.async_api import Error as PlaywrightError
from sqlalchemy import select

from app.config import settings
from app.db.database import AsyncSessionLocal
from app.db.models import BotSettings, Conversation, Lead, PlatformStatus
from app.services.cloud_state_sync import StateSyncError, backup_state_to_hf, cloud_state_configured
from app.services.llm_provider import (
    LLMService,
    MuseWebBackend,
    OllamaBackend,
    OpenAICompatibleBackend,
)
from app.workers.browser_manager import browser_manager
from app.workers.facebook_worker import FacebookWorker, _find_matching_rooms
from app.workers.nhatrovn_worker import NhatrovnWorker, format_guide_message_for_customer
from app.workers.zalo_group_worker import ZaloGroupWorker
from app.workers.zalo_worker import ZaloWorker

logger = logging.getLogger(__name__)


def build_llm_service(cfg: BotSettings) -> LLMService:
    provider = (cfg.llm_provider or "muse_web").lower()
    if provider == "ollama":
        return LLMService(OllamaBackend(cfg.ollama_base_url, cfg.ollama_model))
    if provider == "openai_compatible" and cfg.openai_base_url:
        return LLMService(
            OpenAICompatibleBackend(cfg.openai_base_url, cfg.openai_api_key, cfg.openai_model)
        )
    selectors = settings.load_selectors().get("muse_web", {})
    return LLMService(MuseWebBackend(browser_manager, cfg.muse_web_url, selectors))


class BotScheduler:
    def __init__(self) -> None:
        self.scheduler = AsyncIOScheduler()
        self.fb_worker = FacebookWorker(browser_manager)
        self.zalo_worker = ZaloWorker(browser_manager)
        self.zalo_group_worker = ZaloGroupWorker(browser_manager)
        self.nhatrovn_worker = NhatrovnWorker(browser_manager)
        self._last_fb_full_scan: float = 0.0
        self._fb_full_scan_interval: float = 45.0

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
        if cloud_state_configured():
            self.scheduler.add_job(
                self.job_cloud_state_backup, "interval", minutes=settings.cloud_backup_interval_minutes,
                id="cloud_state_backup", max_instances=1, coalesce=True,
            )
        self.scheduler.start()

    async def job_cloud_state_backup(self) -> None:
        if cloud_state_configured():
            try:
                await backup_state_to_hf()
            except StateSyncError:
                logger.error("Scheduled encrypted cloud backup failed. Local state has been preserved.")

    def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    async def job_publish_posts(self) -> None:
        async with AsyncSessionLocal() as session:
            cfg = await session.get(BotSettings, 1)
            if cfg and cfg.auto_post_groups and not cfg.emergency_paused:
                await self.fb_worker.publish_due_posts(session)

    async def job_keep_alive_nhatrovn(self) -> None:
        async with AsyncSessionLocal() as session:
            cfg = await session.get(BotSettings, 1)
            if cfg is None or cfg.emergency_paused:
                return
            await self.nhatrovn_worker.keep_alive(session)

    async def job_scrape_zalo_groups(self) -> None:
        async with AsyncSessionLocal() as session:
            cfg = await session.get(BotSettings, 1)
            if cfg is None or cfg.emergency_paused or not cfg.auto_scrape_zalo_groups:
                return
            try:
                await self.zalo_group_worker.scrape_groups(session)
            except (PlaywrightError, OSError) as exc:
                await session.rollback()
                logger.warning("Zalo group browser unavailable (%s)", type(exc).__name__)

    async def job_poll_messages(self) -> None:
        async with AsyncSessionLocal() as session:
            cfg = await session.get(BotSettings, 1, populate_existing=True)
            if cfg is None or cfg.emergency_paused:
                return
            llm = build_llm_service(cfg)

        async def _poll_zalo() -> None:
            async with AsyncSessionLocal() as zalo_session:
                try:
                    await self.zalo_worker.poll_zalo_messages(zalo_session, llm)
                except (PlaywrightError, TimeoutError, OSError, RuntimeError) as exc:
                    await zalo_session.rollback()
                    logger.warning("Zalo poll unavailable (%s): %s", type(exc).__name__, exc)

        async def _poll_facebook() -> None:
            async with AsyncSessionLocal() as fb_session:
                fb_cfg = await fb_session.get(BotSettings, 1, populate_existing=True)
                if not fb_cfg or not fb_cfg.auto_reply_fb_messenger or fb_cfg.emergency_paused:
                    return
                facebook = await fb_session.get(PlatformStatus, "facebook", populate_existing=True)
                if facebook and facebook.status == "needs_attention":
                    return
                now = monotonic()
                do_full_scan = (
                    self._last_fb_full_scan == 0.0
                    or (now - self._last_fb_full_scan) >= self._fb_full_scan_interval
                )
                try:
                    if do_full_scan:
                        await self.fb_worker.poll_messenger_inbox(fb_session, llm)
                        self._last_fb_full_scan = monotonic()
                    else:
                        await self.fb_worker.poll_messenger_inbox(
                            fb_session, llm, include_secondary=False
                        )
                except (PlaywrightError, TimeoutError, OSError, RuntimeError) as exc:
                    await fb_session.rollback()
                    logger.warning("Facebook poll unavailable (%s): %s", type(exc).__name__, exc)

        await asyncio.gather(_poll_zalo(), _poll_facebook())

    async def job_sync_and_followup(self) -> None:
        async with AsyncSessionLocal() as session:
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
