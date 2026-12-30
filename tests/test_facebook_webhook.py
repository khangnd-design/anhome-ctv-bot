import json
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.database import get_db, init_db
from app.db.models import BotSettings, Lead, PostQueue
from app.main import app
from app.services.llm_provider import LLMService


class _FakeMuseBackend:
    async def generate(self, system_prompt: str, user_prompt: str, image_paths: list[str] | None = None) -> str:
        return json.dumps(
            {
                "reply_messages": ["Dạ em đã ghi nhận lịch 15h chiều nay của anh/chị ạ!"],
                "extracted_phone": "0933444555",
                "extracted_viewing_time": "15h chiều nay",
                "extracted_area": "Quận 7",
                "extracted_budget": 5200000,
                "needs_human_handoff": False,
                "handoff_reason": "",
            },
            ensure_ascii=False,
        )


@pytest.mark.asyncio
async def test_facebook_official_webhook_and_safe_manual_post(tmp_path):
    test_db_url = f"sqlite+aiosqlite:///{(tmp_path / 'fb_webhook.db').as_posix()}"
    test_engine = create_async_engine(test_db_url, future=True)
    await init_db(target_engine=test_engine)
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async with session_factory() as s:
        cfg = await s.get(BotSettings, 1)
        assert cfg is not None
        cfg.fb_verify_token = "my_secret_verify"
        cfg.fb_page_access_token = "EAAG_TEST_TOKEN"
        await s.commit()

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Verify webhook challenge (valid vs invalid token)
            ok_verify = await client.get(
                "/webhook/facebook?hub.mode=subscribe&hub.verify_token=my_secret_verify&hub.challenge=CHALLENGE_123"
            )
            assert ok_verify.status_code == 200
            assert ok_verify.text == "CHALLENGE_123"

            bad_verify = await client.get(
                "/webhook/facebook?hub.mode=subscribe&hub.verify_token=wrong&hub.challenge=CHALLENGE_123"
            )
            assert bad_verify.status_code == 403

            # 2. Receive official Fanpage Messenger message -> consult via Muse -> reply via Graph API -> create Lead
            webhook_payload = {
                "object": "page",
                "entry": [
                    {
                        "messaging": [
                            {
                                "sender": {"id": "PSID_999888"},
                                "recipient": {"id": "PAGE_111"},
                                "message": {
                                    "mid": "m_TEST_DEDUP_1",
                                    "text": "Chào shop, mình muốn xem phòng Quận 7 lúc 15h chiều nay, sdt 0933444555",
                                },
                            }
                        ]
                    }
                ],
            }
            with (
                patch("app.main.build_llm_service", return_value=LLMService(_FakeMuseBackend())),
                patch("app.main.send_page_message", new_callable=AsyncMock, return_value=True) as mock_send,
            ):
                resp = await client.post("/webhook/facebook", json=webhook_payload)
                assert resp.status_code == 200
                assert resp.json() == {"status": "ok", "processed": 1}
                # Duplicate Meta webhook retry with same mid must be ignored.
                dup_resp = await client.post("/webhook/facebook", json=webhook_payload)
                assert dup_resp.status_code == 200
                assert dup_resp.json() == {"status": "ok", "processed": 0}
                mock_send.assert_awaited_once_with(
                    "EAAG_TEST_TOKEN",
                    "PSID_999888",
                    "Dạ em đã ghi nhận lịch 15h chiều nay của anh/chị ạ!",
                )

            async with session_factory() as s:
                lead = (
                    await s.execute(select(Lead).where(Lead.customer_phone == "0933444555"))
                ).scalar_one_or_none()
                assert lead is not None
                assert lead.viewing_time == "15h chiều nay"
                assert lead.preferred_area == "Quận 7"

            # 3. Safe 1-click manual post workflow
            await client.post(
                "/api/rooms/manual",
                data={
                    "region": "Hồ Chí Minh",
                    "district": "Quận 7",
                    "price_vnd": "5200000",
                    "raw_caption": "Phòng Q7 5tr2 liên hệ 0901222333",
                },
            )
            mark_resp = await client.post("/api/posts/1/mark-posted")
            assert mark_resp.status_code == 303
            async with session_factory() as s:
                post = await s.get(PostQueue, 1)
                assert post is not None
                assert post.status == "posted"
    finally:
        app.dependency_overrides.clear()
        await test_engine.dispose()
