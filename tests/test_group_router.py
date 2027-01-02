import json
import random
from collections import Counter
from datetime import datetime, timedelta
from itertools import pairwise
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.database import get_db, init_db
from app.db.models import BotSettings, PostQueue, Room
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
from app.services.phongtro_club import (
    get_group_priority_tier,
    get_phongtro_club_entry,
    load_phongtro_club_groups,
    sync_phongtro_club_and_reprioritize,
)
from app.workers.facebook_worker import FacebookWorker

HINT_SAMPLE = (
    "📍Hoàng Văn Thụ giao Sầm Sơn - Phường 2 - Tân Bình\n\n"
    "#3tr190k  gác, bancol máy lạnh\n\n"
    "* GIỜ GIẤC TỰ DO, Máy giặt chung\n\n"
    "Ngay sân bay thuận tiện di chuyển các quận lân cận\n\n"
    "📲 0798366897 zalo cho Lam\n"
    "ĐĂNG BÀI - RẢI CMT DẠO 👉🏻 Tân Bình - Tân Phú - quận 10"
)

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


def test_club_catalog_and_canonical_lookup():
    entries = load_phongtro_club_groups()
    assert len({e["group_id"].lower() for e in entries}) == 127
    assert Counter(e["type"] for e in entries) == {"free": 64, "vip": 63}
    for entry in entries:
        alias = entry["url"].replace("www.", "web.").upper().rstrip("/") + "?ref=share"
        assert get_phongtro_club_entry(alias) == entry
        info = classify_fb_group(alias)
        assert info.name == entry["name"] and info.tier == entry["type"]
    assert get_group_priority_tier(entries[0]["url"].replace("www.", "fake")) == "regular"
    assert get_phongtro_club_entry("https://example.org/?next=" + entries[0]["url"]) is None
    counts = summarize_group_buckets([e["url"] for e in entries] + ["https://facebook.com/groups/test/"])
    assert (counts["free_count"], counts["regular_count"], counts["vip_count"]) == (64, 1, 63)


@pytest.mark.parametrize(("zone", "district", "expected"), [
    ("sai_gon", "Tân Phú", [4, 3, 0, 1, 2]),
    ("thu_duc_binh_duong", "Thủ Đức", [2, 1]),
    ("ha_noi", "Cầu Giấy", [6, 5, 0]),
    ("all", "", list(range(8))),
])
def test_club_priority_before_geography_and_limit(zone, district, expected):
    entries = load_phongtro_club_groups()
    by_tier = {tier: [e["url"] for e in entries if e["type"] == tier][:8] for tier in ("vip", "free")}
    by_tier["regular"] = [f"https://facebook.com/groups/test{i}/" for i in range(8)]
    labels = ["Nhà trọ", "Bình Dương", "Thủ Đức", "Sài Gòn", "Tân Phú", "Hà Nội", "Cầu Giấy", "Đà Nẵng"]
    urls = by_tier["vip"] + by_tier["regular"] + by_tier["free"]
    meta = dict(zip(urls, labels * 3, strict=True))
    ordered = [by_tier[t][i] for t in ("free", "regular", "vip") for i in expected]
    result = select_target_groups_for_zone(urls, meta, zone, district=district)
    assert [g.url for g in result] == ordered
    assert [g.url for g in select_target_groups_for_zone(urls, meta, zone, district=district, limit=3)] == ordered[:3]
    shuffled = select_target_groups_for_zone(urls, meta, zone, district=district,
                                             shuffle_within_tier=True, rng=random.Random(42))
    assert [g.tier for g in shuffled] == [g.tier for g in result]
    if zone == "sai_gon":
        for start in (0, 5, 10):
            assert [g.url for g in shuffled[start:start+2]] == ordered[start:start+2]
            assert {g.url for g in shuffled[start+2:start+5]} == set(ordered[start+2:start+5])
    if zone != "all":
        for a, b in zip(result, shuffled, strict=True):
            if a.name == district:
                assert b.name == district


def test_quan_1_does_not_match_quan_11():
    urls = ["https://facebook.com/groups/a/", "https://facebook.com/groups/b/"]
    meta = {urls[0]: "Quận 11", urls[1]: "Quận 1"}
    assert select_target_groups_for_zone(urls, meta, "sai_gon", district="Quận 1")[0].url == urls[1]


@pytest.mark.parametrize("hint", [
    "ĐĂNG BÀI - RẢI CMT DẠO 👉🏻 Tân Bình - Tân Phú - quận 10",
    "dang bai rai cmt dao -> TAN BINH - tan phu - q.10",
    "RẢI CMT ➡️ Tân Bình, Tân Phú, Q10",
    "cmt dạo: Tân Bình - Tân Phú - q10",
    "GỢI Ý ĐĂNG Tân Bình / Tân Phú / quận 10",
])
def test_posting_hint_districts_keep_order_and_word_boundaries(hint):
    from app.services import group_router
    assert group_router.extract_suggested_posting_districts(hint) == ["tan binh", "tan phu", "quan 10"]
    assert group_router.extract_suggested_posting_districts(HINT_SAMPLE) == ["tan binh", "tan phu", "quan 10"]
    assert group_router.extract_suggested_posting_districts("Đăng bài 👉 tđ, thủ đức, Q11, q.1, bình thạnh") == [
        "thu duc", "quan 11", "quan 1", "binh thanh"
    ]
    assert group_router.extract_suggested_posting_districts("Phòng Tân Phú, khách có thể đăng bài trong nhóm") == []


def test_suggested_districts_precede_room_and_city_within_each_tier():
    entries = load_phongtro_club_groups()
    labels = ["Quận 11", "Tân Phú", "PHÒNG TRỌ TP.HCM", "Bình Thạnh", "Quận 10", "Tân Bình",
              "Cần Giờ", "Thủ Đức", "Nhà trọ", "Quận 1", "Hà Nội"]
    by_tier = {tier: [e["url"] for e in entries if e["type"] == tier][:len(labels)] for tier in ("vip", "free")}
    by_tier["regular"] = [f"https://facebook.com/groups/priority{i}/" for i in range(len(labels))]
    urls = by_tier["vip"] + by_tier["regular"] + by_tier["free"]
    meta = dict(zip(urls, labels * 3, strict=True))
    expected = [by_tier[t][i] for t in ("free", "regular", "vip") for i in (5, 1, 4, 3, 2, 0, 6, 9, 7, 8)]
    found = select_target_groups_for_zone(urls, meta, "sai_gon", caption=HINT_SAMPLE, district="Bình Thạnh")
    assert [g.url for g in found] == expected
    for seed in range(3):
        shuffled = select_target_groups_for_zone(urls, meta, "sai_gon", caption=HINT_SAMPLE, district="Bình Thạnh",
                                                 shuffle_within_tier=True, rng=random.Random(seed))
        for start in (0, 10, 20):
            assert [g.url for g in shuffled[start:start+5]] == expected[start:start+5]
            assert {g.url for g in shuffled[start+5:start+8]} == set(expected[start+5:start+8])
            assert {g.url for g in shuffled[start+8:start+10]} == set(expected[start+8:start+10])


def test_room_location_remains_source_zone_when_hint_mentions_another_zone():
    assert detect_source_zone("Phòng Tân Bình 3tr\nĐăng bài 👉 Thủ Đức", region="Hồ Chí Minh") == "sai_gon"


async def test_manual_caption_and_queue_sync_use_original_posting_hints(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'hints.db').as_posix()}")
    await init_db(engine)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def database():
        async with factory() as db:
            yield db

    labels = ["Cần Giờ", "PHÒNG TRỌ TP.HCM", "Tân Bình", "Tân Phú", "Quận 10", "Quận 1"]
    urls = [f"https://facebook.com/groups/manualhint{i}/" for i in range(6)]
    expected = [urls[i] for i in (2, 3, 4, 1, 0, 5)]
    app.dependency_overrides[get_db] = database
    try:
        async with factory() as db:
            cfg = await db.get(BotSettings, 1)
            assert cfg
            cfg.ctv_name, cfg.ctv_phone = "An", "0901234567"
            cfg.target_fb_groups_json = json.dumps(urls)
            cfg.target_fb_group_meta_json = json.dumps(dict(zip(urls, labels, strict=True)))
            cfg.golden_hours_enabled = False
            cfg.min_delay_minutes = cfg.max_delay_minutes = 7
            await db.commit()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            response = await http.post("/api/rooms/manual", data={
                "raw_caption": HINT_SAMPLE, "replace_contact_name": "on", "queue_all_matched": "on",
            })
            assert response.status_code == 303
        async with factory() as db:
            room = (await db.scalars(select(Room))).one()
            assert room.raw_caption == HINT_SAMPLE and room.price_vnd == 3_190_000
            assert "ĐĂNG BÀI" not in room.spun_caption and room.spun_caption.endswith("0901234567 zalo cho An")
            posts = list(await db.scalars(select(PostQueue).order_by(PostQueue.scheduled_at)))
            assert [post.target_group_url for post in posts] == expected
            assert all(post.caption_to_post == room.spun_caption for post in posts)
            await sync_phongtro_club_and_reprioritize(db)
            posts = list(await db.scalars(select(PostQueue).order_by(PostQueue.scheduled_at)))
            assert [p.target_group_url for p in posts if get_group_priority_tier(p.target_group_url) == "regular"] == expected
            assert all("ĐĂNG BÀI" not in p.caption_to_post for p in posts)
            assert room.raw_caption == HINT_SAMPLE
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.parametrize("golden", [True, False])
async def test_club_sync_reorders_once_without_recreating_history(tmp_path, golden):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'sync.db').as_posix()}")
    try:
        await init_db(engine)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            cfg = await db.get(BotSettings, 1)
            assert cfg and json.loads(cfg.target_fb_groups_json) == []
            catalog = load_phongtro_club_groups()
            free = [g["url"] for g in catalog if g["type"] == "free"]
            vip = [g["url"] for g in catalog if g["type"] == "vip"][:38]
            regular = [f"https://facebook.com/groups/local{i}/" for i in range(89)]
            alias = free[0].replace("www.", "web.") + "?ref=share"
            cfg.target_fb_groups_json = json.dumps(vip + regular + [alias] + free[:13])
            cfg.target_fb_group_meta_json = json.dumps({alias: "Thông báo", regular[0]: "Tân Phú",
                                                       regular[1]: "Hà Nội", vip[0]: "Sai tên"})
            cfg.golden_hours_enabled = golden
            cfg.min_delay_minutes = cfg.max_delay_minutes = 7
            original = datetime(2025, 1, 1)
            for rid, label in enumerate(["Tân Phú", "Thủ Đức", "Hà Nội", "Tân Phú", "Tân Phú"], 1):
                db.add(Room(id=rid, source_post_id=str(rid), raw_caption=label, district=label,
                            status="sold_out" if rid == 4 else "available"))
            db.add(Room(id=6, source_post_id="6", raw_caption="Căn hộ ven biển", region="Đà Nẵng"))
            await db.flush()

            def add(rid, url, status="approved"):
                db.add(PostQueue(room_id=rid, target_group_url=url, status=status, scheduled_at=original,
                                 caption_to_post="Caption", image_paths_json='["room.png"]'))
            add(1, vip[0])
            add(1, regular[1])
            add(1, regular[0])
            add(1, free[0], "posted")
            add(1, free[1], "skipped")
            add(1, free[2], "failed")
            add(2, regular[0], "pending_approval")
            add(3, regular[1])
            add(4, regular[0])
            add(5, "")
            add(6, regular[0])
            await db.commit()
            before = datetime.now()
            stats = await sync_phongtro_club_and_reprioritize(db)
            assert (stats["total_groups"], stats["added_free_groups"]) == (191, 51)
            assert (stats["free_count"], stats["regular_count"], stats["vip_count"]) == (64, 89, 38)
            urls = json.loads(cfg.target_fb_groups_json)
            meta = json.loads(cfg.target_fb_group_meta_json)
            assert [get_group_priority_tier(u) for u in urls] == ["free"] * 64 + ["regular"] * 89 + ["vip"] * 38
            assert meta[regular[0]] == "Tân Phú" and meta[alias] == catalog[0]["name"]
            vip_entry = get_phongtro_club_entry(vip[0])
            assert vip_entry and meta[vip[0]] == vip_entry["name"]
            assert stats["added_free_posts"] == 62 - 3 + 6
            assert stats["reprioritized_rooms"] == 5
            assert all(get_group_priority_tier(u) != "vip" or u in vip for u in urls)
            assert stats["reprioritized_posts"] == 7 + stats["added_free_posts"]
            rows = list(await db.scalars(select(PostQueue).order_by(PostQueue.scheduled_at, PostQueue.id)))
            assert len(rows) == 11 + stats["added_free_posts"]
            active = [r for r in rows if r.room_id == 1 and r.status == "approved"]
            assert [r.target_group_url for r in active[-3:]] == [regular[0], vip[0], regular[1]]
            assert active[0].scheduled_at and active[0].scheduled_at > before
            assert all(get_group_priority_tier(r.target_group_url) == "free" for r in active[:-3])
            for a, b in pairwise(active):
                assert a.scheduled_at and b.scheduled_at and a.scheduled_at < b.scheduled_at
                if golden:
                    assert a.scheduled_at.strftime("%H:%M") in json.loads(cfg.golden_hours_json)
                else:
                    assert b.scheduled_at - a.scheduled_at == timedelta(minutes=7)
            assert all(r.status == "pending_approval" for r in rows if r.room_id == 2)
            assert all(r.caption_to_post == "Caption" and r.image_paths_json == '["room.png"]' for r in rows)
            assert all(r.scheduled_at == original for r in rows if r.status in ("posted", "skipped", "failed") or not r.target_group_url)
            snapshot = [(r.id, r.scheduled_at, r.status) for r in rows]
            again = await sync_phongtro_club_and_reprioritize(db)
            assert not any(again[k] for k in ("added_free_groups", "added_free_posts", "reprioritized_rooms", "reprioritized_posts"))
            assert snapshot == [(r.id, r.scheduled_at, r.status) for r in await db.scalars(
                select(PostQueue).order_by(PostQueue.scheduled_at, PostQueue.id))]
    finally:
        await engine.dispose()
