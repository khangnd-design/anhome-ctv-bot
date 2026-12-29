"""Cloud boundaries use temporary files, fake Hub storage and local ASGI only."""

import io
import json
import shutil
import sqlite3
import subprocess
import tarfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import yaml
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.config import AppConfig, settings
from app.main import app


@pytest.fixture(autouse=True)
def isolated_cloud_settings(monkeypatch):
    from app.services.admin_auth import login_failures

    for name, value in {
        'dashboard_admin_password': '', 'dashboard_session_secret': '', 'public_base_url': '',
        'hf_token': '', 'hf_state_dataset_repo': '', 'state_encryption_key': '',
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
async def http():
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
    assert (await http.post('/webhook/facebook', json={})).status_code == 200
    assert (await http.get('/webhook/facebook/extra')).status_code == 303


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    from app.services import cloud_state_sync as sync

    root = tmp_path / 'data'
    root.mkdir()
    monkeypatch.setattr(AppConfig, 'data_dir', property(lambda self: root))
    monkeypatch.setattr(settings, 'hf_token', 'hf_fake_private_token')
    monkeypatch.setattr(settings, 'hf_state_dataset_repo', 'test/private-state')
    monkeypatch.setattr(settings, 'state_encryption_key', 'fake passphrase sufficiently long for testing')
    with closing(sqlite3.connect(root / 'anhome_bot.db')) as db, db:
        db.execute('CREATE TABLE sample (value TEXT)')
        db.execute('INSERT INTO sample VALUES (?)', ('private db content',))
    (root / 'images').mkdir()
    (root / 'images' / 'room.png').write_bytes(b'room image')
    profile = root / 'browser_profiles' / 'facebook'
    profile.mkdir(parents=True)
    (profile / 'Cookies').write_bytes(b'private cookie content')
    for name in [
        'Cache/heavy', 'Code Cache/heavy', 'GPUCache/heavy', 'GrShaderCache/heavy', 'ShaderCache/heavy',
        'Service Worker/CacheStorage/heavy', 'SingletonLock', 'SingletonSocket', 'SingletonCookie', 'debug.log',
    ]:
        path = profile / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'exclude me')
    return sync, root


def test_snapshot_encrypts_sqlite_images_and_profiles_without_caches(cloud, tmp_path):
    sync, root = cloud
    encrypted = tmp_path / 'snapshot.enc'
    sync.create_encrypted_snapshot(root, encrypted, settings.state_encryption_key)
    assert b'private db content' not in encrypted.read_bytes()
    assert b'private cookie content' not in encrypted.read_bytes()
    target = tmp_path / 'restored'
    sync.restore_encrypted_snapshot(encrypted, target, settings.state_encryption_key)
    with closing(sqlite3.connect(target / 'anhome_bot.db')) as db:
        assert db.execute('SELECT value FROM sample').fetchone() == ('private db content',)
    assert (target / 'images/room.png').read_bytes() == b'room image'
    assert (target / 'browser_profiles/facebook/Cookies').read_bytes() == b'private cookie content'
    assert not list(target.rglob('SingletonLock')) and not list(target.rglob('heavy'))
    assert not list(target.rglob('*.log'))


@pytest.mark.parametrize('name', ['../evil', '/evil', 'images/../../evil', 'C:/evil', 'images\\..\\evil'])
def test_restore_rejects_tar_path_traversal_without_partial_writes(cloud, tmp_path, name):
    sync, _ = cloud
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode='w:gz') as archive:
        member = tarfile.TarInfo(name)
        member.size = 4
        archive.addfile(member, io.BytesIO(b'evil'))
    encrypted = tmp_path / 'evil.enc'
    encrypted.write_bytes(sync.encrypt_archive(data.getvalue(), settings.state_encryption_key))
    with pytest.raises(sync.StateSyncError):
        sync.restore_encrypted_snapshot(encrypted, tmp_path / 'target', settings.state_encryption_key)
    assert not (tmp_path / 'evil').exists()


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
    assert (await http.post('/api/cloud/backup-now', headers={'origin': 'https://evil.invalid'})).status_code == 403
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


@pytest.fixture
def hub(cloud, monkeypatch):
    sync, root = cloud
    state: dict[str, Any] = {'content': None, 'private': True, 'uploads': 0, 'downloads': 0, 'creates': []}

    class FakeHub:
        def __init__(self, *, token):
            assert token == 'hf_fake_private_token'

        def create_repo(self, **kwargs):
            state['creates'].append(kwargs)

        def repo_info(self, **kwargs):
            return SimpleNamespace(private=state['private'])

        def upload_file(self, **kwargs):
            assert kwargs['repo_type'] == 'dataset' and kwargs['path_in_repo'] == 'state_snapshot.tar.gz.enc'
            state['content'] = Path(kwargs['path_or_fileobj']).read_bytes()
            state['uploads'] += 1

    def download(**kwargs):
        state['downloads'] += 1
        assert kwargs['repo_type'] == 'dataset' and kwargs['token'] == 'hf_fake_private_token'
        if state['content'] is None:
            from huggingface_hub.errors import RemoteEntryNotFoundError

            # The Hub exposes its own response type across versions. Only this
            # exception boundary is replaced, and the restore logic remains real.
            missing = RemoteEntryNotFoundError.__new__(RemoteEntryNotFoundError)
            Exception.__init__(missing, 'absent')
            raise missing
        path = Path(kwargs['local_dir']) / kwargs['filename']
        path.write_bytes(state['content'])
        return str(path)

    monkeypatch.setattr(sync, 'HfApi', FakeHub)
    monkeypatch.setattr(sync, 'hf_hub_download', download)
    return sync, root, state


async def test_hub_roundtrip_atomic_upload_private_repo_and_no_secrets(hub, caplog):
    sync, root, state = hub
    assert (await sync.backup_state_to_hf())['status'] == 'ok'
    assert state['uploads'] == 1 and state['creates'][0]['private'] is True
    (root / 'anhome_bot.db').unlink()
    (root / 'images/room.png').unlink()
    assert (await sync.restore_state_from_hf())['status'] == 'restored'
    assert (root / 'images/room.png').read_bytes() == b'room image'
    assert (await sync.restore_state_from_hf())['status'] == 'skipped'
    assert state['downloads'] == 1
    assert (await sync.restore_state_from_hf(force=True))['status'] == 'restored'
    assert state['downloads'] == 2
    assert 'hf_fake_private_token' not in caplog.text and settings.state_encryption_key not in caplog.text


async def test_empty_remote_dataset_allows_clean_start_but_wrong_key_stops_restore(hub, monkeypatch):
    sync, root, state = hub
    (root / 'anhome_bot.db').unlink()
    assert (await sync.restore_state_from_hf())['status'] == 'empty'
    state['content'] = b'not a valid archive'
    with pytest.raises(sync.StateSyncError, match='Startup stopped'):
        await sync.restore_state_from_hf()
    assert not (root / 'anhome_bot.db').exists()


async def test_public_dataset_or_sdk_error_never_uploads_or_leaks_secrets(hub, monkeypatch, caplog):
    sync, _, state = hub
    state['private'] = False
    with pytest.raises(sync.StateSyncError):
        await sync.backup_state_to_hf()
    assert state['uploads'] == 0

    def fail():
        raise RuntimeError(settings.hf_token + settings.state_encryption_key)

    monkeypatch.setattr(sync, '_private_api', fail)
    with pytest.raises(sync.StateSyncError) as error:
        await sync.backup_state_to_hf()
    assert settings.hf_token not in str(error.value) + caplog.text
    assert settings.state_encryption_key not in str(error.value) + caplog.text


def test_sqlite_snapshot_includes_committed_wal_and_excludes_uncommitted_data(cloud, tmp_path):
    sync, root = cloud
    with closing(sqlite3.connect(root / 'anhome_bot.db')) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('INSERT INTO sample VALUES (?)', ('committed WAL',))
        db.commit()
        db.execute('INSERT INTO sample VALUES (?)', ('uncommitted',))
        encrypted = tmp_path / 'wal.enc'
        sync.create_encrypted_snapshot(root, encrypted, settings.state_encryption_key)
    sync.restore_encrypted_snapshot(encrypted, tmp_path / 'copy', settings.state_encryption_key)
    with closing(sqlite3.connect(tmp_path / 'copy/anhome_bot.db')) as db:
        assert db.execute('SELECT value FROM sample').fetchall() == [('private db content',), ('committed WAL',)]


def test_fernet_key_and_wrong_passphrase_never_overwrite_existing_database(cloud, tmp_path):
    sync, root = cloud
    encrypted = tmp_path / 'state.enc'
    key = Fernet.generate_key().decode()
    sync.create_encrypted_snapshot(root, encrypted, key)
    target = tmp_path / 'copy'
    sync.restore_encrypted_snapshot(encrypted, target, key)
    original = (target / 'anhome_bot.db').read_bytes()
    with pytest.raises(sync.StateSyncError):
        sync.restore_encrypted_snapshot(encrypted, target, 'wrong key')
    assert (target / 'anhome_bot.db').read_bytes() == original


@pytest.mark.parametrize('kind', [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE])
def test_restore_rejects_links_and_special_files(cloud, tmp_path, kind):
    sync, _ = cloud
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode='w:gz') as archive:
        member = tarfile.TarInfo('images/link')
        member.type = kind
        member.linkname = '../../outside'
        archive.addfile(member)
    encrypted = tmp_path / 'evil.enc'
    encrypted.write_bytes(sync.encrypt_archive(data.getvalue(), settings.state_encryption_key))
    with pytest.raises(sync.StateSyncError):
        sync.restore_encrypted_snapshot(encrypted, tmp_path / 'restored', settings.state_encryption_key)
    assert not (tmp_path / 'restored').exists()


def test_windows_image_paths_rebased_only_in_restored_copy(cloud, tmp_path):
    sync, root = cloud
    source_images = r'D:\GEMINI folder\anhome-ctv-bot\data\images'
    with closing(sqlite3.connect(root / 'anhome_bot.db')) as db, db:
        for table in ['rooms', 'post_queue']:
            db.execute(f'CREATE TABLE {table} (id INTEGER, image_paths_json TEXT)')
            db.execute(f'INSERT INTO {table} VALUES (?,?)', (1, json.dumps([source_images + r'\room.png'])))
    encrypted = tmp_path / 'state.enc'
    # Build the archive from real files and replace only the migration manifest.
    sync.create_encrypted_snapshot(root, encrypted, settings.state_encryption_key)
    decoded = sync._decrypt_archive(encrypted.read_bytes(), settings.state_encryption_key)
    result = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(decoded), mode='r:gz') as source, tarfile.open(fileobj=result, mode='w:gz') as archive:
        for member in source:
            if member.name == 'state_manifest.json':
                body = json.dumps({'images_dir': source_images, 'version': 1}).encode()
                member.size = len(body)
                archive.addfile(member, io.BytesIO(body))
            else:
                archive.addfile(member, source.extractfile(member))
    encrypted.write_bytes(sync.encrypt_archive(result.getvalue(), settings.state_encryption_key))
    target = tmp_path / 'copy'
    sync.restore_encrypted_snapshot(encrypted, target, settings.state_encryption_key)
    with closing(sqlite3.connect(target / 'anhome_bot.db')) as db:
        assert json.loads(db.execute('SELECT image_paths_json FROM rooms').fetchone()[0]) == [str(target / 'images/room.png')]
    with closing(sqlite3.connect(root / 'anhome_bot.db')) as db:
        assert source_images in json.loads(db.execute('SELECT image_paths_json FROM rooms').fetchone()[0])[0]


async def test_backup_endpoint_auth_configuration_and_sanitized_failure(admin, http, monkeypatch):
    from app import main
    from app.services.cloud_state_sync import StateSyncError

    assert (await http.post('/api/cloud/backup-now')).status_code == 401
    await http.post('/login', data={'username': 'admin', 'password': 'fake-password-for-tests'})
    assert (await http.post('/api/cloud/backup-now')).status_code == 409
    monkeypatch.setattr(main, 'cloud_state_configured', lambda: True)
    backup = AsyncMock(return_value={'status': 'ok', 'message': 'saved'})
    monkeypatch.setattr(main, 'backup_state_to_hf', backup)
    assert (await http.post('/api/cloud/backup-now')).json() == {'status': 'ok', 'message': 'saved'}
    backup.side_effect = StateSyncError('secret must not escape')
    response = await http.post('/api/cloud/backup-now')
    assert response.status_code == 502 and 'secret' not in response.text


async def test_cloud_scheduler_registers_interval_only_when_configured(cloud, monkeypatch):
    from app import scheduler

    instance = scheduler.BotScheduler()
    monkeypatch.setattr(instance.scheduler, 'start', lambda: None)
    monkeypatch.setattr(settings, 'cloud_backup_interval_minutes', 37)
    backup = AsyncMock(return_value={'status': 'ok'})
    monkeypatch.setattr(scheduler, 'backup_state_to_hf', backup)
    instance.start()
    job = instance.scheduler.get_job('cloud_state_backup')
    assert job and job.trigger.interval.total_seconds() == 37 * 60
    await instance.job_cloud_state_backup()
    assert backup.await_count == 1
    monkeypatch.setattr(settings, 'hf_token', '')
    await instance.job_cloud_state_backup()
    assert backup.await_count == 1
    other = scheduler.BotScheduler()
    monkeypatch.setattr(other.scheduler, 'start', lambda: None)
    other.start()
    assert other.scheduler.get_job('cloud_state_backup') is None


async def test_lifespan_restores_before_db_and_backs_up_after_browser_close(monkeypatch):
    from app import main

    order = []

    async def restore():
        order.append('restore')

    async def initialize():
        order.append('init')

    async def close():
        order.append('close')

    async def backup():
        order.append('backup')

    monkeypatch.setattr(main, 'restore_state_from_hf', restore)
    monkeypatch.setattr(main, 'init_db', initialize)
    monkeypatch.setattr(main, 'backup_state_to_hf', backup)
    monkeypatch.setattr(main.browser_manager, 'close_all', close)
    monkeypatch.setattr(main.bot_scheduler, 'start', lambda: order.append('start'))
    monkeypatch.setattr(main.bot_scheduler, 'shutdown', lambda: order.append('stop'))
    async with main.lifespan(app):
        order.append('run')
    assert order == ['restore', 'init', 'start', 'run', 'stop', 'close', 'backup']


@pytest.mark.parametrize('mode', ['in_docker', 'public_base_url'])
async def test_cloud_without_admin_password_fails_closed(http, monkeypatch, mode):
    monkeypatch.setattr(settings, mode, True if mode == 'in_docker' else 'https://example.invalid')
    assert (await http.get('/')).status_code == 503
    assert (await http.get('/api/health')).status_code == 200


async def test_new_secrets_never_appear_in_settings_repr_or_dump(monkeypatch):
    for name in ['hf_token', 'state_encryption_key', 'dashboard_admin_password', 'dashboard_session_secret']:
        monkeypatch.setattr(settings, name, 'sentinel-secret-'+name)
    serialized = repr(settings) + json.dumps(settings.model_dump())
    assert 'sentinel-secret' not in serialized


def test_deployment_yaml_parses_and_preserves_safe_network_and_schedule():
    root = Path(__file__).resolve().parents[1]
    compose = yaml.safe_load((root / 'docker-compose.yml').read_text())
    bot = compose['services']['bot']
    assert bot['ports'] == ['127.0.0.1:7860:7860']
    assert bot['volumes'] == ['./data:/app/data']
    # BaseLoader preserves GitHub's YAML 1.2 key "on" as a string.
    workflow = yaml.load((root / '.github/workflows/keep-alive.yml').read_text(), Loader=yaml.BaseLoader)
    assert workflow['on']['schedule'] == [{'cron': '*/20 * * * *'}]
    assert workflow['permissions'] == {'contents': 'read'}
    front_matter = (root / 'README.md').read_text(encoding='utf-8').split('---', 2)[1]
    metadata = yaml.safe_load(front_matter)
    assert metadata['sdk'] == 'docker' and metadata['app_port'] == 7860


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
    assert kwargs.get('args', []) == (['--disable-dev-shm-usage', '--no-sandbox'] if docker else [])


def test_dockerfile_parses_all_instructions_and_uses_non_root_runtime():
    from dockerfile_parse import DockerfileParser

    root = Path(__file__).resolve().parents[1]
    parsed = DockerfileParser(path=str(root), cache_content=True)
    assert parsed.baseimage == 'python:3.11-slim-bookworm'
    assert parsed.envs['IN_DOCKER'] == '1' and parsed.envs['DISPLAY'] == ':99'
    instructions = {entry['instruction']: entry['value'] for entry in parsed.structure}
    assert instructions['USER'] == '1000'
    assert instructions['EXPOSE'] == '7860'
    assert json.loads(instructions['ENTRYPOINT']) == ['/usr/bin/tini', '--', '/app/docker/entrypoint.sh']
    for instruction in parsed.structure:
        assert instruction['instruction'] in {'FROM', 'ENV', 'RUN', 'WORKDIR', 'COPY', 'USER', 'EXPOSE', 'ENTRYPOINT', 'COMMENT'}
    assert '.env' in (root / '.dockerignore').read_text().splitlines()
    assert 'data/' in (root / '.dockerignore').read_text().splitlines()


def test_cloudflare_worker_syntax_and_http_websocket_proxy_behavior():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is needed to execute the Worker runtime test')
    root = Path(__file__).resolve().parents[1]
    source = root / 'deploy/cloudflare-worker.js'
    checked = subprocess.run([node, '--input-type=module', '--check'], input=source.read_text(),
                             capture_output=True, text=True, timeout=15, check=False)
    assert checked.returncode == 0, checked.stderr
    script = r'''
        import assert from 'node:assert/strict';
        import {readFileSync} from 'node:fs';
        const handler = (await import('data:text/javascript;base64,'+Buffer.from(readFileSync(process.argv[1])).toString('base64'))).default;
        const NativeRequest = globalThis.Request;
        globalThis.Request = class extends NativeRequest {
          constructor(input, init) { super(input, init?.body ? {...init,duplex:'half'} : init); }
        };
        let seen;
        globalThis.fetch = async request => {
          seen = request;
          return new Response('ok', {status:200,headers:{'Location':'https://owner-space.hf.space/login'}});
        };
        const env = {HF_SPACE_ORIGIN:'https://owner-space.hf.space'};
        const response = await handler.fetch(new Request('https://ttd0912.ggff.net/api/cloud/backup-now?a=1', {
          method:'POST',body:'payload',headers:{cookie:'admin-session','CF-Connecting-IP':'192.0.2.1'},
        }), env);
        assert.equal(seen.url,'https://owner-space.hf.space/api/cloud/backup-now?a=1');
        assert.equal(seen.headers.get('X-Forwarded-Proto'),'https');
        assert.equal(seen.headers.get('X-Forwarded-Host'),'ttd0912.ggff.net');
        assert.equal(seen.headers.get('cookie'),'admin-session');
        assert.equal(await seen.text(),'payload');
        assert.equal(response.headers.get('Location'),'https://ttd0912.ggff.net/login');
        assert.equal(response.headers.get('cache-control'),'no-store');
        const upgrade = {status:101,webSocket:{sentinel:true}};
        globalThis.fetch = async request => {seen=request; return upgrade;};
        assert.equal(await handler.fetch(new Request('https://ttd0912.ggff.net/vnc/websockify', {
          headers:{Upgrade:'websocket'},
        }),env),upgrade);
        assert.equal(seen.headers.get('Upgrade'),'websocket');
        assert.equal((await handler.fetch(new Request('https://ttd0912.ggff.net/'),{
          HF_SPACE_ORIGIN:'https://external.invalid',
        })).status,503);
        console.log('Worker HTTP, forwarding, redirects and WebSocket PASS');
    '''
    result = subprocess.run([node, '--input-type=module', '-e', script, str(source)],
                            capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == 0, result.stderr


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


def test_restore_removes_stale_sqlite_sidecars_before_database_is_reopened(cloud, tmp_path):
    sync, root = cloud
    encrypted = tmp_path / 'state.enc'
    sync.create_encrypted_snapshot(root, encrypted, settings.state_encryption_key)
    target = tmp_path / 'restored'
    target.mkdir()
    for suffix in ['-wal', '-shm', '-journal']:
        (target / ('anhome_bot.db' + suffix)).write_bytes(b'stale old database state')
    sync.restore_encrypted_snapshot(encrypted, target, settings.state_encryption_key)
    assert not (target / 'anhome_bot.db-wal').exists()
    assert not (target / 'anhome_bot.db-shm').exists()
    assert not (target / 'anhome_bot.db-journal').exists()


def test_restore_rejects_archive_exceeding_size_limit(cloud, tmp_path, monkeypatch):
    sync, root = cloud
    encrypted = tmp_path / 'state.enc'
    sync.create_encrypted_snapshot(root, encrypted, settings.state_encryption_key)
    monkeypatch.setattr(sync, 'MAX_RESTORE_BYTES', 1)
    with pytest.raises(sync.StateSyncError):
        sync.restore_encrypted_snapshot(encrypted, tmp_path / 'restored', settings.state_encryption_key)
    assert not (tmp_path / 'restored').exists()


def test_snapshot_does_not_upload_other_sensitive_data_files(cloud, tmp_path):
    sync, root = cloud
    (root / '.env').write_text('PASSWORD=must-not-archive')
    (root / 'private.txt').write_text('must-not-archive')
    encrypted = tmp_path / 'state.enc'
    sync.create_encrypted_snapshot(root, encrypted, settings.state_encryption_key)
    sync.restore_encrypted_snapshot(encrypted, tmp_path / 'restored', settings.state_encryption_key)
    assert not (tmp_path / 'restored/.env').exists()
    assert not (tmp_path / 'restored/private.txt').exists()


async def test_shutdown_attempts_backup_even_if_browser_close_fails(monkeypatch):
    from app import main

    monkeypatch.setattr(main, 'restore_state_from_hf', AsyncMock())
    monkeypatch.setattr(main, 'init_db', AsyncMock())
    monkeypatch.setattr(main.bot_scheduler, 'start', lambda: None)
    monkeypatch.setattr(main.bot_scheduler, 'shutdown', lambda: None)
    monkeypatch.setattr(main.browser_manager, 'close_all', AsyncMock(side_effect=OSError('browser unavailable')))
    backup = AsyncMock()
    monkeypatch.setattr(main, 'backup_state_to_hf', backup)
    with pytest.raises(OSError):
        async with main.lifespan(app):
            pass
    assert backup.await_count == 1


async def test_dashboard_renders_cloud_buttons_only_when_enabled(admin, http, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.db.database import get_db, init_db

    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        await init_db(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async def database():
            async with factory() as db:
                yield db

        monkeypatch.setitem(app.dependency_overrides, get_db, database)
        await http.post('/login', data={'username': 'admin', 'password': 'fake-password-for-tests'})
        response = await http.get('/')
        assert response.status_code == 200 and 'Đăng xuất' in response.text
        assert 'id="cloud-backup"' not in response.text and '/vnc/vnc.html?' not in response.text
        monkeypatch.setattr(settings, 'novnc_enabled', True)
        for name in ['hf_token', 'hf_state_dataset_repo', 'state_encryption_key']:
            monkeypatch.setattr(settings, name, 'fake-test-value')
        response = await http.get('/')
        assert 'Sao lưu Cloud ngay' in response.text
        assert '/vnc/vnc.html?autoconnect=true&amp;resize=scale&amp;path=vnc/websockify' in response.text
        assert 'fake-test-value' not in response.text
    finally:
        await engine.dispose()


async def test_lifespan_does_not_initialize_empty_db_after_restore_failure(monkeypatch):
    from app import main
    from app.services.cloud_state_sync import StateSyncError

    initialize = AsyncMock()
    monkeypatch.setattr(main, 'restore_state_from_hf', AsyncMock(side_effect=StateSyncError('restore unavailable')))
    monkeypatch.setattr(main, 'init_db', initialize)
    with pytest.raises(StateSyncError):
        async with main.lifespan(app):
            pytest.fail('Startup must stop')
    initialize.assert_not_awaited()


async def test_unconfigured_cloud_never_touches_network(monkeypatch):
    from app.services import cloud_state_sync as sync

    def unexpected(**kwargs):
        pytest.fail('Unconfigured cloud must not contact Hugging Face')

    monkeypatch.setattr(sync, 'HfApi', unexpected)
    assert (await sync.backup_state_to_hf())['status'] == 'disabled'
    assert (await sync.restore_state_from_hf())['status'] == 'disabled'


def test_restore_database_replacement_works_across_docker_volume_boundary(cloud, tmp_path, monkeypatch):
    import errno

    sync, root = cloud
    encrypted = tmp_path / 'state.enc'
    sync.create_encrypted_snapshot(root, encrypted, settings.state_encryption_key)
    original_replace = sync.os.replace

    def replace(source, destination):
        if Path(source).parent != Path(destination).parent:
            raise OSError(errno.EXDEV, 'Cross-device link, as with a mounted /app/data volume')
        return original_replace(source, destination)

    monkeypatch.setattr(sync.os, 'replace', replace)
    target = tmp_path / 'mounted-data'
    sync.restore_encrypted_snapshot(encrypted, target, settings.state_encryption_key)
    with closing(sqlite3.connect(target / 'anhome_bot.db')) as db:
        assert db.execute('SELECT value FROM sample').fetchone() == ('private db content',)
