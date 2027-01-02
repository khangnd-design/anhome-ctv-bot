import hashlib
from pathlib import Path

from PIL import Image

from app.services.caption_processor import (
    create_unique_image_variant,
    extract_phone_numbers,
    replace_contact_info,
    replace_contact_phone,
)


def test_replace_contact_phone_preserves_room_prices():
    raw = (
        "Phòng studio full nội thất Bình Thạnh\n"
        "Giá chỉ 3.500.000 đ/tháng (cọc 3500000)\n"
        "Liên hệ chị Lan: 0901.234.567 hoặc +84 912 345 678\n"
        "Zalo: https://zalo.me/0901234567"
    )
    updated = replace_contact_phone(raw, "0988 777 666")
    assert "3.500.000" in updated
    assert "3500000" in updated
    assert "0901.234.567" not in updated
    assert "0912345678" not in updated
    assert "0988777666" in updated
    assert "zalo.me/0988777666" in updated


def test_replace_contact_phone_appends_when_missing():
    raw = "Phòng trọ mới xây Quận 7, giá 4tr2 full nội thất."
    updated = replace_contact_phone(raw, "0988777666")
    assert "0988777666" in updated
    assert "4tr2" in updated


def test_extract_phone_numbers():
    msg = "Mình tên Nam, sdt 0356-111-222, chiều 3h mình qua xem nha"
    assert extract_phone_numbers(msg) == ["0356111222"]


def test_create_unique_image_variant_changes_hash(tmp_path: Path):
    src = tmp_path / "room.jpg"
    Image.new("RGB", (200, 200), color=(120, 180, 220)).save(src, format="JPEG", quality=95)
    src_hash = hashlib.sha256(src.read_bytes()).hexdigest()

    variant = create_unique_image_variant(src, tmp_path / "out")
    assert variant.exists()
    variant_hash = hashlib.sha256(variant.read_bytes()).hexdigest()
    assert variant_hash != src_hash


def test_replace_contact_info_replaces_name_and_phone_preserving_address():
    raw = (
        "Phòng studio Đường Nguyễn Văn Đậu, Bình Thạnh, gần ĐHQG Thủ Đức\n"
        "Giá 3.500.000 đ/tháng (4tr1 full nội thất)\n"
        "Liên hệ chị Lan: 0901.234.567\n"
        "LH: Anh Minh - 0912 345 678\n"
        "Call: 0909.888.777 (Ms Hoa)"
    )
    updated = replace_contact_info(raw, "0847952922", ctv_name="Nguyễn Duy Khang", replace_name=True)
    assert "Đường Nguyễn Văn Đậu, Bình Thạnh, gần ĐHQG Thủ Đức" in updated
    assert "3.500.000" in updated
    assert "4tr1" in updated
    assert "chị Lan" not in updated
    assert "Anh Minh" not in updated
    assert "Ms Hoa" not in updated
    assert "Nguyễn Duy Khang" in updated
    assert "0847952922" in updated


def test_replace_contact_info_respects_replace_name_false():
    raw = "Liên hệ chị Lan: 0901.234.567"
    updated = replace_contact_info(raw, "0847952922", ctv_name="Nguyễn Duy Khang", replace_name=False)
    assert "chị Lan" in updated
    assert "0847952922" in updated
    assert "0901.234.567" not in updated


def test_replace_emoji_prefixed_name_before_phone_preserves_zalo_call():
    raw = (
        "👀 TÂN PHÚ – PHÒNG BAN CÔNG 19M², CHỈ #4TR490!\n"
        "📍 Khu Phan Anh – Hiệp Tân, Tân Phú.\n"
        "☎️ NHỰT – 0901234567 (Zalo/Call)"
    )
    updated = replace_contact_info(raw, "0847952922", ctv_name="Nguyễn Duy Khang", replace_name=True)
    assert "👀 TÂN PHÚ – PHÒNG BAN CÔNG 19M², CHỈ #4TR490!" in updated
    assert "📍 Khu Phan Anh – Hiệp Tân, Tân Phú." in updated
    assert "NHỰT" not in updated
    assert "☎️ Nguyễn Duy Khang – 0847952922 (Zalo/Call)" in updated


def test_replace_emoji_name_before_phone_no_duplicate_trailing_name():
    assert (
        replace_contact_info("☎️ NHỰT – 0901234567 (Hồng Nhựt)", "0847952922", ctv_name="Nguyễn Duy Khang")
        == "☎️ Nguyễn Duy Khang – 0847952922"
    )
    assert (
        replace_contact_info("☎️ NHỰT – 0901234567", "0847952922", ctv_name="Nguyễn Duy Khang")
        == "☎️ Nguyễn Duy Khang – 0847952922"
    )


def test_replace_zalo_cho_name_and_variants():
    raw = (
        "🔥 KHAI TRƯƠNG DỰ ÁN MỚI – TRƯỜNG CHINH\n\n"
        "📍Trường Chinh gần etown cộng hoà tân bình\n\n"
        "#3tr6 máy lạnh tủ bếp\n\n"
        "Không gian rộng rãi, thoáng mát.rộng 25m2\n\n"
        "📲 0901234567 zalo cho Lam"
    )
    updated = replace_contact_info(raw, "0847952925", ctv_name="Nguyễn Duy Khang", replace_name=True)
    assert "TRƯỜNG CHINH" in updated
    assert "📍Trường Chinh gần etown cộng hoà tân bình" in updated
    assert "#3tr6" in updated
    assert "25m2" in updated
    assert "📲 0847952925 zalo cho Nguyễn Duy Khang" in updated

    assert (
        replace_contact_info("📲 0901234567 zalo cho em Lam nha", "0847952925", ctv_name="Nguyễn Duy Khang")
        == "📲 0847952925 zalo cho Nguyễn Duy Khang nha"
    )
    assert (
        replace_contact_info(
            "📲 0901234567 gọi trực tiếp gặp chị Trúc Lam để xem phòng",
            "0847952925",
            ctv_name="Nguyễn Duy Khang",
        )
        == "📲 0847952925 gọi trực tiếp gặp Nguyễn Duy Khang để xem phòng"
    )
    assert (
        replace_contact_info("📞 0901234567 - Lam", "0847952925", ctv_name="Nguyễn Duy Khang")
        == "📞 0847952925 - Nguyễn Duy Khang"
    )
    assert (
        replace_contact_info("📞 0901234567 - Zalo Lam", "0847952925", ctv_name="Nguyễn Duy Khang")
        == "📞 0847952925 - Zalo Nguyễn Duy Khang"
    )


def test_replace_zalo_cho_safety_negative_cases():
    assert (
        replace_contact_info("📲 0901234567 zalo cho thuê phòng", "0847952925", ctv_name="Nguyễn Duy Khang")
        == "📲 0847952925 zalo cho thuê phòng"
    )
    assert (
        replace_contact_info("📲 0901234567 zalo cho em", "0847952925", ctv_name="Nguyễn Duy Khang")
        == "📲 0847952925 zalo cho em"
    )
    assert (
        replace_contact_info("📞 0901234567 - Zalo/Call", "0847952925", ctv_name="Nguyễn Duy Khang")
        == "📞 0847952925 - Zalo/Call"
    )


def test_internal_posting_hint_is_removed_before_contact_replacement():
    raw = (
        "📍Hoàng Văn Thụ giao Sầm Sơn - Phường 2 - Tân Bình\n\n"
        "#3tr190k  gác, bancol máy lạnh\n\n"
        "* GIỜ GIẤC TỰ DO, Máy giặt chung\n\n"
        "Ngay sân bay thuận tiện di chuyển các quận lân cận\n\n"
        "📲 0798366897 zalo cho Lam\n"
        "ĐĂNG BÀI - RẢI CMT DẠO 👉🏻 Tân Bình - Tân Phú - quận 10\n\n"
    )
    result = replace_contact_info(raw, "0901234567", ctv_name="An")
    assert result.endswith("📲 0901234567 zalo cho An")
    assert "Lam" not in result and "0798366897" not in result and "ĐĂNG BÀI" not in result
    assert result.splitlines()[0] == raw.splitlines()[0]
    assert "#3tr190k  gác, bancol máy lạnh" in result
    from app.services.group_router import strip_internal_posting_hints
    expected = raw[:raw.index("ĐĂNG BÀI")].rstrip()
    assert strip_internal_posting_hints(raw) == expected
    assert replace_contact_info(raw, "", replace_name=False) == expected
    untouched = "Phòng cho thuê gần sân bay\nKhách được đăng bài tìm bạn ở ghép.\n📲 0798366897"
    assert strip_internal_posting_hints(untouched) == untouched
