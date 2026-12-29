import json

import pytest

from app.services.llm_provider import LLMService, is_transient_muse_status


class MockMuseBackend:
    def __init__(self, response_text: str):
        self.response_text = response_text
        self.last_system = ""
        self.last_user = ""

    async def generate(self, system_prompt: str, user_prompt: str, image_paths: list[str] | None = None) -> str:
        self.last_system = system_prompt
        self.last_user = user_prompt
        return self.response_text


@pytest.mark.asyncio
async def test_consult_customer_structured_json_extracts_lead():
    mock_json = json.dumps(
        {
            "reply_messages": [
                "Dạ em đã nhận lịch của anh/chị lúc 16h chiều nay ạ.",
                "Bạn dẫn bên em sẽ liên hệ qua SĐT này trước khi qua nhé!",
            ],
            "extracted_phone": "0909123456",
            "extracted_viewing_date": "29/12/2026",
            "extracted_viewing_time": "16h chiều nay",
            "extracted_area": "Bình Thạnh",
            "extracted_budget": 4200000,
            "needs_human_handoff": False,
            "handoff_reason": "",
        },
        ensure_ascii=False,
    )
    backend = MockMuseBackend(f"```json\n{mock_json}\n```")
    service = LLMService(backend)

    res = await service.consult_customer(
        history=[],
        matched_rooms=[{"district": "Bình Thạnh", "price_vnd": 4200000}],
        customer_message="Số mình 0909123456, 16h chiều nay mình qua xem phòng Bình Thạnh nhé",
    )
    assert res.extracted_phone == "0909123456"
    assert res.extracted_viewing_date == "29/12/2026"
    assert res.extracted_viewing_time == "16h chiều nay"
    assert res.needs_human_handoff is False
    assert len(res.reply_messages) == 2
    assert "QUY TẮC BẢO MẬT" in backend.last_system


@pytest.mark.asyncio
async def test_consult_customer_plain_text_fallback_extracts_phone():
    backend = MockMuseBackend("Dạ em cảm ơn anh, em lưu lịch chiều nay rồi ạ!")
    service = LLMService(backend)

    res = await service.consult_customer(
        history=[],
        matched_rooms=[],
        customer_message="Nhắn mình qua 0918.222.333 nha",
    )
    assert res.extracted_phone == "0918222333"
    assert "cảm ơn" in res.reply_messages[0]


@pytest.mark.asyncio
async def test_consult_customer_human_handoff():
    mock_json = json.dumps(
        {
            "reply_messages": [],
            "extracted_phone": "",
            "extracted_viewing_time": "",
            "needs_human_handoff": True,
            "handoff_reason": "Khách yêu cầu thương lượng giảm cọc 50%",
        },
        ensure_ascii=False,
    )
    service = LLMService(MockMuseBackend(mock_json))
    res = await service.consult_customer([], [], "Cho mình cọc nửa tháng thôi được không?")
    assert res.needs_human_handoff is True
    assert "giảm cọc" in res.handoff_reason


@pytest.mark.asyncio
async def test_truncated_json_recovers_clean_reply_without_leaking_json():
    truncated = (
        '{"reply_messages": ["Dạ em ghi nhận mình muốn xem phòng Thủ Đức ạ."], '
        '"extracted_phone": "0349555212", "extracted_area":'
    )
    service = LLMService(MockMuseBackend(truncated))
    res = await service.consult_customer([], [], "em muốn xem phòng Thủ Đức 0349555212")
    assert res.reply_messages == ["Dạ em ghi nhận mình muốn xem phòng Thủ Đức ạ."]
    assert res.extracted_phone == "0349555212"
    assert not any("{" in m or "extracted_area" in m for m in res.reply_messages)


@pytest.mark.asyncio
async def test_transient_status_and_broken_json_never_leak_to_customer():
    for bad_output in ("Vẫn đang gửi", '{"reply_messages": ['):
        service = LLMService(MockMuseBackend(bad_output))
        res = await service.consult_customer([], [], "alo")
        assert len(res.reply_messages) == 1
        assert "Vẫn đang gửi" not in res.reply_messages[0]
        assert "{" not in res.reply_messages[0]


def test_is_transient_muse_status():
    assert is_transient_muse_status("Vẫn đang gửi") is True
    assert is_transient_muse_status("Đang suy nghĩ...") is True
    assert is_transient_muse_status("Dạ phòng còn ạ") is False
