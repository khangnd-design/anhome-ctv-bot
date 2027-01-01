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
    assert "LUÔN TRẢ LỜI MỌI TIN NHẮN" in backend.last_system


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


@pytest.mark.asyncio
async def test_coding_question_gets_ctv_deflection_without_calling_model():
    from app.services.llm_provider import ConsultationResult, looks_like_coding_reply, looks_like_coding_request

    class ExplodingBackend:
        async def generate(self, system_prompt, user_prompt, image_paths=None):
            raise AssertionError("coding-only question must short-circuit before the model")

    service = LLMService(ExplodingBackend())
    result = await service.consult_customer([], [], "em biết code không? viết python hello world")
    assert isinstance(result, ConsultationResult)
    assert len(result.reply_messages) == 1
    reply = result.reply_messages[0]
    assert "phòng trọ" in reply and "không rành" in reply
    assert "python" not in reply.lower() and "hello world" not in reply.lower()
    assert looks_like_coding_request("viết giúp em chương trình python") is True
    assert looks_like_coding_request("em đang học bài chút") is False
    assert looks_like_coding_request("cho mình hỏi giá phòng") is False
    assert looks_like_coding_request("viết bài tập python giúp em") is True
    assert looks_like_coding_reply("Dạ em có biết chút về code ạ") is True
    assert looks_like_coding_reply("```python\nprint('hi')\n```") is True


@pytest.mark.asyncio
async def test_model_coding_claim_or_code_reply_is_replaced_by_deflection():
    payload = json.dumps(
        {
            "reply_messages": [
                "Mình có biết chút về code nhé, đây là Python Hello World:",
                "```python\nprint('Hello, World!')\n```",
            ]
        }
    )
    backend = MockMuseBackend(payload)
    service = LLMService(backend)
    result = await service.consult_customer([], [], "bạn rành lập trình không?")
    assert len(result.reply_messages) == 1
    assert "không rành" in result.reply_messages[0]
    assert "hello world" not in result.reply_messages[0].lower()
    assert "print(" not in result.reply_messages[0]


@pytest.mark.asyncio
async def test_mixed_rental_and_coding_request_keeps_rental_reply_and_adds_deflection():
    payload = json.dumps(
        {
            "reply_messages": [
                "Dạ phòng Quận 7 còn ạ, giá 3tr8. Bên em có biết chút về code, đây là ví dụ print('hi')."
            ]
        }
    )
    service = LLMService(MockMuseBackend(payload))
    result = await service.consult_customer([], [], "còn phòng q7 không, viết python giúp mình")
    reply = result.reply_messages[0]
    assert "Quận 7" in reply
    assert "print(" not in reply
    assert "phòng trọ" in reply


@pytest.mark.asyncio
async def test_image_request_returns_paths_and_drops_no_image_denial():
    rooms = [
        {
            "id": 1,
            "district": "Quận 1",
            "exact_address": "45/12 Lê Thị Riêng, Quận 1",
            "price_vnd": 4200000,
            "image_count": 2,
            "image_paths": ["/img/q1-a.jpg", "/img/q1-b.jpg"],
            "summary": "Phòng Quận 1",
        },
        {
            "id": 2,
            "district": "Quận 7",
            "exact_address": "Hẻm 123 Trần Xuân Soạn, Quận 7",
            "price_vnd": 3800000,
            "image_count": 2,
            "image_paths": ["/img/q7-a.jpg", "/img/q7-b.jpg"],
            "summary": "Phòng Quận 7",
        },
    ]
    payload = json.dumps(
        {
            "reply_messages": [
                "Dạ hiện chưa có ảnh trong hệ thống ạ, em gửi anh thông tin Quận 1 và Quận 7."
            ]
        }
    )
    service = LLMService(MockMuseBackend(payload))
    result = await service.consult_customer(
        [], rooms, "cho mình xin ảnh phòng Quận 1 và Quận 7"
    )
    joined = " ".join(result.reply_messages).lower()
    assert "chưa có ảnh" not in joined and "không có ảnh" not in joined
    assert result.image_paths
    assert result.image_paths[0] in {"/img/q1-a.jpg", "/img/q1-b.jpg"}
    assert {"/img/q7-a.jpg", "/img/q7-b.jpg"}.intersection(result.image_paths)
    assert len(result.image_paths) <= 6


@pytest.mark.asyncio
async def test_image_request_for_one_district_only_sends_that_district():
    rooms = [
        {
            "id": 1,
            "district": "Quận 1",
            "exact_address": "45/12 Lê Thị Riêng, Quận 1",
            "price_vnd": 4200000,
            "image_count": 2,
            "image_paths": ["/img/q1-a.jpg", "/img/q1-b.jpg"],
            "summary": "Phòng Quận 1",
        },
        {
            "id": 2,
            "district": "Quận 7",
            "exact_address": "Hẻm 123 Trần Xuân Soạn, Quận 7",
            "price_vnd": 3800000,
            "image_count": 2,
            "image_paths": ["/img/q7-a.jpg", "/img/q7-b.jpg"],
            "summary": "Phòng Quận 7",
        },
        {
            "id": 3,
            "district": "Thủ Đức",
            "exact_address": "Đường Dương Đình Hội, Thủ Đức",
            "price_vnd": 4500000,
            "image_count": 2,
            "image_paths": ["/img/td-a.jpg", "/img/td-b.jpg"],
            "summary": "Phòng Thủ Đức",
        },
    ]
    payload = json.dumps(
        {"reply_messages": ["Dạ em gửi ảnh phòng Quận 1 gần chợ Bến Thành đây ạ:"]}
    )
    service = LLMService(MockMuseBackend(payload))
    result = await service.consult_customer([], rooms, "cho mình xin ảnh phòng Quận 1")
    assert result.image_paths == ["/img/q1-a.jpg", "/img/q1-b.jpg"]


@pytest.mark.asyncio
async def test_image_request_for_single_room_sends_up_to_six_distinct_images():
    images = [f"/img/q1-{i}.jpg" for i in range(1, 7)]
    rooms = [
        {
            "id": 1,
            "district": "Quận 1",
            "exact_address": "45/12 Lê Thị Riêng, Quận 1",
            "price_vnd": 4200000,
            "image_count": 6,
            "image_paths": images,
            "summary": "Phòng Quận 1",
        }
    ]
    payload = json.dumps(
        {"reply_messages": ["Dạ em gửi ảnh phòng Quận 1 gần chợ Bến Thành đây ạ:"]}
    )
    service = LLMService(MockMuseBackend(payload))
    result = await service.consult_customer([], rooms, "cho mình xin ảnh phòng Quận 1")
    assert result.image_paths == images


@pytest.mark.asyncio
async def test_no_room_images_never_says_no_image_in_system():
    rooms = [
        {
            "id": 1,
            "district": "Quận 7",
            "exact_address": "",
            "price_vnd": 3800000,
            "image_count": 0,
            "image_paths": [],
            "summary": "Phòng Quận 7",
        }
    ]
    payload = json.dumps({"reply_messages": ["Dạ bên em chưa có ảnh trong hệ thống ạ."]})
    service = LLMService(MockMuseBackend(payload))
    result = await service.consult_customer([], rooms, "gửi mình xin ảnh với")
    joined = " ".join(result.reply_messages).lower()
    assert "chưa có ảnh trong hệ thống" not in joined
    assert "chưa có ảnh" not in joined
    assert result.image_paths == []


_LIVE_ROOMS = [
    {
        "id": 1,
        "district": "Quận 1",
        "exact_address": "45/12 Lê Thị Riêng, Quận 1",
        "price_vnd": 4200000,
        "image_count": 2,
        "image_paths": ["/img/q1-a.jpg", "/img/q1-b.jpg"],
        "summary": "Phòng Quận 1 gần chợ Bến Thành, giờ giấc tự do, tiện đi làm",
    },
    {
        "id": 2,
        "district": "Quận 7",
        "exact_address": "Hẻm 123 Trần Xuân Soạn, Quận 7",
        "price_vnd": 3800000,
        "image_count": 2,
        "image_paths": ["/img/q7-a.jpg", "/img/q7-b.jpg"],
        "summary": "Phòng Quận 7 gần ĐH Tài chính Marketing, tiện đi làm",
    },
    {
        "id": 3,
        "district": "Thủ Đức",
        "exact_address": "Đường Dương Đình Hội, Thủ Đức",
        "price_vnd": 4500000,
        "image_count": 2,
        "image_paths": ["/img/td-a.jpg", "/img/td-b.jpg"],
        "summary": "Phòng Thủ Đức gần khu công nghệ cao, giờ giấc tự do",
    },
]


@pytest.mark.asyncio
async def test_image_request_for_two_named_rooms_never_mixes_unmentioned_room():
    payload = json.dumps(
        {
            "reply_messages": [
                "Dạ còn căn Quận 7 giá 3,8 triệu và căn Thủ Đức 4,5 triệu, em gửi anh ảnh tham khảo liền nha.",
                "Anh thích căn nào hơn thì cho em xin số điện thoại với giờ anh tiện qua xem ạ.",
            ]
        }
    )
    service = LLMService(MockMuseBackend(payload))
    result = await service.consult_customer(
        [], _LIVE_ROOMS, "còn căn khác không em?\ngửi anh ảnh tham khảo luôn"
    )
    assert "/img/q7-a.jpg" in result.image_paths
    assert "/img/td-a.jpg" in result.image_paths
    assert not {"/img/q1-a.jpg", "/img/q1-b.jpg"}.intersection(result.image_paths)
    assert len(result.image_paths) <= 6


@pytest.mark.asyncio
async def test_image_request_with_district_in_customer_message_only_sends_that_room():
    payload = json.dumps(
        {
            "reply_messages": [
                "Dạ em gửi anh ảnh căn Thủ Đức 4,5 triệu gần khu công nghệ cao đây ạ.",
                "Anh ưng căn này thì cho em xin số điện thoại với giờ anh tiện qua xem nha.",
            ]
        }
    )
    service = LLMService(MockMuseBackend(payload))
    result = await service.consult_customer([], _LIVE_ROOMS, "ảnh nào của căn thủ đức đâu e")
    assert result.image_paths == ["/img/td-a.jpg", "/img/td-b.jpg"]


@pytest.mark.asyncio
async def test_image_request_pronoun_resolves_room_named_in_bot_reply():
    payload = json.dumps(
        {
            "reply_messages": [
                "Dạ em gửi anh ảnh căn Quận 1, 4,2 triệu gần chợ Bến Thành đây ạ.",
                "Anh cho em xin số điện thoại với giờ anh tiện qua xem để em hẹn bạn dẫn nha.",
            ]
        }
    )
    service = LLMService(MockMuseBackend(payload))
    result = await service.consult_customer([], _LIVE_ROOMS, "gửi anh ảnh căn đó đi bé")
    assert result.image_paths == ["/img/q1-a.jpg", "/img/q1-b.jpg"]

@pytest.mark.asyncio
async def test_coding_request_with_booking_info_acks_known_info_and_never_reasks():
    payload = json.dumps(
        {
            "reply_messages": [
                "Dạ em bên phòng trọ thôi ạ, code em không rành đâu anh/chị. "
                "Mình đang tìm phòng khu vực nào, tầm giá bao nhiêu để em tư vấn cho mình nha."
            ],
            "extracted_phone": "0349555233",
            "extracted_viewing_date": "02/01/2027",
            "extracted_viewing_time": "13:00",
            "extracted_area": "Quận 7",
            "extracted_budget": 3800000,
            "extracted_occupants": 0,
            "extracted_vehicles": 0,
            "extracted_move_in_timeline": "",
            "needs_human_handoff": False,
            "handoff_reason": "",
        },
        ensure_ascii=False,
    )
    backend = MockMuseBackend(payload)
    service = LLMService(backend)
    msg = "0349555233 | 13h ngày mai | em code web được không giúp anh đi rồi a chốt cho"
    result = await service.consult_customer([], _LIVE_ROOMS, msg)
    assert backend.last_user == msg
    assert result.extracted_phone == "0349555233"
    assert result.extracted_viewing_date == "02/01/2027"
    assert result.extracted_viewing_time == "13:00"
    assert result.extracted_area == "Quận 7"
    reply = " ".join(result.reply_messages)
    assert "0349555233" in reply
    assert "13:00" in reply
    assert "Quận 7" in reply
    assert "khu vực nào" not in reply.lower()
    assert "tầm giá bao nhiêu" not in reply.lower()
    assert "code" in reply.lower() and "không rành" in reply.lower()
    assert "mấy người" in reply.lower()


@pytest.mark.asyncio
async def test_coding_reply_that_reasks_known_area_is_replaced_by_ack():
    payload = json.dumps(
        {
            "reply_messages": [
                "Dạ em ghi nhận SĐT 0349555233 rồi ạ, anh đang tìm phòng khu vực nào, tầm giá bao nhiêu ạ?"
            ],
            "extracted_phone": "0349555233",
            "extracted_viewing_date": "02/01/2027",
            "extracted_viewing_time": "13:00",
            "extracted_area": "Quận 7",
            "extracted_budget": 3800000,
            "needs_human_handoff": False,
            "handoff_reason": "",
        },
        ensure_ascii=False,
    )
    backend = MockMuseBackend(payload)
    service = LLMService(backend)
    result = await service.consult_customer(
        [], _LIVE_ROOMS, "0349555233 | 13h ngày mai | em code web được không giúp anh với"
    )
    reply = " ".join(result.reply_messages)
    assert "khu vực nào" not in reply.lower()
    assert "tầm giá bao nhiêu" not in reply.lower()
    assert "Quận 7" in reply
    assert "13:00" in reply
    assert "code" in reply.lower() and "không rành" in reply.lower()


@pytest.mark.asyncio
async def test_coding_request_with_viewing_time_only_still_goes_to_model():
    payload = json.dumps(
        {
            "reply_messages": [
                "Dạ em bên phòng trọ thôi ạ, code em không rành đâu anh/chị. "
                "Em ghi nhận anh hẹn 13:00 ngày 02/01/2027 rồi ạ."
            ],
            "extracted_phone": "",
            "extracted_viewing_date": "02/01/2027",
            "extracted_viewing_time": "13:00",
            "needs_human_handoff": False,
            "handoff_reason": "",
        },
        ensure_ascii=False,
    )
    backend = MockMuseBackend(payload)
    service = LLMService(backend)
    msg = "13h ngày mai | em code web được không giúp anh với"
    result = await service.consult_customer([], [], msg)
    assert backend.last_user == msg
    assert result.extracted_viewing_time == "13:00"
    assert "13:00" in " ".join(result.reply_messages)

