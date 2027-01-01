import base64
import json
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from playwright.async_api import async_playwright
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import AppConfig, settings
from app.db.database import get_db, init_db
from app.db.models import (
    BotSettings,
    Conversation,
    Lead,
    Message,
    PlatformStatus,
    PostQueue,
    Room,
)
from app.main import app
from app.scheduler import BotScheduler, bot_scheduler
from app.services.llm_provider import ConsultationResult, LLMService
from app.services.room_matcher import (
    extract_address_line,
    parse_budget_vnd,
    rank_matching_rooms,
)
from app.workers.browser_manager import BrowserManager, browser_manager
from app.workers.facebook_worker import (
    _find_matching_rooms,
    _upsert_lead_from_consultation,
)
from app.workers.zalo_worker import _EXTRACT_OPEN_CHAT_JS, ZaloWorker, is_rental_inquiry

GROUPS = [f"https://www.facebook.com/groups/test{i}" for i in range(4)]
ADDRESS = "📍 15 đường Bờ Bao Tân Thắng, gần AEON Tân Phú"


@pytest.fixture
async def sessions(tmp_path, monkeypatch):
    root = tmp_path / "images"
    root.mkdir()
    monkeypatch.setattr(AppConfig, "images_dir", property(lambda self: root))
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        await init_db(target_engine=engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            cfg = await session.get(BotSettings, 1)
            assert cfg is not None
            cfg.target_fb_groups_json = json.dumps(GROUPS)
            cfg.min_delay_minutes = cfg.max_delay_minutes = 7
            await session.commit()
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
async def client(sessions, monkeypatch):
    async def test_db():
        async with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, test_db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


@pytest.fixture
async def page():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            yield await browser.new_page(viewport={"width": 1280, "height": 840}, offline=True)
        finally:
            await browser.close()


def png(color="green"):
    data = BytesIO()
    Image.new("RGB", (120, 90), color).save(data, format="PNG")
    return data.getvalue()


@pytest.mark.parametrize(
    "text,price",
    [("#4TR490", 4_490_000), ("4tr5", 4_500_000), ("3.800.000", 3_800_000), ("4500k", 4_500_000)],
)
def test_caption_price(text, price):
    assert parse_budget_vnd(text) == price


@pytest.mark.parametrize("caption,price", [("#2tr790k", 2_790_000), ("3tr290k", 3_290_000)])
async def test_manual_room_parses_compound_thousand_price(client, sessions, caption, price):
    assert parse_budget_vnd(caption) == price
    response = await client.post("/api/rooms/manual", data={"raw_caption": "Phòng đẹp " + caption})
    assert response.status_code == 303
    async with sessions() as db:
        room = (await db.scalars(select(Room))).one()
        assert room.price_vnd == price and room.raw_caption == "Phòng đẹp " + caption


@pytest.mark.parametrize("with_details", [True, False])
async def test_manual_lead_preserves_room_summary_and_optional_viewing_date(client, sessions, with_details):
    summary = "1047/9/2/3 TỈNH LỘ 43, Tam Bình, Thủ Đức"
    data = {"customer_name": "Lan", "customer_phone": "0912345678"}
    if with_details:
        data.update(room_summary=summary, viewing_date="2026-12-30", viewing_time="17:00")
    response = await client.post("/api/leads/manual", data=data)
    assert response.status_code == 303 and response.headers["location"] == "/#leads"
    async with sessions() as db:
        lead = (await db.scalars(select(Lead))).one()
        assert lead.room_summary == (summary if with_details else "")
        assert lead.viewing_date == ("2026-12-30" if with_details else "")
        assert lead.viewing_time == ("17:00" if with_details else "")
        assert lead.nhatrovn_status == "pending_approval"


@pytest.mark.parametrize("text", ["1 trận", "2 trước", "3tr2k", "2tr790khong", "3tr290kwh"])
def test_compound_price_keeps_word_boundaries(text):
    assert parse_budget_vnd(text) == 0


async def test_manual_room_explicit_price_overrides_compound_caption(client, sessions):
    response = await client.post("/api/rooms/manual", data={"raw_caption": "Phòng #2tr790k", "price_vnd": 3_500_000})
    assert response.status_code == 303
    async with sessions() as db:
        assert (await db.scalars(select(Room))).one().price_vnd == 3_500_000


async def test_address_and_ranking_prioritize_street_over_price_and_recency(sessions):
    caption = f"Studio có ban công\n{ADDRESS}\n#4TR490"
    assert extract_address_line(caption) == ADDRESS
    assert extract_address_line("Studio có ban công") == ""
    async with sessions() as db:
        best = Room(source_post_id="best", raw_caption=caption, price_vnd=4_490_000)
        other = Room(source_post_id="other", district="Tân Phú", price_vnd=3_000_000)
        db.add_all([best, other, Room(source_post_id="old", exact_address=ADDRESS, status="rented")])
        await db.commit()
        query = "Gần AEON đường Bo Bao Tan Thang 3tr"
        assert rank_matching_rooms([other, best], query)[0]["id"] == best.id
        matched = await _find_matching_rooms(db, query_text=query)
        assert [r["id"] for r in matched] == [best.id, other.id]
        assert matched[0]["exact_address"] == ADDRESS


async def test_manual_room_images_schedule_preview_and_media(client, sessions):
    before = datetime.now()
    response = await client.post(
        "/api/rooms/manual",
        data={"raw_caption": f"Phòng đẹp #4TR490\n{ADDRESS}", "queue_group_count": 3},
        files=[
            ("images", ("photo.PNG", png(), "image/png")),
            ("images", ("photo.PNG", png("blue"), "image/png")),
        ],
    )
    assert response.status_code == 303 and response.headers["location"] == "/#posts"
    async with sessions() as db:
        room = (await db.scalars(select(Room))).one()
        assert (room.price_vnd, room.exact_address) == (4_490_000, ADDRESS)
        paths = [Path(p) for p in json.loads(room.image_paths_json)]
        assert len(paths) == len(set(paths)) == 2
        assert all(p.parent == settings.images_dir / "rooms" / str(room.id) for p in paths)
        posts = (await db.scalars(select(PostQueue).order_by(PostQueue.scheduled_at))).all()
        assert [p.target_group_url for p in posts] == GROUPS[:3]
        assert posts[0].scheduled_at >= before + timedelta(minutes=7)
        for index, post in enumerate(posts):
            assert post.scheduled_at == posts[0].scheduled_at + timedelta(minutes=index * 7)
            assert post.status == "pending_approval"
            assert post.image_paths_json == room.image_paths_json

    dashboard = await client.get("/")
    assert dashboard.status_code == 200
    assert "/api/posts/1/publish-now" in dashboard.text
    for path, expected in zip(paths, [png(), png("blue")]):
        url = "/media/images/" + path.relative_to(settings.images_dir).as_posix()
        assert dashboard.text.count(f'src="{url}"') == 3
        media = await client.get(url)
        assert media.status_code == 200 and media.headers["content-type"] == "image/png"
        assert media.content == expected
    assert (await client.get("/media/images/rooms/1/missing.jpg")).status_code == 404


async def test_media_denies_traversal_and_private_chat_images(client):
    (settings.images_dir.parent / "private.png").write_bytes(png())
    (settings.images_dir / "incoming").mkdir()
    (settings.images_dir / "incoming" / "chat.png").write_bytes(png())
    for path in ("%2e%2e/private.png", "..%5Cprivate.png", "incoming/chat.png"):
        assert (await client.get(f"/media/images/{path}")).status_code in (400, 404)


async def test_invalid_upload_does_not_leave_partial_room_or_files(client, sessions):
    for name in ("not-an-image.jpg", "bad.svg"):
        resp = await client.post(
            "/api/rooms/manual",
            data={"raw_caption": "Phòng"},
            files=[("images", ("ok.png", png(), "image/png")), ("images", (name, b"invalid", "image/jpeg"))],
        )
        assert resp.status_code == 400
    assert not any(p.is_file() for p in settings.images_dir.rglob("*"))
    async with sessions() as db:
        assert await db.scalar(select(Room)) is None
        assert await db.scalar(select(PostQueue)) is None


@pytest.mark.parametrize("suffix,fmt", [("jpg", "JPEG"), ("jpeg", "JPEG"), ("webp", "WEBP")])
async def test_other_room_image_formats(client, suffix, fmt):
    source = BytesIO()
    Image.new("RGB", (64, 64), "blue").save(source, format=fmt)
    response = await client.post(
        "/api/rooms/manual",
        data={"raw_caption": "Studio"},
        files={"images": (f"room.{suffix}", source.getvalue())},
    )
    assert response.status_code == 303
    saved = list((settings.images_dir / "rooms").rglob(f"*.{suffix}"))
    assert len(saved) == 1 and saved[0].read_bytes() == source.getvalue()


async def test_truncated_jpeg_is_rejected_before_queueing(client):
    source = BytesIO()
    Image.new("RGB", (128, 128), "blue").save(source, format="JPEG")
    response = await client.post(
        "/api/rooms/manual",
        data={"raw_caption": "Studio"},
        files={"images": ("incomplete.jpg", source.getvalue()[:-32], "image/jpeg")},
    )
    assert response.status_code == 400


async def test_manual_fields_override_caption_and_group_list(client, sessions):
    await client.post("/api/settings/toggles", data={"auto_post_groups": "true"})
    resp = await client.post(
        "/api/rooms/manual",
        data={
            "raw_caption": f"#4TR490\n{ADDRESS}",
            "price_vnd": 5_000_000,
            "exact_address": "  Hẻm 20  ",
            "target_group_url": GROUPS[3],
            "queue_group_count": 3,
        },
    )
    assert resp.status_code == 303
    async with sessions() as db:
        room = (await db.scalars(select(Room))).one()
        assert (room.price_vnd, room.exact_address) == (5_000_000, "Hẻm 20")
        post = (await db.scalars(select(PostQueue))).one()
        assert post.target_group_url == GROUPS[3] and post.status == "approved"


async def test_consultation_forwards_images_and_saves_location_on_create_and_update(sessions):
    class Backend:
        async def generate(self, system_prompt, user_prompt, image_paths=None):
            assert image_paths == ["sample.png"]
            return json.dumps({"extracted_exact_location": ADDRESS, "reply_messages": ["Dạ được ạ"]})

    result = await LLMService(Backend()).consult_customer([], [], "0909123456", image_paths=["sample.png"])
    assert result.extracted_exact_location == ADDRESS
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        conv = Conversation(channel="zalo", external_user_id="An")
        db.add(conv)
        await db.flush()
        lead = await _upsert_lead_from_consultation(db, cfg, conv, result)
        await db.commit()
        assert lead.room_summary == lead.preferred_area == ADDRESS
        result.extracted_area = "Tân Phú"
        result.extracted_exact_location = "Hẻm 30 Lê Trọng Tấn"
        await _upsert_lead_from_consultation(db, cfg, conv, result)
        await db.commit()
        saved = (await db.scalars(select(Lead))).one()
        assert saved.room_summary == "Hẻm 30 Lê Trọng Tấn" and saved.preferred_area == "Tân Phú"


async def test_zalo_only_tags_newest_left_images_after_ctv_and_clears_stale_tags(page):
    await page.set_content("""
        <style>img, p {position:absolute;left:440px;width:120px;height:80px;margin:0}</style>
        <header><span class="header-title">An</span> NGƯỜI LẠ</header>
        <img id="old" style="top:170px" data-bot-incoming-img="1">
        <p class="card--me" style="top:255px;height:20px">Dạ được</p>
        <img id="extra" style="top:280px"><img id="first" style="top:390px">
        <img id="last" style="top:500px"><img id="icon" style="top:600px;width:50px">
        <img id="cut" style="top:710px"><img id="side" style="top:610px;left:20px">
    """)
    info = await page.evaluate(_EXTRACT_OPEN_CHAT_JS)
    assert info["is_stranger_chat"] and not info["is_outgoing"] and not info["text"]
    assert info["incoming_image_count"] == 2
    tagged = page.locator('img[data-bot-incoming-img="1"]')
    assert await tagged.evaluate_all("els => els.map(el => el.id)") == ["first", "last"]
    await page.evaluate("document.querySelector('#side').style.left='1080px'")
    after = await page.evaluate(_EXTRACT_OPEN_CHAT_JS)
    assert after["is_outgoing"] and after["incoming_image_count"] == 0
    assert await tagged.count() == 0


async def test_zalo_image_only_privacy_and_repeat_detection(page, sessions):
    def src(color):
        return "data:image/png;base64," + base64.b64encode(png(color)).decode()

    await page.set_content(f"""
        <header><span class="header-title">Mai</span><span id="kind"></span></header>
        <img src="{src("green")}" style="position:absolute;left:470px;top:240px">
        <div id="richInput" contenteditable="true"></div>
    """)
    worker = ZaloWorker(BrowserManager())
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)

        async def handle(kind):
            await page.locator("#kind").evaluate("(el, s) => el.textContent=s", kind)
            return await worker._handle_open_chat(page, db, cfg, llm, {})

        assert await handle("4 thành viên") == 0
        assert await handle("") == 0  # A friend's unrelated picture
        assert not list(settings.images_dir.rglob("*.png"))
        assert await handle("Người lạ") == 1
        args = llm.consult_customer.await_args
        assert args.args[2] == "[Khách gửi ảnh căn phòng / ảnh chụp màn hình bài đăng]"
        path = Path(args.kwargs["image_paths"][0])
        assert path.parent == settings.images_dir / "incoming"
        with Image.open(path) as image:
            assert image.size == (120, 90)
        assert await handle("Người lạ") == 0  # Same image hash from same stranger is deduped
        await page.locator("img").evaluate("(el, s) => el.src=s", src("blue"))
        assert await handle("") == 0  # Friend (no NGƯỜI LẠ badge) is still strictly blocked
        assert await handle("Người lạ") == 1  # Same placeholder, different image from existing stranger customer
        messages = (await db.scalars(select(Message).where(Message.role == "user"))).all()
        assert len(messages) == 2


def test_zalo_location_and_amenity_inquiries():
    for keyword in ("Hẻm", "Vị trí", "AEON", "ĐH", "thang máy", "ban công", "máy giặt", "Phú Nhuận"):
        assert is_rental_inquiry(f"{keyword} ạ?")


async def test_channel_login_and_publish_once_with_real_file_input(client, sessions, page, monkeypatch):
    login = AsyncMock()
    monkeypatch.setattr(browser_manager, "open_login_session", login)
    assert (await client.post("/api/settings", data={"fb_browser_channel": "msedge"})).status_code == 303
    assert (await client.post("/api/platforms/facebook/login")).status_code == 303
    login.assert_awaited_once_with("facebook", url="https://www.facebook.com", channel="msedge")
    assert (await client.post("/api/settings", data={"fb_browser_channel": "other"})).status_code == 422
    await client.post(
        "/api/rooms/manual",
        data={"raw_caption": "Phòng đẹp", "target_group_url": GROUPS[0]},
        files={"images": ("room.png", png(), "image/png")},
    )
    await page.route("**/*", lambda route: route.fulfill(body="<html></html>"))
    await page.goto(GROUPS[0])
    await page.set_content("""
        <div role="button">Bạn viết gì đi</div>
        <div role="dialog">
          <input type="file" multiple accept="image/*">
          <div role="textbox" contenteditable="true"></div>
          <div role="button" aria-label="Đăng" onclick="this.parentElement.hidden=true">Đăng</div>
        </div>
    """)
    get_page = AsyncMock(return_value=page)
    monkeypatch.setattr(browser_manager, "get_page", get_page)
    for _ in range(2):
        response = await client.post("/api/posts/1/publish-now")
        assert response.status_code == 303 and response.headers["location"] == "/#posts"
    get_page.assert_awaited_once_with("facebook", GROUPS[0], channel="msedge")
    assert await page.locator("input").evaluate("el => el.files[0].type") == "image/jpeg"
    assert (await page.locator('[role="textbox"]').text_content()).strip() == "Phòng đẹp"
    async with sessions() as db:
        post = await db.get(PostQueue, 1)
        assert post.status == "posted" and post.posted_at and not post.error_message


async def test_scheduler_respects_flags_and_stops_at_captcha(client, sessions, page, monkeypatch):
    scheduler = BotScheduler()
    monkeypatch.setattr("app.scheduler.AsyncSessionLocal", sessions)
    scheduler.start()
    try:
        job = scheduler.scheduler.get_job("publish_posts")
        assert job is not None and job.max_instances == 1
        assert job.trigger.interval == timedelta(minutes=5)
    finally:
        scheduler.shutdown()
    await page.set_content('<iframe src="about:blank#captcha"></iframe>')
    get_page = AsyncMock(return_value=page)
    monkeypatch.setattr(browser_manager, "get_page", get_page)
    async with sessions() as db:
        db.add(Room(source_post_id="test"))
        db.add(
            PostQueue(
                room_id=1,
                target_group_url=GROUPS[0],
                caption_to_post="Room",
                status="approved",
                scheduled_at=datetime.now(),
            )
        )
        await db.commit()
    await scheduler.job_publish_posts()
    await client.post("/api/settings/toggles", data={"auto_post_groups": "true"})
    await client.post("/api/emergency-pause")
    await scheduler.job_publish_posts()
    await client.post("/api/posts/1/publish-now")
    get_page.assert_not_awaited()
    await client.post("/api/emergency-pause")
    await scheduler.job_publish_posts()
    get_page.assert_awaited_once_with("facebook", GROUPS[0], channel="chrome")
    async with sessions() as db:
        assert (await db.get(PlatformStatus, "facebook")).status == "needs_attention"
        assert (await db.get(PostQueue, 1)).posted_at is None


async def test_checkpoint_after_submit_does_not_auto_retry_uncertain_post(
    client, sessions, page, monkeypatch
):
    await client.post("/api/settings/toggles", data={"auto_post_groups": "true"})
    await client.post("/api/rooms/manual", data={"raw_caption": "Studio"})
    await page.route("**/*", lambda route: route.fulfill(body="<html></html>"))
    await page.goto(GROUPS[0])
    await page.set_content("""
        <div role="button">Write something</div>
        <div role="dialog">
          <div role="textbox" contenteditable="true"></div>
          <div role="button" aria-label="Post" onclick="this.parentElement.hidden=true;
            document.querySelector('input').hidden=false">Post</div>
        </div>
        <input type="password" hidden>
    """)
    monkeypatch.setattr(browser_manager, "get_page", AsyncMock(return_value=page))
    async with sessions() as db:
        post = await db.get(PostQueue, 1)
        post.scheduled_at = datetime.now()
        await db.commit()
        assert await bot_scheduler.fb_worker.publish_due_posts(db) == 0
        assert (await db.get(PlatformStatus, "facebook")).status == "needs_attention"
        assert post.status != "approved" and post.posted_at is None


async def test_publish_prevents_upload_to_different_group_after_navigation(
    client, sessions, page, monkeypatch
):
    await client.post("/api/rooms/manual", data={"raw_caption": "A", "target_group_url": GROUPS[0]})
    await page.route("**/*", lambda route: route.fulfill(body="<div role='button'>Write something</div>"))
    await page.goto(GROUPS[0] + "other")
    page.set_default_timeout(300)
    await page.evaluate("() => { document.body.onclick = () => document.body.dataset.clicked = '1' }")
    monkeypatch.setattr(browser_manager, "get_page", AsyncMock(return_value=page))
    async with sessions() as db:
        ok, reason = await bot_scheduler.fb_worker.publish_post_by_id(db, 1)
        assert not ok and "nhóm đích" in reason
        assert not await page.locator("body").get_attribute("data-clicked")


async def test_zalo_text_and_photo_prefer_matching_available_room(page, sessions):
    image_src = "data:image/png;base64," + base64.b64encode(png()).decode()
    await page.set_content(f"""
        <header><span class="header-title">An</span><span id="badge"></span></header>
        <div style="position:absolute;left:450px;top:230px">Gần AEON không?</div>
        <img src="{image_src}" style="position:absolute;left:450px;top:270px">
        <div id="richInput" contenteditable="true"></div>
    """)
    async with sessions() as db:
        db.add_all(
            [
                Room(source_post_id="1", exact_address=ADDRESS),
                Room(source_post_id="2", exact_address="Quận 1"),
            ]
        )
        await db.commit()
        llm = AsyncMock(spec=LLMService)
        llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
        cfg = await db.get(BotSettings, 1)
        # Friend (no NGƯỜI LẠ badge) must be skipped even on rental inquiry
        assert await ZaloWorker(BrowserManager())._handle_open_chat(page, db, cfg, llm, {}) == 0
        await page.locator("#badge").evaluate("el => el.textContent = 'NGƯỜI LẠ'")
        assert await ZaloWorker(BrowserManager())._handle_open_chat(page, db, cfg, llm, {}) == 1
        call = llm.consult_customer.await_args
        assert call.args[2] == "Gần AEON không?" and call.args[1][0]["exact_address"] == ADDRESS
        assert len(call.kwargs["image_paths"]) == 1


async def test_publish_now_enforces_daily_limit_and_only_opens_group_links(client, sessions, monkeypatch):
    get_page = AsyncMock(side_effect=AssertionError("Unexpected navigation"))
    monkeypatch.setattr(browser_manager, "get_page", get_page)
    await client.post("/api/rooms/manual", data={"raw_caption": "A", "queue_group_count": 2})
    await client.post("/api/posts/1/mark-posted")
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        cfg.max_posts_per_day = 1
        await db.commit()
        ok, reason = await bot_scheduler.fb_worker.publish_post_by_id(db, 2)
        assert not ok and reason
        cfg.max_posts_per_day = 2
        post = await db.get(PostQueue, 2)
        post.target_group_url = "https://example.org/groups/no"
        await db.commit()
        ok, reason = await bot_scheduler.fb_worker.publish_post_by_id(db, 2)
        assert not ok and reason
    get_page.assert_not_awaited()


async def mock_group_composer(page, monkeypatch, *, enabled=True, with_input=True):
    # Intercept the whole group page in an offline context, including any subresources.
    await page.route("**/*", lambda route: route.fulfill(body="<html></html>"))
    await page.goto(GROUPS[0])
    await page.set_content(f"""
        <div role="button" onclick="document.querySelector('[role=dialog]').hidden=false">Bạn viết gì đi...</div>
        <div role="dialog" hidden>
          {'<input type="file" multiple hidden accept="image/*">' if with_input else ""}
          <div role="textbox" contenteditable="true"></div>
          <div role="button" aria-label="Đăng" aria-disabled="{str(not enabled).lower()}"
               onclick="window.submitted=true">Đăng</div>
        </div>
        <script>
          window.submitted = false;
          document.addEventListener('keydown', e => {{ if (e.key === 'Enter') window.submitted = true; }});
        </script>
    """)
    monkeypatch.setattr(browser_manager, "get_page", AsyncMock(return_value=page))
    clicks = []
    locator_class = type(page.locator("body"))
    original = locator_class.click

    async def record_click(locator, *args, **kwargs):
        label = await locator.get_attribute("aria-label", timeout=1000)
        clicks.append(label)
        if label in {"Đăng", "Post"}:
            pytest.fail("Dry-run attempted to click submit")
        return await original(locator, *args, **kwargs)

    monkeypatch.setattr(locator_class, "click", record_click)
    return clicks


async def test_dry_run_prepares_photos_and_caption_without_submission(client, sessions, page, monkeypatch):
    clicks = await mock_group_composer(page, monkeypatch)
    caption = "Phòng đẹp\nGần trường đại học"
    await client.post(
        "/api/rooms/manual",
        data={"raw_caption": caption},
        files=[("images", ("a.png", png(), "image/png")), ("images", ("b.png", png("red"), "image/png"))],
    )
    async with sessions() as db:
        platform = await db.get(PlatformStatus, "facebook")
        platform.status = "needs_attention"
        post = await db.get(PostQueue, 1)
        post.status = "approved"
        post.error_message = "Thông báo trước đó"
        cfg = await db.get(BotSettings, 1)
        cfg.max_posts_per_day = 1
        db.add(
            PostQueue(
                room_id=post.room_id,
                status="posted",
                posted_at=datetime.now(),
                caption_to_post="Đã gửi",
                target_group_url=GROUPS[1],
            )
        )
        await db.commit()
        scheduled = post.scheduled_at
        ok, report = await bot_scheduler.fb_worker.publish_post_by_id(db, 1, dry_run=True)
        assert isinstance(report, dict)
        assert ok and report["dry_run"] and report["clicked_submit"] is False
        assert report["group_verified"] and report["login_wall"] is False
        assert report["composer_trigger"] and report["dialog_open"] and report["composer_textbox"]
        assert report["composer_photo_input"] and report["uploaded_count"] == report["variant_count"] == 2
        assert report["caption_filled"] and report["submit_visible"] and report["submit_enabled"]
        assert report["composer_submit"] and report["submit_ready"]
        assert len(clicks) == 1 and not await page.evaluate("window.submitted")
        assert await page.locator('[role="textbox"]').inner_text() == caption
        assert await page.locator("input").evaluate("el => Array.from(el.files, f=>f.type)") == [
            "image/jpeg",
            "image/jpeg",
        ]
    async with sessions() as db:
        saved = await db.get(PostQueue, 1)
        assert saved.status == "approved" and saved.posted_at is None and saved.scheduled_at == scheduled
        assert saved.error_message == "Thông báo trước đó"
        assert (await db.get(PlatformStatus, "facebook")).status == "needs_attention"
        assert (await db.get(BotSettings, 1)).auto_post_groups is False


@pytest.mark.parametrize("enabled", [True, False])
async def test_dry_run_endpoint_checks_disabled_and_text_only_posts(
    client, sessions, page, monkeypatch, enabled
):
    clicks = await mock_group_composer(page, monkeypatch, enabled=enabled, with_input=False)
    await client.post("/api/rooms/manual", data={"raw_caption": "Chỉ có nội dung"})
    dashboard = await client.get("/")
    assert "/api/posts/1/dry-run" in dashboard.text and "Test thử (không đăng)" in dashboard.text
    response = await client.post("/api/posts/1/dry-run?dry_run=false")
    assert response.status_code == 200
    report = response.json()
    assert report["ok"] is enabled and report["post_id"] == 1 and report["dry_run"] is True
    assert (
        report["submit_visible"] and report["submit_enabled"] is enabled and report["submit_ready"] is enabled
    )
    assert report["composer_photo_input"] is False and report["uploaded_count"] == 0
    assert report["clicked_submit"] is False and not await page.evaluate("window.submitted")
    assert len(clicks) == 1
    async with sessions() as db:
        item = await db.get(PostQueue, 1)
        assert item.status == "pending_approval" and item.posted_at is None and not item.error_message


async def test_dry_run_stops_at_captcha_and_never_mutates_queue(client, sessions, page, monkeypatch):
    clicks = await mock_group_composer(page, monkeypatch)
    await client.post("/api/rooms/manual", data={"raw_caption": "Phòng cho thuê"})
    await page.set_content('<input type="password">')
    result = (await client.post("/api/posts/1/dry-run")).json()
    assert not result["ok"] and result["login_wall"] and not result["clicked_submit"]
    assert not clicks
    async with sessions() as db:
        item = await db.get(PostQueue, 1)
        assert item.status == "pending_approval" and not item.error_message and item.posted_at is None
        assert (await db.get(PlatformStatus, "facebook")).status != "ready"


async def test_dry_run_preflight_fails_closed(client, sessions, monkeypatch):
    get_page = AsyncMock(side_effect=AssertionError("Unexpected navigation"))
    monkeypatch.setattr(browser_manager, "get_page", get_page)
    assert (await client.post("/api/posts/99/dry-run")).status_code == 404
    await client.post(
        "/api/rooms/manual", data={"raw_caption": "A", "target_group_url": "https://example.org"}
    )
    invalid = (await client.post("/api/posts/1/dry-run")).json()
    assert invalid["ok"] is False and not invalid["group_verified"] and not invalid["clicked_submit"]
    await client.post("/api/emergency-pause")
    paused = (await client.post("/api/posts/1/dry-run")).json()
    assert not paused["ok"] and "tạm dừng" in paused["message"] and not paused["clicked_submit"]
    get_page.assert_not_awaited()


async def test_dry_run_blocks_an_approved_auto_scheduled_post(client, monkeypatch):
    get_page = AsyncMock(side_effect=AssertionError("Unexpected navigation"))
    monkeypatch.setattr(browser_manager, "get_page", get_page)
    await client.post("/api/settings/toggles", data={"auto_post_groups": "true"})
    await client.post("/api/rooms/manual", data={"raw_caption": "A"})
    result = (await client.post("/api/posts/1/dry-run")).json()
    assert not result["ok"] and not result["clicked_submit"] and "tự động" in result["message"]
    get_page.assert_not_awaited()


@pytest.mark.parametrize("case", ["draft", "disabled_photo"])
async def test_dry_run_preserves_drafts_and_stops_on_disabled_photo_input(client, page, monkeypatch, case):
    clicks = await mock_group_composer(page, monkeypatch)
    await client.post(
        "/api/rooms/manual", data={"raw_caption": "Bài mới"}, files={"images": ("a.png", png(), "image/png")}
    )
    textbox = page.locator('[role="textbox"]')
    photo = page.locator('input[type="file"]')
    if case == "draft":
        await textbox.evaluate("el => el.textContent = 'Bản nháp của tôi'")
    else:
        await photo.evaluate("el => el.disabled = true")
    result = (await client.post("/api/posts/1/dry-run")).json()
    assert not result["ok"] and not result["clicked_submit"] and result["uploaded_count"] == 0
    assert len(clicks) == 1 and not await page.evaluate("window.submitted")
    assert await textbox.text_content() == ("Bản nháp của tôi" if case == "draft" else "")
    assert await photo.evaluate("el => el.files.length") == 0


async def test_rank_matching_rooms_exposes_image_paths(sessions):
    async with sessions() as db:
        db.add(
            Room(
                source_post_id="img-room-1",
                raw_caption="Phòng Quận 1 gần Lê Thị Riêng",
                district="Quận 1",
                price_vnd=4_200_000,
                image_paths_json=json.dumps(["/tmp/a.jpg", "/tmp/b.jpg"]),
            )
        )
        await db.commit()
        rooms = (await db.scalars(select(Room))).all()
        ranked = rank_matching_rooms(rooms, "phòng quận 1")
        assert ranked[0]["image_count"] == 2
        assert ranked[0]["image_paths"] == ["/tmp/a.jpg", "/tmp/b.jpg"]
