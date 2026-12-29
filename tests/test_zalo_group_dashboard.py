import asyncio
import json
import socket
from unittest.mock import AsyncMock, Mock

import pytest
import uvicorn
from httpx import ASGITransport, AsyncClient
from playwright.async_api import async_playwright, expect
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.scheduler as scheduler_module
from app.db.database import get_db, init_db
from app.db.models import BotSettings
from app.main import app
from app.scheduler import BotScheduler, bot_scheduler
from app.services.zalo_group_config import load_source_groups


@pytest.fixture
async def sessions(monkeypatch):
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


async def test_source_group_settings_preserve_targets_flags_and_metadata(sessions):
    urls = [f"https://www.facebook.com/groups/{i}/" for i in range(140)]
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        sources = json.loads(cfg.source_zalo_groups_json)
        sources[1]["note"] = "Giữ thông tin nguồn"
        cfg.source_zalo_groups_json = json.dumps(sources, ensure_ascii=False)
        cfg.target_fb_groups_json = json.dumps(urls)
        cfg.auto_post_groups = cfg.auto_reply_fb_messenger = True
        cfg.ctv_phone = "0912345678"
        await db.commit()
        groups = load_source_groups(cfg.source_zalo_groups_json)
        enabled = next(g["key"] for g in groups if g["zone"] == "ha_noi")
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/zalo/group-settings",
            data={
                "zalo_group_scrape_interval_minutes": 21,
                "enabled_group_keys": [enabled],
            },
        )
        assert response.status_code == 303
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        assert cfg.zalo_group_scrape_interval_minutes == 21
        assert not cfg.auto_scrape_zalo_groups
        assert cfg.auto_post_groups and cfg.auto_reply_fb_messenger
        assert json.loads(cfg.target_fb_groups_json) == urls
        assert cfg.ctv_phone == "0912345678"
        stored = json.loads(cfg.source_zalo_groups_json)
        assert [g["url"] for g in stored] == [g["url"] for g in sources]
        assert stored[1]["note"] == "Giữ thông tin nguồn"
        assert [
            g["key"]
            for g in load_source_groups(cfg.source_zalo_groups_json)
            if g["enabled"]
        ] == [enabled]


@pytest.mark.parametrize(
    "fields",
    [
        {"zalo_group_scrape_interval_minutes": 0},
        {"zalo_group_scrape_interval_minutes": 1441},
        {"enabled_group_keys": "unknown"},
    ],
)
async def test_source_group_settings_reject_invalid_input_without_changes(
    sessions, fields
):
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        previous = cfg.source_zalo_groups_json
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/api/zalo/group-settings", data=fields)
        assert response.status_code == 422
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        assert cfg.source_zalo_groups_json == previous
        assert cfg.zalo_group_scrape_interval_minutes == 15


@pytest.mark.parametrize("raw", ["invalid json", "{}", "[123]"])
async def test_malformed_source_configuration_shows_error_and_rejects_save(
    sessions, raw
):
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        cfg.source_zalo_groups_json = raw
        await db.commit()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/")
        assert response.status_code == 200
        assert "Cấu hình group Zalo nguồn không hợp lệ" in response.text
        response = await client.post(
            "/api/zalo/group-settings",
            data={
                "zalo_group_scrape_interval_minutes": 15,
            },
        )
        assert response.status_code == 422
    async with sessions() as db:
        cfg = await db.get(BotSettings, 1)
        assert cfg is not None
        assert cfg.source_zalo_groups_json == raw


async def test_scrape_now_api_returns_detailed_result_without_publishing(
    sessions, monkeypatch
):
    result = {
        "ok": True,
        "imported": 2,
        "duplicates": 3,
        "sold_out": 1,
        "filtered_images": 2,
        "groups": [{"name": "KHU SÀI GÒN", "status": "ok", "imported": 2}],
    }
    worker = AsyncMock()
    worker.scrape_groups.return_value = result
    monkeypatch.setattr(bot_scheduler, "zalo_group_worker", worker, raising=False)
    publish = AsyncMock()
    monkeypatch.setattr(bot_scheduler.fb_worker, "publish_due_posts", publish)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/api/zalo/scrape-groups-now")
    assert response.status_code == 200
    assert response.json() == result
    assert worker.scrape_groups.await_args.kwargs == {"force": True}
    publish.assert_not_awaited()


async def test_scheduler_registers_group_scan_and_respects_pause_and_toggle(
    sessions, monkeypatch
):
    scheduler = BotScheduler()
    registered = Mock(running=False)
    scheduler.scheduler = registered
    scheduler.start()
    job = next(
        call
        for call in registered.add_job.call_args_list
        if call.kwargs.get("id") == "scrape_zalo_groups"
    )
    assert job.args[1] == "interval" and job.kwargs["minutes"] == 1
    assert job.kwargs["max_instances"] == 1
    monkeypatch.setattr(scheduler_module, "AsyncSessionLocal", sessions)
    scrape = AsyncMock()
    scheduler.zalo_group_worker.scrape_groups = scrape
    for enabled, paused in [(False, False), (True, True), (True, False)]:
        async with sessions() as db:
            cfg = await db.get(BotSettings, 1)
            assert cfg is not None
            cfg.auto_scrape_zalo_groups, cfg.emergency_paused = enabled, paused
            await db.commit()
        await scheduler.job_scrape_zalo_groups()
    assert scrape.await_count == 1


async def test_dashboard_group_controls_submit_and_show_scan_result(
    sessions, monkeypatch
):
    started, finish = asyncio.Event(), asyncio.Event()

    async def scrape(_session, *, force=False):
        assert force
        started.set()
        await finish.wait()
        return {
            "ok": True,
            "imported": 2,
            "duplicates": 1,
            "sold_out": 3,
            "filtered_images": 4,
            "groups": [{"name": "KHU SÀI GÒN", "status": "ok", "imported": 2}],
        }

    worker = AsyncMock()
    worker.scrape_groups.side_effect = scrape
    monkeypatch.setattr(bot_scheduler, "zalo_group_worker", worker, raising=False)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        host, port = sock.getsockname()
        origin = f"http://{host}:{port}/"
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        pytest.fail("Test server stopped before startup")
                    await asyncio.sleep(0.01)
            async with async_playwright() as pw:
                browser = await pw.chromium.launch()
                try:
                    page = await browser.new_page()

                    async def serve(route):
                        if route.request.url.startswith(origin):
                            await route.continue_()
                        else:
                            await route.fulfill(status=200, body="")

                    await page.route("**/*", serve)
                    await page.goto(origin)
                    form = page.locator('form[action="/api/zalo/group-settings"]')
                    assert await form.get_by_label(
                        "Tự động quét group Zalo nguồn"
                    ).is_checked()
                    assert await form.get_by_label(
                        "KHU SÀI GÒN", exact=True
                    ).is_checked()
                    assert await form.get_by_label(
                        "KHU HÀ NỘI", exact=True
                    ).is_checked()
                    assert not await form.get_by_label(
                        "KHU THỦ ĐỨC & BÌNH DƯƠNG", exact=True
                    ).is_checked()
                    await form.get_by_label("KHU HÀ NỘI", exact=True).uncheck()
                    await form.get_by_label("Chu kỳ quét (phút)").fill("20")
                    await form.get_by_role("button", name="Lưu cấu hình quét").click()
                    await page.wait_for_url(origin + "#posts")
                    assert not await form.get_by_label(
                        "KHU HÀ NỘI", exact=True
                    ).is_checked()
                    button = page.get_by_role(
                        "button", name="Quét group Zalo ngay", exact=True
                    )
                    await button.click()
                    async with asyncio.timeout(5):
                        await started.wait()
                    assert await button.is_disabled()
                    await button.evaluate("el => el.click()")
                    finish.set()
                    output = page.locator("#zalo-group-scan-result")
                    await expect(output).to_contain_text("2 bài mới")
                    await expect(output).to_contain_text("1 trùng")
                    await expect(output).to_contain_text("3 hết phòng")
                    await expect(output).to_contain_text("4 ảnh hệ thống")
                    await expect(output).to_contain_text("KHU SÀI GÒN")
                    await expect(button).to_be_enabled()
                    assert worker.scrape_groups.await_count == 1
                    assert await page.locator(
                        "input[type=checkbox][name=queue_all_matched]"
                    ).is_checked()
                    await page.route(
                        "**/api/zalo/scrape-groups-now",
                        lambda route: route.fulfill(
                            status=500, body="invalid response"
                        ),
                    )
                    await button.click()
                    await expect(output).to_contain_text("Không nhận được kết quả quét")
                    await expect(output).to_have_attribute("aria-busy", "false")
                    await expect(button).to_be_enabled()
                finally:
                    finish.set()
                    await browser.close()
        finally:
            finish.set()
            server.should_exit = True
            await task
