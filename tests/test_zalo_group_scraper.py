import asyncio
import json
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, async_playwright
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import AppConfig, settings
from app.db.database import get_db, init_db
from app.db.models import BotSettings, PlatformStatus, PostQueue, Room, ZaloGroupScan
from app.main import app
from app.workers.browser_manager import BrowserManager
from app.workers.zalo_group_worker import ZaloGroupWorker


@pytest.fixture
async def sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(AppConfig, "images_dir", property(lambda self: tmp_path / "images"))
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def test_db():
        async with factory() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, test_db)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
async def page():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            yield await browser.new_page(offline=True)
        finally:
            await browser.close()


def png():
    result = BytesIO()
    Image.effect_noise((400, 300), 30).convert("RGB").save(result, format="PNG")
    return result.getvalue()


def message_html(mid, content, extra=""):
    return f'<article data-msg-id="{mid}" {extra}><b class="sender-name">Lan</b>{content}</article>'


def post_html(index):
    return (
        message_html(
            f"photo-{index}",
            f'<img class="room-photo" width="400" height="300" src="https://photo.zdn.vn/{index}.png">',
        )
        + message_html(
            f"caption-{index}",
            f'<div class="card--text">Cho thuê phòng đẹp #4TR490<br>📍 {index} Lê Lợi, Tân Phú</div>',
        )
        + message_html(f"sep-{index}", '<div class="card--text">🍊🍊🍊</div>')
    )


async def prepare_group(page, html):
    await page.set_content(
        '<header><span class="header-title">KHU SÀI GÒN</span><span>200 thành viên</span></header>'
        + '<main id="chatView">'
        + html
        + '</main><div id="richInput" contenteditable="true"></div>'
    )


@pytest.mark.parametrize("contacts_tab", [False, True])
async def test_open_group_prioritizes_contacts_and_avoids_virtual_message_rows(page, monkeypatch, contacts_tab):
    page.set_default_timeout(250)
    contacts = (
        '<div class="conv-item"><span class="conv-item-title__name">KHU HÀ NỘI 🍊</span></div>'
        '<div class="conv-item"><span class="conv-item-title__name">KHU THỦ ĐỨC &amp; BÌNH DƯƠNG</span></div>'
        '<div class="conv-item" onclick="document.querySelector(\'.header-title\').textContent='
        "'KHU\u00a0SÀI GÒN 🍊';console.log('opened contact');\">"
        '<span class="conv-item-title__name">KHU\u00a0SÀI GÒN 🍊</span></div>'
    )
    messages = ''.join(
        f'<div class="msg-item"><span class="search-name" data-virtual-index="{i}">Tin nhắn {i}</span></div>'
        for i in range(24)
    )
    if contacts_tab:
        search_html = (
            '<button role="tab" onclick="document.getElementById(\'contacts\').hidden=false;'
            'document.getElementById(\'messages\').hidden=true;">Liên hệ</button>'
            '<section id="messages">' + messages + '</section>'
            '<section id="contacts" hidden>' + contacts + '</section>'
        )
    else:
        search_html = contacts + messages
    await page.set_content(
        '<input id="contact-search-input"><header><span class="header-title">Chưa mở</span>'
        '<span>200 thành viên</span></header>' + search_html
    )
    # Reading deep virtual results unmounts them, reproducing stale nth() locators.
    original_inner_text = Locator.inner_text

    async def unmount_deep_result(locator, *args, **kwargs):
        if await locator.get_attribute('data-virtual-index', timeout=250) == '18':
            await page.locator('.msg-item').evaluate_all('els => els.slice(18).forEach(el => el.remove())')
        return await original_inner_text(locator, *args, **kwargs)

    monkeypatch.setattr(Locator, 'inner_text', unmount_deep_result)
    await ZaloGroupWorker(BrowserManager())._open_group(page, {"name": "KHU\u00a0 SÀI GÒN"})
    assert await page.locator('.header-title').inner_text() == "KHU\u00a0SÀI GÒN 🍊"
    assert await page.locator('#contact-search-input').input_value() == "KHU SÀI GÒN"
    assert await page.locator('.msg-item').count() == 24


async def test_open_group_does_not_scan_beyond_first_fifteen_visible_results(page):
    await page.set_content(
        '<input id="contact-search-input"><header><span class="header-title">KHU SÀI GÒN</span>'
        '<span>200 thành viên</span></header>'
        + ''.join(f'<div class="conv-item"><span class="conv-item-title__name">Nhóm {i}</span></div>' for i in range(15))
        + '<div class="conv-item"><span class="conv-item-title__name">KHU SÀI GÒN 🍊</span></div>'
    )
    with pytest.raises(ValueError, match="kết quả tìm kiếm"):
        await ZaloGroupWorker(BrowserManager())._open_group(page, {"name": "KHU SÀI GÒN"})


async def test_dom_extracts_only_room_photos_reactions_and_quote(page):
    html = message_html(
        "a",
        """<img class="avatar" src="https://photo.zdn.vn/avatar.png" width="400" height="300">
      <img class="room-photo" data-original="https://photo.zdn.vn/original.png" src="https://photo.zdn.vn/thumb.png" width="400" height="300">
      <img class="sticker" src="https://photo.zdn.vn/sticker.png" width="400" height="300">
      <div class="reaction-summary"><img alt="😡" src="angry.png"></div>
      <div class="reaction-picker"><img alt="😡" src="picker.png"></div>""",
    )
    html += message_html(
        "b",
        """<div class="quote-message" data-quoted-msg-id="a">
      <span class="quote-sender">Lan</span><span class="quote-text">[Hình ảnh]</span>
      <img src="https://photo.zdn.vn/original.png" width="200" height="150"></div>
      <div class="card--text">hết nha</div>""",
    )
    await prepare_group(page, html)
    worker = ZaloGroupWorker(BrowserManager())
    messages = await worker.read_messages(page)
    assert [m["msg_id"] for m in messages] == ["a", "b"]
    assert messages[0]["image_urls"] == ["https://photo.zdn.vn/original.png"]
    assert any("😡" in r for r in messages[0]["reactions"])
    assert messages[1]["text"] == "hết nha"
    assert messages[1]["quoted_msg_id"] == "a"
    assert messages[1]["quoted_image_urls"] == ["https://photo.zdn.vn/original.png"]
    assert messages[1]["image_urls"] == []
    assert await page.locator("#richInput").inner_text() == ""


async def test_imports_all_matching_groups_images_and_deduplicates(sessions, page, monkeypatch):
    await prepare_group(page, post_html(1))
    worker = ZaloGroupWorker(BrowserManager())
    monkeypatch.setattr(worker, "_read_image_bytes", AsyncMock(return_value=png()))
    urls = [
        "https://www.facebook.com/groups/PhongTroSaiGon/",
        "https://www.facebook.com/groups/PhongTroHaNoi/",
        "https://www.facebook.com/groups/PhongTroThuDuc/",
        "https://www.facebook.com/groups/ChoThuePhongTro/",
    ]
    group = {"name": "KHU SÀI GÒN", "url": "https://zalo.me/g/sg", "enabled": True}
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        cfg.target_fb_groups_json = json.dumps(urls)
        cfg.ctv_name, cfg.ctv_phone = "Khang", "0847952922"
        cfg.auto_post_groups = False
        result = await worker.import_messages(db, cfg, group, await worker.read_messages(page), page)
        assert result["imported"] == 1
        room = (await db.scalars(select(Room))).one()
        assert room.source_region == "KHU SÀI GÒN"
        assert room.price_vnd == 4_490_000 and "Lê Lợi" in room.exact_address
        assert "Khang - 0847952922" in room.spun_caption
        paths = json.loads(room.image_paths_json)
        assert len(paths) == 1
        path = Path(paths[0])
        assert path.parent == settings.images_dir / "rooms" / str(room.id)
        with Image.open(path) as image:
            image.verify()
        posts = list(await db.scalars(select(PostQueue)))
        assert {p.target_group_url for p in posts} == {urls[0], urls[2], urls[3]}
        assert {p.status for p in posts} == {"approved"}
        again = await worker.import_messages(db, cfg, group, await worker.read_messages(page), page)
        assert again["duplicates"] == 1 and again["imported"] == 0
        assert await db.scalar(select(func.count(Room.id))) == 1
        assert await db.scalar(select(func.count(PostQueue.id))) == 3
        assert cfg.auto_post_groups is False


@pytest.mark.parametrize("notice", ["hết nha", "đã cọc", "ngưng bán"])
async def test_reply_to_imported_photo_marks_sold_out_and_keeps_posted(sessions, page, monkeypatch, notice):
    await prepare_group(page, post_html(1))
    worker = ZaloGroupWorker(BrowserManager())
    monkeypatch.setattr(worker, "_read_image_bytes", AsyncMock(return_value=png()))
    group = {"name": "KHU SÀI GÒN", "url": "https://zalo.me/g/sg"}
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        cfg.target_fb_groups_json = '["https://www.facebook.com/groups/PhongTroSaiGon/"]'
        await worker.import_messages(db, cfg, group, await worker.read_messages(page), page)
        original = (await db.scalars(select(PostQueue))).one()
        db.add(
            PostQueue(
                room_id=original.room_id,
                target_group_url=original.target_group_url,
                caption_to_post="Already sent",
                status="posted",
            )
        )
        await db.commit()
        reply = {
            "msg_id": "reply-1",
            "text": notice,
            "quoted_msg_id": "photo-1",
            "quoted_text": "[Hình ảnh]",
            "image_urls": [],
            "reactions": [],
        }
        result = await worker.import_messages(db, cfg, group, [reply], page)
        assert result["sold_out"] == 1 and result["imported"] == 0
        room = (await db.scalars(select(Room))).one()
        assert room.status == "sold_out"
        assert {p.status for p in await db.scalars(select(PostQueue))} == {"posted", "skipped"}


async def test_reaction_or_image_quote_blocks_current_post_and_initial_cap(sessions, page, monkeypatch):
    worker = ZaloGroupWorker(BrowserManager())
    monkeypatch.setattr(worker, "_read_image_bytes", AsyncMock(return_value=png()))
    await prepare_group(page, "".join(post_html(i) for i in range(20)))
    messages = await worker.read_messages(page)
    group = {"name": "KHU HÀ NỘI", "url": "https://zalo.me/g/hn"}
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        cfg.golden_hours_enabled = False
        cfg.target_fb_groups_json = json.dumps(
            [
                "https://www.facebook.com/groups/PhongTroSaiGon/",
                "https://www.facebook.com/groups/PhongTroHaNoi/",
            ]
        )
        result = await worker.import_messages(db, cfg, group, messages, page)
        assert result["imported"] == 15
        assert await db.scalar(select(func.count(Room.id))) == 15
        assert {p.target_group_url for p in await db.scalars(select(PostQueue))} == {
            "https://www.facebook.com/groups/PhongTroHaNoi/"
        }
        assert {r.source_region for r in await db.scalars(select(Room))} == {"KHU HÀ NỘI"}
        assert not any(" 0 Lê Lợi" in r.raw_caption for r in await db.scalars(select(Room)))
        # Angry reactions on photos must skip a previously imported room even without its caption.
        result = await worker.import_messages(db, cfg, group, [dict(messages[-3], reactions=["😡"])], page)
        assert result["sold_out"] == 1
        last_room = await db.scalar(select(Room).order_by(Room.id.desc()))
        assert last_room is not None and last_room.status == "sold_out"
        assert await db.scalar(select(func.count(PostQueue.id)).where(PostQueue.status == "skipped")) == 1
        await prepare_group(page, post_html(25))
        fresh = await worker.read_messages(page)
        fresh.append(
            {
                "msg_id": "sold",
                "text": "hết nha",
                "quoted_text": "[Hình ảnh]",
                "quoted_image_urls": ["https://photo.zdn.vn/25.png"],
                "reactions": [],
            }
        )
        skipped = await worker.import_messages(db, cfg, group, fresh, page)
        assert skipped["imported"] == 0 and skipped["sold_out"] == 1


async def test_screenshot_filtered_but_room_photo_kept_and_failure_retry(sessions, page, monkeypatch):
    from PIL import ImageDraw

    screenshot = Image.new("RGB", (600, 900), "white")
    draw = ImageDraw.Draw(screenshot)
    draw.rectangle((0, 0, 600, 80), fill="#0068ff")
    for y in range(110, 850, 25):
        draw.text((20, y), "Gia cho thue: 3,500,000 - Dien: 3500/kWh", fill="black")
    image_bytes = BytesIO()
    screenshot.save(image_bytes, format="PNG")
    await prepare_group(page, post_html(1).replace("</article>", "</article>", 1))
    worker = ZaloGroupWorker(BrowserManager())
    messages = await worker.read_messages(page)
    messages[0]["image_urls"].insert(0, "https://photo.zdn.vn/screenshot.png")
    fetch = AsyncMock(side_effect=[image_bytes.getvalue(), png()])
    monkeypatch.setattr(worker, "_read_image_bytes", fetch)
    group = {"name": "KHU SÀI GÒN", "url": "https://zalo.me/g/sg"}
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        result = await worker.import_messages(db, cfg, group, messages, page)
        assert result["filtered_images"] == 1 and result["imported"] == 1
        room = (await db.scalars(select(Room))).one()
        assert len(json.loads(room.image_paths_json)) == 1
        assert len(list((settings.images_dir / "rooms" / str(room.id)).glob("*"))) == 1
        await prepare_group(page, post_html(2))
        new = await worker.read_messages(page)
        fetch.side_effect = OSError("network unavailable")
        failed = await worker.import_messages(db, cfg, group, new, page)
        assert failed["errors"] == 1 and failed["imported"] == 0
        assert await db.scalar(select(func.count(Room.id))) == 1
        fetch.side_effect = None
        fetch.return_value = png()
        retried = await worker.import_messages(db, cfg, group, new, page)
        assert retried["imported"] == 1
        assert await db.scalar(select(func.count(Room.id))) == 2


@pytest.mark.parametrize("group_name", ["KHU HÀ NỘI", "KHU SÀI GÒN"])
@pytest.mark.parametrize("appears_after_reload", [True, False])
async def test_empty_group_reloads_once_then_imports_now_or_next_cycle(
    sessions, page, monkeypatch, group_name, appears_after_reload
):
    await prepare_group(page, "")
    manager = BrowserManager()
    manager.get_page = AsyncMock(return_value=page)
    manager.detect_login_wall = AsyncMock(return_value=False)
    worker = ZaloGroupWorker(manager)

    async def open_group(current_page, group):
        await current_page.locator('.header-title').evaluate('(el, name) => el.textContent = name', group['name'])

    async def reload_page(**kwargs):
        await prepare_group(page, post_html(1) if appears_after_reload else "")

    opened = AsyncMock(side_effect=open_group)
    reload = AsyncMock(side_effect=reload_page)
    monkeypatch.setattr(worker, "_open_group", opened)
    monkeypatch.setattr(page, "reload", reload)
    monkeypatch.setattr(worker, "_read_image_bytes", AsyncMock(return_value=png()))
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        cfg.source_zalo_groups_json = json.dumps([{"name": group_name, "enabled": True}])
        cfg.target_fb_groups_json = '["https://www.facebook.com/groups/ChoThuePhongTro/"]'
        await db.commit()
        report = await worker.scrape_groups(db)
        assert report["ok"] and report["errors"] == 0
        assert report["groups"][0]["status"] == "ok"
        reload.assert_awaited_once_with(wait_until="domcontentloaded", timeout=20000)
        assert [call.args[1]["name"] for call in opened.await_args_list] == [group_name, group_name]
        if appears_after_reload:
            assert report["imported"] == 1 and report["groups"][0]["messages_read"] == 3
        else:
            assert report["imported"] == 0 and report["groups"][0]["messages_read"] == 0
            assert "đã làm mới 1 lần" in report["groups"][0]["message"]
            assert await db.scalar(select(func.count(Room.id))) == 0
            scan = (await db.scalars(select(ZaloGroupScan))).one()
            scan.last_scanned_at = datetime.now() - timedelta(minutes=cfg.zalo_group_scrape_interval_minutes + 1)
            await db.commit()
            await prepare_group(page, post_html(2))
            next_cycle = await worker.scrape_groups(db)
            assert next_cycle["ok"] and next_cycle["imported"] == 1 and next_cycle["errors"] == 0
            reload.assert_awaited_once()
        room = (await db.scalars(select(Room))).one()
        posts = list(await db.scalars(select(PostQueue)))
        assert room.source_region == group_name and room.price_vnd == 4_490_000
        assert len(json.loads(room.image_paths_json)) == 1
        assert len(posts) == 1 and posts[0].room_id == room.id
        assert posts[0].status == "approved" and posts[0].posted_at is None


@pytest.mark.parametrize("reload_mode", [
    "missing", "playwright_error", "os_error", "runtime_error", "non_callable", "not_async"
])
async def test_empty_group_handles_unavailable_reload_without_crashing(sessions, page, monkeypatch, reload_mode):
    await prepare_group(page, "")
    target_page = SimpleNamespace(locator=page.locator)
    if reload_mode in {"playwright_error", "os_error", "runtime_error"}:
        error = {
            "playwright_error": PlaywrightError("reload timed out"),
            "os_error": OSError("reload failed"),
            "runtime_error": RuntimeError("reload failed"),
        }[reload_mode]
        target_page.reload = AsyncMock(side_effect=error)
    elif reload_mode == "non_callable":
        target_page.reload = None
    elif reload_mode == "not_async":
        target_page.reload = lambda **kwargs: None
    manager = BrowserManager()
    manager.get_page = AsyncMock(return_value=target_page)
    manager.detect_login_wall = AsyncMock(return_value=False)
    worker = ZaloGroupWorker(manager)
    monkeypatch.setattr(worker, "_open_group", AsyncMock())
    collected = AsyncMock(return_value=[])
    monkeypatch.setattr(worker, "_collect_messages", collected)
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        cfg.source_zalo_groups_json = '[{"name":"KHU SÀI GÒN"}]'
        await db.commit()
        report = await worker.scrape_groups(db)
        assert report["ok"] and report["errors"] == 0
        assert report["groups"][0]["status"] == "ok"
        assert "làm mới" in report["groups"][0]["message"]
        assert collected.await_count == 2
        if reload_mode in {"playwright_error", "os_error", "runtime_error"}:
            assert isinstance(target_page.reload, AsyncMock)
            target_page.reload.assert_awaited_once()


async def test_empty_group_reload_rechecks_login_before_opening_or_importing(sessions, page, monkeypatch):
    await prepare_group(page, "")
    manager = BrowserManager()
    manager.get_page = AsyncMock(return_value=page)
    manager.detect_login_wall = AsyncMock(side_effect=[False, True])
    worker = ZaloGroupWorker(manager)
    opened = AsyncMock()
    collected = AsyncMock(return_value=[])
    reload = AsyncMock()
    monkeypatch.setattr(page, "reload", reload)
    monkeypatch.setattr(worker, "_open_group", opened)
    monkeypatch.setattr(worker, "_collect_messages", collected)
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        cfg.source_zalo_groups_json = '[{"name":"KHU SÀI GÒN"}]'
        await db.commit()
        report = await worker.scrape_groups(db)
        assert not report["ok"] and report["groups"][0]["status"] == "login_required"
        assert (await db.get(PlatformStatus, "zalo")).status == "needs_attention"
        assert await db.scalar(select(func.count(Room.id))) == 0
        assert await db.scalar(select(func.count(ZaloGroupScan.group_key))) == 0
    reload.assert_awaited_once()
    opened.assert_awaited_once()
    collected.assert_awaited_once()


async def test_scraper_respects_groups_interval_pause_login_and_shared_lock(sessions, page, monkeypatch):
    from app.services.llm_provider import LLMService
    from app.workers.zalo_worker import ZaloWorker

    manager = BrowserManager()
    manager.get_page = AsyncMock(return_value=page)
    manager.detect_login_wall = AsyncMock(return_value=False)
    worker = ZaloGroupWorker(manager)
    open_group = AsyncMock()
    monkeypatch.setattr(worker, "_open_group", open_group)
    monkeypatch.setattr(worker, "_collect_messages", AsyncMock(return_value=[]))
    async with sessions() as db:
        result = await worker.scrape_groups(db)
        assert [g["name"] for g in result["groups"] if g["status"] == "ok"] == ["KHU SÀI GÒN", "KHU HÀ NỘI"]
        again = await worker.scrape_groups(db)
        assert [g["status"] for g in again["groups"]].count("not_due") == 2
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        cfg.emergency_paused = True
        await db.commit()
        opened = open_group.await_count
        assert (await worker.scrape_groups(db, force=True))["groups"] == []
        assert open_group.await_count == opened
        cfg.emergency_paused = False
        await db.commit()
        manager.detect_login_wall.return_value = True
        result = await worker.scrape_groups(db, force=True)
        assert result["ok"] is False and result["groups"][1]["status"] == "login_required"
        manager.detect_login_wall.return_value = False
        async with manager.zalo_lock:
            waiting = asyncio.create_task(worker.scrape_groups(db, force=True))
            await asyncio.sleep(0.05)
            assert not waiting.done()
        await asyncio.wait_for(waiting, 5)
        customer_worker = ZaloWorker(manager)
        poll = AsyncMock(return_value=0)
        monkeypatch.setattr(customer_worker, "_poll_zalo_messages_locked", poll)
        async with manager.zalo_lock:
            waiting = asyncio.create_task(customer_worker.poll_zalo_messages(db, AsyncMock(spec=LLMService)))
            await asyncio.sleep(0.05)
            poll.assert_not_awaited()
        await asyncio.wait_for(waiting, 5)
        poll.assert_awaited_once()


async def test_legacy_migration_preserves_140_target_groups_and_rooms(sessions):
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        original = json.dumps([f"https://www.facebook.com/groups/{i}/" for i in range(140)])
        cfg.target_fb_groups_json = original
        db.add(Room(source_post_id="legacy", raw_caption="Existing room"))
        await db.commit()
        engine = db.bind
    async with engine.begin() as conn:
        for column in ["auto_scrape_zalo_groups", "zalo_group_scrape_interval_minutes"]:
            await conn.execute(text(f"ALTER TABLE settings DROP COLUMN {column}"))
        await conn.execute(text("ALTER TABLE rooms DROP COLUMN source_region"))
    await init_db(engine)
    await init_db(engine)
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None and cfg.target_fb_groups_json == original
        assert cfg.auto_scrape_zalo_groups and cfg.zalo_group_scrape_interval_minutes == 15
        room = (await db.scalars(select(Room))).one()
        assert room.source_post_id == "legacy" and room.raw_caption == "Existing room"


async def test_browser_reads_blob_image_without_network_and_rejects_arbitrary_hosts(page):
    await page.route(
        "https://chat.zalo.me/**", lambda route: route.fulfill(body="<html></html>", content_type="text/html")
    )
    await page.goto("https://chat.zalo.me/")
    raw = png()
    import base64

    blob_url = await page.evaluate(
        """data=>URL.createObjectURL(new Blob([Uint8Array.from(atob(data),c=>c.charCodeAt(0))],{type:'image/png'}))""",
        base64.b64encode(raw).decode(),
    )
    worker = ZaloGroupWorker(BrowserManager())
    assert await worker._read_image_bytes(page, blob_url) == raw
    for url in [
        "file:///C:/secret",
        "http://127.0.0.1/",
        "https://example.com/photo.png",
        "https://photo.zdn.vn.evil.test/image",
        "https://zdn.vn@evil.test/image",
    ]:
        with pytest.raises(ValueError, match="Zalo CDN"):
            await worker._read_image_bytes(page, url)


@pytest.mark.parametrize(
    "caption,expected",
    [
        ("🏡 TRỐNG 1 PHÒNG – NHẬN Ở LIỀN\n📍 Ngay Hoàng Hoa Thám\n💰 Giá chỉ 2,990K/tháng.", 2_990_000),
        ("📍 135 Trần Quang Cơ, Tân Phú\n💰 Chỉ 3tr490k/tháng\nFull nội thất", 3_490_000),
        (
            "🎉 Studio Full nội thất ngay Văn Hội, Đức Thắng, Đông Ngạc\n💰 5tr790\n📱 0798366897 zalo cho Lam",
            5_790_000,
        ),
    ],
)
async def test_real_caption_prices_and_completed_pairs_without_posting(
    sessions, page, monkeypatch, caption, expected
):
    await prepare_group(page, post_html(1))
    worker = ZaloGroupWorker(BrowserManager())
    monkeypatch.setattr(worker, "_read_image_bytes", AsyncMock(return_value=png()))
    messages = await worker.read_messages(page)
    messages[1]["text"] = caption
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        result = await worker.import_messages(
            db, cfg, {"name": "KHU HÀ NỘI", "url": "https://zalo.me/g/hn"}, messages, page
        )
        assert result["imported"] == 1
        room = (await db.scalars(select(Room))).one()
        assert room.price_vnd == expected
        assert room.raw_caption == caption


async def test_reply_and_original_in_same_scan_count_one_sold_out(sessions, page, monkeypatch):
    await prepare_group(page, post_html(1))
    worker = ZaloGroupWorker(BrowserManager())
    monkeypatch.setattr(worker, "_read_image_bytes", AsyncMock(return_value=png()))
    group = {"name": "KHU SÀI GÒN", "url": "https://zalo.me/g/sg"}
    messages = await worker.read_messages(page)
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        await worker.import_messages(db, cfg, group, messages, page)
        messages.append({"msg_id": "out", "text": "hết nha", "quoted_msg_id": "photo-1"})
        result = await worker.import_messages(db, cfg, group, messages, page)
        assert result["sold_out"] == 1


async def test_quoted_blob_photo_hash_matches_previous_scan(sessions, page, monkeypatch):
    worker = ZaloGroupWorker(BrowserManager())
    raw = png()
    monkeypatch.setattr(worker, "_read_image_bytes", AsyncMock(return_value=raw))
    await prepare_group(page, post_html(1))
    messages = await worker.read_messages(page)
    messages[0]["image_urls"] = ["blob:https://chat.zalo.me/old-object"]
    group = {"name": "KHU SÀI GÒN", "url": "https://zalo.me/g/sg"}
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        await worker.import_messages(db, cfg, group, messages, page)
        result = await worker.import_messages(
            db,
            cfg,
            group,
            [
                {
                    "msg_id": "reply",
                    "text": "hết nha",
                    "quoted_text": "[Hình ảnh]",
                    "quoted_image_urls": ["blob:https://chat.zalo.me/new-object"],
                }
            ],
            page,
        )
        assert result["sold_out"] == 1
        room = (await db.scalars(select(Room))).one()
        assert room.status == "sold_out"


async def test_live_zalo_album_structure_excludes_video_toolbar_and_keeps_aliases(page):
    await page.set_content("""<main id="messageView"><div class="chat-item"><div class="chat-content">
      <div id="bb_msg_id_100" data-component="bubble-message">
        <div id="message-frame_100" data-component="message-content-view" data-qid="server-a@100_Lan_group">
          <div class="img-msg-v2"><img id="img-100.Lan.group-MESSAGE_LIST_GROUP_PHOTO"
            width="400" height="300" src="blob:https://chat.zalo.me/a"></div>
          <div data-qid="server-b@101_Lan_group"><img id="img-101.Lan.group-MESSAGE_LIST_GROUP_PHOTO"
            width="400" height="300" src="blob:https://chat.zalo.me/b"></div>
          <div class="video-message__non-caption-wrapper"><img width="400" height="300" src="blob:https://chat.zalo.me/video"></div>
          <div class="message-reaction-container"><div class="emoji-list-wrapper hide-elist"><span class="reaction-summary">😡</span></div></div>
        </div>
      </div>
      <div id="bb_msg_id_102" data-component="bubble-message"><div data-component="message-content-view" data-qid="server-c@102_Lan_group">
        <div data-component="message-text-content"><span>📍 135 Trần Quang Cơ, Tân Phú\n💰 Chỉ 3tr490k/tháng\nFull nội thất</span></div>
      </div></div></div></div></main>""")
    messages = await ZaloGroupWorker(BrowserManager()).read_messages(page)
    assert len(messages) == 2
    assert messages[0]["msg_id"] == "100"
    assert {"server-a", "server-b", "100", "101"} <= set(messages[0]["msg_id_aliases"])
    assert messages[0]["image_urls"] == ["blob:https://chat.zalo.me/a", "blob:https://chat.zalo.me/b"]
    assert messages[0]["reactions"] == []
    assert messages[1]["text"].startswith("📍 135 Trần Quang Cơ")


async def test_sold_out_notice_is_persistent_before_first_import(sessions, page, monkeypatch):
    await prepare_group(page, post_html(1))
    worker = ZaloGroupWorker(BrowserManager())
    fetch = AsyncMock(return_value=png())
    monkeypatch.setattr(worker, "_read_image_bytes", fetch)
    messages = await worker.read_messages(page)
    group = {"name": "KHU SÀI GÒN", "url": "https://zalo.me/g/sg"}
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        first = await worker.import_messages(
            db,
            cfg,
            group,
            messages + [{"msg_id": "sold", "text": "hết nha", "quoted_msg_id": "photo-1"}],
            page,
        )
        assert first["imported"] == 0 and first["sold_out"] == 1
        second = await worker.import_messages(db, cfg, group, messages, page)
        assert second["imported"] == 0 and second["duplicates"] == 1
        assert await db.scalar(select(func.count(Room.id))) == 0
        assert await db.scalar(select(func.count(PostQueue.id))) == 0
        fetch.assert_not_awaited()


async def test_hidden_ancestor_reaction_is_not_read(page):
    await prepare_group(
        page,
        message_html(
            "a",
            '<div class="card--text">Cho thuê phòng đẹp 4tr5</div>'
            '<div hidden><div class="reaction-summary">😡</div></div>',
        ),
    )
    messages = await ZaloGroupWorker(BrowserManager()).read_messages(page)
    assert messages[0]["reactions"] == []


async def test_duplicate_refresh_preserves_server_id_alias(sessions, page, monkeypatch):
    await prepare_group(page, post_html(1))
    worker = ZaloGroupWorker(BrowserManager())
    monkeypatch.setattr(worker, "_read_image_bytes", AsyncMock(return_value=png()))
    messages = await worker.read_messages(page)
    messages[0]["msg_id_aliases"] = ["photo-1", "server-photo"]
    group = {"name": "KHU SÀI GÒN", "url": "https://zalo.me/g/sg"}
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        await worker.import_messages(db, cfg, group, messages, page)
        messages[0] = {**messages[0], "msg_id_aliases": ["photo-1"]}
        await worker.import_messages(db, cfg, group, messages, page)
        result = await worker.import_messages(
            db, cfg, group, [{"msg_id": "reply", "text": "hết nha", "quoted_msg_id": "server-photo"}], page
        )
        assert result["sold_out"] == 1
        room = (await db.scalars(select(Room))).one()
        assert room.status == "sold_out"


@pytest.mark.parametrize("media", ["img_attributes", "img_layout", "img_natural", "background_inline", "background_class"])
async def test_go_dau_hd_albums_import_both_posts_and_filter_system_screenshot(sessions, page, monkeypatch, media):
    first = (
        "178 Gò Dầu, Phường Tân Sơn Nhì, Quận Tân Phú, Thành phố Hồ Chí Minh\n"
        "- thang máy cho nuôi thú\n"
        "#3tr7 - sẵn máy lạnh cửa sổ trời thang máy\n"
        "Điện: 3,500/kWh\nNước: 80,000/ng\nXe: 100,000/xe\n"
        "Quản lý: 80,000/ph\nWifi: 50,000/ph"
    )
    second = "38 gò dầu\nđiện 3k8 nước 100 xe 100 dịch vụ 150\nchưa nội thất, có kệ bếp, gác"

    def photo(name):
        url = f"https://photo.zdn.vn/{name}.png"
        if media == "img_attributes":
            return f'<img width="80" height="80" src="{url}">'
        if media == "img_layout":
            return f'<img style="width:80px;height:80px" src="{url}">'
        if media == "img_natural":
            return f'<img class="natural-photo" data-url="{url}" src="{url}">'
        if media == "background_class":
            return f'<span class="image-box__image photo-{name}" style="display:inline-block;width:80px;height:80px"></span>'
        return f'<div class="image-box__image" style="width:80px;height:80px;background-image:url(\'{url}\')"></div>'

    styles = "<style>" + "".join(
        f'.photo-{name}' + '{background-image:url("https://photo.zdn.vn/' + name + '.png")}'
        for name in ["room1", "room2", "room3", "room4", "system"]
    ) + "</style>"
    album = (
        '<div class="chat-item" data-qid="server-album@album-photos_Lan_group" id="album-photos">'
        '<div data-component="message-content-view"><div class="photo-group">'
        + "".join(photo(name) for name in ["system", "room1", "room2", "room3"])
        + '</div></div></div>'
    )
    noise = "".join(
        f'<div class="{kind}"><img width="80" height="80" src="https://photo.zdn.vn/{kind}.png">'
        f'<div style="width:80px;height:80px;background-image:url(https://photo.zdn.vn/{kind}-bg.png)"></div></div>'
        for kind in ["avatar", "zavatar", "sticker", "emoji", "reaction-summary", "video-message", "link-preview"]
    )
    await prepare_group(
        page,
        styles + message_html("caption1", '<div class="card--text" style="white-space:pre-wrap">' + first + '</div>')
        + album
        + message_html("separator", '<div class="card--text">🌻🌻🌻🌻🌻🌻🌻🌻🌻</div>')
        + message_html("caption2", '<div class="card--text" style="white-space:pre-wrap">' + second + '</div>')
        + '<div id="single-photo" data-component="message-content-view">' + photo("room4") + noise + '</div>'
        + message_html("chatter", '<div class="card--text">Điện nước hôm nay tính thế nào chị?</div>'),
    )
    if media == "img_natural":
        # A locally loaded 80x80 thumbnail has no width/height attributes or CSS sizing.
        import base64

        thumb = BytesIO()
        Image.new("RGB", (80, 80), "gray").save(thumb, format="PNG")
        await page.locator(".natural-photo").evaluate_all(
            """async (images, data) => {
                await Promise.all(images.map(img => new Promise(resolve => {
                    img.dataset.original = img.dataset.url;
                    img.onload = resolve;
                    img.src = 'data:image/png;base64,' + data;
                })));
            }""",
            base64.b64encode(thumb.getvalue()).decode(),
        )
    screenshot = Image.new("RGB", (600, 900), "white")
    draw = ImageDraw.Draw(screenshot)
    draw.rectangle((0, 0, 600, 80), fill="#0068ff")
    for y in range(110, 850, 25):
        draw.text((20, y), "nhatrovn Gia cho thue: 3,500,000 - Dien: 3500/kWh", fill="black")
    system_bytes = BytesIO()
    screenshot.save(system_bytes, format="PNG")
    room_bytes = png()
    received = []

    async def get_image(url, *, timeout, max_redirects):
        assert timeout == 20000 and max_redirects == 0
        received.append(url)
        raw = system_bytes.getvalue() if url.endswith("/system.png") else room_bytes
        return SimpleNamespace(status=200, headers={}, body=AsyncMock(return_value=raw), dispose=AsyncMock())

    monkeypatch.setattr(page.context.request, "get", get_image)
    worker = ZaloGroupWorker(BrowserManager())
    messages = await worker.read_messages(page)
    assert [msg["msg_id"] for msg in messages] == [
        "caption1", "album-photos", "separator", "caption2", "single-photo", "chatter",
    ]
    assert messages[1]["image_urls"] == [
        "https://photo.zdn.vn/system.png", "https://photo.zdn.vn/room1.png",
        "https://photo.zdn.vn/room2.png", "https://photo.zdn.vn/room3.png",
    ]
    assert messages[4]["image_urls"] == ["https://photo.zdn.vn/room4.png"]
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        cfg.auto_post_groups = False
        group = {"name": "KHU SÀI GÒN", "url": "https://zalo.me/g/sg"}
        result = await worker.import_messages(db, cfg, group, messages, page)
        assert result["status"] == "ok"
        assert result["imported"] == 2 and result["incomplete"] == 0 and result["errors"] == 0
        assert result["filtered_images"] == 1
        rooms = list(await db.scalars(select(Room).order_by(Room.id)))
        assert [room.raw_caption for room in rooms] == [first, second]
        assert [room.price_vnd for room in rooms] == [3_700_000, 0]
        paths = [json.loads(room.image_paths_json) for room in rooms]
        assert [len(items) for items in paths] == [3, 1]
        for path in [path for items in paths for path in items]:
            with Image.open(path) as image:
                image.verify()
        posts = list(await db.scalars(select(PostQueue).order_by(PostQueue.id)))
        assert len(posts) == 2
        assert [json.loads(post.image_paths_json) for post in posts] == paths
        assert all(post.posted_at is None and post.status != "posted" for post in posts)
        assert cfg.auto_post_groups is False
        again = await worker.import_messages(db, cfg, group, messages, page)
        assert again["duplicates"] == 2 and again["imported"] == 0
        assert len(received) == 5
    assert await page.locator("#richInput").inner_text() == ""


async def test_album_backgrounds_exclude_quotes_hidden_small_and_unsupported_media(page):
    await prepare_group(page, message_html("album", """
        <div class="quote-message"><div style="width:80px;height:80px;background-image:url(https://photo.zdn.vn/quoted.png)"></div></div>
        <div hidden><div style="width:80px;height:80px;background-image:url(https://photo.zdn.vn/hidden.png)"></div></div>
        <div style="visibility:hidden;width:80px;height:80px;background-image:url(https://photo.zdn.vn/invisible.png)"></div>
        <div style="width:63px;height:80px;background-image:url(https://photo.zdn.vn/small.png)"></div>
        <div style="width:80px;height:80px;background-image:url(data:image/png;base64,abcd)"></div>
        <div style="width:80px;height:80px;background-image:url(file:///secret.png)"></div>
        <div style="width:80px;height:80px;background-image:url('blob:https://chat.zalo.me/room')"></div>
        <img width="80" height="80" src="https://photo.zdn.vn/room.png">
        <div style="width:80px;height:80px;background-image:url('https://photo.zdn.vn/room.png')"></div>
    """))
    messages = await ZaloGroupWorker(BrowserManager()).read_messages(page)
    assert len(messages) == 1
    assert set(messages[0]["image_urls"]) == {
        "blob:https://chat.zalo.me/room", "https://photo.zdn.vn/room.png",
    }
    assert len(messages[0]["image_urls"]) == 2


async def test_standalone_hd_album_rows_keep_qid_when_html_id_is_missing(page):
    await prepare_group(page, """
        <div class="chat-item" data-qid="server-album@client-album_Lan_group">
          <div data-component="message-content-view">
            <img width="64" height="64" src="https://photo.zdn.vn/album.png">
          </div>
        </div>
        <div data-component="message-content-view" data-qid="server-single@client-single_Lan_group">
          <div style="width:64px;height:64px;background-image:url(https://photo.zdn.vn/single.png)"></div>
        </div>
    """)
    messages = await ZaloGroupWorker(BrowserManager())._collect_messages(page)
    assert [msg["msg_id"] for msg in messages] == ["client-album", "client-single"]
    assert [msg["image_urls"] for msg in messages] == [
        ["https://photo.zdn.vn/album.png"], ["https://photo.zdn.vn/single.png"],
    ]
    assert "server-album" in messages[0]["msg_id_aliases"]
    assert "server-single" in messages[1]["msg_id_aliases"]


@pytest.mark.parametrize("host", ["photo.zdn.vn", "photo.zadn.vn", "media.zalo.me", "media.zaloapp.com"])
async def test_image_download_accepts_zalo_cdns_without_following_redirects(monkeypatch, host):
    raw = png()
    response = SimpleNamespace(status=200, headers={}, body=AsyncMock(return_value=raw), dispose=AsyncMock())
    get = AsyncMock(return_value=response)
    page = SimpleNamespace(context=SimpleNamespace(request=SimpleNamespace(get=get)))
    url = f"https://{host}/room.png"
    worker = ZaloGroupWorker(BrowserManager())
    assert await worker._read_image_bytes(page, url) == raw
    get.assert_awaited_once_with(url, timeout=20000, max_redirects=0)
    response.status = 302
    with pytest.raises(ValueError, match="HTTP 302"):
        await worker._read_image_bytes(page, url)


@pytest.mark.parametrize("url", [
    "https://zdn.vn.evil.test/a.png", "https://evilzdn.vn/a.png",
    "https://zdn.vn@127.0.0.1/a.png", "https://127.0.0.1/a.png",
    "http://photo.zdn.vn/a.png", "blob:https://evil.test/a",
])
async def test_image_download_rejects_ssrf_before_request(url):
    get = AsyncMock()
    page = SimpleNamespace(context=SimpleNamespace(request=SimpleNamespace(get=get)))
    with pytest.raises(ValueError, match="Zalo CDN"):
        await ZaloGroupWorker(BrowserManager())._read_image_bytes(page, url)
    get.assert_not_awaited()


@pytest.mark.parametrize("image_first", [True, False])
@pytest.mark.parametrize("standalone", [True, False])
async def test_real_sample_preserves_posting_hint_and_routes_without_publishing(
    sessions, page, monkeypatch, image_first, standalone,
):
    from app.services.phongtro_club import load_phongtro_club_groups

    caption = (
        "📍Hoàng Văn Thụ giao Sầm Sơn - Phường 2 - Tân Bình\n\n"
        "#3tr190k  gác, bancol máy lạnh\n\n"
        "* GIỜ GIẤC TỰ DO, Máy giặt chung\n\n"
        "Ngay sân bay thuận tiện di chuyển các quận lân cận\n\n"
        " 📲 0798366897 zalo cho Lam"
    )
    numbered_district = "quận 11" if standalone else "quận 10"
    hint = "ĐĂNG BÀI - RẢI CMT DẠO 👉🏻 Tân Bình - Tân Phú - " + numbered_district
    source = caption if standalone else caption + "\n" + hint
    text_html = message_html("caption", '<div class="card--text" style="white-space:pre-wrap">' + source + '</div>')
    image_html = message_html(
        "album", '<img width="80" height="80" src="https://photo.zdn.vn/one.png">'
        '<img width="80" height="80" src="https://photo.zdn.vn/two.png">',
    )
    await prepare_group(
        page, (image_html + text_html if image_first else text_html + image_html)
        + (message_html("instruction", '<div class="card--text">' + hint + '</div>') if standalone else "")
        + message_html("separator", '<div class="card--text">🌻🌻🌻🌻🌻</div>'),
    )
    catalog = load_phongtro_club_groups()
    by_tier = {
        tier: [item["url"] for item in catalog if item["type"] == tier][:5]
        for tier in ("free", "vip")
    }
    by_tier["regular"] = [f"https://facebook.com/groups/test-posting-{i}/" for i in range(5)]
    meta = {
        url: label
        for urls in by_tier.values()
        for url, label in zip(urls, ["Tân Bình", "Tân Phú", numbered_district, "PHÒNG TRỌ TP.HCM", "Cần Giờ"], strict=True)
    }
    # Start in the reverse of the intended tier/geographic order.
    urls = list(reversed(by_tier["vip"] + by_tier["regular"] + by_tier["free"]))
    expected = by_tier["free"] + by_tier["regular"] + by_tier["vip"]
    worker = ZaloGroupWorker(BrowserManager())
    monkeypatch.setattr(worker, "_read_image_bytes", AsyncMock(return_value=png()))
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        cfg.ctv_name, cfg.ctv_phone = "Khang", "0847952922"
        cfg.auto_replace_contact_name = True
        cfg.target_fb_groups_json = json.dumps(urls)
        cfg.target_fb_group_meta_json = json.dumps(meta)
        group = {"name": "KHU SÀI GÒN", "url": "https://zalo.me/g/sg"}
        result = await worker.import_messages(db, cfg, group, await worker.read_messages(page), page)
        assert (result["imported"], result["incomplete"], result["errors"]) == (1, 0, 0)
        room = (await db.scalars(select(Room))).one()
        assert room.raw_caption == caption + "\n" + hint
        assert room.district == "tan binh" and room.price_vnd == 3_190_000
        assert "ĐĂNG BÀI" not in room.spun_caption and "RẢI CMT" not in room.spun_caption
        assert "0798366897" not in room.spun_caption and "Lam" not in room.spun_caption
        assert "0847952922" in room.spun_caption and "Khang" in room.spun_caption
        assert "Hoàng Văn Thụ giao Sầm Sơn - Phường 2 - Tân Bình" in room.spun_caption
        paths = json.loads(room.image_paths_json)
        assert len(paths) == 2 and all(Path(path).is_file() for path in paths)
        posts = list(await db.scalars(select(PostQueue).order_by(PostQueue.scheduled_at, PostQueue.id)))
        assert [post.target_group_url for post in posts] == expected
        assert all(post.caption_to_post == room.spun_caption for post in posts)
        assert all(post.posted_at is None and post.status == "approved" for post in posts)
        again = await worker.import_messages(db, cfg, group, await worker.read_messages(page), page)
        assert (again["imported"], again["duplicates"]) == (0, 1)
        assert await db.scalar(select(func.count(PostQueue.id))) == 15
    assert await page.locator("#richInput").inner_text() == ""


async def test_posting_hint_districts_do_not_replace_room_address(sessions, page, monkeypatch):
    caption = "📍 18 Nguyễn Thị Thập, Quận 7\nPhòng trọ ban công, máy lạnh giá 4tr5"
    hint = "ĐĂNG BÀI - RẢI CMT DẠO 👉🏻 Tân Bình - Tân Phú - quận 10"
    await prepare_group(
        page,
        message_html("caption", '<div class="card--text" style="white-space:pre-wrap">' + caption + "\n" + hint + '</div>')
        + message_html("photo", '<img width="80" height="80" src="https://photo.zdn.vn/one.png">'),
    )
    worker = ZaloGroupWorker(BrowserManager())
    monkeypatch.setattr(worker, "_read_image_bytes", AsyncMock(return_value=png()))
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        group = {"name": "KHU SÀI GÒN", "url": "https://zalo.me/g/sg"}
        result = await worker.import_messages(db, cfg, group, await worker.read_messages(page), page)
        assert result["imported"] == 1
        room = (await db.scalars(select(Room))).one()
        assert room.district == "quan 7"
        assert room.exact_address == "📍 18 Nguyễn Thị Thập, Quận 7"
        assert room.raw_caption == caption + "\n" + hint
        assert "ĐĂNG BÀI" not in room.spun_caption
