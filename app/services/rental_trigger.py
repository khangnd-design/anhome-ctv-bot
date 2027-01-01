"""Rental-intent filter shared by the two personal inboxes."""

import re

from app.services.caption_processor import extract_phone_numbers
from app.services.room_matcher import parse_budget_vnd, strip_vn_accents

GREETING_TRIGGER_KEYWORDS = (
    "hi",
    "hello",
    "alo",
    "chào bạn",
    "chào shop",
    "chào anh",
    "chào chị",
    "chào em",
    "shop ơi",
    "ad ơi",
    "anh ơi",
    "chị ơi",
    "em ơi",
    "bạn ơi",
    "hỏi chút",
    "hỏi xíu",
)

DEFAULT_RENTAL_TRIGGER_KEYWORDS = (
    "xin tt",
    "xin thông tin",
    "xin info",
    "thông tin",
    "tư vấn",
    "quan tâm",
    "còn k",
    "còn ạ",
    "căn này",
    "bài đăng",
    "cho mình hỏi",
    "cho em hỏi",
    "nhà trọ",
    "ở ghép",
    "ktx",
    "ký túc xá",
    "sleepbox",
    "nguyên căn",
    "phòng",
    "trọ",
    "thuê",
    "giá",
    "cọc",
    "xem phòng",
    "còn không",
    "còn ko",
    "còn phòng",
    "điện nước",
    "tiền điện",
    "tiền nước",
    "vị trí",
    "địa chỉ",
    "đường",
    "hẻm",
    "phường",
    "quận",
    "khu vực",
    "chung cư",
    "studio",
    "duplex",
    "căn hộ",
    "gác",
    "ban công",
    "nội thất",
    "máy lạnh",
    "máy giặt",
    "thang máy",
    "gần",
    "gần đh",
    "đại học",
    "đh",
    "chợ",
    "gần chợ",
    "aeon",
    "lịch xem",
    "sđt",
    "sdt",
    "Hồ Chí Minh",
    "Sài Gòn",
    "HCM",
    "TPHCM",
    "Thủ Đức",
    "Bình Thạnh",
    "Tân Phú",
    "Bình Tân",
    "Tân Bình",
    "Gò Vấp",
    "Phú Nhuận",
    "Nhà Bè",
    "Bình Chánh",
    "Hóc Môn",
    "Củ Chi",
    "Cần Giờ",
    "Hà Nội",
    "HN",
    "Cầu Giấy",
    "Đống Đa",
    "Hai Bà Trưng",
    "Bắc Từ Liêm",
    "Nam Từ Liêm",
    "Hoàn Kiếm",
    "Ba Đình",
    "Thanh Xuân",
    "Tây Hồ",
    "Hà Đông",
    "Long Biên",
    "Hoàng Mai",
    "Gia Lâm",
    "Bình Dương",
    "Dĩ An",
    "Thuận An",
    "Thủ Dầu Một",
    "Bến Cát",
    "Tân Uyên",
    "Cần Thơ",
    "Ninh Kiều",
    "Bình Thủy",
    "Cái Răng",
    "Ô Môn",
    "Thốt Nốt",
    "Đà Nẵng",
    "Hải Châu",
    "Sơn Trà",
    "Liên Chiểu",
    "Thanh Khê",
    "Cẩm Lệ",
    "Ngũ Hành Sơn",
    *(f"q{i}" for i in range(1, 13)),
)


def split_trigger_keywords(value: str) -> list[str]:
    return [term.strip() for term in re.split(r"[,;\n]", value or "") if term.strip()]


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", strip_vn_accents(text)))


# Match complete words. Bare “cho” often means “give”, not “market”.
_GREETINGS = frozenset(map(_words, GREETING_TRIGGER_KEYWORDS))
_DEFAULT_TERMS = frozenset(_words(term) for term in DEFAULT_RENTAL_TRIGGER_KEYWORDS if term != "chợ")


def matches_rental_trigger(
    text: str,
    *,
    has_incoming_image: bool = False,
    is_existing_customer: bool = False,
    is_non_friend: bool = False,
    custom_keywords: list[str] | None = None,
    trigger_enabled: bool = True,
) -> bool:
    text = (text or "").strip().casefold()
    words = _words(text)
    if not trigger_enabled:
        return bool(text) or is_existing_customer or (has_incoming_image and is_non_friend)
    if not is_non_friend and words in _GREETINGS:
        return False
    if is_existing_customer or (has_incoming_image and is_non_friend):
        return True
    if not text:
        return False
    if parse_budget_vnd(text) > 0 or extract_phone_numbers(text):
        return True
    if re.search(r"\bchợ\b", text):
        return True
    normalized = f" {words} "
    if is_non_friend and any(f" {term} " in normalized for term in _GREETINGS):
        return True
    if any(f" {term} " in normalized for term in map(_words, custom_keywords or []) if term and term not in _GREETINGS):
        return True
    # Folding Vietnamese diacritics also turns “đi ăn” into “Dĩ An”.
    clean = re.sub(r"\b(?:đi ăn|gia đình|trò chơi|trò chuyện)\b", " ", text)
    normalized = f" {_words(clean)} "
    return any(f" {term} " in normalized for term in _DEFAULT_TERMS)
