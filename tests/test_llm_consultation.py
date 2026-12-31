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
    assert is_transient_muse_status("00:15\nVẫn đang gửi...") is True
    assert is_transient_muse_status("Đã gửi") is True
    assert is_transient_muse_status("Dạ phòng còn ạ") is False


def test_muse_backends_share_browser_manager_lock():
    from app.services.llm_provider import MuseWebBackend
    from app.workers.browser_manager import BrowserManager, _same_app_destination

    mgr = BrowserManager()
    b1 = MuseWebBackend(mgr, "https://muse.ai", {})
    b2 = MuseWebBackend(mgr, "https://muse.ai", {})
    assert b1._lock is b2._lock is mgr.muse_lock

    assert _same_app_destination("muse_web", "https://app.muse.ai/c/12345", "https://muse.ai") is True
    assert _same_app_destination("muse_web", "https://other.invalid/", "https://muse.ai") is False
    assert _same_app_destination(
        "facebook",
        "https://www.facebook.com/messages/e2ee/t/2344602112991829/",
        "https://web.facebook.com/messages/t/",
    ) is True
    assert _same_app_destination(
        "facebook",
        "https://web.facebook.com/messages/requests/t/",
        "https://web.facebook.com/messages/t/",
    ) is False


@pytest.mark.asyncio
async def test_muse_web_backend_skips_timestamp_sibling_and_resets_chat():
    from playwright.async_api import async_playwright

    from app.services.llm_provider import MUSE_MAX_TURNS_PER_CHAT, MuseWebBackend
    from app.workers.browser_manager import BrowserManager

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page(offline=True)
            await page.set_content("""
                <button aria-label="New chat" onclick="window.newChatClicks++;document.getElementById('chat').innerHTML='';">New chat</button>
                <div id="chat"></div>
                <textarea placeholder="Nhắn tin"></textarea>
                <button type="submit">Gửi</button>
                <script>
                  window.newChatClicks = 0;
                  const box = document.querySelector('textarea');
                  const btn = document.querySelector('button[type=submit]');
                  btn.onclick = () => {
                    const txt = box.value;
                    box.value = '';
                    const chat = document.getElementById('chat');
                    const userRow = document.createElement('div');
                    userRow.innerHTML = '<div class="bubble"></div><span class="time">00:15</span><span class="st">Đã gửi</span>';
                    userRow.querySelector('.bubble').textContent = txt;
                    chat.appendChild(userRow);
                    setTimeout(() => {
                      const botRow = document.createElement('div');
                      botRow.innerHTML = '<div class="reply">{"reply_messages": ["Dạ phòng còn ạ"]}</div><button>Sao chép</button>';
                      chat.appendChild(botRow);
                    }, 100);
                  };
                </script>
            """)
            mgr = BrowserManager()
            mgr._pages["muse_web"] = page

            async def fake_get_page(platform, target_url=None, headless=None, channel=None):
                assert platform == "muse_web"
                return page

            mgr.get_page = fake_get_page
            mgr.muse_turn_count = MUSE_MAX_TURNS_PER_CHAT
            backend = MuseWebBackend(mgr, "https://muse.ai", {})
            out = await backend.generate('Trả JSON {"reply_messages": []}', "Phòng còn không?")
            assert '"reply_messages"' in out
            assert "Dạ phòng còn ạ" in out
            assert await page.evaluate("window.newChatClicks") == 1
            assert mgr.muse_turn_count == 1
        finally:
            await browser.close()
