import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.database import get_db, init_db
from app.db.models import BotSettings, Commission, Conversation, Lead, Message, PostQueue, Room
from app.main import app
from app.workers.zalo_worker import format_coordinator_message


@pytest.mark.asyncio
async def test_dashboard_and_end_to_end_safe_mode_workflow(tmp_path):
    test_db_url = f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}"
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
            # 1. Health & Dashboard render
            health = await client.get("/api/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            dash = await client.get("/")
            assert dash.status_code == 200
            assert "Anhome / Nhatrovn CTV Console" in dash.text

            # 2. Save settings with CTV phone and Muse Web
            resp = await client.post(
                "/api/settings",
                data={
                    "ctv_name": "Nguyen Van A",
                    "ctv_phone": "0988777666",
                    "coordinator_zalo_name": "Chi Dieu Phoi",
                    "llm_provider": "muse_web",
                    "muse_web_url": "https://muse.ai",
                    "max_posts_per_day": "8",
                    "min_delay_minutes": "15",
                    "max_delay_minutes": "45",
                },
            )
            assert resp.status_code == 303

            # 3. Add manual room -> phone & contact name auto-replaced, queued as pending_approval (Safe Mode)
            resp = await client.post(
                "/api/rooms/manual",
                data={
                    "region": "Hồ Chí Minh",
                    "district": "Bình Thạnh",
                    "price_vnd": "4500000",
                    "raw_caption": "Phòng đẹp 4.500.000đ liên hệ chị Lan: 0901.111.222",
                    "replace_contact_name": "true",
                },
            )
            assert resp.status_code == 303

            dash2 = await client.get("/")
            assert "0988777666" in dash2.text
            assert "Nguyen Van A" in dash2.text
            assert "chị Lan" not in dash2.text
            assert "0901.111.222" not in dash2.text
            assert "pending_approval" in dash2.text

            marked = await client.post("/api/posts/1/mark-posted")
            assert marked.status_code == 303 and marked.headers["location"] == "/#posts"
            async with session_factory() as db:
                post = await db.get(PostQueue, 1)
                assert post and post.status == "posted" and post.posted_at is not None

            # 4. Create lead -> mark success -> Anhome commission recorded
            resp = await client.post(
                "/api/leads/manual",
                data={
                    "customer_name": "Tran Thi B",
                    "customer_phone": "0912345678",
                    "viewing_date": "2026-12-29",
                    "viewing_time": "17:00",
                    "preferred_area": "Bình Thạnh",
                    "budget_vnd": "4500000",
                },
            )
            assert resp.status_code == 303

            dash3 = await client.get("/")
            assert "2026-12-29" in dash3.text
            assert "17:00" in dash3.text

            async with session_factory() as s:
                created_lead = await s.get(Lead, 1)
                assert created_lead is not None
                coord_msg = format_coordinator_message(created_lead)
                assert "Ngày đi xem: 2026-12-29" in coord_msg
                assert "Giờ đi xem: 17:00" in coord_msg

            resp = await client.post(
                "/api/leads/1/mark-success",
                data={"room_price_vnd": "4500000", "contract_months": "6"},
            )
            assert resp.status_code == 303

            # Verify commission preview API matches Anhome table (4.5tr -> 750k gross, 675k net)
            preview = await client.get("/api/commission/preview?room_price_vnd=4500000&contract_months=6")
            assert preview.status_code == 200
            data = preview.json()
            assert data["gross_commission_vnd"] == 750_000
            assert data["pit_tax_vnd"] == 75_000
            assert data["net_commission_vnd"] == 675_000
    finally:
        app.dependency_overrides.clear()
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_delete_and_clear_options_at_every_step(tmp_path):
    test_db_url = f"sqlite+aiosqlite:///{(tmp_path / 'test_delete.db').as_posix()}"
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
            # Seed Post + Room, Conversation + Message, Lead + Commission
            await client.post(
                "/api/rooms/manual",
                data={"region": "Hồ Chí Minh", "district": "Thủ Đức", "price_vnd": "4100000", "raw_caption": "Phòng 4tr1"},
            )
            async with session_factory() as s:
                conv = Conversation(channel="zalo", external_user_id="khach1", customer_name="Khách 1")
                s.add(conv)
                await s.flush()
                s.add(Message(conversation_id=conv.id, role="user", content="Phòng còn không?"))
                await s.commit()

            await client.post(
                "/api/leads/manual",
                data={"customer_name": "Khách 1", "customer_phone": "0911222333", "viewing_time": "5h"},
            )
            await client.post("/api/leads/1/mark-success", data={"room_price_vnd": "4100000", "contract_months": "6"})

            # Per-item deletes
            assert (await client.post("/api/commissions/1/delete")).status_code == 303
            assert (await client.post("/api/commissions/999/delete")).status_code == 404
            assert (await client.post("/api/conversations/1/delete")).status_code == 303
            assert (await client.post("/api/leads/1/delete")).status_code == 303
            assert (await client.post("/api/posts/1/delete")).status_code == 303

            async with session_factory() as s:
                assert (await s.execute(select(func.count(PostQueue.id)))).scalar_one() == 0
                assert (await s.execute(select(func.count(Room.id)))).scalar_one() == 0
                assert (await s.execute(select(func.count(Conversation.id)))).scalar_one() == 0
                assert (await s.execute(select(func.count(Message.id)))).scalar_one() == 0
                assert (await s.execute(select(func.count(Lead.id)))).scalar_one() == 0
                assert (await s.execute(select(func.count(Commission.id)))).scalar_one() == 0
                assert (await s.get(BotSettings, 1)) is not None

            # Bulk clear endpoints
            await client.post(
                "/api/rooms/manual",
                data={"region": "Hồ Chí Minh", "district": "Q7", "price_vnd": "5000000", "raw_caption": "Phòng Q7"},
            )
            await client.post(
                "/api/leads/manual",
                data={"customer_name": "Khách 2", "customer_phone": "0988111222", "viewing_time": "6h"},
            )
            assert (await client.post("/api/posts/clear")).status_code == 303
            assert (await client.post("/api/conversations/clear")).status_code == 303
            assert (await client.post("/api/leads/clear")).status_code == 303
            assert (await client.post("/api/commissions/clear")).status_code == 303

            async with session_factory() as s:
                assert (await s.execute(select(func.count(PostQueue.id)))).scalar_one() == 0
                assert (await s.execute(select(func.count(Lead.id)))).scalar_one() == 0
                assert (await s.get(BotSettings, 1)) is not None
    finally:
        app.dependency_overrides.clear()
        await test_engine.dispose()
