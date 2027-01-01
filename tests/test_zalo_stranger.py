from app.config import settings
from app.db.models import BotSettings
from app.main import app
from app.services.room_matcher import parse_budget_vnd
from app.workers.zalo_worker import (
    ZaloWorker,
    clean_zalo_bubble_text,
    is_group_chat_header,
    is_outgoing_preview,
    is_rental_inquiry,
)


def test_zalo_selectors_include_stranger_messages_and_tabs():
    zalo_sel = settings.load_selectors().get("zalo_web", {})
    assert "stranger_messages_entry" in zalo_sel
    assert "Tin nhắn từ người lạ" in zalo_sel["stranger_messages_entry"]
    assert "stranger_accept_button" in zalo_sel
    assert "stranger_back_button" in zalo_sel
    assert "priority_tab" in zalo_sel
    assert "other_tab" in zalo_sel


def test_zalo_worker_has_candidate_processor():
    assert hasattr(ZaloWorker, "_process_candidates_in_current_view")
    assert hasattr(ZaloWorker, "_handle_open_chat")


def test_zalo_poll_now_route_registered():
    paths = {route.path for route in app.routes if hasattr(route, "path")}
    assert "/api/zalo/poll-now" in paths


def test_rental_inquiry_filter_protects_friends_and_detects_renters():
    assert is_rental_inquiry("Chào bạn, phòng này còn không ạ? Điện nước tính sao?") is True
    assert is_rental_inquiry("ở quê bn ăn cua miễn phí bro") is False
    assert is_rental_inquiry("0912345678 chiều 4h nhé") is True
    assert is_rental_inquiry("ok nha bạn", is_existing_customer=True) is True


def test_zalo_trigger_disabled_replies_to_any_message():
    cfg = BotSettings(rental_trigger_enabled=False)
    assert is_rental_inquiry("ăn cơm chưa bro", cfg=cfg) is True
    assert is_rental_inquiry("hi", cfg=cfg) is True
    assert is_rental_inquiry("em biết code không?", cfg=cfg) is True
    assert is_rental_inquiry("", cfg=cfg) is False


def test_group_chat_and_outgoing_preview_detection():
    assert is_group_chat_header("SGW BADMINTON CLUB\n42 thành viên") is True
    assert is_group_chat_header("tắc\nNGƯỜI LẠ") is False
    assert is_outgoing_preview("Bạn: [Tài khoản ngân hàng]") is True
    assert is_outgoing_preview("Chào bạn, phòng này còn không ạ?") is False


def test_clean_zalo_bubble_text_strips_timestamps_and_reactions():
    raw = "Chào bạn, phòng này còn không ạ?\n02:03\n/-strong\n/-heart\n:>\n:o\n:-((\n:-h"
    assert clean_zalo_bubble_text(raw) == "Chào bạn, phòng này còn không ạ?"


def test_parse_budget_and_rental_trigger_ignore_non_price_vietnamese_words():
    for non_price in ("vcl từ 1 trận thành 100", "2 trước khi đi", "1 trên 10", "3 trong số đó"):
        assert parse_budget_vnd(non_price) == 0
        assert is_rental_inquiry(non_price) is False
    assert parse_budget_vnd("4.5tr") == 4_500_000
    assert parse_budget_vnd("4,5 triệu") == 4_500_000
    assert parse_budget_vnd("#4TR490") == 4_490_000


def test_clean_zalo_bubble_text_strips_typing_indicator_and_date_dividers():
    assert clean_zalo_bubble_text("21:04 Hôm nay\ncc\ntài\nđang soạn tin", customer_name="tài") == "cc"
    assert clean_zalo_bubble_text("tài\nđang soạn tin", customer_name="tài") == ""
