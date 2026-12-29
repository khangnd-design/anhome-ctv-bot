from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from playwright.async_api import async_playwright
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import init_db
from app.db.models import BotSettings, PlatformStatus, PostQueue, Room
from app.workers.browser_manager import BrowserManager
from app.workers.facebook_worker import FacebookWorker

GROUP = 'https://www.facebook.com/groups/local-publish-guard/'


@pytest.fixture
async def prepared(monkeypatch):
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        await init_db(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as db:
            cfg = await db.get(BotSettings, 1)
            platform = await db.get(PlatformStatus, 'facebook')
            assert cfg is not None and platform is not None
            cfg.auto_post_groups = True
            platform.status = 'ready'
            room = Room(source_post_id='local-guard', raw_caption='Phòng đẹp')
            db.add(room)
            await db.flush()
            db.add(PostQueue(
                room_id=room.id, target_group_url=GROUP, caption_to_post='Phòng đẹp',
                status='approved', scheduled_at=datetime.now(),
            ))
            await db.commit()
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                page = await browser.new_page(offline=True)
                await page.route('**/*', lambda route: route.fulfill(body='<html></html>'))
                await page.goto(GROUP)
                await page.set_content('''
                    <div role="button">Bạn viết gì đi...</div>
                    <div role="dialog">
                      <div role="textbox" contenteditable="true"></div>
                      <div role="button" aria-label="Đăng"
                           onclick="window.submits++;this.parentElement.hidden=true">Đăng</div>
                    </div>
                    <script>window.submits=0;</script>
                ''')
                manager = BrowserManager()
                manager.get_page = AsyncMock(return_value=page)
                manager.detect_login_wall = AsyncMock(return_value=False)
                async def type_caption(locator, caption):
                    await locator.fill(caption)
                monkeypatch.setattr('app.workers.facebook_worker.human_type', type_caption)
                yield factory, FacebookWorker(manager), page
            finally:
                await browser.close()
    finally:
        await engine.dispose()


async def test_automatic_publish_rechecks_switch_before_submit(prepared, monkeypatch):
    factory, worker, page = prepared
    async def disable_during_composer(locator, caption):
        await locator.fill(caption)
        async with factory() as changed:
            cfg = await changed.get(BotSettings, 1)
            assert cfg is not None
            cfg.auto_post_groups = False
            await changed.commit()
    monkeypatch.setattr('app.workers.facebook_worker.human_type', disable_during_composer)
    async with factory() as db:
        assert await worker.publish_due_posts(db) == 0
        post = await db.get(PostQueue, 1)
        assert post is not None and post.status == 'approved' and post.posted_at is None
        assert await db.scalar(select(func.count(PostQueue.id)).where(PostQueue.status == 'posted')) == 0
    assert await page.evaluate('window.submits') == 0


async def test_automatic_publish_keeps_switch_enabled_and_counts_one_post(prepared):
    factory, worker, page = prepared
    async with factory() as db:
        assert await worker.publish_due_posts(db) == 1
        assert await worker.publish_due_posts(db) == 0
        post = await db.get(PostQueue, 1)
        assert post is not None and post.status == 'posted' and post.posted_at is not None
        assert await db.scalar(select(func.count(PostQueue.id)).where(PostQueue.status == 'posted')) == 1
    assert await page.evaluate('window.submits') == 1


async def test_manual_publish_still_works_with_automatic_switch_disabled(prepared):
    factory, worker, page = prepared
    async with factory() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        cfg.auto_post_groups = False
        await db.commit()
        assert await worker.publish_due_posts(db) == 0
        worker.manager.get_page.assert_not_awaited()
        ok, _ = await worker.publish_post_by_id(db, 1)
        assert ok
    assert await page.evaluate('window.submits') == 1
