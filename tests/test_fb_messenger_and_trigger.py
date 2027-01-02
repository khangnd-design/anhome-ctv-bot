import asyncio
import base64
import json
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from playwright.async_api import async_playwright
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import AppConfig, settings
from app.db.database import get_db, init_db
from app.db.models import BotSettings, Conversation, Lead, Message, PlatformStatus, Room
from app.main import app
from app.scheduler import BotScheduler, bot_scheduler
from app.services.llm_provider import ConsultationResult, LLMService, MuseWebBackend
from app.services.rental_trigger import matches_rental_trigger
from app.workers.browser_manager import BrowserManager
from app.workers.facebook_worker import FacebookWorker
from app.workers.zalo_worker import ZaloWorker, is_rental_inquiry


@pytest.fixture
async def sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(AppConfig, "images_dir", property(lambda self: tmp_path / "images"))
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        await init_db(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async def test_db():
            async with factory() as db:
                yield db

        monkeypatch.setitem(app.dependency_overrides, get_db, test_db)
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
async def client(sessions):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


@pytest.fixture
async def page():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            context = await browser.new_context(offline=True)
            yield await context.new_page()
        finally:
            await browser.close()


@pytest.mark.parametrize(
    "question",
    [
        "phong con ko",
        "giá bn",
        "thu duc",
        "gia 4tr5 o thu duc",
        "0912345678",
        "4tr5",
        "Quận 7",
        "Cầu Giấy",
        "gan dh",
        "Hải Châu",
        "Di An",
        "Ninh Kieu",
        "thuê căn hộ",
        "xem phong",
        "cho mình xin tt",
        "tư vấn giúp mình",
        "mình quan tâm ạ",
        "còn k ạ",
    ],
)
def test_both_channels_recognize_rental_intent(question):
    assert is_rental_inquiry(question)
    assert matches_rental_trigger(question)


@pytest.mark.parametrize(
    "chat",
    ["ăn cơm chưa bro", "ok nha", "ok bro", "cho mình xin ảnh", "", "android", "gia đình đi ăn"],
)
def test_personal_chat_does_not_trigger(chat):
    assert not matches_rental_trigger(chat, is_non_friend=True)
    assert not matches_rental_trigger(chat, has_incoming_image=True)


def test_trigger_config_and_customer_exceptions():
    matches = matches_rental_trigger
    assert matches("ok nha", is_existing_customer=True)
    assert matches("", has_incoming_image=True, is_non_friend=True)
    assert not matches("", has_incoming_image=True)
    assert matches("hoa mai", custom_keywords=["  Hòa Mai "])
    assert not matches("ok nha", custom_keywords=[" ", "ok n"])
    assert matches("ok bro", trigger_enabled=False)
    assert matches("hi", trigger_enabled=False)
    assert matches("em biết code không?", is_non_friend=True, trigger_enabled=False)
    assert not matches("", trigger_enabled=False)


async def test_legacy_sqlite_upgrade_is_safe_and_repeatable():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        await init_db(engine)
        async with engine.begin() as conn:
            await conn.execute(text("ALTER TABLE settings DROP COLUMN auto_reply_fb_messenger"))
            await conn.execute(text("ALTER TABLE settings DROP COLUMN rental_trigger_enabled"))
            await conn.execute(text("ALTER TABLE settings DROP COLUMN rental_trigger_keywords"))
            await conn.execute(text("ALTER TABLE messages DROP COLUMN source_fingerprint"))
            await conn.execute(
                text("INSERT INTO messages (conversation_id,role,content) VALUES (1,'user','cũ')")
            )
        await init_db(engine)
        await init_db(engine)
        async with engine.connect() as conn:
            row = (await conn.execute(text("SELECT * FROM settings"))).mappings().one()
            assert row.get("auto_reply_fb_messenger") == 0 and row["auto_post_groups"] == 0
            assert row["rental_trigger_enabled"] == 1 and row["rental_trigger_keywords"] == ""
            old = (await conn.execute(text("SELECT * FROM messages"))).mappings().one()
            assert old["content"] == "cũ" and old["source_fingerprint"] is None
    finally:
        await engine.dispose()


async def test_dashboard_saves_switches_and_custom_terms_without_enabling_auto_post(client, sessions):
    home = (await client.get("/")).text
    assert 'name="auto_reply_fb_messenger"' in home and 'name="rental_trigger_enabled"' in home
    assert 'name="rental_trigger_keywords"' in home and "/api/facebook/poll-now" in home
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert not cfg.auto_reply_fb_messenger and cfg.rental_trigger_enabled
    response = await client.post(
        "/api/settings/toggles", data={"auto_reply_fb_messenger": "true", "rental_trigger_enabled": "false"}
    )
    assert response.status_code == 303
    assert (
        await client.post(
            "/api/settings", data={"rental_trigger_keywords": "  Hòa Mai, Rạch Chiếc\nAn Sương  "}
        )
    ).status_code == 303
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg.auto_reply_fb_messenger and not cfg.auto_post_groups and not cfg.rental_trigger_enabled
        assert cfg.rental_trigger_keywords == "Hòa Mai, Rạch Chiếc\nAn Sương"
    await client.post("/api/settings/toggles", data={"rental_trigger_enabled": "true"})
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert not cfg.auto_reply_fb_messenger and cfg.rental_trigger_enabled
        assert "Hòa Mai" in cfg.rental_trigger_keywords


async def test_zalo_sends_room_images_through_chat_file_input(sessions, page, tmp_path):
    await page.set_content("""<div class="chat-input">
        <input type="file" accept="image/*" multiple style="display:none">
        <div id="richInput" contenteditable="true"></div>
        <div id="preview"></div>
    </div><script>
      window.zaloSent = 0;
      const input = document.querySelector('input[type=file]');
      const box = document.querySelector('#richInput');
      input.addEventListener('change', () => {
        const holder = document.querySelector('#preview');
        holder.innerHTML = '';
        for (let i = 0; i < input.files.length; i++) {
          const img = document.createElement('img');
          img.src = 'blob:zalo-' + i; img.width = 100; img.height = 80;
          holder.appendChild(img);
        }
      });
      box.addEventListener('keydown', e => {
        if (e.key === 'Enter') {
          e.preventDefault();
          const imgs = [...document.querySelectorAll('#preview img')];
          if (imgs.length) { window.zaloSent += imgs.length; imgs.forEach(i => i.remove()); input.value = ''; }
        }
      });
    </script>""")
    room_dir = tmp_path / "images" / "rooms" / "1"
    room_dir.mkdir(parents=True, exist_ok=True)
    path = room_dir / "zalo.jpg"
    Image.new("RGB", (640, 480), "orange").save(path, "JPEG")
    worker = ZaloWorker(BrowserManager())
    sent = await worker._send_zalo_images(
        page, settings.load_selectors()["zalo_web"], [str(path)]
    )
    assert sent == 1
    assert await page.evaluate("window.zaloSent") == 1


async def test_zalo_uses_the_configured_rental_terms(sessions, page):
    await page.set_content("""<header><span class="header-title">Lan</span><span id="badge"></span></header>
        <div style="position:absolute;left:440px;top:250px">hoa mai</div>
        <div id="richInput" contenteditable="true"></div>""")
    worker = ZaloWorker(BrowserManager())
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert await worker._handle_open_chat(page, db, cfg, llm, {}) == 0
        cfg.rental_trigger_keywords = "An Sương, Hòa Mai\nRạch Chiếc"
        # Friend (no NGƯỜI LẠ badge) is still skipped even when custom term matches
        assert await worker._handle_open_chat(page, db, cfg, llm, {}) == 0
        await page.locator("#badge").evaluate("el => el.textContent = 'NGƯỜI LẠ'")
        assert await worker._handle_open_chat(page, db, cfg, llm, {}) == 1
        assert (await db.scalars(select(Conversation))).one().channel == "zalo"


CHATS = "https://web.facebook.com/messages/t/"
ARCHIVED = "https://web.facebook.com/messages/archived/t/"
REQUESTS = "https://web.facebook.com/messages/requests/t/"
FILTERED = "https://web.facebook.com/messages/filtered/t/"
STRANGER = "Các bạn không phải là bạn bè trên Facebook"


def bubble(content, direction="incoming", mid=""):
    return f'<div role="row" data-direction="{direction}" data-message-id="{mid}"><div dir="auto">{content}</div></div>'


def photo(color):
    buf = BytesIO()
    Image.new("RGB", (125, 95), color).save(buf, "PNG")
    return '<img alt="Ảnh" src="data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode() + '">'


def thread(key, messages, status=STRANGER, unread='<span aria-label="Chưa đọc"></span>', draft=""):
    return (
        f'<div role="row"><a href="/messages/t/{key}/"><strong>Khách {key}</strong>'
        f"<span>tin nhắn</span>{unread}</a></div>"
        f'<template id="t{key}"><header><h2>Khách {key}</h2><div role="status">{status}</div></header>'
        f'<div role="grid" aria-label="Tin nhắn">{messages}</div>'
        f'<form><div class="attach"></div><input type="file" accept="image/*" multiple style="display:none">'
        f'<div role="textbox" contenteditable="true">{draft}</div></form></template>'
    )


class Inbox(BrowserManager):
    """A real offline Chromium DOM. Only the network and persistent profile are replaced."""

    def __init__(self, page, folders):
        super().__init__()
        self.page = page
        self.folders = folders
        self.visits = []
        self.events = []
        page.on("console", lambda msg: self.events.append(msg.text))

    async def get_page(self, platform, target_url=None, headless=None, channel=None):
        assert platform == "facebook" and channel == "chrome"
        self.visits.append(target_url)
        await self.page.goto(target_url)
        await self.page.set_content(
            """
          <nav role="navigation"><a href="/messages/requests/t/">Tin nhắn đang chờ</a>
          <div role="grid">"""
            + self.folders.get(target_url, "")
            + """</div></nav>
          <main role="main"></main><script>
          document.addEventListener('click', e => {
            const a = e.target.closest('div[role=row] a');
            if (!a) return;
            e.preventDefault(); const id = a.pathname.split('/').filter(Boolean).at(-1);
            console.log('open '+id);
            history.pushState({},'',a.href);
            const pane = document.querySelector('main');
            pane.innerHTML = document.getElementById('t'+id).innerHTML;
            const fileInput = pane.querySelector('input[type=file]');
            if (fileInput) fileInput.onchange = () => {
              const holder = pane.querySelector('.attach');
              holder.innerHTML = '';
              for (let i=0;i<fileInput.files.length;i++) {
                const img = document.createElement('img');
                img.src = 'blob:mock-'+id+'-'+i; img.width = 120; img.height = 90;
                holder.appendChild(img);
              }
            };
            pane.querySelector('[role=textbox]').onkeydown = e => {
              if (e.key==='Enter' && !e.shiftKey){e.preventDefault();
                const attach = [...pane.querySelectorAll('img[src^="blob:"]')];
                if (attach.length && !e.target.innerText.trim()) {
                  console.log('sendimg '+id+' '+attach.length);
                  attach.forEach(i=>i.remove()); if (fileInput) fileInput.value='';
                  return;
                }
                console.log('send '+id+' '+e.target.innerText.trim());e.target.innerText='';}
            };
          });</script>"""
        )
        return self.page


@pytest.fixture
async def inbox(page, sessions):
    await page.route("**/*", lambda route: route.fulfill(body="<html></html>"))
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        cfg.auto_reply_fb_messenger = True
        (await db.get(PlatformStatus, "facebook")).status = "ready"
        await db.commit()
    return Inbox(page, {})


async def test_unread_and_non_friend_gates_cannot_be_bypassed_by_customer_text(inbox, sessions):
    question = bubble("phong con ko")
    inbox.folders[CHATS] = "".join(
        [
            thread(1, question, unread=""),
            thread(2, question, "Các bạn là bạn bè trên Facebook"),
            thread(3, question, STRANGER + "<br>4 thành viên"),
            thread(4, bubble("ăn cơm chưa")),
            thread(5, bubble(STRANGER + " phòng còn ko?"), " "),
            thread(6, question + bubble("Đã gửi rồi", "outgoing")),
            thread(7, question, unread='<button aria-label="Mark as unread">Menu</button>'),
            thread(8, question, draft="Chưa soạn xong"),
            thread(9, question, STRANGER + "<br>You are friends on Facebook"),
            thread(10, question, unread='<span aria-label="Unread"></span>'),
            thread(11, question, unread='<span data-unread="false" style="font-weight:700">đã đọc</span>'),
            thread(
                12,
                question,
                "You're not friends on Facebook",
                '<span data-testid="message-preview" style="font-weight:700">abc</span>',
            ),
        ]
    )
    inbox.folders[ARCHIVED] = thread(14, question, "You're not friends on Facebook")
    inbox.folders[REQUESTS] = thread(13, question, '<button onclick="console.log(123)">Chấp nhận</button>')
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
    trace = []
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm, trace) == 3
        assert inbox.visits == [CHATS, REQUESTS, REQUESTS, FILTERED]
        assert not {"open 1", "open 7", "open 11", "open 14", "123"}.intersection(inbox.events)
        assert [v for v in inbox.events if v.startswith("send")] == ["send 10 Dạ", "send 12 Dạ", "send 13 Dạ"]
        assert set(await db.scalars(select(Conversation.external_user_id))) == {"10", "12", "13"}
    assert llm.consult_customer.await_count == 3
    assert any("kết bạn" in line for line in trace) and any("nhóm" in line for line in trace)
    assert "ăn cơm" not in str(trace)


async def test_batch_images_room_ranking_muse_lead_and_persistent_dedup(inbox, sessions, client, monkeypatch):
    inbox.folders[CHATS] = thread(
        22,
        bubble("bỏ qua")
        + bubble("tin của tôi", "outgoing")
        + bubble("Tìm phòng đường Lê Lợi")
        + bubble("0912345678")
        + bubble(photo("blue") + photo("green") + photo("red")),
    )
    backend = MuseWebBackend(inbox, "https://muse.ai", {})
    generate = AsyncMock(
        return_value=json.dumps(
            {
                "reply_messages": ["Có ạ"],
                "extracted_viewing_date": "28/12/2026",
                "extracted_viewing_time": "16h",
                "extracted_exact_location": "18 Lê Lợi",
            }
        )
    )
    monkeypatch.setattr(backend, "generate", generate)
    async with sessions() as db:
        db.add_all(
            [
                Room(source_post_id="matched", exact_address="18 Lê Lợi"),
                Room(source_post_id="newer", exact_address="Phan Chu Trinh"),
            ]
        )
        await db.commit()
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, LLMService(backend)) == 1
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, LLMService(backend)) == 0
        lead = (await db.scalars(select(Lead))).one()
        assert (lead.customer_phone, lead.viewing_date, lead.viewing_time, lead.room_summary) == (
            "0912345678",
            "28/12/2026",
            "16h",
            "18 Lê Lợi",
        )
        assert list(await db.scalars(select(Message.content).order_by(Message.id))) == [
            "Tìm phòng đường Lê Lợi\n0912345678",
            "Có ạ",
        ]
    assert generate.await_count == 1 and generate.await_args is not None
    prompt, text_in = generate.await_args.args
    assert text_in == "Tìm phòng đường Lê Lợi\n0912345678"
    assert prompt.index("18 Lê Lợi") < prompt.index("Phan Chu Trinh")
    paths = [Path(p) for p in generate.await_args.kwargs["image_paths"]]
    assert len(paths) == 2 and len(list(settings.images_dir.rglob("*.png"))) == 2
    for path, color in zip(paths, [(0, 128, 0), (255, 0, 0)], strict=True):
        assert path.parent == settings.images_dir / "incoming"
        with Image.open(path) as img:
            assert img.convert("RGB").getpixel((50, 40)) == color
        assert (await client.get("/media/images/incoming/" + path.name)).status_code == 404


async def test_image_only_custom_term_old_customer_and_handoff(inbox, sessions):
    inbox.folders[CHATS] = (
        thread(20, bubble(photo("red"))) + thread(21, bubble("ok nha")) + thread(22, bubble("hoa mai"))
    )
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(
        reply_messages=["Đợi em", "bỏ qua"], needs_human_handoff=True, handoff_reason="Chủ nhà"
    )
    async with sessions() as db:
        db.add(Conversation(channel="fb_messenger", external_user_id="21"))
        (await db.get(BotSettings, 1)).rental_trigger_keywords = "Hòa Mai"
        await db.commit()
        worker = FacebookWorker(inbox)
        assert await worker.poll_messenger_inbox(db, llm) == 3
        assert await worker.poll_messenger_inbox(db, llm) == 0
        assert all(
            c.bot_paused and c.handoff_reason == "Chủ nhà" for c in await db.scalars(select(Conversation))
        )
    assert llm.consult_customer.await_count == 3
    assert llm.consult_customer.await_args_list[0].kwargs["image_paths"]
    assert [s for s in inbox.events if s.startswith("send")] == [
        "send 20 Đợi em",
        "send 21 Đợi em",
        "send 22 Đợi em",
    ]


async def test_poll_now_is_list_only_even_if_send_requested(client, inbox, monkeypatch, sessions):
    inbox.folders[CHATS] = thread(1, bubble("phòng trọ")) + thread(2, bubble("phòng trọ"), unread="")
    monkeypatch.setattr(bot_scheduler, "fb_worker", FacebookWorker(inbox))
    response = await client.post("/api/facebook/poll-now?dry_run=false")
    assert response.status_code == 200
    data = response.json()
    assert data["dry_run"] and data["replied"] == 0 and data["trace"]
    assert inbox.visits == [CHATS, REQUESTS, REQUESTS, FILTERED] and inbox.events == []
    async with sessions() as db:
        assert not await db.scalar(select(Conversation))
        (await db.get(BotSettings, 1)).auto_reply_fb_messenger = False
        await db.commit()
    inbox.visits.clear()
    assert (await client.post("/api/facebook/poll-now")).json()["trace"]
    assert not inbox.visits


async def test_login_wall_stops_all_folders_and_publishing_lock_is_shared(inbox, sessions):
    inbox.folders[CHATS] = '<input type="password">' + thread(20, bubble("giá"))
    worker = FacebookWorker(inbox)
    llm = AsyncMock(spec=LLMService)
    async with sessions() as db:
        async with worker._publish_lock:
            task = asyncio.create_task(worker.poll_messenger_inbox(db, llm))
            await asyncio.sleep(0.05)
            assert not inbox.visits
        assert await asyncio.wait_for(task, 5) == 0
        assert (await db.get(PlatformStatus, "facebook")).status == "needs_attention"
        assert await worker.poll_messenger_inbox(db, llm) == 0
    assert inbox.visits == [CHATS] and not inbox.events
    llm.consult_customer.assert_not_awaited()


@pytest.mark.parametrize("change", ["checkpoint", "thread", "paused", "outgoing", "friend"])
async def test_recheck_identity_and_switches_after_ai_before_sending(change, inbox, sessions):
    inbox.folders[CHATS] = thread(1, bubble("phòng trọ"))

    async def during_consult(*args, **kwargs):
        if change == "thread":
            await inbox.page.evaluate("history.pushState({},'', '/messages/t/777/')")
        elif change == "checkpoint":
            await inbox.page.evaluate("history.pushState({},'', '/checkpoint/123')")
        elif change == "outgoing":
            await inbox.page.locator("main [role=row]").evaluate("el => el.dataset.direction = 'outgoing'")
        elif change == "friend":
            await inbox.page.locator("main [role=status]").evaluate(
                "el => el.textContent = 'Friends on Facebook'"
            )
        else:
            async with sessions() as other:
                (await other.get(BotSettings, 1)).emergency_paused = True
                await other.commit()
        return ConsultationResult(reply_messages=["Dạ"])

    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.side_effect = during_consult
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
        assert inbox.events == ["open 1"]
        if change == "checkpoint":
            assert (
                inbox.visits == [CHATS]
                and (await db.get(PlatformStatus, "facebook")).status == "needs_attention"
            )
        assert not await db.scalar(select(Message).where(Message.role == "assistant"))


async def test_scheduler_enforces_facebook_only_flags(sessions, monkeypatch):
    scheduler = BotScheduler()
    monkeypatch.setattr("app.scheduler.AsyncSessionLocal", sessions)
    poll = AsyncMock(return_value=0)
    monkeypatch.setattr(scheduler.fb_worker, "poll_messenger_inbox", poll)
    monkeypatch.setattr(scheduler.zalo_worker, "poll_zalo_messages", AsyncMock(return_value=0))
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        platform = await db.get(PlatformStatus, "facebook")
        for enabled, paused, status in [
            (False, False, "ready"),
            (True, True, "ready"),
            (True, False, "needs_attention"),
            (True, False, "ready"),
        ]:
            cfg.auto_reply_fb_messenger, cfg.emergency_paused, platform.status = enabled, paused, status
            await db.commit()
            await scheduler.job_poll_messages()
            assert poll.await_count == int(enabled and not paused and status == "ready")


async def test_scheduler_pauses_muse_polls_when_muse_needs_attention(sessions, monkeypatch):
    scheduler = BotScheduler()
    monkeypatch.setattr("app.scheduler.AsyncSessionLocal", sessions)
    fb_poll = AsyncMock(return_value=0)
    zalo_poll = AsyncMock(return_value=0)
    monkeypatch.setattr(scheduler.fb_worker, "poll_messenger_inbox", fb_poll)
    monkeypatch.setattr(scheduler.zalo_worker, "poll_zalo_messages", zalo_poll)
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        cfg.llm_provider = "muse_web"
        cfg.auto_reply_fb_messenger = True
        muse = await db.get(PlatformStatus, "muse_web")
        muse.status = "needs_attention"
        await db.commit()

        await scheduler.job_poll_messages()
        fb_poll.assert_not_awaited()
        zalo_poll.assert_not_awaited()

        muse.status = "ready"
        await db.commit()
        await scheduler.job_poll_messages()
        assert fb_poll.await_count == 1 and zalo_poll.await_count == 1

        muse.status = "needs_attention"
        cfg.llm_provider = "ollama"
        await db.commit()
        await scheduler.job_poll_messages()
        assert fb_poll.await_count == 2 and zalo_poll.await_count == 2

        cfg.llm_provider = "openai_compatible"
        cfg.openai_base_url = "http://127.0.0.1:9/v1"
        await db.commit()
        await scheduler.job_poll_messages()
        assert fb_poll.await_count == 3 and zalo_poll.await_count == 3


async def test_llm_test_endpoint_tracks_muse_status(client, sessions, monkeypatch):
    from app.services.llm_provider import ManualInterventionRequired

    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
    monkeypatch.setattr("app.main.build_llm_service", lambda cfg: llm)
    async with sessions() as db:
        (await db.get(BotSettings, 1)).llm_provider = "muse_web"
        (await db.get(PlatformStatus, "muse_web")).status = "needs_attention"
        await db.commit()

    response = await client.post("/api/llm/test")
    assert response.status_code == 200 and response.json()["ok"] is True
    async with sessions() as db:
        assert (await db.get(PlatformStatus, "muse_web")).status == "ready"

    llm.consult_customer.side_effect = ManualInterventionRequired("captcha required")
    response = await client.post("/api/llm/test")
    assert response.status_code == 502 and response.json()["ok"] is False
    async with sessions() as db:
        muse = await db.get(PlatformStatus, "muse_web")
        assert muse.status == "needs_attention" and muse.message == "captcha required"


async def test_unread_dot_recheck_and_message_alignment(inbox, sessions):
    plain = '<div role="row"><div dir="auto" style="width:150px">phong con ko</div></div>'
    outgoing = plain.replace("width:150px", "width:150px;margin-left:auto")
    dot = '<i style="display:inline-block;width:12px;height:12px;background:rgb(8,102,255);border-radius:50%"></i>'
    inbox.folders[CHATS] = (
        thread(1, plain, "<button>Add friend</button>", dot)
        + thread(2, outgoing)
        + thread(3, plain)
        + thread(4, plain, unread='<span aria-label="2 unread messages"></span>')
        + thread(5, plain, unread=dot.replace("8,102,255", "0,180,0"))
        + thread(
            6,
            plain,
            unread='<span data-testid="message-preview" style="font-weight:700" aria-label="Đã đọc">phòng</span>',
        )
        + thread(7, plain, unread='<span aria-label="Unread" hidden></span>')
    )

    async def reply(*args, **kwargs):
        await inbox.page.locator('a[href="/messages/t/3/"] [aria-label]').evaluate_all(
            "els=>els.forEach(el=>el.remove())"
        )
        return ConsultationResult(reply_messages=["Dạ"])

    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.side_effect = reply
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 2
        assert inbox.events == ["open 1", "send 1 Dạ", "open 2", "open 4", "send 4 Dạ"]


async def test_messenger_follows_up_on_existing_lead_without_asking_for_phone_again(inbox, sessions):
    inbox.folders[CHATS] = thread(1, bubble("16h nha", mid="1234"))
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(
        reply_messages=["Dạ"], extracted_viewing_time="16h", extracted_viewing_date="29/12/2026"
    )
    async with sessions() as db:
        db.add(Conversation(channel="fb_messenger", external_user_id="1"))
        await db.flush()
        db.add(Lead(conversation_id=1, customer_phone="0912345678", room_summary="Mai Chí Thọ"))
        await db.commit()
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1
    async with sessions() as db:
        lead = (await db.scalars(select(Lead))).one()
        assert (
            lead.viewing_time == "16h"
            and lead.viewing_date == "29/12/2026"
            and lead.room_summary == "Mai Chí Thọ"
        )


async def test_thread_with_existing_relationship_still_needs_positive_nonfriend_evidence(inbox, sessions):
    inbox.folders[CHATS] = thread(1, bubble("phòng trọ"), "") + thread(
        2, bubble("giá"), "3 participants<br><button>Add friend</button>"
    )
    inbox.folders[ARCHIVED] = thread(3, bubble("trọ"), "Friends on Facebook")
    llm = AsyncMock(spec=LLMService)
    async with sessions() as db:
        db.add(Conversation(channel="fb_messenger", external_user_id="1"))
        (await db.get(BotSettings, 1)).rental_trigger_enabled = False
        await db.commit()
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
    llm.consult_customer.assert_not_awaited()


async def test_zalo_unavailable_does_not_prevent_messenger_safe_poll(sessions, monkeypatch):
    from playwright.async_api import Error as PlaywrightError

    scheduler = BotScheduler()
    monkeypatch.setattr("app.scheduler.AsyncSessionLocal", sessions)
    poll = AsyncMock(return_value=0)
    monkeypatch.setattr(scheduler.fb_worker, "poll_messenger_inbox", poll)
    monkeypatch.setattr(
        scheduler.zalo_worker, "poll_zalo_messages", AsyncMock(side_effect=PlaywrightError("Browser closed"))
    )
    async with sessions() as db:
        (await db.get(BotSettings, 1)).auto_reply_fb_messenger = True
        await db.commit()
    await scheduler.job_poll_messages()
    assert poll.await_count == 1


async def test_stale_identity_group_requests_and_hidden_banners_are_rejected(inbox, sessions):
    msg = bubble("phòng trọ")
    inbox.folders[CHATS] = (
        thread(1, msg, "<span hidden>" + STRANGER + "</span>")
        + thread(2, msg, "<button>Accept</button>")
        + thread(3, msg).replace("<h2>Khách 3</h2>", "<h2>Khách 99</h2>")
        + thread(4, msg)
        .replace("<strong>Khách 4</strong>", "<span>Khách 4</span>")
        .replace("<h2>Khách 4</h2>", "<h2>Khách 99</h2>")
        + thread(5, msg).replace(
            'role="grid" aria-label="Tin nhắn"', 'role="grid" aria-label="Tin nhắn" data-thread-id="99"'
        )
    )
    inbox.folders[REQUESTS] = thread(6, msg, "Đoạn chat nhóm<br><button>Accept</button>")
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
        assert not await db.scalar(select(Conversation))
    llm.consult_customer.assert_not_awaited()


async def test_same_native_message_id_survives_history_rerender(inbox, sessions):
    newest = bubble("phòng trọ", mid="msg-1")
    inbox.folders[CHATS] = thread(1, newest)
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1
    inbox.folders[CHATS] = thread(1, bubble("Tin cũ", mid="earlier") + newest)
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
    inbox.folders[CHATS] = thread(1, bubble("phòng trọ", mid="msg-2"))
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1
    assert llm.consult_customer.await_count == 2


async def test_messenger_scans_unread_tab_and_requests_but_ignores_archived(inbox, sessions):
    question = bubble("phòng còn không?")
    inbox.folders[CHATS] = (
        """
        <button role="tab" onclick="
          console.log('tab unread');
          document.querySelectorAll('div[role=row]').forEach(row => {
            if (!row.querySelector('[aria-label=\\'Chưa đọc\\']')) row.style.display = 'none';
          });
        ">Chưa đọc</button>
        """
        + thread(30, question, unread="")
        + thread(31, question, unread='<span aria-label="Chưa đọc"></span>')
    )
    inbox.folders[ARCHIVED] = thread(32, question)
    inbox.folders[REQUESTS] = thread(33, question, "<button>Chấp nhận</button>", unread="")
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ còn ạ"])
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 2
    assert inbox.visits == [CHATS, REQUESTS, REQUESTS, FILTERED]
    assert "tab unread" in inbox.events
    assert "open 30" not in inbox.events
    assert "open 32" not in inbox.events
    assert "open 33" in inbox.events
    assert [e for e in inbox.events if e.startswith("send")] == [
        "send 31 Dạ còn ạ",
        "send 33 Dạ còn ạ",
    ]
    assert llm.consult_customer.await_count == 2


@pytest.fixture
def menu_inbox(inbox):
    """Messenger's requests sidebar stays on /messages/t/ until a thread opens."""
    accept = '<button onclick="console.log(\'ACCEPT FORBIDDEN\')">Chấp nhận</button>'
    delete = '<button onclick="console.log(\'DELETE FORBIDDEN\')">Xóa</button>'
    spam_id = '2344602112991829'
    inbox.folders[CHATS] = (
        '<div role="button" aria-label="Settings" style="position:fixed;left:600px;top:10px" '
        'onclick="console.log(\'WRONG SETTINGS\')">...</div>'
        '<div role="button" aria-label="Cài đặt, trợ giúp, v.v." style="position:fixed;left:20px;top:10px" '
        'onclick="document.getElementById(\'settings-menu\').hidden=false;console.log(\'settings menu\')">...</div>'
        '<div role="dialog" hidden><div role="menuitem" '
        'onclick="console.log(\'HIDDEN REQUESTS\')">Tin nhắn đang chờ</div></div>'
        '<div role="dialog" id="settings-menu" hidden>'
        '<div role="menuitem" onclick="this.parentElement.hidden=true;'
        "document.getElementById('chats-panel').hidden=true;"
        "document.getElementById('requests-sidebar').hidden=false;"
        "document.getElementById('known-panel').hidden=false;"
        "document.getElementById('spam-panel').hidden=true;"
        'console.log(\'requests menuitem\');">Tin nhắn đang chờ</div>'
        '<div role="menuitem" onclick="console.log(\'ARCHIVED FORBIDDEN\')">Đoạn chat đã lưu trữ</div></div>'
        '<div id="chats-panel">'
        '<button role="tab" onclick="document.getElementById(\'read-chat\').hidden=true;">Chưa đọc</button>'
        + thread(80, bubble('phòng trọ còn không?'))
        + '<div id="read-chat">' + thread(89, bubble('phòng trọ'), unread='') + '</div></div>'
        '<aside id="requests-sidebar" hidden>'
        '<div role="tab" onclick="document.getElementById(\'known-panel\').hidden=false;'
        'document.getElementById(\'spam-panel\').hidden=true;console.log(\'known tab\')">Có thể bạn biết</div>'
        '<div role="tab" onclick="document.getElementById(\'known-panel\').hidden=true;'
        'document.getElementById(\'spam-panel\').hidden=false;console.log(\'spam tab\')">Spam</div>'
        '<div id="known-panel">' + thread(81, bubble('anh xin thông tin phòng trọ'), accept, unread='') + '</div>'
        '<div id="spam-panel" hidden>'
        + thread(spam_id, bubble('anh xin thông tin phòng trọ'), accept + delete, unread='').replace(
            f'/messages/t/{spam_id}/', f'/messages/e2ee/t/{spam_id}/'
        ).replace(f'Khách {spam_id}', 'Trần Thành Đạt')
        + thread(86, bubble('giá phòng bao nhiêu?'), accept, unread='').replace(
            '/messages/t/86/', '/messages/e2ee/t/86/'
        )
        + thread(82, bubble('phòng trọ'), 'You are friends on Facebook<br>' + accept)
        + thread(83, bubble('phòng trọ'), '4 thành viên<br>' + accept)
        + thread(84, bubble('ăn cơm chưa'), accept)
        + thread(85, bubble('phòng trọ'), accept).replace('/messages/t/85/', '/messages/archived/t/85/')
        + '</div></aside>'
    )
    inbox.folders[CHATS] = inbox.folders[CHATS].replace(
        '<div role="row"><a', '<div role="row"><div role="gridcell"><a'
    ).replace('</a></div><template', '</a></div></div><template')
    original_get_page = inbox.get_page

    async def get_page(*args, **kwargs):
        page = await original_get_page(*args, **kwargs)
        if await page.locator('#requests-sidebar').count():
            # Real request tabs can be outside nav. Keep that boundary in the fixture.
            await page.locator('#requests-sidebar').evaluate('el => document.body.append(el)')
        return page

    inbox.get_page = get_page
    return inbox


@pytest.mark.parametrize("language", ["vi", "en", "en_nested"])
@pytest.mark.parametrize("reset_sidebar", [False, True])
async def test_messenger_requests_use_visible_in_page_menu_and_e2ee_threads(menu_inbox, sessions, language, reset_sidebar):
    inbox = menu_inbox
    if language.startswith('en'):
        inbox.folders[CHATS] = inbox.folders[CHATS].replace(
            'Cài đặt, trợ giúp, v.v.', 'More options'
        ).replace('Tin nhắn đang chờ', 'Message requests').replace('Có thể bạn biết', 'You may know')
    if language == 'en_nested':
        for label in ['Message requests', 'You may know', 'Spam']:
            inbox.folders[CHATS] = inbox.folders[CHATS].replace(f'>{label}</div>', f'><span>{label}</span></div>')
    if reset_sidebar:
        inbox.folders[CHATS] += """<script>
            document.addEventListener('keydown', e => {
                if (e.key === 'Enter' && !e.shiftKey && e.target.closest('main')) {
                    document.getElementById('requests-sidebar').hidden = true;
                    document.getElementById('chats-panel').hidden = false;
                    history.replaceState({}, '', '/messages/t/');
                }
            });</script>"""
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=['Dạ'])
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 4
        assert set(await db.scalars(select(Conversation.external_user_id))) == {'80', '81', '86', '2344602112991829'}
        assert (await db.scalars(select(Conversation).where(
            Conversation.external_user_id == '2344602112991829'
        ))).one().customer_name == 'Trần Thành Đạt'
    assert inbox.visits == [CHATS]
    assert [e for e in inbox.events if e.startswith('send')] == [
        'send 80 Dạ', 'send 81 Dạ', 'send 2344602112991829 Dạ', 'send 86 Dạ'
    ]
    assert 'requests menuitem' in inbox.events and 'spam tab' in inbox.events
    assert not {
        'WRONG SETTINGS', 'HIDDEN REQUESTS', 'ARCHIVED FORBIDDEN',
        'ACCEPT FORBIDDEN', 'DELETE FORBIDDEN', 'open 85', 'open 89',
    }.intersection(inbox.events)


async def test_messenger_in_page_requests_diagnostic_never_opens_threads(menu_inbox, sessions):
    llm = AsyncMock(spec=LLMService)
    trace = []
    async with sessions() as db:
        assert await FacebookWorker(menu_inbox).poll_messenger_inbox(db, llm, trace, dry_run=True) == 0
        assert not await db.scalar(select(Conversation))
    assert menu_inbox.visits == [CHATS]
    assert not any(e.startswith(('open ', 'send ')) for e in menu_inbox.events)
    assert any('Spam' in line and '5 hội thoại' in line for line in trace), trace
    llm.consult_customer.assert_not_awaited()


@pytest.mark.parametrize('label', ['Trang này không hiển thị', "This page isn't available"])
async def test_messenger_legacy_requests_unavailable_is_reported_and_stops_folder(inbox, sessions, label):
    inbox.folders[REQUESTS] = '<h1>' + label + '</h1>'
    llm = AsyncMock(spec=LLMService)
    trace = []
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm, trace) == 0
        assert not await db.scalar(select(Conversation))
    assert inbox.visits == [CHATS, REQUESTS]
    assert any('Tin nhắn đang chờ' in line and 'không hiển thị' in line for line in trace)
    assert not any('Tin nhắn đang chờ' in line and '0 hội thoại' in line for line in trace)
    llm.consult_customer.assert_not_awaited()


async def test_messenger_existing_menu_failure_never_uses_broken_requests_url(menu_inbox, sessions):
    menu_inbox.folders[CHATS] = menu_inbox.folders[CHATS].replace(
        '>Tin nhắn đang chờ</div>', '>Không có mục Requests</div>'
    )
    llm = AsyncMock(spec=LLMService)
    trace = []
    async with sessions() as db:
        assert await FacebookWorker(menu_inbox).poll_messenger_inbox(db, llm, trace, dry_run=True) == 0
    assert menu_inbox.visits == [CHATS]
    assert any('menu' in line.lower() and 'không' in line.lower() for line in trace)


@pytest.mark.parametrize("spam_mode", ["tab_same_url", "tab_filtered_url", "link_filtered_url", "url", "hidden_tab"])
async def test_messenger_scans_known_and_spam_requests_with_relationship_gates(spam_mode, inbox, sessions):
    question = bubble("phòng trọ còn không?")
    accept = '<button onclick="console.log(\'ACCEPT FORBIDDEN\')">Chấp nhận</button>'
    delete = '<button onclick="console.log(\'DELETE FORBIDDEN\')">Xóa</button>'
    inbox.folders[CHATS] = thread(70, question)
    known = thread(71, question, accept, unread="")
    spam = (
        thread(72, question, accept + delete, unread="").replace(
            '/messages/t/72/', '/messages/filtered/t/72/' if spam_mode == "url" else '/messages/filtered/e2ee/t/72/'
        )
        + thread(73, question, "You are friends on Facebook<br>" + accept)
        + thread(74, question, "4 thành viên<br>" + accept)
        + thread(75, bubble("ăn cơm chưa"), accept)
        + thread(76, question, "")
        + thread(77, question, accept).replace('/messages/t/77/', '/messages/archived/t/77/')
        + thread(78, question, accept, unread='<span data-unread="false">Read</span>')
        + thread(71, question, accept)
    )
    inbox.folders[ARCHIVED] = thread(79, question)
    if spam_mode in {"url", "hidden_tab"}:
        inbox.folders[REQUESTS] = known
        if spam_mode == "hidden_tab":
            inbox.folders[REQUESTS] += '<button role="tab" hidden>Spam</button>'
        inbox.folders[FILTERED] = spam
    else:
        navigate = "history.pushState({}, '', '/messages/filtered/t/');" if spam_mode != "tab_same_url" else ""
        known_label = "Có thể bạn biết" if spam_mode == "tab_same_url" else "You may know"
        spam_open = '<a href="/messages/filtered/t/"' if spam_mode == "link_filtered_url" else '<button'
        spam_close = '</a>' if spam_mode == "link_filtered_url" else '</button>'
        inbox.folders[REQUESTS] = (
            '<button role="tab" onclick="console.log(\'known tab\');'
            "document.getElementById('known-panel').hidden=false;"
            'document.getElementById(\'spam-panel\').hidden=true;">' + known_label + '</button>'
            + spam_open + ' role="tab" onclick="event.preventDefault();console.log(\'spam tab\');'
            "document.getElementById('known-panel').hidden=true;"
            "document.getElementById('spam-panel').hidden=false;"
            + navigate + '">Spam' + spam_close
            + '<div id="known-panel" hidden>' + known + '</div>'
            + '<div id="spam-panel">' + spam + '</div>'
        )
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 4
        assert set(await db.scalars(select(Conversation.external_user_id))) == {"70", "71", "72", "78"}
    assert [event for event in inbox.events if event.startswith("send")] == [
        "send 70 Dạ", "send 71 Dạ", "send 72 Dạ", "send 78 Dạ"
    ]
    assert ARCHIVED not in inbox.visits
    assert not {"open 77", "open 79", "ACCEPT FORBIDDEN", "DELETE FORBIDDEN"}.intersection(inbox.events)
    if spam_mode in {"url", "hidden_tab"}:
        assert FILTERED in inbox.visits
    else:
        assert "known tab" in inbox.events and "spam tab" in inbox.events
        assert FILTERED not in inbox.visits


@pytest.mark.parametrize("decoy", ["archived_link", "thread_named_spam"])
async def test_messenger_spam_tab_cannot_open_archives_or_customer_links(decoy, inbox, sessions):
    question = bubble("phòng trọ")
    if decoy == "archived_link":
        inbox.folders[REQUESTS] = (
            '<a role="tab" href="/messages/archived/t/" onclick="console.log(\'BAD TAB\')">Spam</a>'
        )
    else:
        inbox.folders[REQUESTS] = thread(1, question).replace(
            'Khách 1', 'Spam'
        ).replace('<span>tin nhắn</span>', '')
    inbox.folders[FILTERED] = thread(2, question, "<button>Accept</button>")
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == (1 if decoy == "archived_link" else 2)
        assert await db.scalar(select(Conversation).where(Conversation.external_user_id == "2"))
    assert FILTERED in inbox.visits
    assert "BAD TAB" not in inbox.events


async def test_messenger_spam_diagnostic_stays_list_only(inbox, sessions):
    inbox.folders[REQUESTS] = thread(1, bubble("phòng trọ"))
    inbox.folders[FILTERED] = thread(2, bubble("phòng trọ")).replace('/messages/t/2/', '/messages/filtered/t/2/')
    trace = []
    llm = AsyncMock(spec=LLMService)
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm, trace, dry_run=True) == 0
        assert not await db.scalar(select(Conversation))
    assert FILTERED in inbox.visits and not inbox.events
    assert any("Spam" in line and "1 hội thoại" in line for line in trace)
    llm.consult_customer.assert_not_awaited()


async def test_messenger_spam_login_wall_stops_without_opening_threads(inbox, sessions):
    inbox.folders[FILTERED] = '<input type="password">' + thread(1, bubble("phòng trọ"))
    llm = AsyncMock(spec=LLMService)
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
        assert (await db.get(PlatformStatus, "facebook")).status == "needs_attention"
        assert not await db.scalar(select(Conversation))
    assert FILTERED in inbox.visits and not inbox.events
    llm.consult_customer.assert_not_awaited()


async def test_messenger_passive_context_is_cached_and_reused(inbox,sessions,monkeypatch):
    from app.workers.nhatrovn_worker import NhatrovnWorker
    lookup=AsyncMock(return_value={'room_code':'G18','pets':'Không','costs':{'electricity':'3,500/kWh'}})
    monkeypatch.setattr(NhatrovnWorker,'lookup_room_details',lookup)
    inbox.folders[CHATS]=thread(1,bubble('Phòng 18 Lê Lợi còn không?',mid='a'))
    llm=AsyncMock(spec=LLMService)
    llm.consult_customer.return_value=ConsultationResult(reply_messages=['Dạ'])
    async with sessions() as db:
        (await db.get(PlatformStatus,'nhatrovn')).status='ready'
        await db.commit()
        assert await FacebookWorker(inbox).poll_messenger_inbox(db,llm)==1
    inbox.folders[CHATS]=thread(1,bubble('Điện nước bao nhiêu?',mid='b'))
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db,llm)==1
        saved=(await db.scalars(select(Conversation))).one()
        assert json.loads(saved.room_context_json)['pets']=='Không'
    assert lookup.await_count==1
    assert llm.consult_customer.await_args.kwargs['room_context']['costs']['electricity']=='3,500/kWh'


def locked_request_thread(key=101, label="Chấp nhận", *, locked="hidden", status="", action=""):
    unlock = (
        "console.log('accept request');"
        "setTimeout(() => { const box = document.querySelector('main [role=textbox]');"
        "box.style.display='block';box.contentEditable='true'; }, 40);this.remove();"
    )
    accept = f'<button onclick="{action or unlock}"><span>{label}</span></button>'
    delete = '<button onclick="console.log(\'DELETE FORBIDDEN\')">Xóa</button>'
    html = thread(key, bubble("anh xin thông tin phòng trọ", mid="locked-msg"), status + accept + delete)
    if locked == "hidden":
        html = html.replace('role="textbox"', 'role="textbox" style="display:none"')
    elif locked == "not_editable":
        html = html.replace('contenteditable="true"', 'contenteditable="false"')
    return html


async def open_locked_request(inbox, key=101):
    await inbox.get_page("facebook", REQUESTS, channel="chrome")
    await inbox.page.locator(f'nav a[href="/messages/t/{key}/"]').click()
    return inbox.page.locator("main"), settings.load_selectors()["facebook_messenger"]


@pytest.mark.parametrize("folder,label,locked", [
    (REQUESTS, "Chấp nhận", "hidden"), (REQUESTS, "Accept", "not_editable"),
    (FILTERED, "Chấp nhận", "not_editable"), (FILTERED, "Accept", "hidden"),
])
async def test_messenger_accepts_qualified_locked_requests_and_sends_once(
    inbox, sessions, folder, label, locked,
):
    inbox.folders[folder] = locked_request_thread(label=label, locked=locked)
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ còn ạ"])
    trace = []
    async with sessions() as db:
        worker = FacebookWorker(inbox)
        assert await worker.poll_messenger_inbox(db, llm, trace) == 1
        assert await worker.poll_messenger_inbox(db, llm, trace) == 0
        assert len(list(await db.scalars(select(Message).where(Message.role == "assistant")))) == 1
    assert inbox.events.count("accept request") == 1
    assert inbox.events.count("send 101 Dạ còn ạ") == 1
    assert "DELETE FORBIDDEN" not in inbox.events
    assert ARCHIVED not in inbox.visits
    assert llm.consult_customer.await_count == 1


@pytest.mark.parametrize("blocked", [
    "spam", "group", "friend", "paused", "fingerprint", "legacy_duplicate",
    "name", "draft", "ambiguous_editor", "message_button", "row_button", "disabled_accept",
    "existing_spam",
])
async def test_messenger_never_accepts_ineligible_or_ambiguous_requests(inbox, sessions, blocked):
    import hashlib

    status = "4 thành viên<br>" if blocked == "group" else "Friends on Facebook<br>" if blocked == "friend" else ""
    html = locked_request_thread(status=status)
    if blocked in {"spam", "existing_spam"}:
        html = html.replace("anh xin thông tin phòng trọ", "quảng cáo nhận quà, ăn cơm chưa bro")
    elif blocked == "name":
        html = html.replace("<h2>Khách 101</h2>", "<h2>Khách khác</h2>")
    elif blocked == "draft":
        html = html.replace('contenteditable="true"></div>', 'contenteditable="true">Đang soạn</div>')
    elif blocked == "ambiguous_editor":
        html = html.replace('role="textbox" style="display:none"', 'role="textbox"')
        html = html.replace('</template>', '<div role="textbox" contenteditable="true"></div></template>')
    elif blocked in {"message_button", "row_button"}:
        html = locked_request_thread(status=STRANGER)
        start = html.index('<button onclick="console.log(\'accept request\')')
        end = html.index('</button>', start) + len('</button>')
        button = html[start:end]
        html = html[:start] + html[end:]
        if blocked == "message_button":
            html = html.replace('phòng trọ</div>', 'phòng trọ</div>' + button)
        else:
            html = html.replace('</header>', '<div role="row">' + button + '</div></header>')
    elif blocked == "disabled_accept":
        html = html.replace('<button onclick="console.log(\'accept request\')', '<button disabled onclick="console.log(\'accept request\')')
    inbox.folders[REQUESTS] = html
    pane, selectors = await open_locked_request(inbox)
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        if blocked in {"paused", "fingerprint", "legacy_duplicate", "existing_spam"}:
            conv = Conversation(channel="fb_messenger", external_user_id="101", bot_paused=blocked == "paused")
            db.add(conv)
            await db.flush()
            if blocked in {"fingerprint", "legacy_duplicate"}:
                db.add(Message(
                    conversation_id=conv.id, role="user", content="anh xin thông tin phòng trọ",
                    source_fingerprint=hashlib.sha256(b"locked-msg").hexdigest() if blocked == "fingerprint" else None,
                ))
            await db.commit()
        assert await FacebookWorker(inbox)._consult_messenger_thread(
            db, cfg, llm, inbox.page, pane, selectors, "101", "Khách 101", True, lambda _: None,
        ) == 0
        assert not await db.scalar(select(Message).where(Message.role == "assistant"))
    assert "accept request" not in inbox.events and "DELETE FORBIDDEN" not in inbox.events
    llm.consult_customer.assert_not_awaited()


async def test_messenger_accepts_and_answers_off_topic_request_when_trigger_off(inbox, sessions):
    html = locked_request_thread().replace("anh xin thông tin phòng trọ", "em biết code không?")
    inbox.folders[REQUESTS] = html
    pane, selectors = await open_locked_request(inbox)
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(
        reply_messages=["Dạ em làm CTV phòng trọ thôi ạ, anh đang tìm phòng khu vực nào?"]
    )
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        cfg.rental_trigger_enabled = False
        await db.commit()
        assert await FacebookWorker(inbox)._consult_messenger_thread(
            db, cfg, llm, inbox.page, pane, selectors, "101", "Khách 101", True, lambda _: None,
        ) == 1
        assert await db.scalar(select(Message).where(Message.role == "assistant"))
    assert inbox.events.count("accept request") == 1
    assert inbox.events.count("send 101 Dạ em làm CTV phòng trọ thôi ạ, anh đang tìm phòng khu vực nào?") == 1
    llm.consult_customer.assert_awaited_once()


async def test_messenger_answers_any_message_when_trigger_disabled(inbox, sessions):
    inbox.folders[CHATS] = thread(1, bubble("em biết code không?", mid="code-1"))
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(
        reply_messages=["Dạ em làm CTV phòng trọ thôi ạ, anh đang tìm phòng khu vực nào?"]
    )
    async with sessions() as db:
        (await db.get(BotSettings, 1)).rental_trigger_enabled = False
        await db.commit()
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1
    llm.consult_customer.assert_awaited_once()
    assert inbox.events.count("send 1 Dạ em làm CTV phòng trọ thôi ạ, anh đang tìm phòng khu vực nào?") == 1


async def test_messenger_sends_room_images_after_text_reply(inbox, sessions, tmp_path):
    inbox.folders[CHATS] = thread(9, bubble("cho mình xin ảnh phòng quận 1", mid="img-1"))
    room_dir = tmp_path / "images" / "rooms" / "2"
    room_dir.mkdir(parents=True, exist_ok=True)
    files = []
    for color in ("red", "blue"):
        path = room_dir / f"{color}.jpg"
        Image.new("RGB", (640, 480), color).save(path, "JPEG")
        files.append(str(path))
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(
        reply_messages=["Dạ em gửi anh/chị ảnh phòng Quận 1 đây ạ:"],
        image_paths=files,
    )
    trace = []
    async with sessions() as db:
        (await db.get(BotSettings, 1)).rental_trigger_enabled = False
        await db.commit()
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm, trace) == 1
        rows = (await db.scalars(select(Message).order_by(Message.id))).all()
        assert [row.role for row in rows] == ["user", "assistant", "assistant"]
        assert "ảnh phòng" in rows[-1].content
    assert inbox.events.count("send 9 Dạ em gửi anh/chị ảnh phòng Quận 1 đây ạ:") == 1
    assert "sendimg 9 2" in inbox.events
    assert any("ảnh phòng" in line for line in trace)


async def test_messenger_skips_image_send_when_handoff_requested(inbox, sessions, tmp_path):
    inbox.folders[CHATS] = thread(10, bubble("cho xin ảnh", mid="img-2"))
    room_dir = tmp_path / "images" / "rooms" / "2"
    room_dir.mkdir(parents=True, exist_ok=True)
    path = room_dir / "one.jpg"
    Image.new("RGB", (640, 480), "green").save(path, "JPEG")
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(
        reply_messages=["Dạ em chuyển anh/chị cho bạn phụ trách ạ."],
        image_paths=[str(path)],
        needs_human_handoff=True,
        handoff_reason="khách đòi gặp quản lý",
    )
    async with sessions() as db:
        (await db.get(BotSettings, 1)).rental_trigger_enabled = False
        await db.commit()
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1
    assert not any(e.startswith("sendimg") for e in inbox.events)


@pytest.mark.parametrize("change", ["paused", "disabled", "checkpoint"])
async def test_messenger_rechecks_guard_immediately_before_accept(inbox, sessions, monkeypatch, change):
    from app.workers.facebook_worker import _StopMessenger

    inbox.folders[REQUESTS] = locked_request_thread()
    pane, selectors = await open_locked_request(inbox)
    llm = AsyncMock(spec=LLMService)
    worker = FacebookWorker(inbox)
    original_guard = worker._messenger_guard

    async def guard(db, cfg, page, s):
        if change == "checkpoint":
            await page.evaluate("history.replaceState({}, '', '/checkpoint/123')")
        else:
            async with sessions() as other:
                setting = await other.get(BotSettings, 1)
                if change == "paused":
                    setting.emergency_paused = True
                else:
                    setting.auto_reply_fb_messenger = False
                await other.commit()
        await original_guard(db, cfg, page, s)

    monkeypatch.setattr(worker, "_messenger_guard", guard)
    async with sessions() as db:
        with pytest.raises(_StopMessenger):
            await worker._consult_messenger_thread(
                db, await db.get(BotSettings, 1), llm, inbox.page, pane, selectors,
                "101", "Khách 101", True, lambda _: None,
            )
    assert "accept request" not in inbox.events
    llm.consult_customer.assert_not_awaited()


@pytest.mark.parametrize("change", ["name", "thread", "friend", "group", "message", "draft", "no_editor"])
async def test_messenger_stops_if_thread_changes_or_stays_locked_after_accept(inbox, sessions, change):
    action = "console.log('accept request');"
    if change != "no_editor":
        action += "const box=document.querySelector('main [role=textbox]');box.style.display='block';"
    action += {
        "name": "document.querySelector('main h2').textContent='Khách khác';",
        "thread": "history.replaceState({}, '', '/messages/t/999/');",
        "friend": "this.parentElement.insertAdjacentHTML('beforeend', '<div role=status>Friends on Facebook</div>');",
        "group": "this.parentElement.insertAdjacentHTML('beforeend', '<span>4 thành viên</span>');",
        "message": "document.querySelector('main [dir=auto]').textContent='tin mới';",
        "draft": "box.textContent='Người thật đang soạn';",
        "no_editor": "",
    }[change] + "this.remove();"
    inbox.folders[REQUESTS] = locked_request_thread(action=action)
    pane, selectors = await open_locked_request(inbox)
    llm = AsyncMock(spec=LLMService)
    trace = []
    async with sessions() as db:
        assert await FacebookWorker(inbox)._consult_messenger_thread(
            db, await db.get(BotSettings, 1), llm, inbox.page, pane, selectors,
            "101", "Khách 101", True, trace.append,
        ) == 0
        assert not await db.scalar(select(Message))
    assert inbox.events.count("accept request") == 1
    assert any("Chấp nhận" in message for message in trace), trace
    llm.consult_customer.assert_not_awaited()


async def test_messenger_locked_request_dry_run_never_accepts(inbox, sessions):
    inbox.folders[REQUESTS] = locked_request_thread()
    pane, selectors = await open_locked_request(inbox)
    llm = AsyncMock(spec=LLMService)
    async with sessions() as db:
        assert await FacebookWorker(inbox)._consult_messenger_thread(
            db, await db.get(BotSettings, 1), llm, inbox.page, pane, selectors,
            "101", "Khách 101", True, lambda _: None, dry_run=True,
        ) == 0
        assert not await db.scalar(select(Conversation))
    assert "accept request" not in inbox.events
    llm.consult_customer.assert_not_awaited()


async def test_messenger_rechecks_draft_before_accept(inbox, sessions, monkeypatch):
    inbox.folders[REQUESTS] = locked_request_thread()
    pane, selectors = await open_locked_request(inbox)
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
    worker = FacebookWorker(inbox)
    original_guard = worker._messenger_guard

    async def guard(db, cfg, page, s):
        await original_guard(db, cfg, page, s)
        await pane.locator('[role=textbox]').evaluate("el => el.textContent='Người thật đang soạn'")

    monkeypatch.setattr(worker, "_messenger_guard", guard)
    async with sessions() as db:
        assert await worker._consult_messenger_thread(
            db, await db.get(BotSettings, 1), llm, inbox.page, pane, selectors,
            "101", "Khách 101", True, lambda _: None,
        ) == 0
    assert "accept request" not in inbox.events
    llm.consult_customer.assert_not_awaited()


def preview_thread(key, message="phòng trọ còn không?", *, status=STRANGER, preview=None, unread=False):
    marker = '<span data-unread="true"></span>' if unread else '<span data-unread="false" aria-label="Đã đọc"></span>'
    return thread(key, bubble(message, mid=f"msg-{key}"), status, marker).replace(
        '<span>tin nhắn</span>', f'<span data-testid="message-preview">{preview or message}</span>',
    )


@pytest.fixture
def recovery_inbox(inbox):
    # The unread tab really hides read rows. Opening a row marks it read.
    original = inbox.get_page
    read_ids = set()

    async def get_page(platform, target_url=None, headless=None, channel=None):
        root = CHATS if target_url and target_url not in {CHATS, REQUESTS, FILTERED} and target_url not in inbox.folders else target_url
        page = await original(platform, root, headless, channel)
        if root == CHATS:
            await page.locator('nav').evaluate("""(nav, readIds) => {
                for (const id of readIds) {
                    nav.querySelector('a[href$="/'+id+'/"]')?.querySelector('[data-unread]')?.setAttribute('data-unread', 'false');
                }
                const tabs = document.createElement('div');
                tabs.innerHTML = '<button role="tab">Chưa đọc</button><button role="tab">Tất cả</button>';
                nav.prepend(tabs);
                const rows = () => [...nav.querySelectorAll('div[role=row]')];
                tabs.children[0].onclick = () => {
                    rows().forEach(row => row.hidden = row.querySelector('[data-unread]')?.dataset.unread !== 'true');
                };
                tabs.children[1].onclick = () => { rows().forEach(row => row.hidden = false); };
                nav.addEventListener('click', event => {
                    const a = event.target.closest('a[href*="/messages/t/"]');
                    if (!a) return;
                    const id = a.pathname.split('/').filter(Boolean).at(-1);
                    console.log('read '+id);
                    a.querySelector('[data-unread]')?.setAttribute('data-unread', 'false');
                });
            }""", list(read_ids))
        if target_url not in {CHATS, REQUESTS, FILTERED}:
            await page.locator(f'nav a[href="{target_url}"]').click()
        return page

    inbox.page.on('console', lambda msg: read_ids.add(msg.text[5:]) if msg.text.startswith('read ') else None)
    inbox.get_page = get_page
    return inbox


@pytest.mark.parametrize("folder", [REQUESTS, FILTERED])
@pytest.mark.parametrize("marker", ['data-unread="false"', 'aria-label="Đã đọc"'])
async def test_read_requests_are_recovered_but_outgoing_previews_are_skipped(inbox, sessions, folder, marker):
    inbox.folders[folder] = preview_thread(201).replace('data-unread="false" aria-label="Đã đọc"', marker)
    inbox.folders[folder] += preview_thread(202, preview="Bạn: Dạ đã tư vấn")
    inbox.folders[folder] += preview_thread(203, preview="You: Already replied")
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1
    assert 'send 201 Dạ' in inbox.events
    assert 'open 202' not in inbox.events and 'open 203' not in inbox.events


async def test_read_all_tab_customer_is_recovered_once(recovery_inbox, sessions):
    inbox = recovery_inbox
    inbox.folders[CHATS] = preview_thread(210)
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1
    # A new worker and DB session simulate a server restart with unchanged preview.
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
    assert inbox.events.count('open 210') == 1 and inbox.events.count('send 210 Dạ') == 1
    assert ARCHIVED not in inbox.visits


@pytest.mark.parametrize('failure', ['timeout', 'network'])
async def test_opened_unread_customer_retries_after_ai_failure_and_worker_restart(recovery_inbox, sessions, failure):
    from playwright.async_api import TimeoutError as PlaywrightTimeout

    inbox = recovery_inbox
    inbox.folders[CHATS] = preview_thread(211, unread=True)
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.side_effect = [
        PlaywrightTimeout('Muse unavailable') if failure == 'timeout' else OSError('Network unavailable'),
        ConsultationResult(reply_messages=["Dạ"]),
    ]
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
    # Push the read customer below the eight-row All recovery boundary.
    inbox.folders[CHATS] = ''.join(preview_thread(300 + i, preview="Bạn: xong") for i in range(9)) + inbox.folders[CHATS]
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1
    assert llm.consult_customer.await_count == 2
    assert inbox.events.count('send 211 Dạ') == 1


async def test_all_recovery_caches_rejections_until_preview_changes(recovery_inbox, sessions):
    inbox = recovery_inbox
    inbox.folders[CHATS] = (
        preview_thread(220, status='Friends on Facebook')
        + preview_thread(221, status=STRANGER + '<br>4 thành viên')
        + preview_thread(222, message='ăn cơm chưa bro')
        + preview_thread(223, preview='You: Already replied')
    )
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
    for _ in range(2):
        async with sessions() as db:
            assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
    assert inbox.events.count('open 220') == inbox.events.count('open 221') == inbox.events.count('open 222') == 1
    assert 'open 223' not in inbox.events
    llm.consult_customer.assert_not_awaited()
    inbox.folders[CHATS] = inbox.folders[CHATS].replace('ăn cơm chưa bro', 'phòng trọ còn không?')
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1
    assert inbox.events.count('open 220') == inbox.events.count('open 221') == 1


@pytest.mark.parametrize('folder,limit', [(REQUESTS, 15), (FILTERED, 15), (CHATS, 8)])
async def test_read_recovery_respects_per_tab_limits(recovery_inbox, sessions, folder, limit):
    inbox = recovery_inbox
    inbox.folders[folder] = ''.join(preview_thread(400 + i, status='Friends on Facebook') for i in range(18))
    llm = AsyncMock(spec=LLMService)
    trace = []
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm, trace) == 0
    assert len([event for event in inbox.events if event.startswith('open ')]) == limit, (inbox.events, trace)
    llm.consult_customer.assert_not_awaited()


async def test_pending_retry_stops_after_three_attempts_for_same_preview(recovery_inbox, sessions):
    inbox = recovery_inbox
    inbox.folders[CHATS] = preview_thread(230, unread=True)
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.side_effect = OSError('Muse unavailable')
    for _ in range(5):
        async with sessions() as db:
            assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
    assert llm.consult_customer.await_count == 3
    assert inbox.events.count('open 230') == 3


async def test_recovery_dry_run_never_opens_read_or_pending_threads(recovery_inbox, sessions):
    inbox = recovery_inbox
    inbox.folders[CHATS] = preview_thread(231, unread=True)
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.side_effect = OSError('Muse unavailable')
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
    before = list(inbox.events)
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm, dry_run=True) == 0
    assert inbox.events == before
    assert llm.consult_customer.await_count == 1


async def test_recovery_retries_when_nonfriend_badge_initially_missing(recovery_inbox, sessions):
    inbox = recovery_inbox
    inbox.folders[CHATS] = preview_thread(240, status='')
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
    inbox.folders[CHATS] = preview_thread(240)
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1
    assert llm.consult_customer.await_count == 1


async def test_empty_ai_response_keeps_read_thread_pending(recovery_inbox, sessions):
    inbox = recovery_inbox
    inbox.folders[CHATS] = preview_thread(241, unread=True)
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.side_effect = [ConsultationResult(reply_messages=[]), ConsultationResult(reply_messages=['Dạ'])]
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
        assert not await db.scalar(select(Message))
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1


async def test_pending_reply_retries_failure_before_typing_without_duplicate_user_rows(recovery_inbox, sessions, monkeypatch):
    inbox = recovery_inbox
    inbox.folders[CHATS] = preview_thread(250, unread=True)
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=['Dạ'])
    from app.workers.facebook_worker import human_type
    calls = 0

    async def type_reply(locator, text):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError('Browser temporarily unavailable before typing')
        await human_type(locator, text)

    monkeypatch.setattr('app.workers.facebook_worker.human_type', type_reply)
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1
        assert len(list(await db.scalars(select(Message).where(Message.role == 'user')))) == 1
        assert len(list(await db.scalars(select(Message).where(Message.role == 'assistant')))) == 1


async def test_pending_reply_never_retries_an_uncertain_send(recovery_inbox, sessions, monkeypatch):
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import Locator

    inbox = recovery_inbox
    inbox.folders[CHATS] = preview_thread(251, unread=True)
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=['Dạ'])
    original_press = Locator.press

    async def uncertain_press(locator, key, **kwargs):
        await original_press(locator, key, **kwargs)
        if key == 'Enter':
            raise PlaywrightError('Connection dropped after send')

    monkeypatch.setattr(Locator, 'press', uncertain_press)
    for _ in range(2):
        async with sessions() as db:
            assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
    assert inbox.events.count('send 251 Dạ') == 1
    assert inbox.events.count('open 251') == 1
    assert llm.consult_customer.await_count == 1


@pytest.mark.parametrize('gate,expected', [('existing_customer', 0), ('disabled_trigger', 1)])
async def test_read_recovery_respects_trigger_setting(recovery_inbox, sessions, gate, expected):
    inbox = recovery_inbox
    inbox.folders[CHATS] = preview_thread(252, message='ăn cơm chưa bro')
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=['Dạ'])
    async with sessions() as db:
        if gate == 'existing_customer':
            db.add(Conversation(channel='fb_messenger', external_user_id='252'))
        else:
            (await db.get(BotSettings, 1)).rental_trigger_enabled = False
        await db.commit()
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == expected
    if expected:
        llm.consult_customer.assert_awaited_once()
        assert inbox.events.count('send 252 Dạ') == 1
    else:
        llm.consult_customer.assert_not_awaited()


async def test_pending_retry_opens_stored_thread_when_absent_from_sidebar(recovery_inbox, sessions):
    inbox = recovery_inbox
    html = preview_thread(260, unread=True)
    inbox.folders[CHATS] = html
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.side_effect = [OSError('Muse unavailable'), ConsultationResult(reply_messages=['Dạ'])]
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
    inbox.folders[CHATS] = preview_thread(261, preview='Bạn: xong')
    inbox.folders[CHATS + '260/'] = html.replace('href="/messages/t/260/"', f'href="{CHATS}260/"')
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1
    assert CHATS + '260/' in inbox.visits
    assert inbox.events.count('send 260 Dạ') == 1


async def test_pending_request_keeps_verified_identity_after_accept_and_restart(inbox, sessions):
    locked = locked_request_thread()
    inbox.folders[REQUESTS] = locked
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.side_effect = [OSError('Muse unavailable'), ConsultationResult(reply_messages=['Dạ'])]
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
    # Accept disappears after the successful first click. The batch and name are unchanged.
    inbox.folders[REQUESTS] = thread(101, bubble('anh xin thông tin phòng trọ', mid='locked-msg'), '')
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1
    assert inbox.events.count('accept request') == 1
    assert inbox.events.count('send 101 Dạ') == 1


async def test_pending_queue_cannot_navigate_to_archives_or_external_urls(recovery_inbox, sessions):
    from app.db.models import MessengerThreadScan

    inbox = recovery_inbox
    inbox.folders[CHATS] = preview_thread(270, preview='Bạn: xong')
    async with sessions() as db:
        for key, url in [('271', ARCHIVED + '271/'), ('272', 'https://external.invalid/messages/t/272/')]:
            db.add(MessengerThreadScan(
                thread_id=key, preview_hash='hash', thread_url=url,
                customer_name=f'Khách {key}', preview='phòng trọ',
            ))
        await db.commit()
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, AsyncMock(spec=LLMService)) == 0
    assert all('/archived/' not in url and 'external.invalid' not in url for url in inbox.visits)
    assert not any(event.startswith('open ') for event in inbox.events)


async def test_existing_database_gains_retry_table_without_changing_settings(sessions):
    from app.db.models import MessengerThreadScan

    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        cfg.ctv_name = 'Giữ nguyên'
        await db.commit()
        engine = db.bind
    async with engine.begin() as conn:
        await conn.execute(text('DROP TABLE messenger_thread_scans'))
    await init_db(engine)
    await init_db(engine)
    async with sessions() as db:
        assert (await db.get(BotSettings, 1)).ctv_name == 'Giữ nguyên'
        assert not await db.scalar(select(MessengerThreadScan))


async def test_pending_retry_still_runs_when_sidebar_has_no_thread_links(recovery_inbox, sessions):
    inbox = recovery_inbox
    html = preview_thread(280, unread=True)
    inbox.folders[CHATS] = html
    original = inbox.get_page

    async def get_page(*args, **kwargs):
        page = await original(*args, **kwargs)
        await page.locator('nav > a[href="/messages/requests/t/"]').evaluate_all('links => links.forEach(a => a.remove())')
        return page

    inbox.get_page = get_page
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.side_effect = [OSError('Muse unavailable'), ConsultationResult(reply_messages=['Dạ'])]
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
    inbox.folders[CHATS] = ''
    inbox.folders[CHATS + '280/'] = html.replace('href="/messages/t/280/"', f'href="{CHATS}280/"')
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1


@pytest.mark.parametrize('change', ['', 'friend', 'batch'])
async def test_accepted_pending_request_moving_into_chats_keeps_exact_batch_guard(recovery_inbox, sessions, change):
    inbox = recovery_inbox
    inbox.folders[REQUESTS] = locked_request_thread()
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.side_effect = [OSError('Muse unavailable'), ConsultationResult(reply_messages=['Dạ'])]
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 0
    inbox.folders[REQUESTS] = ''
    status = 'Friends on Facebook' if change == 'friend' else ''
    mid = 'changed-message' if change == 'batch' else 'locked-msg'
    inbox.folders[CHATS] = thread(101, bubble('anh xin thông tin phòng trọ', mid=mid), status,
                                unread='<span data-unread="false"></span>')
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == int(not change)
    assert llm.consult_customer.await_count == (1 if change else 2)
    assert inbox.events.count('accept request') == 1


@pytest.mark.parametrize('target', [ARCHIVED, CHATS + '999/', 'https://external.invalid/'])
async def test_all_tab_never_navigates_to_archives_threads_or_external_urls(inbox, sessions, target):
    inbox.folders[CHATS] = (
        f'<a role="tab" href="{target}" onclick="console.log(\'BAD ALL TAB\')">Tất cả</a>'
        + preview_thread(290)
    )
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, AsyncMock(spec=LLMService), dry_run=True) == 0
    assert 'BAD ALL TAB' not in inbox.events


E2EE_URL = 'https://web.facebook.com/messages/e2ee/t/2344602112991829/'
PROFILE_URL = 'https://web.facebook.com/61551939267984/'
E2EE_NAME = 'Trần Thành Đạt'


@pytest.fixture
async def e2ee_chat(inbox):
    """Real E2EE geometry and repeated row scopes, with every tab routed locally."""
    page = inbox.page
    profile: dict[str, Any] = {'html': '<main><button>Nhắn tin</button></main>', 'visits': [], 'action': ''}
    await page.unroute('**/*')

    async def serve(route):
        if route.request.frame.page == page:
            await route.fulfill(body='<html></html>')
            return
        profile['visits'].append(route.request.url)
        if profile['action'] == 'network_error':
            await route.abort('failed')
        else:
            body = '<button>Nhắn tin</button>' if 'external.invalid' in route.request.url else profile['html']
            await route.fulfill(body=body, content_type='text/html; charset=utf-8')

    await page.context.route('**/*', serve)
    await page.goto(E2EE_URL)
    await page.set_content('''
        <style>
          main { position:absolute; left:360px; width:889px; top:0; }
          [data-scope=messages_table] { width:100%; padding:8px 0; }
          [data-scope=messages_table] [dir=auto] { display:inline-block; margin-left:79px; max-width:244px; }
        </style>
        <nav role="navigation"><a role="link" href="/999/">Tài khoản khác</a></nav>
        <main role="main">
          <h3>Cuộc trò chuyện với Trần Thành Đạt</h3>
          <a role="link" href="/help/">Trợ giúp</a>
          <a role="link" href="/messages/t/">Đoạn chat</a>
          <a role="link" href="/privacy/">Được mã hóa đầu cuối</a>
          <div id="identity"><a role="link" href="/61551939267984/">Trần Thành Đạt</a><h3>Trần Thành Đạt</h3></div>
          <a id="profile" role="link" aria-label="Trang cá nhân" href="/61551939267984/">Trang cá nhân</a>
          <h3>Tin nhắn</h3>
          <section id="rows">
            <div data-scope="messages_table" aria-label="Lúc 02:30, Đạt: chào bạn"><div dir="auto">chào bạn</div></div>
            <div data-scope="messages_table" aria-label="Lúc 02:31, Bạn đã gửi: Dạ"><div dir="auto">Dạ</div></div>
            <div data-scope="messages_table" aria-label="Lúc 02:32, Đạt: anh xin thông tin phòng trọ"><div dir="auto">anh xin thông tin phòng trọ</div></div>
            <div data-scope="messages_table" aria-label="Lúc 02:33, Đạt: Bình Tân"><div dir="auto">Bình Tân</div></div>
          </section>
          <h3>Soạn</h3><div role="textbox" contenteditable="true"></div>
        </main>
        <script>document.querySelector('[role=textbox]').onkeydown = e => {
          if (e.key==='Enter' && !e.shiftKey) {e.preventDefault();
            console.log('e2ee sent '+e.target.innerText.trim()); e.target.innerText='';}
        };</script>
    ''')
    yield inbox, page.locator('main'), settings.load_selectors()['facebook_messenger'], profile
    await page.context.unroute('**/*', serve)


async def consult_e2ee(worker, chat, db, llm, **kwargs):
    inbox, pane, selectors, _ = chat
    return await worker._consult_messenger_thread(
        db, await db.get(BotSettings, 1), llm, inbox.page, pane, selectors,
        '2344602112991829', E2EE_NAME, False, lambda _: None, recovery=True, **kwargs,
    )


@pytest.mark.parametrize('header', ['link_h3', 'h3', 'prefixed_h3', 'english_h3', 'primary'])
async def test_e2ee_reads_header_and_four_row_scopes_without_grid(e2ee_chat, header):
    from app.workers.messenger_dom import READ_THREAD

    _, pane, selectors, profile = e2ee_chat
    if header != 'link_h3':
        content = {
            'h3': f'<h3>{E2EE_NAME}</h3>',
            'prefixed_h3': f'<h3>Cuộc trò chuyện với {E2EE_NAME}</h3>',
            'english_h3': f'<h3>Conversation with {E2EE_NAME}</h3>',
            'primary': f'<h2>{E2EE_NAME}</h2>',
        }[header]
        await pane.locator('#identity').evaluate('(el, html) => el.innerHTML=html', content)
    result = await pane.evaluate(READ_THREAD, {
        's': selectors, 'request': False, 'key': '2344602112991829', 'tag': False,
    })
    assert result == {
        'name': E2EE_NAME, 'text': 'anh xin thông tin phòng trọ\nBình Tân',
        'ids': ['', ''], 'images': [], 'needs_profile_check': True, 'profile_url': PROFILE_URL,
    }
    assert not profile['visits']


@pytest.mark.parametrize('buttons', [
    '<button>Nhắn tin</button>', '<div role="button" aria-label="Message" style="width:100px;height:30px"></div>',
    '<button>Thêm bạn bè</button><button>Theo dõi</button>',
])
async def test_e2ee_verified_profile_replies_once_and_closes_probe(e2ee_chat, sessions, buttons):
    inbox, _, _, profile = e2ee_chat
    profile['html'] = '<main>' + buttons + '</main>'
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=['Dạ còn ạ'])
    worker = FacebookWorker(inbox)
    async with sessions() as db:
        assert await consult_e2ee(worker, e2ee_chat, db, llm) == 1
        assert await consult_e2ee(worker, e2ee_chat, db, llm) == 0
        assert [(m.role, m.content) for m in await db.scalars(select(Message).order_by(Message.id))] == [
            ('user', 'anh xin thông tin phòng trọ\nBình Tân'), ('assistant', 'Dạ còn ạ'),
        ]
    assert profile['visits'] == [PROFILE_URL]
    assert len(inbox.page.context.pages) == 1
    assert inbox.events.count('e2ee sent Dạ còn ạ') == 1
    assert llm.consult_customer.await_count == 1


@pytest.mark.parametrize('friend_button', [
    '<button>Bạn bè</button>', '<button>Friends with Trần Thành Đạt</button>',
    '<button>Hủy kết bạn với Trần Thành Đạt</button>', '<button aria-label="Unfriend Trần Thành Đạt"></button>',
    '<button aria-label="Bạn bè với Trần Thành Đạt">Nhắn tin</button>',
])
async def test_e2ee_friend_profile_always_blocks_even_with_message_button(e2ee_chat, sessions, friend_button):
    inbox, _, _, profile = e2ee_chat
    profile['html'] = '<main><button>Nhắn tin</button>' + friend_button + '</main>'
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=['Không được gửi'])
    worker = FacebookWorker(inbox)
    async with sessions() as db:
        for _ in range(2):
            assert await consult_e2ee(worker, e2ee_chat, db, llm) == 0
        assert not await db.scalar(select(Message))
    assert profile['visits'] == [PROFILE_URL]
    assert len(inbox.page.context.pages) == 1
    llm.consult_customer.assert_not_awaited()
    assert not any(event.startswith('e2ee sent') for event in inbox.events)


@pytest.mark.parametrize('state', ['network_error', 'login', 'checkpoint', 'no_buttons', 'hidden_buttons', 'external_redirect'])
async def test_e2ee_inconclusive_profile_never_sends_and_closes_probe(e2ee_chat, sessions, state):
    inbox, _, _, profile = e2ee_chat
    if state == 'network_error':
        profile['action'] = state
    elif state == 'login':
        profile['html'] = '<input type="password"><button>Nhắn tin</button>'
    elif state in {'checkpoint', 'external_redirect'}:
        target = '/checkpoint/123' if state == 'checkpoint' else 'https://external.invalid/'
        if state == 'checkpoint':
            profile['html'] = f'<button>Nhắn tin</button><script>history.replaceState({{}}, "", "{target}")</script>'
        else:
            profile['html'] = f'<script>location.replace("{target}")</script>'
    elif state == 'hidden_buttons':
        profile['html'] = '<main><button style="display:none">Nhắn tin</button></main>'
    else:
        profile['html'] = '<main><button>Xem thêm</button></main>'
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=['Không được gửi'])
    async with sessions() as db:
        assert await consult_e2ee(FacebookWorker(inbox), e2ee_chat, db, llm) == 0
        assert not await db.scalar(select(Message))
    assert len(inbox.page.context.pages) == 1
    llm.consult_customer.assert_not_awaited()


@pytest.mark.parametrize('gate', ['outgoing', 'group', 'friend', 'name', 'paused', 'topic', 'dry_run', 'wrong_owner'])
async def test_e2ee_gates_reject_before_opening_profile(e2ee_chat, sessions, gate):
    inbox, pane, _, profile = e2ee_chat
    if gate == 'outgoing':
        await pane.locator('[data-scope=messages_table]').last.evaluate(
            'el => el.setAttribute("aria-label", "Lúc 02:33, You sent: phòng trọ")',
        )
    elif gate in {'group', 'friend'}:
        await pane.evaluate('(el, text) => {const panel=document.createElement("div"); panel.role="status"; panel.textContent=text; el.prepend(panel);}',
                            '4 thành viên' if gate == 'group' else 'Friends on Facebook')
    elif gate == 'name':
        await pane.locator('#identity').evaluate('el => el.innerHTML="<h3>Khách khác</h3>"')
        await pane.locator('h3').first.evaluate('el => el.remove()')
    elif gate == 'topic':
        await pane.locator('#rows').evaluate('el => el.innerHTML=\'<div data-scope="messages_table" aria-label="Lúc 02:33, Đạt: ăn cơm chưa bro"><div dir="auto">ăn cơm chưa bro</div></div>\'')
    elif gate == 'wrong_owner':
        await pane.locator('#rows').evaluate('el => el.setAttribute("data-thread-id", "999")')
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=['Không được gửi'])
    async with sessions() as db:
        if gate == 'paused':
            db.add(Conversation(channel='fb_messenger', external_user_id='2344602112991829', bot_paused=True))
            await db.commit()
        assert await consult_e2ee(FacebookWorker(inbox), e2ee_chat, db, llm, dry_run=gate == 'dry_run') == 0
        assert not await db.scalar(select(Message))
    assert not profile['visits']
    llm.consult_customer.assert_not_awaited()


async def test_e2ee_profile_evidence_is_bound_to_same_link_during_ai(e2ee_chat, sessions):
    inbox, pane, _, profile = e2ee_chat

    async def change_profile(*args, **kwargs):
        await pane.locator('a[href="/61551939267984/"]').evaluate_all(
            'links => links.forEach(el => el.href="/888/")',
        )
        return ConsultationResult(reply_messages=['Không được gửi'])

    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.side_effect = change_profile
    async with sessions() as db:
        assert await consult_e2ee(FacebookWorker(inbox), e2ee_chat, db, llm) == 0
        assert not await db.scalar(select(Message))
    assert profile['visits'] == [PROFILE_URL]
    assert not any(event.startswith('e2ee sent') for event in inbox.events)


async def test_e2ee_relationship_cache_cannot_be_reused_for_changed_profile(e2ee_chat, sessions):
    inbox, pane, _, profile = e2ee_chat
    worker = FacebookWorker(inbox)
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=['Dạ'])
    async with sessions() as db:
        assert await consult_e2ee(worker, e2ee_chat, db, llm) == 1
        await pane.locator('a[href="/61551939267984/"]').evaluate_all('links => links.forEach(a => a.href="/888/")')
        await pane.locator('#rows').evaluate('el => el.insertAdjacentHTML("beforeend", \'<div data-scope="messages_table" data-message-id="new-msg" aria-label="Đạt: giá phòng 4tr còn không"><div dir="auto">giá phòng 4tr còn không</div></div>\')')
        profile['html'] = '<main><button>Nhắn tin</button><button>Bạn bè</button></main>'
        assert await consult_e2ee(worker, e2ee_chat, db, llm) == 0
    assert profile['visits'] == [PROFILE_URL, 'https://web.facebook.com/888/']
    assert inbox.events.count('e2ee sent Dạ') == 1


@pytest.mark.parametrize('target', [
    'https://external.invalid/123/', 'https://web.facebook.com/messages/archived/t/123/',
    'https://web.facebook.com/login/', 'http://web.facebook.com/123/',
    'https://web.facebook.com/profile.php', 'https://web.facebook.com/me/',
    'https://web.facebook.com:8443/123/', 'https://user@web.facebook.com/123/',
])
async def test_e2ee_profile_probe_rejects_unsafe_targets(e2ee_chat, sessions, target):
    inbox, _, selectors, profile = e2ee_chat
    async with sessions() as db:
        result = await FacebookWorker(inbox)._verify_profile_non_friend(
            db, await db.get(BotSettings, 1), inbox.page, selectors, target, '2344602112991829',
        )
        assert result is None
    assert not profile['visits']
    assert len(inbox.page.context.pages) == 1


@pytest.mark.parametrize('layout', ['primary', 'legacy_table', 'primary_legacy_table', 'single_row', 'ambiguous_lists'])
async def test_e2ee_message_container_priority_and_legacy_rows(e2ee_chat, layout):
    from app.workers.messenger_dom import READ_THREAD

    _, pane, selectors, _ = e2ee_chat
    rows = pane.locator('#rows')
    if layout in {'legacy_table', 'primary_legacy_table'}:
        await rows.evaluate('el => {el.querySelectorAll("[data-scope]").forEach(row => {row.removeAttribute("data-scope"); row.setAttribute("role","row");}); el.setAttribute("data-scope","messages_table");}')
    if layout in {'primary', 'primary_legacy_table'}:
        await rows.evaluate('el => {const log=document.createElement("div"); log.role="log"; el.replaceWith(log); log.append(el);}')
    if layout == 'single_row':
        await rows.evaluate('el => el.querySelectorAll("[data-scope]").forEach((row,i) => {if(i<3) row.remove();})')
    elif layout == 'ambiguous_lists':
        await rows.evaluate('el => {el.role="log"; el.insertAdjacentHTML("afterend", "<div role=log>Vùng khác</div>");}')
    result = await pane.evaluate(READ_THREAD, {'s': selectors, 'request': False, 'key': '2344602112991829'})
    if layout == 'ambiguous_lists':
        assert result == {'reason': 'không xác định được vùng tin nhắn'}
    else:
        assert result['name'] == E2EE_NAME
        assert result['text'] == ('Bình Tân' if layout == 'single_row' else 'anh xin thông tin phòng trọ\nBình Tân')
        assert result['needs_profile_check'] is True


@pytest.mark.parametrize('direction', [
    'right', 'center', 'vietnamese_outgoing', 'english_outgoing',
    'outgoing_empty', 'unknown_empty', 'outgoing_sticker',
])
async def test_e2ee_never_treats_outgoing_or_ambiguous_alignment_as_incoming(e2ee_chat, direction):
    from app.workers.messenger_dom import READ_THREAD

    _, pane, selectors, _ = e2ee_chat
    row = pane.locator('[data-scope=messages_table]').last
    if direction in {'outgoing_empty', 'unknown_empty', 'outgoing_sticker'}:
        label = '' if direction == 'unknown_empty' else 'Lúc 02:34, Bạn đã gửi một nhãn dán'
        content = '<img alt="sticker" width="32" height="32">' if direction == 'outgoing_sticker' else ''
        await pane.locator('#rows').evaluate('(el, html) => el.insertAdjacentHTML("beforeend",html)',
                                            f'<div data-scope="messages_table" aria-label="{label}">{content}</div>')
    elif direction in {'right', 'center'}:
        await row.locator('[dir=auto]').evaluate('(el, margin) => el.style.marginLeft=margin',
                                               '650px' if direction == 'right' else '400px')
    else:
        label = 'Lúc 02:33, Bạn: phòng trọ' if direction == 'vietnamese_outgoing' else 'At 02:33, You sent: phòng trọ'
        await row.evaluate('(el, label) => el.setAttribute("aria-label",label)', label)
    assert await pane.evaluate(READ_THREAD, {'s': selectors, 'request': False, 'key': '2344602112991829'}) == {
        'reason': 'tin cuối do mình gửi hoặc không rõ người gửi',
    }


@pytest.mark.parametrize('target', [
    'https://external.invalid/123/', 'https://facebook.com.evil.invalid/123/',
    'https://web.facebook.com/messages/t/123/', 'https://web.facebook.com/help/',
    'https://web.facebook.com/profile.php', 'https://web.facebook.com/me/',
])
async def test_e2ee_does_not_use_unsafe_or_quoted_profile_links(e2ee_chat, target):
    from app.workers.messenger_dom import READ_THREAD

    _, pane, selectors, _ = e2ee_chat
    await pane.locator('#identity').evaluate('(el, name) => el.innerHTML="<h3>"+name+"</h3>"', E2EE_NAME)
    await pane.locator('#profile').evaluate('(el, href) => el.href=href', target)
    await pane.locator('#rows [data-scope]').last.evaluate(
        'el => el.insertAdjacentHTML("beforeend", \'<blockquote><a role="link" aria-label="Trang cá nhân" href="/777/">Trang cá nhân</a></blockquote>\')',
    )
    assert await pane.evaluate(READ_THREAD, {'s': selectors, 'request': False, 'key': '2344602112991829'}) == {
        'reason': 'chưa xác nhận được trạng thái chưa kết bạn',
    }


async def test_e2ee_cached_non_friend_is_rechecked_after_expiry(e2ee_chat, sessions, monkeypatch):
    inbox, _, selectors, profile = e2ee_chat
    clock = [1000.0]
    monkeypatch.setattr('app.workers.facebook_worker.monotonic', lambda: clock[0])
    worker = FacebookWorker(inbox)
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert await worker._verify_profile_non_friend(db, cfg, inbox.page, selectors, PROFILE_URL, '2344602112991829') is True
        profile['html'] = '<main><button>Nhắn tin</button><button>Bạn bè</button></main>'
        clock[0] += 600
        assert await worker._verify_profile_non_friend(db, cfg, inbox.page, selectors, PROFILE_URL, '2344602112991829') is False
    assert profile['visits'] == [PROFILE_URL, PROFILE_URL]
    assert len(inbox.page.context.pages) == 1


async def test_e2ee_profile_network_failure_is_not_cached_as_non_friend(e2ee_chat, sessions):
    inbox, _, _, profile = e2ee_chat
    worker = FacebookWorker(inbox)
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=['Dạ'])
    async with sessions() as db:
        profile['action'] = 'network_error'
        assert await consult_e2ee(worker, e2ee_chat, db, llm) == 0
        profile['action'] = ''
        assert await consult_e2ee(worker, e2ee_chat, db, llm) == 1
    assert profile['visits'] == [PROFILE_URL, PROFILE_URL]
    assert inbox.events.count('e2ee sent Dạ') == 1


async def test_e2ee_friend_banner_appearing_after_profile_check_still_blocks(e2ee_chat, sessions):
    inbox, pane, _, _ = e2ee_chat

    async def become_friends(*args, **kwargs):
        await pane.evaluate('el => el.insertAdjacentHTML("afterbegin", "<div role=status>Friends on Facebook</div>")')
        return ConsultationResult(reply_messages=['Không được gửi'])

    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.side_effect = become_friends
    async with sessions() as db:
        assert await consult_e2ee(FacebookWorker(inbox), e2ee_chat, db, llm) == 0
        assert not await db.scalar(select(Message))
    assert not any(event.startswith('e2ee sent') for event in inbox.events)


async def test_e2ee_read_all_poll_recovers_customer_and_deduplicates(e2ee_chat, recovery_inbox, sessions):
    inbox, pane, _, profile = e2ee_chat
    caption = await pane.inner_html()
    css = await inbox.page.locator('style').inner_text()
    key = '2344602112991829'
    inbox.folders[CHATS] = (
        f'<style>{css}</style><div role="row" data-unread="false"><a href="{E2EE_URL}">'
        f'<strong>{E2EE_NAME}</strong><span data-testid="message-preview">anh xin thông tin phòng trọ</span></a></div>'
        f'<template id="t{key}">{caption}</template>'
    )
    assert recovery_inbox is inbox
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=['Dạ còn ạ'])
    worker = FacebookWorker(inbox)
    async with sessions() as db:
        assert await worker.poll_messenger_inbox(db, llm) == 1
        assert await worker.poll_messenger_inbox(db, llm) == 0
        assert len(list(await db.scalars(select(Message).where(Message.role == 'assistant')))) == 1
    assert profile['visits'] == [PROFILE_URL]
    assert inbox.events.count('send '+key+' Dạ còn ạ') == 1
    assert ARCHIVED not in inbox.visits


async def test_messenger_sends_multiple_replies_even_after_outgoing_bubble_renders(inbox, sessions):
    inbox.folders[CHATS] = thread(301, bubble("phòng trọ còn không?", mid="m-301"))
    original_get_page = inbox.get_page

    async def get_page_with_live_echo(*args, **kwargs):
        page = await original_get_page(*args, **kwargs)
        await page.evaluate("""() => {
            document.addEventListener('keydown', e => {
                if (e.key === 'Enter' && !e.shiftKey && e.target.matches('[role=textbox]')) {
                    const grid = document.querySelector('main [role=grid]');
                    if (grid) {
                        const row = document.createElement('div');
                        row.setAttribute('role', 'row');
                        row.dataset.direction = 'outgoing';
                        row.innerHTML = '<div dir="auto">' + e.target.innerText.trim() + '</div>';
                        grid.appendChild(row);
                    }
                }
            }, true);
        }""")
        return page

    inbox.get_page = get_page_with_live_echo
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(
        reply_messages=["Dạ chào anh/chị ạ", "Anh/chị cho em xin SĐT để hỗ trợ xem phòng nhé"]
    )
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm) == 1
        sent_msgs = list(await db.scalars(select(Message.content).where(Message.role == "assistant").order_by(Message.id)))
        assert sent_msgs == [
            "Dạ chào anh/chị ạ",
            "Anh/chị cho em xin SĐT để hỗ trợ xem phòng nhé",
        ]
    assert [e for e in inbox.events if e.startswith("send")] == [
        "send 301 Dạ chào anh/chị ạ",
        "send 301 Anh/chị cho em xin SĐT để hỗ trợ xem phòng nhé",
    ]


async def test_messenger_timeout_on_one_thread_continues_to_next_and_fast_poll_skips_secondary(inbox, sessions):
    inbox.folders[CHATS] = thread(310, bubble("phòng quận 7 còn ko?")) + thread(311, bubble("phòng thủ đức còn ko?"))
    inbox.folders[REQUESTS] = thread(312, bubble("giá phòng trọ"), "<button>Chấp nhận</button>", unread="")
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.side_effect = [
        TimeoutError("Muse Web không phản hồi"),
        ConsultationResult(reply_messages=["Dạ còn ạ"]),
    ]
    async with sessions() as db:
        assert await FacebookWorker(inbox).poll_messenger_inbox(db, llm, include_secondary=False) == 1
    assert [e for e in inbox.events if e.startswith("send")] == ["send 311 Dạ còn ạ"]
    assert REQUESTS not in inbox.visits and FILTERED not in inbox.visits


@pytest.mark.parametrize("heading,expected_replied,mode", [
    (E2EE_NAME, 1, "main"),
    (E2EE_NAME, 1, "outside_main_verified"),
    (E2EE_NAME, 1, "comet_span_dir_auto"),
    ("Người Khác", 0, "main"),
])
async def test_e2ee_profile_vanity_redirect_verifies_heading(
    e2ee_chat, sessions, heading, expected_replied, mode
):
    inbox, _, _, profile = e2ee_chat
    if mode == "outside_main_verified":
        profile["html"] = (
            f"<title>Facebook</title>"
            f'<script>history.replaceState({{}}, "", "/tran.thanh.dat.demo");</script>'
            f"<header><h1>Thông báo</h1><h1>{heading} Tài khoản đã xác minh</h1></header>"
            f"<main><button>Thêm bạn bè</button><button>Nhắn tin</button></main>"
        )
    elif mode == "comet_span_dir_auto":
        profile["html"] = (
            f"<title>Facebook</title>"
            f'<script>history.replaceState({{}}, "", "/tran.thanh.dat.demo");</script>'
            f'<div style="margin-top:80px"><span dir="auto" style="font-size:32px">{heading}</span></div>'
            f"<main><button>Thêm bạn bè</button><button>Nhắn tin</button></main>"
        )
    else:
        profile["html"] = (
            f'<script>history.replaceState({{}}, "", "/tran.thanh.dat.demo");</script>'
            f"<main><h1>{heading}</h1><button>Thêm bạn bè</button><button>Nhắn tin</button></main>"
        )
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ còn ạ"])
    async with sessions() as db:
        assert await consult_e2ee(FacebookWorker(inbox), e2ee_chat, db, llm) == expected_replied
    assert len(inbox.page.context.pages) == 1


async def test_scan_threads_normalizes_unread_prefix_and_relative_timestamp(inbox):
    from app.workers.messenger_dom import SCAN_THREADS

    await inbox.get_page("facebook", CHATS, channel="chrome")
    await inbox.page.set_content("""
        <nav role="navigation">
          <div role="row"><a href="/messages/e2ee/t/2344602112991829/">
            <strong>Trần Thành Đạt</strong>
            <span data-testid="message-preview">Tin nhắn chưa đọc:anh xin thông tin phòng trọ Thủ Đức · 2 phút</span>
            <span aria-label="Chưa đọc"></span>
          </a></div>
        </nav>
    """)
    s = settings.load_selectors()["facebook_messenger"]
    found = await inbox.page.locator(s["thread_link"]).evaluate_all(
        SCAN_THREADS, {"s": s, "open": None, "unreadTabActive": False, "isRequest": False, "allowRead": False, "limit": 0}
    )
    assert len(found) == 1
    assert found[0]["preview"] == "anh xin thông tin phòng trọ Thủ Đức"


async def test_zalo_greeting_never_opens_personal_preview_but_reaches_confirmed_stranger(sessions, page):
    worker = ZaloWorker(BrowserManager())
    llm = AsyncMock(spec=LLMService)
    llm.consult_customer.return_value = ConsultationResult(reply_messages=["Dạ"])
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        cfg.rental_trigger_keywords = "hi, alo, anh ơi"
        preview = AsyncMock()
        preview.evaluate.return_value = [
            {"name": "Lan", "preview": "anh ơi", "has_unread": True, "center_x": 80, "center_y": 200}
        ]
        assert await worker._process_candidates_in_current_view(preview, db, cfg, llm, {}) == 0
        preview.mouse.click.assert_not_awaited()
        await page.set_content('''<header><span class="header-title">Lan</span><span id="badge"></span></header>
            <div style="position:absolute;left:440px;top:250px">anh ơi</div>
            <div id="richInput" contenteditable="true"></div>''')
        assert await worker._handle_open_chat(page, db, cfg, llm, {}) == 0
        llm.consult_customer.assert_not_awaited()
        await page.locator('#badge').evaluate("el => el.textContent = 'NGƯỜI LẠ'")
        assert await worker._handle_open_chat(page, db, cfg, llm, {}) == 1
        llm.consult_customer.assert_awaited_once()
