import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.config import AppConfig, settings
from app.db.database import get_db, init_db
from app.db.models import BotSettings, PostQueue, Room
from app.main import app
from app.scheduler import BotScheduler
from app.services.rental_trigger import matches_rental_trigger
from app.workers.zalo_worker import is_rental_inquiry


@pytest.fixture(autouse=True)
def isolated_vps_settings(monkeypatch):
    from app.services.admin_auth import login_failures

    for name, value in {
        'dashboard_admin_password': '', 'dashboard_session_secret': '', 'app_host': '127.0.0.1',
        'in_docker': False, 'novnc_enabled': False,
    }.items():
        monkeypatch.setattr(settings, name, value)
    login_failures.clear()
    yield
    login_failures.clear()


@pytest.fixture
def admin(monkeypatch):
    monkeypatch.setattr(settings, 'dashboard_admin_username', 'admin')
    monkeypatch.setattr(settings, 'dashboard_admin_password', 'fake-password-for-tests')
    monkeypatch.setattr(settings, 'dashboard_session_secret', 'fake-session-secret')


@pytest.fixture
async def http(database):
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        yield client


async def test_auth_disabled_keeps_local_health_and_unknown_api_accessible(http, monkeypatch):
    monkeypatch.setattr(settings, 'dashboard_admin_password', '')
    assert (await http.get('/api/health')).status_code == 200
    assert (await http.get('/api/does-not-exist')).status_code == 404


@pytest.mark.parametrize('path,expected', [
    ('/', 303), ('/api/private', 401), ('/media/images/a.png', 303),
    ('/vnc/vnc.html', 303), ('/docs', 303), ('/api/health/private', 401),
])
async def test_auth_protects_all_private_paths(admin, http, path, expected):
    response = await http.get(path)
    assert response.status_code == expected
    if expected == 303:
        assert response.headers['location'] == '/login'


async def test_login_signed_cookie_logout_and_tampering(admin, http):
    response = await http.post('/login', data={'username': 'admin', 'password': 'fake-password-for-tests'})
    assert response.status_code == 303
    cookie = response.headers['set-cookie'].lower()
    assert 'httponly' in cookie and 'samesite=lax' in cookie
    assert 'fake-password' not in cookie
    assert (await http.get('/api/does-not-exist')).status_code == 404
    token = http.cookies.get('anhome_admin')
    http.cookies.set('anhome_admin', token + 'tamper')
    assert (await http.get('/api/does-not-exist')).status_code == 401
    http.cookies.clear()
    await http.post('/login', data={'username': 'admin', 'password': 'fake-password-for-tests'})
    response = await http.post('/logout')
    assert response.status_code == 303 and 'max-age=0' in response.headers['set-cookie'].lower()
    assert (await http.get('/api/private')).status_code == 401


async def test_auth_public_allowlist_is_exact(admin, http):
    assert (await http.get('/api/health')).status_code == 200
    assert (await http.post('/api/health')).status_code == 401
    assert (await http.get('/login')).status_code == 200
    assert (await http.post('/webhook/facebook', json={})).status_code == 303
    assert (await http.get('/webhook/facebook/extra')).status_code == 303


async def test_bad_login_rate_limit_does_not_trust_spoofed_forwarded_ip(admin, http, monkeypatch, caplog):
    from app.services import admin_auth

    now = [1000.0]
    monkeypatch.setattr(admin_auth.time, 'monotonic', lambda: now[0])
    for i in range(10):
        response = await http.post('/login', data={'username': 'admin', 'password': 'wrong-secret'},
                                   headers={'x-forwarded-for': f'10.0.0.{i}'})
        assert response.status_code == 401
    assert (await http.post('/login', data={'username': 'admin', 'password': 'fake-password-for-tests'})).status_code == 429
    now[0] += 301
    assert (await http.post('/login', data={'username': 'admin', 'password': 'fake-password-for-tests'})).status_code == 303
    assert 'wrong-secret' not in caplog.text and 'fake-password-for-tests' not in caplog.text


@pytest.mark.parametrize('base,headers', [('https://test', {}), ('http://test', {'x-forwarded-proto': 'https'})])
async def test_login_marks_cookie_secure_on_https_or_forwarded_https(admin, base, headers):
    async with AsyncClient(transport=ASGITransport(app=app), base_url=base) as client:
        response = await client.post('/login', data={'username': 'admin', 'password': 'fake-password-for-tests'}, headers=headers)
        assert 'secure' in response.headers['set-cookie'].lower()


async def test_cookie_expiry_password_change_and_csrf_rejected(admin, http, monkeypatch):
    from app.services import admin_auth

    now = [1000.0]
    monkeypatch.setattr(admin_auth.time, 'time', lambda: now[0])
    await http.post('/login', data={'username': 'admin', 'password': 'fake-password-for-tests'})
    assert (await http.post('/api/settings', headers={'origin': 'https://evil.invalid'})).status_code == 403
    assert (await http.post('/logout', headers={'sec-fetch-site': 'cross-site'})).status_code == 403
    assert (await http.post('/login', data={}, headers={'origin': 'https://evil.invalid'})).status_code == 403
    now[0] += 13 * 3600
    assert (await http.get('/api/private')).status_code == 401
    await http.post('/login', data={'username': 'admin', 'password': 'fake-password-for-tests'})
    monkeypatch.setattr(settings, 'dashboard_admin_password', 'changed-password')
    assert (await http.get('/api/private')).status_code == 401


async def test_session_fallback_secret_is_stable_and_credentials_support_unicode(admin, http, monkeypatch):
    monkeypatch.setattr(settings, 'dashboard_session_secret', '')
    monkeypatch.setattr(settings, 'dashboard_admin_username', 'quản trị')
    monkeypatch.setattr(settings, 'dashboard_admin_password', 'mật khẩu thử nghiệm')
    assert (await http.post('/login', data={'username': 'quản trị', 'password': 'mật khẩu thử nghiệm'})).status_code == 303
    assert (await http.get('/api/private')).status_code == 404


def test_websocket_auth_and_cross_origin_fail_before_upstream(admin, monkeypatch):
    monkeypatch.setattr(settings, 'novnc_enabled', True)
    client = TestClient(app, follow_redirects=False)  # No lifespan, no production DB or scheduler.
    try:
        with pytest.raises(WebSocketDisconnect) as blocked, client.websocket_connect('/vnc/websockify'):
            pytest.fail('Anonymous WebSocket must be rejected')
        assert blocked.value.code == 1008
        response = client.post('/login', data={'username': 'admin', 'password': 'fake-password-for-tests'})
        assert response.status_code == 303
        with pytest.raises(WebSocketDisconnect) as blocked, client.websocket_connect(
            '/vnc/websockify', headers={'origin': 'https://evil.invalid'},
        ):
            pytest.fail('Cross-origin WebSocket must be rejected')
        assert blocked.value.code == 1008
    finally:
        client.close()


@pytest.mark.parametrize('mode', ['in_docker', 'app_host'])
async def test_vps_without_admin_password_fails_closed(http, monkeypatch, mode):
    monkeypatch.setattr(settings, mode, True if mode == 'in_docker' else '0.0.0.0')
    assert (await http.get('/')).status_code == 503
    assert (await http.get('/api/health')).status_code == 200


async def test_new_secrets_never_appear_in_settings_repr_or_dump(monkeypatch):
    for name in ['dashboard_admin_password', 'dashboard_session_secret']:
        monkeypatch.setattr(settings, name, 'sentinel-secret-'+name)
    serialized = repr(settings) + json.dumps(settings.model_dump())
    assert 'sentinel-secret' not in serialized


def test_deployment_yaml_preserves_loopback_storage_and_restart():
    root = Path(__file__).resolve().parents[1]
    compose = yaml.safe_load((root / 'docker-compose.yml').read_text())
    bot = compose['services']['bot']
    assert bot['ports'] == ['127.0.0.1:8000:8000']
    assert bot['volumes'] == ['./data:/app/data']
    assert bot['shm_size'] == '1gb' and bot['restart'] == 'unless-stopped'
    assert bot['environment']['IN_DOCKER'] == '1'


async def test_novnc_http_proxy_is_loopback_only_and_drops_credentials(admin, http, monkeypatch):
    import httpx

    from app.services import novnc_proxy

    monkeypatch.setattr(settings, 'novnc_enabled', True)
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(200, content=b'noVNC local content', headers={'content-type': 'text/html'})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(novnc_proxy.httpx, 'AsyncClient', lambda **kwargs: real_client(
        transport=httpx.MockTransport(upstream), **kwargs,
    ))
    await http.post('/login', data={'username': 'admin', 'password': 'fake-password-for-tests'})
    response = await http.get('/vnc/vnc.html?path=vnc/websockify', headers={'authorization': 'private'})
    assert response.status_code == 200 and response.content == b'noVNC local content'
    assert str(calls[0].url) == 'http://127.0.0.1:6080/vnc.html?path=vnc%2Fwebsockify'
    assert 'cookie' not in calls[0].headers and 'authorization' not in calls[0].headers
    assert (await http.get('/vnc/http:%2F%2Fevil.invalid')).status_code == 400
    monkeypatch.setattr(settings, 'novnc_enabled', False)
    assert (await http.get('/vnc/vnc.html')).status_code == 404


def test_novnc_websocket_relays_binary_with_admin_session(admin, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager

    from app.services import novnc_proxy

    monkeypatch.setattr(settings, 'novnc_enabled', True)
    destinations = []

    class Peer:
        subprotocol = 'binary'

        def __init__(self):
            self.queue = asyncio.Queue()

        async def send(self, message):
            await self.queue.put(message)

        async def __aiter__(self):
            while True:
                yield await self.queue.get()

    @asynccontextmanager
    async def connect(url, **kwargs):
        destinations.append((url, kwargs['subprotocols']))
        yield Peer()

    monkeypatch.setattr(novnc_proxy, 'connect', connect)
    client = TestClient(app, follow_redirects=False)
    try:
        client.post('/login', data={'username': 'admin', 'password': 'fake-password-for-tests'})
        with client.websocket_connect('/vnc/websockify', subprotocols=['binary'], headers={'origin': 'http://testserver'}) as socket:
            socket.send_bytes(b'RFB binary frame')
            assert socket.receive_bytes() == b'RFB binary frame'
            socket.close()
            assert socket.receive()['type'] == 'websocket.close'
        assert destinations == [('ws://127.0.0.1:6080/websockify', ['binary'])]
    finally:
        client.close()


@pytest.mark.parametrize('platform,chrome,display,docker', [
    ('linux', False, ':99', True), ('win32', True, '', False), ('linux', True, '', False),
])
async def test_browser_launch_preserves_windows_and_supports_linux_container(monkeypatch, tmp_path, platform, chrome, display, docker):
    from app.workers import browser_manager as manager_module

    monkeypatch.setattr(manager_module.sys, 'platform', platform)
    monkeypatch.setattr(manager_module.shutil, 'which', lambda command: '/chrome' if chrome else None)
    monkeypatch.setattr(settings, 'in_docker', docker)
    monkeypatch.setattr(AppConfig, 'browser_profiles_dir', property(lambda self: tmp_path / 'profiles'))
    monkeypatch.setenv('DISPLAY', display)
    page = SimpleNamespace(url='about:blank', is_closed=lambda: False, goto=AsyncMock())
    context = SimpleNamespace(pages=[page])
    launch = AsyncMock(return_value=context)
    manager = manager_module.BrowserManager()
    monkeypatch.setattr(manager, '_ensure_playwright', AsyncMock(return_value=SimpleNamespace(
        chromium=SimpleNamespace(launch_persistent_context=launch),
    )))
    assert await manager.get_page('facebook', 'https://example.invalid', headless=True, channel='chrome') is page
    kwargs = launch.call_args.kwargs
    assert kwargs.get('channel') == ('chrome' if chrome else None)
    assert kwargs['headless'] is (not bool(display))
    flags = set(kwargs['args'])
    assert {'--disable-gpu', '--disable-extensions', '--disable-background-networking',
            '--disable-renderer-backgrounding', '--disable-background-timer-throttling',
            '--disable-ipc-flooding-protection', '--no-first-run', '--no-default-browser-check',
            '--metrics-recording-only', '--mute-audio', '--disable-component-update'} <= flags
    assert ('--no-sandbox' in flags) == docker
    assert ('--disable-dev-shm-usage' in flags) == docker
    leaked = SimpleNamespace(is_closed=lambda: False, close=AsyncMock())
    context.pages.append(leaked)
    assert await manager.get_page('facebook', 'https://example.invalid') is page
    leaked.close.assert_awaited_once()
    launch.assert_awaited_once()


def test_dockerfile_parses_all_instructions_and_uses_non_root_runtime():
    from dockerfile_parse import DockerfileParser

    root = Path(__file__).resolve().parents[1]
    parsed = DockerfileParser(path=str(root), cache_content=True)
    assert parsed.baseimage == 'python:3.11-slim-bookworm'
    assert parsed.envs['IN_DOCKER'] == '1' and parsed.envs['DISPLAY'] == ':99'
    instructions = {entry['instruction']: entry['value'] for entry in parsed.structure}
    assert instructions['USER'] == '1000'
    assert instructions['EXPOSE'] == '8000'
    assert json.loads(instructions['ENTRYPOINT']) == ['/usr/bin/tini', '--', '/app/docker/entrypoint.sh']
    for instruction in parsed.structure:
        assert instruction['instruction'] in {'FROM', 'ENV', 'RUN', 'WORKDIR', 'COPY', 'USER', 'EXPOSE', 'ENTRYPOINT', 'COMMENT'}
    assert '.env' in (root / '.dockerignore').read_text().splitlines()
    assert 'data/' in (root / '.dockerignore').read_text().splitlines()


def test_entrypoint_shell_syntax_when_bash_available():
    root = Path(__file__).resolve().parents[1]
    bash = shutil.which('bash')
    git = shutil.which('git')
    if not bash and git:
        candidate = Path(git).parent.parent / 'bin/bash.exe'
        bash = str(candidate) if candidate.is_file() else None
    if not bash:
        pytest.skip('Bash is needed for the entrypoint syntax check')
    result = subprocess.run([bash, '-n', str(root / 'docker/entrypoint.sh')],
                            capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 0, result.stderr


async def test_dashboard_renders_novnc_only_when_enabled(admin, http, monkeypatch):
    await http.post('/login', data={'username': 'admin', 'password': 'fake-password-for-tests'})
    response = await http.get('/')
    assert response.status_code == 200 and 'Đăng xuất' in response.text
    assert 'id="cloud-backup"' not in response.text and '/vnc/vnc.html?' not in response.text
    monkeypatch.setattr(settings, 'novnc_enabled', True)
    response = await http.get('/')
    assert 'Sao lưu Cloud ngay' not in response.text
    assert '/vnc/vnc.html?autoconnect=true&amp;resize=scale&amp;path=vnc/websockify' in response.text


@pytest.fixture
async def database(monkeypatch):
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        await init_db(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async def local_db():
            async with factory() as db:
                yield db

        monkeypatch.setitem(app.dependency_overrides, get_db, local_db)
        monkeypatch.setattr('app.scheduler.AsyncSessionLocal', factory)
        yield factory
    finally:
        await engine.dispose()


@pytest.mark.parametrize('greeting', ['hi', 'HELLO', 'alo', 'chào bạn', 'chào shop', 'anh ơi',
                                      'chị ơi', 'em ơi', 'bạn ơi', 'hỏi chút', 'hỏi xíu', 'ad ơi'])
def test_greetings_only_trigger_for_verified_strangers(greeting):
    for check in (matches_rental_trigger, is_rental_inquiry):
        assert check(greeting, is_non_friend=True)
        assert not check(greeting, is_non_friend=False)
        assert not check(greeting, is_non_friend=False, is_existing_customer=True)
        for stranger in (True, False):
            assert check('phòng trọ Tân Phú', is_non_friend=stranger)


@pytest.mark.parametrize('host', ['0.0.0.0', '::', '192.0.2.1'])
async def test_external_host_requires_password_before_startup(monkeypatch, host):
    from app import main

    monkeypatch.setattr(settings, 'app_host', host)
    init = AsyncMock(side_effect=AssertionError('DB must remain unopened'))
    monkeypatch.setattr(main, 'init_db', init)
    with pytest.raises(RuntimeError, match='DASHBOARD_ADMIN_PASSWORD'):
        async with main.lifespan(app):
            pytest.fail('Public server started without a password')
    init.assert_not_awaited()


@pytest.mark.parametrize('host', ['127.0.0.1', 'localhost', '::1'])
async def test_loopback_without_password_preserves_local_dashboard(http, monkeypatch, host):
    monkeypatch.setattr(settings, 'app_host', host)
    assert (await http.get('/')).status_code == 200


@pytest.mark.parametrize('base', ['http://192.0.2.1:8000', 'http://127.0.0.1:8000'])
async def test_login_and_logout_at_matching_ip_origin(admin, base):
    async with AsyncClient(transport=ASGITransport(app=app), base_url=base, headers={'origin': base}) as client:
        assert (await client.post('/login', data={'username': 'admin', 'password': 'fake-password-for-tests'})).status_code == 303
        assert (await client.post('/logout')).status_code == 303


async def test_sqlite_pragmas_on_each_connection(tmp_path):
    from app.db.database import create_db_engine

    engine = create_db_engine('sqlite+aiosqlite:///' + (tmp_path / 'local.db').as_posix())
    try:
        async with engine.connect() as first, engine.connect() as second:
            for conn in (first, second):
                assert await conn.scalar(text('PRAGMA journal_mode')) == 'wal'
                assert await conn.scalar(text('PRAGMA busy_timeout')) == 15000
                assert await conn.scalar(text('PRAGMA synchronous')) == 1
                assert await conn.scalar(text('PRAGMA foreign_keys')) == 1
    finally:
        await engine.dispose()


async def test_public_health_counts_only_today_and_open_browsers(admin, http, database, monkeypatch):
    from app.main import browser_manager

    monkeypatch.setattr(browser_manager, '_pages', {
        'zalo': SimpleNamespace(is_closed=lambda: False), 'facebook': SimpleNamespace(is_closed=lambda: True),
    })
    async with database() as db:
        (await db.get(BotSettings, 1)).max_posts_per_day = 11
        db.add(Room(id=1, source_post_id='room'))
        now = datetime.now()
        for status, when in [('posted', now), ('posted', now - timedelta(days=1)), ('approved', None)]:
            db.add(PostQueue(room_id=1, target_group_url='', caption_to_post='private', status=status, posted_at=when))
        await db.commit()
    data = (await http.get('/api/health')).json()
    assert isinstance(data['uptime_seconds'], int) and data['uptime_seconds'] >= 0
    assert data == {
        'status': 'ok', 'service': 'anhome-ctv-bot', 'scheduler_running': False, 'active_browsers': 1,
        'posted_today': 1, 'max_posts_per_day': 11, 'uptime_seconds': data['uptime_seconds'],
    }


async def test_cleanup_only_old_temporary_images(tmp_path, monkeypatch):
    monkeypatch.setattr(AppConfig, 'images_dir', property(lambda self: tmp_path))
    for folder in ('variants', 'incoming', 'rooms'):
        root = tmp_path / folder
        root.mkdir()
        for name in ('old.png', 'old.jpg', 'new.webp', 'notes.txt'):
            file = root / name
            file.write_bytes(b'fixture')
            if name != 'new.webp':
                old = time.time() - 49 * 3600
                os.utime(file, (old, old))
    scheduler = BotScheduler()
    scheduler.start()
    try:
        job = scheduler.scheduler.get_job('cleanup_temp_images')
        assert job.trigger.interval.total_seconds() == 6 * 3600
        await job.func()
    finally:
        scheduler.shutdown()
    for folder in ('variants', 'incoming'):
        assert {p.name for p in (tmp_path / folder).iterdir()} == {'new.webp', 'notes.txt'}
    assert len(list((tmp_path / 'rooms').iterdir())) == 4


async def test_facebook_busy_does_not_delay_zalo(database, monkeypatch):
    scheduler = BotScheduler()
    async with database() as db:
        (await db.get(BotSettings, 1)).auto_reply_fb_messenger = True
        await db.commit()
    fb, zalo = AsyncMock(), AsyncMock()
    monkeypatch.setattr(scheduler.fb_worker, 'poll_messenger_inbox', fb)
    monkeypatch.setattr(scheduler.zalo_worker, 'poll_zalo_messages', zalo)
    async with scheduler.fb_worker._publish_lock:
        await scheduler.job_poll_messages()
        fb.assert_not_awaited()
    await scheduler.job_poll_messages()
    await scheduler.job_poll_messages()
    assert zalo.await_count == 3 and fb.await_count == 2
    assert 'include_secondary' not in fb.await_args_list[0].kwargs
    assert fb.await_args_list[1].kwargs['include_secondary'] is False


@pytest.mark.parametrize('job', ['job_publish_posts', 'job_scrape_zalo_groups', 'job_sync_and_followup',
                                 'job_keep_alive_nhatrovn', 'job_poll_messages'])
async def test_job_rolls_back_on_database_failure(job, monkeypatch, caplog):
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.get.side_effect = RuntimeError('private database details')
    monkeypatch.setattr('app.scheduler.AsyncSessionLocal', lambda: session)
    await getattr(BotScheduler(), job)()
    session.rollback.assert_awaited_once()
    assert job in caplog.text and 'private database details' not in caplog.text


async def test_dashboard_groups_secondary_actions_and_retains_legacy_settings(http, database):
    from playwright.async_api import async_playwright

    async with database() as db:
        cfg = await db.get(BotSettings, 1)
        cfg.source_fb_groups_json = '["legacy"]'
        cfg.fb_verify_token, cfg.fb_page_access_token = 'legacy-verify', 'legacy-page'
        cfg.auto_post_groups = True
        await db.commit()
    url = 'https://www.facebook.com/groups/123456789/'
    await http.post('/api/settings', data={'target_fb_groups': url, 'source_fb_groups': 'new',
                    'fb_verify_token': 'changed', 'fb_page_access_token': 'changed'})
    await http.post('/api/rooms/manual', data={'raw_caption': 'Studio 4tr', 'target_group_url': url})
    async with database() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg.source_fb_groups_json == '["legacy"]'
        assert (cfg.fb_verify_token, cfg.fb_page_access_token) == ('legacy-verify', 'legacy-page')
        (await db.get(PostQueue, 1)).status = 'pending_approval'
        await db.commit()
    html = (await http.get('/')).text
    assert 'legacy-verify' not in html and 'legacy-page' not in html
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page(offline=True)
            await page.route('**/*', lambda route: route.fulfill(body=''))
            await page.set_content(html)
            assert await page.locator('[data-sync-fb-groups]').count() == 1
            assert await page.locator('#settings [data-sync-fb-groups]').count() == 1
            assert await page.locator('#posts a[href="#settings"]').count() >= 2
            for name in ('source_fb_groups', 'fb_verify_token', 'fb_page_access_token'):
                assert await page.locator(f'[name="{name}"]').count() == 0
            assert not await page.locator('[name="ollama_model"]').is_visible()
            await page.locator('#settings details summary').click()
            assert await page.locator('[name="openai_model"]').is_visible()
            row = page.locator('#posts tbody tr').first
            for action in ('publish-now', 'toggle-sold-out', 'delete'):
                assert await row.locator(f'form[action$="/{action}"] button').is_visible()
            assert not await row.locator('[data-dry-run]').is_visible()
            await row.locator('summary').click()
            assert await row.locator('[data-dry-run]').is_visible()
            for action in ('approve', 'skip', 'mark-posted'):
                assert await row.locator(f'details form[action$="/{action}"] button').is_visible()
        finally:
            await browser.close()


async def test_lifespan_rotates_logs_and_releases_resources(tmp_path, monkeypatch):
    import logging
    from logging.handlers import RotatingFileHandler
    from unittest.mock import Mock

    from app import main

    monkeypatch.setattr(AppConfig, 'data_dir', property(lambda self: tmp_path))
    monkeypatch.setattr(main, 'init_db', AsyncMock())
    scheduler = Mock()
    monkeypatch.setattr(main, 'bot_scheduler', scheduler)
    close = AsyncMock()
    monkeypatch.setattr(main.browser_manager, 'close_all', close)
    async with main.lifespan(app):
        scheduler.start.assert_called_once()
        path = tmp_path / 'logs' / 'bot.log'
        handler = next(h for h in logging.getLogger().handlers if isinstance(h, RotatingFileHandler)
                       and Path(h.baseFilename) == path)
        assert handler.maxBytes == 5 * 1024 * 1024 and handler.backupCount == 5
        main.logger.warning('rotation test')
        assert 'rotation test' in path.read_text(encoding='utf-8')
    assert handler not in logging.getLogger().handlers
    scheduler.shutdown.assert_called_once()
    close.assert_awaited_once()


async def test_retired_endpoints_are_not_registered(http):
    assert (await http.post('/webhook/facebook', json={})).status_code == 404
    assert (await http.get('/webhook/facebook')).status_code == 404
    assert (await http.post('/api/cloud/backup-now')).status_code == 404


@pytest.mark.skipif(os.name != 'nt', reason='Windows batch launcher')
@pytest.mark.parametrize('watchdog', [True, False])
def test_windows_launcher_uses_env_and_recovers_from_crash(tmp_path, watchdog):
    import sys

    root = Path(__file__).resolve().parents[1]
    for name in ('start.bat', 'start_vps.bat'):
        shutil.copyfile(root / name, tmp_path / name)
    # An isolated launcher with a stub server, no DB, browser or listening socket.
    scripts = tmp_path / '.venv' / 'Scripts'
    scripts.mkdir(parents=True)
    shutil.copyfile(sys.executable, scripts / 'python.exe')
    (tmp_path / '.venv' / 'pyvenv.cfg').write_text(
        'home = ' + sys.base_prefix + '\ninclude-system-site-packages = false\n', encoding='utf-8')
    (tmp_path / 'app').mkdir()
    shutil.copyfile(root / 'app/config.py', tmp_path / 'app/config.py')
    (tmp_path / '.env').write_text('APP_HOST=localhost\nAPP_PORT=9812\n', encoding='utf-8')
    (tmp_path / 'uvicorn.py').write_text('''
from pathlib import Path

def run(app, *, host, port, **kwargs):
    assert app == 'app.main:app'
    log = Path('started')
    with log.open('a') as f:
        print(host, port, file=f)
    if Path('crash').exists():
        Path('crash').unlink()
        raise SystemExit(7)
''', encoding='utf-8')
    if watchdog:
        (tmp_path / 'crash').touch()
    env = {k: v for k, v in os.environ.items() if k.upper() not in ('APP_HOST', 'APP_PORT')}
    env['PYTHONPATH'] = str(Path(sys.executable).parents[1] / 'Lib' / 'site-packages')
    result = subprocess.run(['cmd.exe', '/d', '/c', 'start_vps.bat' if watchdog else 'start.bat'],
                            cwd=tmp_path, capture_output=True, timeout=25, env=env, check=False)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / 'started').read_text().splitlines() == ['localhost 9812'] * (2 if watchdog else 1)
    if watchdog:
        assert '7' in (tmp_path / 'data/logs/watchdog.log').read_text()


async def test_lifespan_holds_single_instance_lock(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from app import main
    from app.services.instance_lock import acquire_instance_lock, release_instance_lock

    monkeypatch.setattr(AppConfig, 'data_dir', property(lambda self: tmp_path))
    monkeypatch.setattr(main, 'init_db', AsyncMock())
    scheduler = Mock()
    monkeypatch.setattr(main, 'bot_scheduler', scheduler)
    monkeypatch.setattr(main.browser_manager, 'close_all', AsyncMock())

    held = acquire_instance_lock(tmp_path / 'bot.lock')
    try:
        with pytest.raises(RuntimeError, match='Another bot instance'):
            async with main.lifespan(app):
                pytest.fail('second instance must not start')
        scheduler.start.assert_not_called()
    finally:
        release_instance_lock(held)

    async with main.lifespan(app):
        scheduler.start.assert_called_once()
    scheduler.shutdown.assert_called_once()
    async with main.lifespan(app):
        pass


@pytest.mark.skipif(os.name != 'nt', reason='Windows batch launcher')
def test_windows_watchdog_halts_on_setup_error_and_repeated_crashes(tmp_path):
    import sys

    root = Path(__file__).resolve().parents[1]
    for name in ('start.bat', 'start_vps.bat'):
        shutil.copyfile(root / name, tmp_path / name)
    scripts = tmp_path / '.venv' / 'Scripts'
    scripts.mkdir(parents=True)
    shutil.copyfile(sys.executable, scripts / 'python.exe')
    (tmp_path / '.venv' / 'pyvenv.cfg').write_text(
        'home = ' + sys.base_prefix + '\ninclude-system-site-packages = false\n', encoding='utf-8')
    (tmp_path / 'app').mkdir()
    shutil.copyfile(root / 'app/config.py', tmp_path / 'app/config.py')
    (tmp_path / '.env').write_text('APP_HOST=localhost\nAPP_PORT=9812\n', encoding='utf-8')
    (tmp_path / 'uvicorn.py').write_text('''
from pathlib import Path

def run(app, *, host, port, **kwargs):
    assert app == 'app.main:app'
    with Path('started').open('a') as f:
        print(host, port, file=f)
    if Path('setup-error').exists():
        raise SystemExit(86)
    if Path('always-crash').exists():
        raise SystemExit(7)
''', encoding='utf-8')
    env = {k: v for k, v in os.environ.items() if k.upper() not in ('APP_HOST', 'APP_PORT')}
    env['PYTHONPATH'] = str(Path(sys.executable).parents[1] / 'Lib' / 'site-packages')

    (tmp_path / 'setup-error').touch()
    setup = subprocess.run(['cmd.exe', '/d', '/c', 'start_vps.bat'], cwd=tmp_path,
                           capture_output=True, timeout=25, env=env, check=False)
    assert setup.returncode == 86, setup.stderr
    assert (tmp_path / 'started').read_text().splitlines() == ['localhost 9812']
    assert 'exit 86' in (tmp_path / 'data/logs/watchdog.log').read_text()

    (tmp_path / 'setup-error').unlink()
    (tmp_path / 'always-crash').touch()
    (tmp_path / 'data/logs/watchdog.log').unlink()
    crash_env = dict(env, WATCHDOG_MAX_FAILS='2', WATCHDOG_BASE_DELAY='1')
    crash = subprocess.run(['cmd.exe', '/d', '/c', 'start_vps.bat'], cwd=tmp_path,
                           capture_output=True, timeout=25, env=crash_env, check=False)
    assert crash.returncode == 1, crash.stderr
    assert len((tmp_path / 'started').read_text().splitlines()) == 3
    log = (tmp_path / 'data/logs/watchdog.log').read_text()
    assert 'fails=2/2' in log and 'halted' in log


def _isolated_windows_launcher(tmp_path):
    import sys

    root = Path(__file__).resolve().parents[1]
    for name in ('start.bat', 'start_vps.bat'):
        shutil.copyfile(root / name, tmp_path / name)
    scripts = tmp_path / '.venv' / 'Scripts'
    scripts.mkdir(parents=True)
    shutil.copyfile(sys.executable, scripts / 'python.exe')
    (tmp_path / '.venv' / 'pyvenv.cfg').write_text(
        'home = ' + sys.base_prefix + '\ninclude-system-site-packages = false\n', encoding='utf-8')
    (tmp_path / 'app/services').mkdir(parents=True)
    shutil.copyfile(root / 'app/config.py', tmp_path / 'app/config.py')
    shutil.copyfile(root / 'app/services/instance_lock.py', tmp_path / 'app/services/instance_lock.py')
    env = {k: v for k, v in os.environ.items() if k.upper() not in {
        'APP_HOST', 'APP_PORT', 'DASHBOARD_ADMIN_PASSWORD', 'IN_DOCKER'
    }}
    env.update(PYTHONPATH=str(Path(sys.executable).parents[1] / 'Lib' / 'site-packages'),
               WATCHDOG_MAX_FAILS='2', WATCHDOG_BASE_DELAY='0')
    return root, env


@pytest.mark.skipif(os.name != 'nt', reason='Windows batch launcher')
def test_windows_watchdog_stops_on_missing_external_host_password(tmp_path):
    _, env = _isolated_windows_launcher(tmp_path)
    (tmp_path / '.env').write_text(
        'APP_HOST=0.0.0.0\nAPP_PORT=9812\nDASHBOARD_ADMIN_PASSWORD=\n', encoding='utf-8')
    (tmp_path / 'uvicorn.py').write_text(
        "from pathlib import Path\ndef run(*args, **kwargs): Path('started').touch()\n", encoding='utf-8')
    result = subprocess.run(['cmd.exe', '/d', '/c', 'start_vps.bat'], cwd=tmp_path,
                            capture_output=True, timeout=20, env=env, check=False)
    assert result.returncode == 86, result.stderr
    assert not (tmp_path / 'started').exists()
    assert 'exit 86' in (tmp_path / 'data/logs/watchdog.log').read_text()


@pytest.mark.skipif(os.name != 'nt', reason='Windows batch launcher')
def test_windows_duplicate_watchdog_preserves_active_instance(tmp_path):
    from app.services.instance_lock import acquire_instance_lock, release_instance_lock

    root, env = _isolated_windows_launcher(tmp_path)
    (tmp_path / '.env').write_text('APP_HOST=localhost\nAPP_PORT=9812\n', encoding='utf-8')
    (tmp_path / 'data/browser_profiles').mkdir(parents=True)
    (tmp_path / 'uvicorn.py').write_text(
        "from pathlib import Path\nfrom app.services.instance_lock import acquire_instance_lock\n"
        "def run(*args, **kwargs):\n"
        "    with Path('started').open('a') as f: f.write('attempt\\n')\n"
        "    acquire_instance_lock(Path('data/bot.lock'))\n", encoding='utf-8')
    wrapper = tmp_path / 'scripts' / 'cleanup_orphan_browsers.ps1'
    wrapper.parent.mkdir()
    cleanup = str(root / 'scripts/cleanup_orphan_browsers.ps1').replace("'", "''")
    python = str(tmp_path / '.venv/Scripts/python.exe').replace("'", "''")
    probe = (
        'from pathlib import Path; from app.services.instance_lock import acquire_instance_lock\n'
        "try:\n    acquire_instance_lock(Path('data/bot.lock'))\n"
        'except RuntimeError:\n    raise SystemExit(1)\n'
    ).replace("'", "''")
    wrapper.write_text(
        "param([string]$ProfileRoot)\n"
        "function Get-CimInstance { [pscustomobject]@{ CommandLine=$ProfileRoot; ProcessId=67890 } }\n"
        "function Stop-Process { param($Id, [switch]$Force, $ErrorAction) "
        "& '" + python + "' -c '" + probe + "' 2>$null; "
        "[IO.File]::WriteAllText((Join-Path (Get-Location) 'browser-killed'), [string]$LASTEXITCODE) }\n"
        "& '" + cleanup + "' -ProfileRoot $ProfileRoot\nexit $LASTEXITCODE\n", encoding='utf-8')
    held = acquire_instance_lock(tmp_path / 'data/bot.lock')
    try:
        result = subprocess.run(['cmd.exe', '/d', '/c', 'start_vps.bat'], cwd=tmp_path,
                                capture_output=True, timeout=25, env=env, check=False)
        assert result.returncode == 86, result.stderr
        assert not (tmp_path / 'browser-killed').exists()
        assert (tmp_path / 'started').read_text().splitlines() == ['attempt']
        with pytest.raises(RuntimeError, match='Another bot instance'):
            acquire_instance_lock(tmp_path / 'data/bot.lock')
    finally:
        release_instance_lock(held)
    # With no running owner, cleanup is allowed and retains the exclusive lock
    # while the simulated process is stopped, preventing a concurrent startup.
    cleaned = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-File', str(wrapper),
                              '-ProfileRoot', str(tmp_path / 'data/browser_profiles')], cwd=tmp_path,
                             capture_output=True, timeout=20, env=env, check=False)
    assert cleaned.returncode == 0, cleaned.stderr
    assert (tmp_path / 'browser-killed').read_text() == '1'
    released = acquire_instance_lock(tmp_path / 'data/bot.lock')
    release_instance_lock(released)
