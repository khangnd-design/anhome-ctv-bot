import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from playwright.async_api import async_playwright
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import AppConfig, settings
from app.db.database import get_db, init_db
from app.db.models import BotSettings, Conversation, PlatformStatus, PostQueue
from app.main import app
from app.services.caption_processor import replace_contact_info, replace_contact_phone
from app.services.llm_provider import LLMService
from app.workers.browser_manager import BrowserManager, DEFAULT_PLATFORM_URLS
from app.workers.nhatrovn_worker import NhatrovnWorker

URL = 'https://quanly.nhatrovn.vn/main/room-sale/init'
ADDRESS = '1047/9/2/3 TỈNH LỘ 43'


@pytest.mark.parametrize('icon', ['☎️', '☎', '📞', '📲'])
@pytest.mark.parametrize('named', [True, False])
def test_contact_in_empty_phone_slot_is_inserted_once(icon, named):
    caption = f'Giá #4TR490\n{icon}\n📍 Tân Phú'
    result = replace_contact_info(caption, '0847952922', 'Khang', replace_name=named)
    contact = 'Khang - 0847952922' if named else '0847952922'
    assert f'{icon} {contact}\n📍 Tân Phú' in result
    assert result.count('0847952922') == 1
    assert replace_contact_info(result, '0847952922', 'Khang', replace_name=named) == result
    assert f'{icon} 0847952922\n' in replace_contact_phone(caption, '0847952922')


def test_contact_appends_at_end_and_recognizes_formatted_ctv_phone():
    assert replace_contact_info('Phòng đẹp', '0847952922', replace_name=False) == 'Phòng đẹp\n\n☎️ 0847952922'
    assert replace_contact_info('Phòng đẹp', '0847952922','Khang') == 'Phòng đẹp\n\n☎️ Khang - 0847952922'
    for existing in ['0847.952.922', '+84 847 952 922']:
        result = replace_contact_info(f'☎️\nSĐT {existing}', '0847952922')
        assert result.count('0847952922') == 1 and result.count('☎') == 1


@pytest.fixture
async def sessions(tmp_path,monkeypatch):
    monkeypatch.setattr(AppConfig,'images_dir',property(lambda self: tmp_path / 'images'))
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    await init_db(engine)
    factory = async_sessionmaker(engine,expire_on_commit=False)
    async def test_db():
        async with factory() as db:
            yield db
    monkeypatch.setitem(app.dependency_overrides,get_db,test_db)
    yield factory
    await engine.dispose()


async def test_default_all_matched_and_explicit_limit_are_preserved(sessions):
    urls = [f'https://www.facebook.com/groups/PhongTroThuDuc{i}/' for i in range(4)]
    async with sessions() as db:
        (await db.get(BotSettings,1)).target_fb_groups_json = json.dumps(urls)
        await db.commit()
    async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test') as client:
        await client.post('/api/rooms/manual',data={'raw_caption':'Phòng Thủ Đức'})
        await client.post('/api/rooms/manual',data={'raw_caption':'Phòng Thủ Đức','queue_all_matched':'false','queue_group_count':2})
        await client.post('/api/rooms/manual',data={'raw_caption':'Phòng Thủ Đức','target_group_url':urls[0]})
        async with sessions() as db:
            posts = list(await db.scalars(select(PostQueue).order_by(PostQueue.id)))
            assert len(posts) == 7
            assert [p.target_group_url for p in posts[:4]] == urls
            assert {p.status for p in posts} == {'pending_approval'}
        home = (await client.get('/')).text
        assert 'name="queue_all_matched" value="true" checked' in home
        assert 'name="queue_all_matched" value="false"' in home
        cases = [
            ({'queue_group_count': 3}, urls[:3]),
            ({'queue_all_matched': 'false'}, urls),
            *[({'queue_all_matched': value, 'queue_group_count': 2}, urls)
              for value in ('true', 'on', '1')],
        ]
        offset = 7
        for fields, expected in cases:
            response = await client.post(
                '/api/rooms/manual', data={'raw_caption': 'Phòng Thủ Đức', **fields}
            )
            assert response.status_code == 303
            async with sessions() as db:
                posts = list(await db.scalars(select(PostQueue).order_by(PostQueue.id)))
                assert [p.target_group_url for p in posts[offset:]] == expected
                offset += len(expected)


def card(code,status='Trống'):
    return f'''<article class="room-card" style="width:700px;min-height:180px">
    <div>{code} - {ADDRESS}</div><p>Địa chỉ: {ADDRESS}, Tam Bình, Thủ Đức</p>
    <div>Giá cho thuê: 2,500,000</div><div>Cọc thuê: HĐ 12 th - cọc 1 th</div>
    <div>Cọc giữ chỗ: 500,000</div><div>Hẹn bổ sung cọc: 30/12/2026</div><div>Hẹn dọn vào: 02/01/2027</div>
    <div>Trạng thái: {status}</div><div>Điện: 3,500/kWh | Nước: 100,000/ng | Wifi: 50,000 | M.giặt: 30,000</div>
    <div>Xe: 100,000 | Thẻ: 50,000 | Quản lý: 150,000 | Phí DV: 100,000</div>
    <div>Phòng: Phòng trọ | Vị trí: Trệt | Diện tích: 20m2 | Toilet: Riêng | Để xe: Chung | Sân phơi: Chung</div>
    <div>Khóa cổng: Vân tay | Giờ giấc: Tự do | SL xe: 2 | SL người: 3</div>
    <button type="button" onclick="this.nextElementSibling.hidden=false;window.expanded++">[Ẩn/hiện nội thất]</button>
    <section hidden><div>Gác: ✓ | Cửa sổ: ✗ | Ban công: Không | Tủ lạnh: Có | Tivi: ✗</div>
    <div>Máy giặt: Chung | Kệ bếp: ✓ | Bồn rửa chén: ✓ | Nước nóng: ✓ | Giường: ✗</div>
    <div>Nệm: ✗ | Tủ quần áo: ✓ | Chung chủ: ✗ | Thang máy: ✗ | Bảo vệ: ✓ | Máy lạnh: ✓ | Giếng trời: ✗</div>
    <div>Nuôi thú cưng: Không | Nhận xe điện: Có | Tiện ích xung quanh: Gần chợ Tam Bình</div></section>
    <button title="Thêm khách" onclick="window.writes++">+ người</button></article>'''


@pytest.fixture
async def room_page(sessions, monkeypatch):
    monkeypatch.setattr('app.workers.nhatrovn_worker.AsyncSessionLocal', sessions)
    monkeypatch.setattr(settings, 'nhatrovn_username', '')
    monkeypatch.setattr(settings, 'nhatrovn_password', '')
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page(offline=True)
        html = '''<label>Tỉnh/Thành phố<select><option>Thành phố Hồ Chí Minh</option></select></label>
        <label>Quận/Huyện<select><option>Thủ Đức</option></select></label>
        <label>Phường/Xã<select><option>Tam Bình</option></select></label>
        <input placeholder="Tìm kiếm"><button onclick="window.searches++">Tìm kiếm</button>
        <script>window.writes=0;window.searches=0;window.expanded=0;</script>'''
        await page.route('**/*',lambda route:route.fulfill(content_type='text/html; charset=utf-8', body=html+card('G19','Hết')+card('G18')+card('G10')))
        manager = BrowserManager()
        manager.get_page=AsyncMock(return_value=page)
        await page.goto(URL)
        yield page,manager
        await browser.close()


@pytest.mark.parametrize('code,expected', [('', 'G18'),('G10','G10'),('G11', None)])
async def test_room_lookup_chooses_exact_code_or_first_available_and_parses_details(room_page,code,expected):
    page,manager=room_page
    data=await NhatrovnWorker(manager).lookup_room_details(f'{code} - {ADDRESS}, Phường Tam Bình, Thủ Đức'.lstrip(' -'))
    assert await page.evaluate('window.writes') == 0
    if not expected:
        assert data is None
        return
    assert data is not None
    assert data['room_code'] == expected and data['price_vnd'] == 2_500_000
    assert data['rental_deposit'] == 'HĐ 12 th - cọc 1 th'
    assert data['holding_deposit'] == '500,000' and data['deposit_due'] == '30/12/2026'
    assert data['move_in_date'] == '02/01/2027' and data['status'] == 'Trống'
    assert data['costs'] == {'electricity':'3,500/kWh','water':'100,000/ng','wifi':'50,000','washing':'30,000',
        'parking':'100,000','access_card':'50,000','management':'150,000','service':'100,000'}
    assert data['specs']['area']=='20m2' and data['specs']['vehicle_limit']=='2' and data['specs']['people_limit']=='3'
    assert data['furnishings']['loft'] is True and data['furnishings']['window'] is False
    assert data['furnishings']['washing_machine'] == 'Chung' and data['furnishings']['air_conditioner'] is True
    assert len(data['furnishings'])==17
    assert data['pets']=='Không' and data['electric_vehicles']=='Có' and data['nearby']=='Gần chợ Tam Bình'
    assert data['source_url'] == URL
    assert await page.locator('input').input_value() == ADDRESS
    assert await page.evaluate('window.expanded') == 1


async def test_passive_prompt_only_uses_system_facts_when_asked():
    backend=AsyncMock()
    backend.generate.return_value='{"reply_messages":["Dạ"]}'
    context={'room_code':'G18','costs':{'electricity':'3,500/kWh'},'pets':'Không'}
    await LLMService(backend).consult_customer([],[], 'Phòng còn không?',room_context=context)
    prompt=backend.generate.await_args.args[0]
    assert '3,500/kWh' in prompt and 'KHÔNG tự động liệt kê' in prompt
    assert 'CHỈ' in prompt and 'không bịa' in prompt.lower()


async def test_lookup_failure_never_breaks_reply_and_cache_is_persistent(sessions,room_page):
    from app.services.room_context import get_passive_room_context
    page,manager=room_page
    async with sessions() as db:
        (await db.get(PlatformStatus,'nhatrovn')).status = 'ready'
        conv=Conversation(channel='zalo',external_user_id='1')
        db.add(conv);await db.flush()
        data=await get_passive_room_context(db,manager,conv,ADDRESS,[],[],None)
        assert data and data['room_code']=='G18'
        await db.commit()
    manager.get_page.reset_mock()
    async with sessions() as db:
        conv=await db.get(Conversation,1)
        data=await get_passive_room_context(db,manager,conv,'Có cho nuôi mèo không?',[],[],None)
        assert data and data['pets']=='Không'
        manager.get_page.assert_not_awaited()
    await page.set_content('<input type="password">')
    assert await NhatrovnWorker(manager).lookup_room_details(ADDRESS) is None
    manager.get_page.side_effect=RuntimeError('Offline')
    assert await NhatrovnWorker(manager).lookup_room_details(ADDRESS) is None


async def test_live_login_route_and_all_defaults_use_correct_sales_url(sessions,monkeypatch):
    from app.workers.browser_manager import browser_manager
    assert AppConfig(_env_file=None).nhatrovn_base_url == URL
    assert settings.nhatrovn_base_url == DEFAULT_PLATFORM_URLS['nhatrovn'] == URL
    assert settings.load_selectors()['nhatrovn']['base_url'] == URL
    opened=AsyncMock(return_value=URL)
    monkeypatch.setattr(browser_manager,'open_login_session',opened)
    async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test') as client:
        response=await client.post('/api/platforms/nhatrovn/login')
    assert response.status_code==303
    opened.assert_awaited_once_with('nhatrovn',url=URL,channel=None)


async def test_legacy_conversation_migration_preserves_existing_data(sessions):
    async with sessions() as db:
        db.add(Conversation(channel='zalo',external_user_id='unchanged'))
        await db.commit()
        engine=db.bind
    async with engine.begin() as connection:
        await connection.execute(text('ALTER TABLE conversations DROP COLUMN room_context_json'))
    await init_db(engine)
    await init_db(engine)
    async with sessions() as db:
        conv=(await db.scalars(select(Conversation))).one()
        assert conv.external_user_id=='unchanged' and conv.room_context_json=='{}'


async def test_code_only_and_unknown_facts_and_icon_furnishings(room_page):
    page,manager=room_page
    await page.route('**/*',lambda route:route.fulfill(content_type='text/html; charset=utf-8',body='<input placeholder="Tìm kiếm"><button>Tìm kiếm</button>'+card('G18').replace('Gác: ✓','Gác: <i class="fa fa-check"></i>').replace('Cửa sổ: ✗','Cửa sổ: <i class="fa fa-times"></i>')))
    data=await NhatrovnWorker(manager).lookup_room_details('G18')
    assert data and data['furnishings']['loft'] is True and data['furnishings']['window'] is False
    from app.services.room_details import parse_room_details
    small=parse_room_details('G18 - 18 Lê Lợi\nTrạng thái: Trống')
    assert 'price_vnd' not in small and small['costs']=={} and small['furnishings']=={}


async def test_images_reference_is_read_then_lookup_is_cached(sessions,room_page):
    from app.services.room_context import get_passive_room_context,room_reference
    assert room_reference('ở 2 người 2 xe, cọc 1 tháng',[])==''
    page,manager=room_page
    backend=AsyncMock()
    backend.generate.return_value=json.dumps({'room_code':'G10','address':ADDRESS})
    llm=LLMService(backend)
    async with sessions() as db:
        (await db.get(PlatformStatus,'nhatrovn')).status='ready'
        conv=Conversation(channel='fb_messenger',external_user_id='1')
        db.add(conv);await db.flush()
        context=await get_passive_room_context(db,manager,conv,'[Khách gửi ảnh căn phòng / ảnh chụp màn hình bài đăng]',[],['screenshot.png'],llm)
        assert context and context['room_code']=='G10'
        assert backend.generate.await_args.kwargs['image_paths']==['screenshot.png']
        await db.commit()
    async with sessions() as db:
        context=await get_passive_room_context(db,manager,await db.get(Conversation,1),'Tiền nước bao nhiêu?',[],[],llm)
        assert context and context['costs']['water']=='100,000/ng'
        assert backend.generate.await_count==1


async def test_region_mismatch_missing_room_and_login_errors_skip_lookup(sessions,room_page):
    from app.services.room_context import get_passive_room_context
    page,manager=room_page
    assert await NhatrovnWorker(manager).lookup_room_details('999/88 Đường Khác') is None
    manager.get_page.reset_mock()
    async with sessions() as db:
        assert await get_passive_room_context(db,manager,None,ADDRESS,[],[],None) is None
        manager.get_page.assert_not_awaited()
        (await db.get(PlatformStatus,'nhatrovn')).status='ready'
        llm=AsyncMock()
        llm.extract_room_reference.side_effect=OSError('unavailable')
        assert await get_passive_room_context(db,manager,None,'[Ảnh]',[],['a.png'],llm) is None


async def test_zalo_passes_cached_system_facts_to_ai_without_another_lookup(sessions,room_page,monkeypatch):
    from app.services.llm_provider import ConsultationResult
    from app.workers.zalo_worker import ZaloWorker
    page,manager=room_page
    await page.set_content('''<header><span class="header-title">Lan</span><span>NGƯỜI LẠ</span></header>
      <div id="message" style="position:absolute;left:440px;top:250px">Phòng 18 Lê Lợi còn không?</div>
      <div id="richInput" contenteditable="true"></div>''')
    facts={'room_code':'G18','costs':{'water':'100,000/ng'},'pets':'Không'}
    lookup=AsyncMock(return_value=facts)
    monkeypatch.setattr(NhatrovnWorker,'lookup_room_details',lookup)
    llm=AsyncMock(spec=LLMService)
    llm.consult_customer.return_value=ConsultationResult(reply_messages=['Dạ'])
    async with sessions() as db:
        cfg=await db.get(BotSettings,1)
        (await db.get(PlatformStatus,'nhatrovn')).status='ready'
        worker=ZaloWorker(manager)
        assert await worker._handle_open_chat(page,db,cfg,llm,{})==1
        await page.locator('#message').evaluate("el=>el.textContent='Nuôi thú cưng được không?'")
        assert await worker._handle_open_chat(page,db,cfg,llm,{})==1
        conv=(await db.scalars(select(Conversation))).one()
        assert json.loads(conv.room_context_json)['pets']=='Không'
    assert lookup.await_count==1
    assert llm.consult_customer.await_args.kwargs['room_context']['costs']['water']=='100,000/ng'


async def test_dashboard_default_checkbox_and_opt_out_submit_real_form(sessions):
    import socket

    import uvicorn

    urls = [f'https://www.facebook.com/groups/PhongTroThuDuc{i}/' for i in range(4)]
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        cfg.target_fb_groups_json = json.dumps(urls)
        await db.commit()

    # Chromium bypasses page.route for redirected requests, so use a loopback server.
    # Disabling lifespan keeps the real scheduler and browser workers stopped.
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        host, port = sock.getsockname()
        origin = f'http://{host}:{port}/'
        server = uvicorn.Server(uvicorn.Config(app, lifespan='off', log_level='error'))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        pytest.fail('Loopback test server stopped before startup')
                    await asyncio.sleep(0.01)
            async with async_playwright() as pw:
                browser = await pw.chromium.launch()
                try:
                    page = await browser.new_page()
                    async def serve(route):
                        if route.request.url.startswith(origin):
                            await route.continue_()
                        else:
                            await route.fulfill(status=200, body='')
                    await page.route('**/*', serve)
                    await page.goto(origin)
                    toggle = page.locator('input[type=checkbox][name=queue_all_matched]')
                    count = page.locator('[name=queue_group_count]')
                    assert await toggle.is_checked() and await count.is_disabled()
                    await toggle.uncheck()
                    assert await count.is_enabled()
                    await count.fill('2')
                    await page.locator('[name=raw_caption]').fill('Phòng ở Thủ Đức')
                    async with page.expect_response(
                        lambda response: response.request.method == 'POST'
                        and response.url == origin + 'api/rooms/manual'
                    ) as submitted:
                        await page.locator('form[action="/api/rooms/manual"] button').click()
                    response = await submitted.value
                    assert response.status == 303 and response.headers['location'] == '/#posts'
                    await page.wait_for_url(origin + '#posts')
                    assert await toggle.is_checked() and await count.is_disabled()
                    async with sessions() as db:
                        posts = list(await db.scalars(select(PostQueue).order_by(PostQueue.id)))
                        assert [post.target_group_url for post in posts] == urls[:2]
                        assert {post.status for post in posts} == {'pending_approval'}
                finally:
                    await browser.close()
        finally:
            server.should_exit = True
            await task
