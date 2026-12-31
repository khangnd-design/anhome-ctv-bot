import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.database import get_db, init_db
from app.db.models import BotSettings, Lead, PlatformStatus, PostQueue, Room
from app.main import app
from app.services.golden_hours import format_golden_hours, next_golden_slot
from app.services.llm_provider import LLMService
from app.workers.facebook_worker import _find_matching_rooms
from app.workers.nhatrovn_worker import (
    NhatrovnWorker,
    extract_nhatrovn_search_terms,
    format_guide_message_for_customer,
    format_nhatrovn_datetime,
    map_nhatrovn_status,
    parse_viewing_card_text,
    score_nhatrovn_room_card,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Khách cọc giữ chỗ", "success"),
        ("Chăm sóc thêm", "viewed_not_closed"),
        ("Khách suy nghĩ thêm", "viewed_not_closed"),
        ("Khách không thuê", "viewed_not_closed"),
        ("Khách không đến xem", "viewed_not_closed"),
        ("Khách hẹn giờ khác", "viewed_not_closed"),
        ("Bỏ cọc", "cancelled"),
        ("Đã nhận", "viewing_scheduled"),
    ],
)
def test_map_nhatrovn_real_statuses(raw, expected):
    assert map_nhatrovn_status(raw) == expected


def test_parse_viewing_card_text_extracts_guide_and_feedback():
    card = (
        "409/40 NGUYỄN TRI PHƯƠNG - 208\n"
        "Họ tên khách: NGUYỄN NHẬT HUY\n"
        "SĐT: 0912345678\n"
        "Giá tư vấn: 4,500,000\n"
        "Người nhận tin: 0342525124 TRẦN NGUYÊN\n"
        "Kết quả: Khách cọc giữ chỗ\n"
        "Ghi chú kết quả: Khách ưng ban công, cọc giữ chỗ 1tr\n"
    )
    info = parse_viewing_card_text(card)
    assert info["customer_phone"] == "0912345678"
    assert info["price_vnd"] == 4_500_000
    assert info["guide_phone"] == "0342525124"
    assert info["guide_name"] == "TRẦN NGUYÊN"
    assert info["raw_status"] == "Khách cọc giữ chỗ"
    assert "cọc giữ chỗ" in info["result_feedback"]


def test_format_guide_message_and_nhatrovn_datetime():
    lead = Lead(
        customer_name="Nam",
        customer_phone="0912345678",
        viewing_date="2026-12-29",
        viewing_time="17:00",
        guide_name="TRẦN NGUYÊN",
        guide_phone="0342525124",
    )
    assert format_nhatrovn_datetime(lead.viewing_date, lead.viewing_time) == "29/12/2026 17:00"
    msg = format_guide_message_for_customer(lead)
    assert "TRẦN NGUYÊN" in msg
    assert "0342525124" in msg
    assert "17:00" in msg


def test_golden_hours_slots():
    assert format_golden_hours(None) == ["00:00", "06:30", "11:45", "20:45"]
    now = datetime(2026, 12, 29, 10, 0, 0)
    s0 = next_golden_slot(now, ["06:30", "11:45", "20:45", "00:00"], slot_index=0)
    s1 = next_golden_slot(now, ["06:30", "11:45", "20:45", "00:00"], slot_index=1)
    s2 = next_golden_slot(now, ["06:30", "11:45", "20:45", "00:00"], slot_index=2)
    assert s0 == datetime(2026, 12, 29, 11, 45)
    assert s1 == datetime(2026, 12, 29, 20, 45)
    assert s2 == datetime(2026, 12, 30, 0, 0)


@pytest.mark.asyncio
async def test_llm_extracts_tips_lum_coc_fields():
    captured_system = ""

    class _MockBackend:
        async def generate(self, system_prompt, user_prompt, image_paths=None):
            nonlocal captured_system
            captured_system = system_prompt
            return json.dumps(
                {
                    "reply_messages": ["Dạ mình qua sau 25 phút nữa nhé để bạn dẫn kịp chạy qua ạ."],
                    "extracted_phone": "0909888777",
                    "extracted_viewing_date": "29/12/2026",
                    "extracted_viewing_time": "17:30",
                    "extracted_area": "Tân Bình",
                    "extracted_exact_location": "61/20 Nhất Chi Mai",
                    "extracted_budget": 3500000,
                    "extracted_occupants": 2,
                    "extracted_vehicles": 2,
                    "extracted_move_in_timeline": "5 ngày",
                    "extracted_pet_status": "Không",
                    "needs_human_handoff": False,
                    "handoff_reason": "",
                },
                ensure_ascii=False,
            )

    svc = LLMService(_MockBackend())
    res = await svc.consult_customer([], [], "Mình ở 2 người 2 xe, 5 ngày nữa dọn vào, qua xem liền được không? 0909888777")
    assert "20-30 phút" in captured_system
    assert "Ở mấy người, mấy xe, khi nào cần phòng" in captured_system
    assert res.extracted_occupants == 2
    assert res.extracted_vehicles == 2
    assert res.extracted_move_in_timeline == "5 ngày"
    assert res.extracted_pet_status == "Không"


@pytest.mark.asyncio
async def test_sold_out_toggle_golden_hours_and_lead_dry_run(tmp_path):
    test_db_url = f"sqlite+aiosqlite:///{(tmp_path / 'v2_test.db').as_posix()}"
    test_engine = create_async_engine(test_db_url, future=True)
    await init_db(target_engine=test_engine)
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Add room with Golden Hours enabled
            resp = await client.post(
                "/api/rooms/manual",
                data={
                    "region": "Hồ Chí Minh",
                    "district": "Tân Bình",
                    "price_vnd": "3500000",
                    "raw_caption": "Phòng 107 - 61/20 Nhất Chi Mai, giá 3tr5",
                    "target_group_url": "https://web.facebook.com/groups/PhongTroThuDuc/",
                    "use_golden_hours": "true",
                },
            )
            assert resp.status_code == 303

            async with session_factory() as s:
                post = await s.get(PostQueue, 1)
                assert post is not None
                assert post.scheduled_at is not None
                assert post.scheduled_at.strftime("%H:%M") in {"06:30", "11:45", "20:45", "00:00"}

            # 2. Toggle room sold-out (😡) -> auto-skips unposted queue item & removes from available rooms
            resp_sold = await client.post("/api/rooms/1/toggle-sold-out")
            assert resp_sold.status_code == 303

            async with session_factory() as s:
                room = await s.get(Room, 1)
                post = await s.get(PostQueue, 1)
                assert room is not None and post is not None
                assert room.status == "sold_out"
                assert post.status == "skipped"
                assert await _find_matching_rooms(s, query_text="Nhất Chi Mai") == []

            # 3. Nhatrovn modal dry-run fills fields without ever clicking submit
            await client.post(
                "/api/leads/manual",
                data={
                    "customer_name": "Anh Tuấn",
                    "customer_phone": "0988777666",
                    "viewing_date": "2026-12-29",
                    "viewing_time": "17:00",
                    "preferred_area": "Tân Bình",
                    "budget_vnd": "3500000",
                    "occupants_count": "2",
                    "vehicles_count": "1",
                    "move_in_timeline": "5 ngày",
                    "pet_status": "Không",
                },
            )

            mock_submit_btn = MagicMock()
            mock_submit_btn.count = AsyncMock(return_value=1)
            mock_submit_btn.is_visible = AsyncMock(return_value=True)
            mock_submit_btn.click = AsyncMock()

            mock_field = MagicMock()
            mock_field.count = AsyncMock(return_value=1)
            mock_field.is_visible = AsyncMock(return_value=True)
            mock_field.fill = AsyncMock()
            mock_field.select_option = AsyncMock()
            mock_field.click = AsyncMock()

            mock_page = MagicMock()
            mock_page.goto = AsyncMock()
            mock_page.wait_for_timeout = AsyncMock()

            def _locator(sel):
                loc = MagicMock()
                if "Chấp nhận" in sel or "submit" in sel:
                    loc.first = mock_submit_btn
                    loc.count = AsyncMock(return_value=1)
                else:
                    loc.first = mock_field
                    loc.count = AsyncMock(return_value=1)
                return loc

            mock_page.locator = _locator
            mock_mgr = MagicMock()
            mock_mgr.get_page = AsyncMock(return_value=mock_page)
            mock_mgr.detect_login_wall = AsyncMock(return_value=False)

            worker = NhatrovnWorker(mock_mgr)
            async with session_factory() as s:
                ok, report = await worker.submit_lead_by_id(s, 1, dry_run=True)
                assert ok is True
                assert report["dry_run"] is True
                assert report["clicked_submit"] is False
                assert report["submit_button_ready"] is True
                assert "customer_phone" in report["filled_fields"]
                assert "occupants_count" in report["filled_fields"]
                mock_submit_btn.click.assert_not_awaited()
                lead = await s.get(Lead, 1)
                assert lead is not None
                assert lead.nhatrovn_status == "pending_approval"
    finally:
        app.dependency_overrides.clear()
        await test_engine.dispose()


def test_extract_nhatrovn_search_terms_and_card_scoring():
    lead = Lead(
        customer_name="Đạt",
        customer_phone="0349555212",
        viewing_date="2026-12-29",
        viewing_time="17:00",
        preferred_area="Thủ Đức",
        room_summary="G18 - 1047/9/2/3 TỈNH LỘ 43, Phường Tam Bình, Thủ Đức",
        budget_vnd=2_500_000,
    )
    terms = extract_nhatrovn_search_terms(lead)
    assert terms["province"] == "Thành phố Hồ Chí Minh"
    assert terms["district"] == "Thủ Đức"
    assert terms["ward"] == "Tam Bình"
    assert terms["room_code"] == "G18"
    assert terms["house_number"] == "1047/9/2/3"
    assert "1047/9/2/3" in terms["street_query"]

    card_target = (
        "G18 - 1047/9/2/3 TỈNH LỘ 43 [Ẩn/hiện]\n"
        "1047/9/2/3 TỈNH LỘ 43, Phường Tam Bình, Thành phố Thủ Đức, Thành phố Hồ Chí Minh\n"
        "Giá cho thuê: 2,500,000\n"
        "Trạng thái: Trống"
    )
    card_wrong = (
        "204 - 101 NGUYỄN SỸ [Ẩn/hiện]\n"
        "101 Nguyễn Sỹ, Phường Tân Quy, Quận 7, Thành phố Hồ Chí Minh\n"
        "Giá cho thuê: 4,000,000\n"
        "Trạng thái: Trống"
    )
    card_sold_out = card_target.replace("Trạng thái: Trống", "Trạng thái: Hết phòng")

    score_ok, title_ok = score_nhatrovn_room_card(card_target, terms)
    score_wrong, _ = score_nhatrovn_room_card(card_wrong, terms)
    score_sold, _ = score_nhatrovn_room_card(card_sold_out, terms)

    assert title_ok == "G18 - 1047/9/2/3 TỈNH LỘ 43"
    assert score_ok >= 200
    assert score_wrong == 0
    assert score_sold == -1


@pytest.mark.asyncio
async def test_nhatrovn_exact_room_search_card_icon_modal_and_fail_closed(tmp_path):
    from playwright.async_api import async_playwright

    test_db_url = f"sqlite+aiosqlite:///{(tmp_path / 'nhatrovn_dom.db').as_posix()}"
    test_engine = create_async_engine(test_db_url, future=True)
    await init_db(target_engine=test_engine)
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    html = """
    <html><body style="font-family:sans-serif;width:1000px">
      <div id="filters">
        <div><label>Tỉnh/Thành phố</label><select id="sel-prov"><option value="">Chọn tất cả</option><option value="hcm">Thành phố Hồ Chí Minh</option></select></div>
        <div><label>Quận/Huyện</label><select id="sel-dist"><option value="">Chọn tất cả</option><option value="td">Thành phố Thủ Đức</option><option value="q7">Quận 7</option></select></div>
        <div><label>Tìm kiếm</label><input id="inp-search" placeholder="Nhập từ khóa tìm kiếm" /></div>
        <button id="btn-search" onclick="window.lastSearch = document.getElementById('inp-search').value">Tìm kiếm</button>
      </div>
      <div id="cards" style="display:flex;gap:16px">
        <div class="room-card" style="position:relative;width:420px;height:220px;border:1px solid #ccc;padding:12px">
          <div>204 - 101 NGUYỄN SỸ [Ẩn/hiện]</div>
          <div>101 Nguyễn Sỹ, Quận 7, Thành phố Hồ Chí Minh</div>
          <div>Giá cho thuê: 4,000,000</div>
          <div>Trạng thái: Trống</div>
          <button style="position:absolute;right:10px;top:10px;width:36px;height:36px" onclick="openModal('204','101 NGUYỄN SỸ')">+👤</button>
        </div>
        <div class="room-card" style="position:relative;width:420px;height:220px;border:1px solid #ccc;padding:12px">
          <div>G18 - 1047/9/2/3 TỈNH LỘ 43 [Ẩn/hiện]</div>
          <div>1047/9/2/3 TỈNH LỘ 43, Phường Tam Bình, Thành phố Thủ Đức, Thành phố Hồ Chí Minh</div>
          <div>Giá cho thuê: 2,500,000</div>
          <div>Trạng thái: Trống</div>
          <button style="position:absolute;right:10px;top:10px;width:36px;height:36px" onclick="openModal('G18','1047/9/2/3 TỈNH LỘ 43')">+👤</button>
        </div>
      </div>
      <div class="modal show" id="lead-modal" style="display:none;border:2px solid #000;padding:16px">
        <h3>THÊM KHÁCH XEM PHÒNG</h3>
        <div id="modal-room"></div>
        <div><label>Tên khách hàng</label><input id="m-name" /></div>
        <div><label>Số điện thoại</label><input id="m-phone" /></div>
        <div><label>Ngày giờ xem</label><input id="m-time" /></div>
        <div><label>Giá tư vấn</label><input id="m-price" value="2500000" /></div>
        <div><label>Nguồn khách hàng</label><select id="m-src"><option>Facebook</option><option>Zalo</option></select></div>
        <div><label>Số người</label><input id="m-occ" /></div>
        <div><label>Số xe</label><input id="m-veh" /></div>
        <div><label>Thời gian ở</label><select id="m-move"><option>Xem xong mới chọn</option><option>5 ngày</option></select></div>
        <div><label>Nuôi thú cưng</label><select id="m-pet"><option>Chưa biết</option><option>Không</option></select></div>
        <div><label>Ghi chú</label><textarea id="m-note"></textarea></div>
        <button id="btn-accept" onclick="window.submitted = {room: window.openedRoom, phone: document.getElementById('m-phone').value, name: document.getElementById('m-name').value}">Chấp nhận</button>
      </div>
      <script>
        window.openedRoom = null;
        window.submitted = false;
        window.lastSearch = '';
        function openModal(code, addr) {
          window.openedRoom = code;
          document.getElementById('modal-room').textContent = code + ' - ' + addr;
          document.getElementById('lead-modal').style.display = 'block';
        }
      </script>
    </body></html>
    """

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1200, "height": 800})
        await page.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html))

        mock_mgr = MagicMock()
        mock_mgr.get_page = AsyncMock(return_value=page)
        mock_mgr.detect_login_wall = AsyncMock(return_value=False)
        worker = NhatrovnWorker(mock_mgr)

        try:
            async with session_factory() as s:
                lead_ok = Lead(
                    customer_name="Nguyễn Văn Đạt",
                    customer_phone="0349555212",
                    viewing_date="2026-12-29",
                    viewing_time="17:00",
                    preferred_area="Thủ Đức",
                    room_summary="G18 - 1047/9/2/3 TỈNH LỘ 43, Phường Tam Bình, Thủ Đức",
                    budget_vnd=2_500_000,
                    lead_source="Zalo",
                    occupants_count=2,
                    vehicles_count=1,
                    move_in_timeline="5 ngày",
                    pet_status="Không",
                    nhatrovn_status="approved",
                )
                lead_missing = Lead(
                    customer_name="Khách Lạ",
                    customer_phone="0909111222",
                    viewing_date="2026-12-29",
                    viewing_time="18:00",
                    preferred_area="Quận 1",
                    room_summary="999/88 Đường Không Tồn Tại",
                    nhatrovn_status="approved",
                )
                s.add_all([lead_ok, lead_missing])
                await s.commit()

                # 1. Dry-run finds exact card G18, opens modal, fills fields, NEVER clicks Chấp nhận
                ok_dry, rep_dry = await worker.submit_lead_by_id(s, lead_ok.id, dry_run=True)
                assert ok_dry is True
                assert rep_dry["matched_room_title"] == "G18 - 1047/9/2/3 TỈNH LỘ 43"
                assert rep_dry["modal_opened"] is True
                assert rep_dry["submit_button_ready"] is True
                assert rep_dry["clicked_submit"] is False
                assert await page.evaluate("window.openedRoom") == "G18"
                assert await page.evaluate("window.submitted") is False
                assert await page.locator("#m-phone").input_value() == "0349555212"
                assert await page.locator("#m-src").input_value() == "Zalo"
                assert await page.locator("#sel-dist").input_value() == "td"

                # 2. Real submit clicks Chấp nhận on exact card G18 and marks lead submitted
                ok_real, rep_real = await worker.submit_lead_by_id(s, lead_ok.id, dry_run=False)
                assert ok_real is True
                assert rep_real["clicked_submit"] is True
                submitted = await page.evaluate("window.submitted")
                assert submitted == {"room": "G18", "phone": "0349555212", "name": "Nguyễn Văn Đạt"}
                await s.refresh(lead_ok)
                assert lead_ok.nhatrovn_status == "submitted"

                # 3. Fail-closed when address does NOT match any card -> never opens modal or submits
                ok_miss, rep_miss = await worker.submit_lead_by_id(s, lead_missing.id, dry_run=False)
                assert ok_miss is False
                assert rep_miss["clicked_submit"] is False
                assert await page.evaluate("window.openedRoom") is None
                assert await page.evaluate("window.submitted") is False
                await s.refresh(lead_missing)
                assert lead_missing.nhatrovn_status == "approved"
        finally:
            await browser.close()
            await test_engine.dispose()


NHATROVN_SALES = "https://quanly.nhatrovn.vn/main/room-sale/init"
NHATROVN_LIST = "https://quanly.nhatrovn.vn/main/customer-viewing/init"


@pytest.fixture
async def nhatrovn_sessions(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.workers.nhatrovn_worker.AsyncSessionLocal", factory)
    monkeypatch.setattr("app.scheduler.AsyncSessionLocal", factory)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
async def nhatrovn_login(monkeypatch):
    from playwright.async_api import async_playwright

    from app.config import settings
    from app.workers.browser_manager import BrowserManager

    selectors = settings.load_selectors()["nhatrovn"]
    config = SimpleNamespace(
        nhatrovn_username="ctv-local",
        nhatrovn_password="test-only-sensitive-value",
        nhatrovn_keepalive_minutes=25,
        nhatrovn_base_url=NHATROVN_SALES,
        load_selectors=lambda: {"nhatrovn": selectors},
    )
    monkeypatch.setattr("app.workers.nhatrovn_worker.settings", config)
    monkeypatch.setattr("app.scheduler.settings", config)
    authenticated_html = """
      <input placeholder="Tìm kiếm"><button>Tìm kiếm</button>
      <article class="room-card" style="width:700px;height:220px">
        <h3>G18 - 18 LÊ LỢI</h3><div>Địa chỉ: 18 LÊ LỢI</div>
        <div>Giá cho thuê: 2,790,000</div><div>Trạng thái: Trống</div>
        <button title="Thêm khách" onclick="document.querySelector('#lead-form').style.display='block'">+ người</button>
      </article>
      <div class="customer-card">SĐT: 0909111222<br>Kết quả: Khách suy nghĩ thêm</div>
      <div id="lead-form" role="dialog" style="display:none">
        <input name="customer_name"><input name="phone"><button>Chấp nhận</button>
      </div>
    """
    state = {"mode": "success", "captcha": "", "remember": "", "username": "username"}
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page(offline=True)
        visits = []

        async def serve(route):
            visits.append(route.request.url)
            if route.request.frame != page.main_frame:
                await route.fulfill(content_type="text/html", body="<html></html>")
                return
            # Every request is fulfilled locally, including fake authentication redirects.
            login_html = f"""
              <form hidden><input name="username"><input type="password"></form>
              <form id="login" action="/login" onsubmit="signIn(event)">
                <input name="{state['username']}" placeholder="Tên đăng nhập">
                <input name="password" type="password">
                <input id="remember" type="checkbox" {state['remember']}>
                <button type="submit">Đăng nhập</button>
                {state['captcha']}
              </form>
            """
            html = """<html><body><script>
              const signedIn = sessionStorage.getItem('authenticated') === 'yes';
              document.write(signedIn ? AUTH_HTML : LOGIN_HTML);
              function signIn(event) {
                event.preventDefault();
                sessionStorage.setItem('attempts', Number(sessionStorage.getItem('attempts') || 0) + 1);
                sessionStorage.setItem('remembered', document.querySelector('#remember').checked);
                sessionStorage.setItem('user', document.querySelector('#login input').value);
                if (MODE === 'success') {
                  sessionStorage.setItem('authenticated', 'yes');
                  setTimeout(() => { location.href = '/main/home'; }, 20);
                }
              }
            </script></body></html>"""
            html = html.replace("AUTH_HTML", json.dumps(authenticated_html))
            html = html.replace("LOGIN_HTML", json.dumps(login_html))
            html = html.replace("MODE", json.dumps(state["mode"]))
            await route.fulfill(content_type="text/html; charset=utf-8", body=html)

        await page.route("**/*", serve)
        manager = BrowserManager()

        async def get_page(platform, target_url=None, headless=None, channel=None):
            assert platform == "nhatrovn"
            assert target_url is not None
            if page.url != target_url:
                await page.goto(target_url)
            return page

        manager.get_page = get_page
        try:
            yield SimpleNamespace(
                page=page, manager=manager, worker=NhatrovnWorker(manager),
                config=config, selectors=selectors, state=state, visits=visits,
            )
        finally:
            await browser.close()


def test_nhatrovn_credentials_load_from_env_without_serializing_password(tmp_path, monkeypatch):
    from app.config import AppConfig

    for key in ("NHATROVN_USERNAME", "NHATROVN_PASSWORD", "NHATROVN_KEEPALIVE_MINUTES"):
        monkeypatch.delenv(key, raising=False)
    env = tmp_path / "local.env"
    env.write_text(
        "NHATROVN_USERNAME=local-user\nNHATROVN_PASSWORD=local-sensitive-value\n"
        "NHATROVN_KEEPALIVE_MINUTES=31\n", encoding="utf-8",
    )
    config = AppConfig(_env_file=env)
    assert getattr(config, "nhatrovn_username", None) == "local-user"
    assert config.nhatrovn_password == "local-sensitive-value"
    assert config.nhatrovn_keepalive_minutes == 31
    assert "local-sensitive-value" not in repr(config)
    assert "local-sensitive-value" not in config.model_dump_json()


@pytest.mark.parametrize("username,remember", [("username", ""), ("phone", "checked")])
async def test_nhatrovn_auto_login_restores_target_and_keeps_password_private(
    nhatrovn_login, nhatrovn_sessions, caplog, username, remember,
):
    portal = nhatrovn_login
    portal.state.update(username=username, remember=remember)
    await portal.page.goto(NHATROVN_SALES)
    async with nhatrovn_sessions() as db:
        assert await portal.worker._ensure_logged_in(db, portal.page, portal.selectors, NHATROVN_SALES)
        status = await db.get(PlatformStatus, "nhatrovn")
        assert status.status == "ready"
        assert "tự động đăng nhập lại" in status.message
        assert portal.config.nhatrovn_password not in status.message + caplog.text
    assert portal.page.url == NHATROVN_SALES
    assert await portal.page.evaluate("sessionStorage.getItem('attempts')") == "1"
    assert await portal.page.evaluate("sessionStorage.getItem('remembered')") == "true"
    assert await portal.page.evaluate("sessionStorage.getItem('user')") == "ctv-local"
    # No customer submission or unrelated browser navigation takes place.
    assert set(portal.visits) <= {NHATROVN_SALES, "https://quanly.nhatrovn.vn/main/home"}


@pytest.mark.parametrize("missing", ["nhatrovn_username", "nhatrovn_password"])
async def test_nhatrovn_missing_credentials_fail_closed(nhatrovn_login, nhatrovn_sessions, missing):
    portal = nhatrovn_login
    setattr(portal.config, missing, "")
    await portal.page.goto(NHATROVN_SALES)
    async with nhatrovn_sessions() as db:
        assert not await portal.worker._ensure_logged_in(db, portal.page, portal.selectors, NHATROVN_SALES)
        assert (await db.get(PlatformStatus, "nhatrovn")).status == "needs_attention"
    assert await portal.page.locator("#login input[type=password]").input_value() == ""
    assert await portal.page.evaluate("sessionStorage.getItem('attempts')") is None


@pytest.mark.parametrize("captcha", [
    '<iframe src="/captcha"></iframe>', '<iframe title="CAPTCHA"></iframe>',
    '<input name="captchaCode">', '<p>Xác minh không phải robot</p>',
])
async def test_nhatrovn_captcha_never_fills_or_submits_credentials(
    nhatrovn_login, nhatrovn_sessions, captcha,
):
    portal = nhatrovn_login
    portal.state["captcha"] = captcha
    await portal.page.goto(NHATROVN_SALES)
    async with nhatrovn_sessions() as db:
        assert not await portal.worker._ensure_logged_in(db, portal.page, portal.selectors, NHATROVN_SALES)
        status = await db.get(PlatformStatus, "nhatrovn")
        assert status.status == "needs_attention" and "CAPTCHA" in status.message
    assert await portal.page.locator("#login input[type=password]").input_value() == ""
    assert await portal.page.evaluate("sessionStorage.getItem('attempts')") is None


async def test_nhatrovn_wrong_password_attempts_login_once(nhatrovn_login, nhatrovn_sessions, caplog):
    portal = nhatrovn_login
    portal.state["mode"] = "wrong-password"
    await portal.page.goto(NHATROVN_SALES)
    async with nhatrovn_sessions() as db:
        assert not await portal.worker._ensure_logged_in(db, portal.page, portal.selectors, NHATROVN_SALES)
        status = await db.get(PlatformStatus, "nhatrovn")
        assert status.status == "needs_attention" and "thất bại" in status.message
        assert portal.config.nhatrovn_password not in status.message + caplog.text
    assert await portal.page.evaluate("sessionStorage.getItem('attempts')") == "1"


async def test_nhatrovn_login_exception_does_not_leak_password(
    nhatrovn_login, nhatrovn_sessions, monkeypatch, caplog,
):
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import Locator

    portal = nhatrovn_login
    original_fill = Locator.fill

    async def fail_password_fill(locator, value, **kwargs):
        if value == portal.config.nhatrovn_password:
            raise PlaywrightError(f"Sensitive driver failure {value}")
        return await original_fill(locator, value, **kwargs)

    monkeypatch.setattr(Locator, "fill", fail_password_fill)
    await portal.page.goto(NHATROVN_SALES)
    async with nhatrovn_sessions() as db:
        assert not await portal.worker._ensure_logged_in(db, portal.page, portal.selectors, NHATROVN_SALES)
        status = await db.get(PlatformStatus, "nhatrovn")
        assert status.status == "needs_attention"
        assert portal.config.nhatrovn_password not in caplog.text + status.message
    assert await portal.page.evaluate("sessionStorage.getItem('attempts')") is None


@pytest.mark.parametrize("operation", ["lookup", "submit_dry_run", "sync"])
async def test_nhatrovn_existing_operations_auto_login(
    nhatrovn_login, nhatrovn_sessions, operation,
):
    portal = nhatrovn_login
    async with nhatrovn_sessions() as db:
        lead = Lead(customer_phone="0909111222", nhatrovn_status="approved", room_summary="18 Lê Lợi")
        db.add(lead)
        await db.commit()
        if operation == "lookup":
            details = await portal.worker.lookup_room_details("G18", session=db)
            assert details and details["room_code"] == "G18"
        elif operation == "sync":
            assert await portal.worker.sync_lead_statuses(db) == 1
            assert lead.nhatrovn_status == "viewed_not_closed"
        else:
            ok, report = await portal.worker.submit_lead_by_id(db, lead.id, dry_run=True)
            assert ok and report["submit_button_ready"]
            assert not report["clicked_submit"]
            assert portal.config.nhatrovn_password not in json.dumps(report)
            assert lead.nhatrovn_status == "approved"
        assert (await db.get(PlatformStatus, "nhatrovn")).status == "ready"
    assert await portal.page.evaluate("sessionStorage.getItem('attempts')") == "1"


async def test_nhatrovn_keepalive_refreshes_existing_session_without_credentials(
    nhatrovn_login, nhatrovn_sessions,
):
    portal = nhatrovn_login
    portal.config.nhatrovn_username = portal.config.nhatrovn_password = ""
    await portal.page.goto(NHATROVN_SALES)
    await portal.page.evaluate("sessionStorage.setItem('authenticated', 'yes')")
    await portal.page.reload()
    async with nhatrovn_sessions() as db:
        assert await portal.worker.keep_alive(db)
    assert portal.visits.count(NHATROVN_SALES) >= 3
    assert await portal.page.evaluate("sessionStorage.getItem('attempts')") is None


@pytest.mark.parametrize("pause_while_waiting", [False, True])
async def test_nhatrovn_keepalive_uses_shared_lock_and_honors_pause(
    nhatrovn_login, nhatrovn_sessions, pause_while_waiting,
):
    portal = nhatrovn_login
    async with nhatrovn_sessions() as db:
        cfg = await db.get(BotSettings, 1)
        cfg.emergency_paused = not pause_while_waiting
        await db.commit()
    async with nhatrovn_sessions() as db:
        if not pause_while_waiting:
            assert not await portal.worker.keep_alive(db)
        else:
            async with portal.manager.nhatrovn_lock:
                task = asyncio.create_task(portal.worker.keep_alive(db))
                await asyncio.sleep(0.03)
                assert not task.done() and not portal.visits
                async with nhatrovn_sessions() as other:
                    (await other.get(BotSettings, 1)).emergency_paused = True
                    await other.commit()
            assert not await task
    assert not portal.visits


@pytest.mark.parametrize("minutes", [25, 31])
async def test_nhatrovn_scheduler_keepalive_interval_and_emergency_pause(
    nhatrovn_login, nhatrovn_sessions, minutes,
):
    from app.scheduler import BotScheduler

    portal = nhatrovn_login
    portal.config.nhatrovn_keepalive_minutes = minutes
    scheduler = BotScheduler()
    scheduler.nhatrovn_worker = portal.worker
    scheduler.start()
    try:
        job = scheduler.scheduler.get_job("keep_alive_nhatrovn")
        assert job is not None
        assert job.trigger.interval.total_seconds() == minutes * 60
        assert job.max_instances == 1 and job.coalesce
        assert {job.id for job in scheduler.scheduler.get_jobs()} == {
            "keep_alive_nhatrovn", "publish_posts", "poll_messages", "sync_followup", "scrape_zalo_groups", "cleanup_temp_images",
        }
        async with nhatrovn_sessions() as db:
            (await db.get(BotSettings, 1)).emergency_paused = True
            await db.commit()
        await job.func()
        assert not portal.visits
        async with nhatrovn_sessions() as db:
            (await db.get(BotSettings, 1)).emergency_paused = False
            await db.commit()
        await job.func()
        assert await portal.page.evaluate("sessionStorage.getItem('attempts')") == "1"
        async with nhatrovn_sessions() as db:
            assert (await db.get(PlatformStatus, "nhatrovn")).status == "ready"
    finally:
        scheduler.shutdown()


async def test_nhatrovn_scheduler_without_credentials_stops_at_login(nhatrovn_login, nhatrovn_sessions):
    from app.scheduler import BotScheduler

    portal = nhatrovn_login
    portal.config.nhatrovn_username = portal.config.nhatrovn_password = ""
    scheduler = BotScheduler()
    scheduler.nhatrovn_worker = portal.worker
    await scheduler.job_keep_alive_nhatrovn()
    async with nhatrovn_sessions() as db:
        assert (await db.get(PlatformStatus, "nhatrovn")).status == "needs_attention"
    assert await portal.page.evaluate("sessionStorage.getItem('attempts')") is None


async def test_nhatrovn_keepalive_browser_failure_is_safe(nhatrovn_login, nhatrovn_sessions, monkeypatch, caplog):
    from playwright.async_api import Error as PlaywrightError

    portal = nhatrovn_login
    async def unavailable(*args, **kwargs):
        raise PlaywrightError("Browser closed")
    monkeypatch.setattr(portal.manager, "get_page", unavailable)
    async with nhatrovn_sessions() as db:
        assert not await portal.worker.keep_alive(db)
        status = await db.get(PlatformStatus, "nhatrovn")
        assert status.status == "needs_attention"
        assert portal.config.nhatrovn_password not in status.message + caplog.text
