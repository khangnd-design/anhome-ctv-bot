from datetime import datetime, timedelta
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


@pytest.mark.parametrize(("label", "dry", "limit", "expected"), [
    ("Tham gia nhóm", False, False, "Đã bấm Tham gia nhóm"),
    ("Join group", True, False, "Chưa tham gia nhóm"),
    ("Đang chờ duyệt", False, False, "Đang chờ admin"),
    ("Hủy yêu cầu", True, False, "Đang chờ admin"),
    ("Cancel request", False, False, "Đang chờ admin"),
    ("Join group", False, True, "Đã đạt giới hạn"),
])
async def test_join_group_guards_and_deferral(prepared, label, dry, limit, expected):
    factory, worker, page = prepared
    await page.set_content(f"""
        <button hidden onclick="window.wrong++">Join group</button>
        <div role="article"><button onclick="window.wrong++">Join group</button></div>
        <div role="button" onclick="window.joins++;document.querySelector('[role=dialog]').hidden=false">{label}</div>
        <div role="dialog" hidden><input placeholder="Trả lời"><button onclick="window.wrong++">Đăng</button></div>
        <script>
          window.wrong=window.joins=window.escapes=0;
          document.onkeydown=e=>{{if(e.key==='Escape'){{window.escapes++;document.querySelector('[role=dialog]').hidden=true}}}};
        </script>""")
    if limit:
        for _ in range(6):
            worker._record_auto_join()
        assert not worker._can_auto_join_today()
    async with factory() as db:
        cfg = await db.get(BotSettings, 1)
        post = await db.get(PostQueue, 1)
        assert cfg and post
        cfg.auto_post_groups = not dry
        await db.commit()
        original = post.scheduled_at
        before = datetime.now()
        ok, result = await worker.publish_post_by_id(db, 1, dry_run=dry)
        assert not ok
        await db.refresh(post)
        assert post.status == "approved" and post.posted_at is None
        assert await db.scalar(select(func.count(PostQueue.id)).where(PostQueue.status == "posted")) == 0
        if dry:
            assert isinstance(result, dict) and expected in result["message"] and not result["clicked_submit"]
            assert original == post.scheduled_at and not post.error_message
        else:
            assert expected in post.error_message and result == post.error_message
            assert post.scheduled_at and before + timedelta(days=1) <= post.scheduled_at <= datetime.now() + timedelta(days=1)
            assert await worker.publish_due_posts(db) == 0
        clicks = int(expected.startswith("Đã bấm"))
        assert await page.evaluate("[window.joins,window.escapes,window.wrong]") == [clicks, clicks, 0]
        assert not await page.locator('[role=dialog]').is_visible()
        assert await page.locator('input').input_value() == ""


async def test_auto_join_checkpoint_stops_and_counts_attempt(prepared):
    factory, worker, page = prepared
    await page.set_content('<button onclick="window.joined=true">Join group</button>')
    async def blocked(*args):
        return await page.evaluate('Boolean(window.joined)')
    worker.manager.detect_login_wall = AsyncMock(side_effect=blocked)
    async with factory() as db:
        assert await worker.publish_due_posts(db) == 0
        platform = await db.get(PlatformStatus, "facebook")
        assert platform and platform.status == "needs_attention"
        assert await page.evaluate("window.joined")
        for _ in range(5):
            worker._record_auto_join()
        assert not worker._can_auto_join_today()


async def test_auto_join_rechecks_pause_after_navigation(prepared):
    factory, worker, page = prepared
    await page.set_content('<button onclick="window.joined=true">Join group</button>')
    async def pause(*args, **kwargs):
        async with factory() as update:
            cfg = await update.get(BotSettings, 1)
            assert cfg
            cfg.emergency_paused = True
            await update.commit()
        return page
    worker.manager.get_page = AsyncMock(side_effect=pause)
    async with factory() as db:
        assert await worker.publish_due_posts(db) == 0
        post = await db.get(PostQueue, 1)
        assert post and post.status == "approved" and not post.error_message
        assert not await page.evaluate('Boolean(window.joined)')


def test_join_limit_rolls_over_by_calendar_day():
    worker = FacebookWorker(BrowserManager())
    worker._auto_join_history = [(datetime.now() - timedelta(days=1)).date()] * 6
    assert worker._can_auto_join_today()
    worker._record_auto_join()
    assert len(worker._auto_join_history) == 1


async def test_pending_takes_precedence_and_next_tick_moves_on(prepared):
    factory, worker, page = prepared
    await page.set_content("""<button onclick="window.clicked=true">Join group</button>
        <button onclick="window.clicked=true">Pending</button>""")
    async with factory() as db:
        db.add(PostQueue(room_id=1, target_group_url=GROUP + "?ref=test", caption_to_post="Next",
                         status="approved", scheduled_at=datetime.now()))
        await db.commit()
        assert await worker.publish_due_posts(db) == 0
        assert await worker.publish_due_posts(db) == 0
        assert worker.manager.get_page.await_count == 2
        assert worker.manager.get_page.await_args.args[1].endswith("?ref=test")
        assert not await page.evaluate('Boolean(window.clicked)')
        assert not worker._auto_join_history
