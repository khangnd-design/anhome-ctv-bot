import json
import random
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.database import get_db, init_db
from app.db.models import BotSettings, PostQueue
from app.main import app
from app.services.group_router import (
    classify_fb_group,
    clean_scraped_group_title,
    detect_source_zone,
    load_group_meta,
    parse_target_group_lines,
    select_target_groups_for_zone,
    summarize_group_buckets,
)
from app.workers.facebook_worker import FacebookWorker


SAMPLE_GROUPS = [
    ("https://web.facebook.com/groups/PhongTroThuDuc/", ""),
    ("https://web.facebook.com/groups/phongtrothudau1/", ""),
    ("https://web.facebook.com/groups/1001/", "Phòng trọ Dĩ An - Bình Dương"),
    ("https://web.facebook.com/groups/1002/", "Phòng trọ Bình Thạnh - Sài Gòn"),
    ("https://web.facebook.com/groups/1003/", "Cho thuê phòng trọ Quận 7 TPHCM"),
    ("https://web.facebook.com/groups/1004/", "Tìm phòng trọ Cầu Giấy Hà Nội"),
    ("https://web.facebook.com/groups/1005/", "Phòng trọ Hà Nội giá rẻ"),
    ("https://web.facebook.com/groups/1006/", "Phòng trọ Đà Nẵng chính chủ"),
    ("https://web.facebook.com/groups/1007/", "Hội tìm phòng trọ giá rẻ sinh viên"),
    ("https://web.facebook.com/groups/999999999/", ""),  # unknown numeric ID
]


@pytest.mark.parametrize("label", [
    "Thông báo", "Notifications", "Facebook", "Trang chủ", "Home",
    "Bạn hiện không xem được nội dung này", "Nội dung này hiện không hiển thị",
    "Đăng nhập", "Log in", "(12) THÔNG BÁO | Facebook",
])
def test_facebook_ui_labels_are_unknown_and_not_loaded_as_group_names(label):
    url = "https://web.facebook.com/groups/123456/"
    assert clean_scraped_group_title(label) == ""
    assert classify_fb_group(url, label).bucket == "unknown"
    assert classify_fb_group("https://web.facebook.com/groups/PhongTroThuDuc/", label).bucket == "unknown"
    meta = load_group_meta(json.dumps({url: label, "valid": "Phòng trọ Thủ Đức"}))
    assert url not in meta
    assert meta["valid"] == "Phòng trọ Thủ Đức"
    assert clean_scraped_group_title("Thông báo Phòng trọ Thủ Đức") == "Thông báo Phòng trọ Thủ Đức"


@pytest.mark.parametrize("fallback_valid", [False, True])
@pytest.mark.parametrize("slug", ["123456", "PhongTroThuDuc"])
async def test_sync_retries_polluted_group_name_and_rejects_ui_title(fallback_valid, slug):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        await init_db(engine)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        url = f"https://web.facebook.com/groups/{slug}/"
        good_url = "https://web.facebook.com/groups/654321/"
        h1 = MagicMock()
        h1.count = AsyncMock(return_value=1)
        h1.inner_text = AsyncMock(return_value="Thông báo")
        page = MagicMock()
        page.url = url
        page.locator.return_value.first = h1
        page.title = AsyncMock(return_value=("Phòng trọ Hà Nội | Facebook" if fallback_valid else "Notifications | Facebook"))
        manager = MagicMock()
        manager.get_page = AsyncMock(return_value=page)
        manager.detect_login_wall = AsyncMock(return_value=False)
        async with sessions() as db:
            cfg = await db.get(BotSettings, 1)
            assert cfg is not None
            cfg.target_fb_groups_json = json.dumps([url, good_url])
            cfg.target_fb_group_meta_json = json.dumps({url: "Thông báo", good_url: "Phòng trọ Sài Gòn"})
            await db.commit()
            result = await FacebookWorker(manager).sync_target_group_names(db)
            cached = json.loads(cfg.target_fb_group_meta_json)
            assert cached.get(url) == ("Phòng trọ Hà Nội" if fallback_valid else None)
            assert cached[good_url] == "Phòng trọ Sài Gòn"
            assert result["updated"] == int(fallback_valid)
            assert result["remaining"] == int(not fallback_valid)
            manager.get_page.assert_awaited_once_with("facebook", url, channel="chrome")
    finally:
        await engine.dispose()


def test_classify_fb_group_all_buckets():
    assert classify_fb_group("https://web.facebook.com/groups/PhongTroThuDuc/").bucket == "thu_duc_binh_duong"
    assert classify_fb_group("https://web.facebook.com/groups/phongtrothudau1/").bucket == "thu_duc_binh_duong"
    assert classify_fb_group("https://web.facebook.com/groups/1001/", "Phòng trọ Dĩ An - Bình Dương").bucket == "thu_duc_binh_duong"
    assert classify_fb_group("https://web.facebook.com/groups/1002/", "Phòng trọ Bình Thạnh - Sài Gòn").bucket == "sai_gon"
    assert classify_fb_group("https://web.facebook.com/groups/1004/", "Tìm phòng trọ Cầu Giấy Hà Nội").bucket == "ha_noi"
    assert classify_fb_group("https://web.facebook.com/groups/1006/", "Phòng trọ Đà Nẵng chính chủ").bucket == "other_province"
    assert classify_fb_group("https://web.facebook.com/groups/1007/", "Hội tìm phòng trọ giá rẻ sinh viên").bucket == "generic"
    assert classify_fb_group("https://web.facebook.com/groups/999999999/").bucket == "unknown"


def test_clean_scraped_group_title():
    assert clean_scraped_group_title("(2) Phòng trọ Thủ Đức | Facebook") == "Phòng trọ Thủ Đức"
    assert clean_scraped_group_title("Hội Tìm Trọ Hà Nội - Facebook") == "Hội Tìm Trọ Hà Nội"


def test_regional_routing_matrix_strict_rules():
    urls = [u for u, _ in SAMPLE_GROUPS]
    meta = {u: n for u, n in SAMPLE_GROUPS if n}
    rng = random.Random(42)

    # 1. KHU THỦ ĐỨC & BÌNH DƯƠNG -> ONLY thu_duc_binh_duong
    td_bd = select_target_groups_for_zone(urls, meta, "thu_duc_binh_duong", caption="Phòng gần ĐHQG Thủ Đức", rng=rng)
    assert {g.url for g in td_bd} == {
        "https://web.facebook.com/groups/PhongTroThuDuc/",
        "https://web.facebook.com/groups/phongtrothudau1/",
        "https://web.facebook.com/groups/1001/",
    }
    assert td_bd[0].url == "https://web.facebook.com/groups/PhongTroThuDuc/"

    # 2. KHU SÀI GÒN -> sai_gon + thu_duc_binh_duong + generic (NO ha_noi, other_province, unknown)
    sg = select_target_groups_for_zone(urls, meta, "sai_gon", caption="Studio Bình Thạnh 4tr5", rng=rng)
    sg_urls = [g.url for g in sg]
    assert sg_urls[0] == "https://web.facebook.com/groups/1002/"  # Exact district match first
    assert "https://web.facebook.com/groups/1003/" in sg_urls  # Quận 7 (Sài Gòn)
    assert "https://web.facebook.com/groups/PhongTroThuDuc/" in sg_urls  # Thủ Đức included
    assert "https://web.facebook.com/groups/1001/" in sg_urls  # Bình Dương included
    assert "https://web.facebook.com/groups/1007/" in sg_urls  # Generic included
    assert "https://web.facebook.com/groups/1004/" not in sg_urls  # Hà Nội excluded
    assert "https://web.facebook.com/groups/1006/" not in sg_urls  # Đà Nẵng excluded
    assert "https://web.facebook.com/groups/999999999/" not in sg_urls  # Unknown excluded
    assert sg_urls[-1] == "https://web.facebook.com/groups/1007/"  # Generic comes last

    # 3. KHU HÀ NỘI -> ha_noi + generic (NO sai_gon, thu_duc_binh_duong, other_province, unknown)
    hn = select_target_groups_for_zone(urls, meta, "ha_noi", caption="Phòng Cầu Giấy 4tr", rng=rng)
    hn_urls = [g.url for g in hn]
    assert hn_urls[0] == "https://web.facebook.com/groups/1004/"  # Exact district Cầu Giấy first
    assert hn_urls == [
        "https://web.facebook.com/groups/1004/",
        "https://web.facebook.com/groups/1005/",
        "https://web.facebook.com/groups/1007/",
    ]


def test_detect_source_zone_and_summary():
    assert detect_source_zone("Phòng gần ĐHQG Thủ Đức", region="Hồ Chí Minh") == "thu_duc_binh_duong"
    assert detect_source_zone("Phòng Dĩ An giá rẻ", region="Bình Dương") == "thu_duc_binh_duong"
    assert detect_source_zone("Tân Phú ban công 4tr490", region="Hồ Chí Minh") == "sai_gon"
    assert detect_source_zone("Phòng Cầu Giấy full đồ", region="Hà Nội") == "ha_noi"

    urls = [u for u, _ in SAMPLE_GROUPS]
    meta = {u: n for u, n in SAMPLE_GROUPS if n}
    summary = summarize_group_buckets(urls, meta)
    assert summary["eligible_thu_duc_binh_duong"] == 3
    assert summary["eligible_sai_gon"] == 6
    assert summary["eligible_ha_noi"] == 3
    assert summary["unknown"] == 1


@pytest.mark.asyncio
async def test_settings_name_pipe_url_and_manual_room_zone_routing(tmp_path):
    test_db_url = f"sqlite+aiosqlite:///{(tmp_path / 'router_test.db').as_posix()}"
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
            lines = "\n".join(
                [
                    "Phòng trọ Thủ Đức | https://web.facebook.com/groups/111111/",
                    "Phòng trọ Bình Dương | https://web.facebook.com/groups/222222/",
                    "Phòng trọ Hà Nội | https://web.facebook.com/groups/333333/",
                    "Hội tìm trọ giá rẻ | https://web.facebook.com/groups/444444/",
                    "https://web.facebook.com/groups/555555/",
                ]
            )
            resp = await client.post("/api/settings", data={"target_fb_groups": lines})
            assert resp.status_code == 303

            # Queue all matched for KHU THỦ ĐỨC & BÌNH DƯƠNG -> should queue ONLY 2 groups (111111 & 222222)
            resp2 = await client.post(
                "/api/rooms/manual",
                data={
                    "region": "Hồ Chí Minh",
                    "district": "Thủ Đức",
                    "raw_caption": "Phòng Thủ Đức 4tr",
                    "source_zone": "thu_duc_binh_duong",
                    "queue_all_matched": "true",
                },
            )
            assert resp2.status_code == 303

            async with session_factory() as s:
                queued = (await s.execute(select(PostQueue))).scalars().all()
                assert {p.target_group_url for p in queued} == {
                    "https://web.facebook.com/groups/111111/",
                    "https://web.facebook.com/groups/222222/",
                }

            # Verify sync_target_group_names scans ONLY the 1 unknown URL (555555)
            mock_h1 = MagicMock()
            mock_h1.count = AsyncMock(return_value=1)
            mock_h1.inner_text = AsyncMock(return_value="Phòng Trọ Tân Phú Sài Gòn")

            mock_page = MagicMock()
            mock_page.url = "https://web.facebook.com/groups/555555/"
            mock_page.locator = lambda _sel: MagicMock(first=mock_h1)
            mock_page.title = AsyncMock(return_value="(1) Phòng Trọ Tân Phú Sài Gòn | Facebook")

            mock_mgr = MagicMock()
            mock_mgr.get_page = AsyncMock(return_value=mock_page)
            mock_mgr.detect_login_wall = AsyncMock(return_value=False)

            worker = FacebookWorker(mock_mgr)
            async with session_factory() as s:
                res = await worker.sync_target_group_names(s)
                assert res["ok"] is True
                assert res["updated"] == 1
                assert res["summary"]["unknown"] == 0
                assert res["summary"]["sai_gon"] == 1
                cfg = await s.get(BotSettings, 1)
                assert cfg is not None
                meta = json.loads(cfg.target_fb_group_meta_json)
                assert meta["https://web.facebook.com/groups/555555/"] == "Phòng Trọ Tân Phú Sài Gòn"
    finally:
        app.dependency_overrides.clear()
        await test_engine.dispose()


def test_parse_target_group_lines_skips_headings_dedups_hosts_and_ha_noi_slugs():
    raw = (
        "## Hà Nội - Nhóm Công Khai\n"
        "- https://www.facebook.com/groups/111111/\n"
        "https://web.facebook.com/groups/111111/\n"
        "1. https://www.facebook.com/groups/NhatroBKHN/\n"
        "https://www.facebook.com/groups/cmmnnga4so/\n"
        "Dòng ghi chú không phải link\n"
    )
    urls, meta = parse_target_group_lines(
        raw,
        existing_meta={"https://web.facebook.com/groups/111111/": "Phòng trọ Thủ Đức"},
    )
    assert urls == [
        "https://www.facebook.com/groups/111111/",
        "https://www.facebook.com/groups/NhatroBKHN/",
        "https://www.facebook.com/groups/cmmnnga4so/",
    ]
    assert meta["https://www.facebook.com/groups/111111/"] == "Phòng trọ Thủ Đức"
    assert classify_fb_group("https://www.facebook.com/groups/NhatroBKHN/").bucket == "ha_noi"
    assert classify_fb_group("https://www.facebook.com/groups/cmmnnga4so/").bucket == "ha_noi"


@pytest.mark.asyncio
async def test_sync_group_names_endpoint_autosaves_new_list_before_scanning(tmp_path, monkeypatch):
    from app.main import bot_scheduler

    test_db_url = f"sqlite+aiosqlite:///{(tmp_path / 'sync_autosave.db').as_posix()}"
    test_engine = create_async_engine(test_db_url, future=True)
    await init_db(target_engine=test_engine)
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    try:
        mock_h1 = MagicMock()
        mock_h1.count = AsyncMock(return_value=1)
        mock_h1.inner_text = AsyncMock(return_value="Phòng Trọ Cầu Giấy Hà Nội")

        mock_page = MagicMock()
        mock_page.url = "https://www.facebook.com/groups/777777/"
        mock_page.locator = lambda _sel: MagicMock(first=mock_h1)
        mock_page.title = AsyncMock(return_value="Phòng Trọ Cầu Giấy Hà Nội | Facebook")

        mock_mgr = MagicMock()
        mock_mgr.get_page = AsyncMock(return_value=mock_page)
        mock_mgr.detect_login_wall = AsyncMock(return_value=False)

        monkeypatch.setattr(bot_scheduler, "fb_worker", FacebookWorker(mock_mgr))

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Start with 1 old group saved in DB
            await client.post(
                "/api/settings",
                data={"target_fb_groups": "https://web.facebook.com/groups/PhongTroThuDuc/"},
            )
            # Click sync with a NEW unsaved list (including a markdown heading) in the JSON payload
            resp = await client.post(
                "/api/facebook/sync-group-names",
                json={
                    "target_fb_groups": (
                        "## Hà Nội - Nhóm Công Khai\n"
                        "https://www.facebook.com/groups/777777/\n"
                        "https://www.facebook.com/groups/NhatroBKHN/\n"
                    )
                },
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["ok"] is True
            assert data["total"] == 2
            assert data["updated"] == 1
            assert data["remaining"] == 0
            assert data["summary"]["ha_noi"] == 2

            async with session_factory() as s:
                cfg = await s.get(BotSettings, 1)
                assert cfg is not None
                assert json.loads(cfg.target_fb_groups_json) == [
                    "https://www.facebook.com/groups/777777/",
                    "https://www.facebook.com/groups/NhatroBKHN/",
                ]
    finally:
        app.dependency_overrides.clear()
        await test_engine.dispose()
