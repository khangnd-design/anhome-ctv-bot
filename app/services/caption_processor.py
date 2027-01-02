from __future__ import annotations

import hashlib
import random
import re
from pathlib import Path

from PIL import Image

from app.services.group_router import strip_internal_posting_hints


# Matches Vietnamese mobile/landline phone numbers (03x, 05x, 07x, 08x, 09x, 02x, +84...)
# with optional dot/space/dash separators while avoiding monetary figures like 3.500.000.
VN_PHONE_REGEX = re.compile(
    r"(?<!\d)(?:(?:\+?84)|0)(?:[.\-\s]?\d){8,9}(?!\d)"
)
ZALO_LINK_REGEX = re.compile(
    r"(?:https?://)?(?:www\.)?zalo\.me/[0-9a-zA-Z._-]+",
    re.IGNORECASE,
)


def normalize_phone(raw_phone: str) -> str:
    digits = re.sub(r"\D", "", raw_phone)
    if digits.startswith("84") and len(digits) in (10, 11):
        digits = "0" + digits[2:]
    return digits


def is_valid_vn_phone(raw_phone: str) -> bool:
    digits = normalize_phone(raw_phone)
    return bool(re.fullmatch(r"0[235789]\d{8}", digits))


def extract_phone_numbers(text: str) -> list[str]:
    found: list[str] = []
    for match in VN_PHONE_REGEX.finditer(text):
        candidate = match.group(0)
        if is_valid_vn_phone(candidate):
            normalized = normalize_phone(candidate)
            if normalized not in found:
                found.append(normalized)
    return found


GENERIC_CONTACT_PHRASES = {
    "xem phòng",
    "trực tiếp",
    "chính chủ",
    "ngay",
    "số",
    "sdt",
    "sđt",
    "miễn phí",
    "zalo",
    "call",
    "sms",
    "fb",
    "facebook",
    "tele",
    "telegram",
    "messenger",
    "hotline",
    "nhắn tin",
    "gọi",
    "inbox",
    "ib",
    "tư vấn",
    "đặt lịch",
    "phòng trọ",
    "24/7",
    "liên hệ",
    "lh",
    "cho thuê",
    "thuê",
    "thuê phòng",
    "xem nhà",
    "hỗ trợ",
}

STANDALONE_PRONOUNS = {
    "mình",
    "em",
    "anh",
    "chị",
    "bạn",
    "shop",
    "admin",
    "chủ",
    "chủ nhà",
}

NON_NAME_CONTEXT_WORDS = {
    "quận",
    "phường",
    "đường",
    "hẻm",
    "khu",
    "gần",
    "giá",
    "chỉ",
    "phòng",
    "cọc",
    "điện",
    "nước",
    "ban công",
    "nội thất",
    "thuê",
}


def _is_generic_contact_phrase(text: str) -> bool:
    cleaned = (text or "").strip().lower()
    if not cleaned:
        return True
    if cleaned in GENERIC_CONTACT_PHRASES:
        return True
    tokens = [t.strip() for t in re.split(r"[/,\-&+]+", cleaned) if t.strip()]
    return bool(tokens) and all(t in GENERIC_CONTACT_PHRASES for t in tokens)


CONTACT_PREFIX_NAME_REGEX = re.compile(
    r"(?P<prefix>(?:liên\s*hệ|lh|call\s*/\s*zalo|zalo\s*/\s*call|nhắn\s*zalo|add\s*zalo|kết\s*bạn\s*zalo|nhắn\s*tin|nhắn|gọi\s*điện|gọi|call|zalo|hotline|tư\s*vấn|người\s*liên\s*hệ|inbox|ib)\s*[:\-–]?\s*(?:(?:trực\s*tiếp\s+)?(?:cho|gặp|với|qua)\s+)?)"
    r"(?P<honorific>(?:chị|c\.|anh|a\.|em|e\.|ms\.?|mr\.?|mrs\.?|bạn)\s+)?"
    r"(?P<name>[A-ZÀ-Ỹa-zà-ỹ][^\n,.;:!?0-9()\-–/]{1,35}?)"
    r"(?=\s*[:\-–(]?\s*(?:(?:\+?84|0)(?:[.\-\s]?\d){8,9})|\s+(?:nhé|nha|nhá|ạ|để\s+xem|xem\s+phòng|tư\s+vấn|hỗ\s+trợ)(?=\s|[.!?,]|$)|\s*[.!?(\n]|\s*$)",
    re.IGNORECASE | re.MULTILINE,
)

# Matches emoji/start-of-line contact format: "☎️ NHỰT – 0901234567" or "📞 Minh Anh - 0912 345 678"
LINE_NAME_BEFORE_PHONE_REGEX = re.compile(
    r"^(?P<lead>[^\w\n]*)"
    r"(?P<honorific>(?:chị|c\.|anh|a\.|em|e\.|ms\.?|mr\.?|mrs\.?|bạn)\s+)?"
    r"(?P<name>[A-ZÀ-Ỹa-zà-ỹ][^\n,;:0-9()\-–/|]{1,29}?)"
    r"(?P<sep>\s*(?:[–\-:|])\s*)"
    r"(?P<phone>(?:\+?84|0)(?:[.\-\s]?\d){8,9})",
    re.IGNORECASE | re.MULTILINE,
)

PHONE_PAREN_NAME_REGEX = re.compile(
    r"(?P<phone>(?<!\d)(?:(?:\+?84)|0)(?:[.\-\s]?\d){8,9}(?!\d))\s*\(\s*"
    r"(?P<person>(?:(?:chị|c\.|anh|a\.|em|e\.|ms\.?|mr\.?|mrs\.?|bạn)\s+)?[A-ZÀ-Ỹa-zà-ỹ][^\n()0-9]{1,30}?)"
    r"\s*\)",
    re.IGNORECASE,
)

PHONE_DASH_NAME_REGEX = re.compile(
    r"(?P<phone>(?<!\d)(?:(?:\+?84)|0)(?:[.\-\s]?\d){8,9}(?!\d))(?P<sep>\s*[-–]\s*)"
    r"(?P<honorific>(?:chị|c\.|anh|a\.|em|e\.|ms\.?|mr\.?|mrs\.?|bạn)\s+)?"
    r"(?P<name>[A-ZÀ-Ỹa-zà-ỹ][^\n,.;:!?0-9()\-–/]{1,25})",
    re.IGNORECASE,
)


def _insert_missing_contact(caption: str, contact: str) -> str:
    icon = re.search(r"(?:☎\ufe0f?|📞|📲)[ \t]*", caption)
    if icon:
        tail = caption[icon.end():]
        gap = " " if tail and not tail.startswith("\n") else ""
        return caption[:icon.start()] + icon.group().rstrip() + " " + contact + gap + tail
    return f"{caption.rstrip()}\n\n☎️ {contact}"


def replace_contact_phone(caption: str, ctv_phone: str) -> str:
    """Replace all Vietnamese phone numbers and zalo.me links with the CTV's phone."""
    clean_ctv_phone = normalize_phone(ctv_phone)
    if not clean_ctv_phone:
        return caption

    def _replace_phone(match: re.Match[str]) -> str:
        raw = match.group(0)
        return clean_ctv_phone if is_valid_vn_phone(raw) else raw

    updated = ZALO_LINK_REGEX.sub(f"zalo.me/{clean_ctv_phone}", caption)
    updated = VN_PHONE_REGEX.sub(_replace_phone, updated)

    # Append CTV contact line if original caption contained no phone number at all
    if clean_ctv_phone not in updated:
        updated = _insert_missing_contact(updated, clean_ctv_phone)
    return updated


def replace_contact_info(
    caption: str, ctv_phone: str, ctv_name: str = "", replace_name: bool = True
) -> str:
    """Replace contact phone numbers and (optionally) contact person names with CTV info.

    Only modifies names anchored to explicit contact labels or adjacent to phone numbers,
    so street names, districts, and landmarks remain untouched.
    """
    updated = strip_internal_posting_hints(caption)
    clean_name = (ctv_name or "").strip()

    if replace_name and clean_name:
        def _replace_prefix_name(match: re.Match[str]) -> str:
            prefix = match.group("prefix")
            honorific = match.group("honorific") or ""
            name = match.group("name").strip()
            low_name = name.lower()
            if (
                _is_generic_contact_phrase(low_name)
                or low_name in STANDALONE_PRONOUNS
                or any(low_name.startswith(p + " ") for p in GENERIC_CONTACT_PHRASES)
                or any(w in low_name for w in NON_NAME_CONTEXT_WORDS)
                or len(name.split()) > 4
                or clean_name.lower() in low_name
            ):
                return match.group(0)
            if not honorific and not name[0].isupper():
                return match.group(0)
            return f"{prefix}{clean_name}"

        def _replace_line_name_before_phone(match: re.Match[str]) -> str:
            lead = match.group("lead")
            name = match.group("name").strip()
            sep = match.group("sep")
            phone = match.group("phone")
            if not is_valid_vn_phone(phone):
                return match.group(0)
            low_name = name.lower()
            if _is_generic_contact_phrase(low_name):
                return match.group(0)
            if any(w in low_name for w in NON_NAME_CONTEXT_WORDS):
                return match.group(0)
            if len(name.split()) > 4:
                return match.group(0)
            return f"{lead}{clean_name}{sep}{phone}"

        def _replace_paren_name(match: re.Match[str]) -> str:
            phone = match.group("phone")
            person = match.group("person").strip()
            if not is_valid_vn_phone(phone) or _is_generic_contact_phrase(person):
                return match.group(0)
            line_start = match.string.rfind("\n", 0, match.start()) + 1
            line_prefix = match.string[line_start : match.start()]
            if clean_name.lower() in line_prefix.lower():
                return phone
            return f"{phone} ({clean_name})"

        def _replace_dash_name(match: re.Match[str]) -> str:
            phone = match.group("phone")
            sep = match.group("sep")
            honorific = match.group("honorific") or ""
            name = match.group("name").strip()
            low_name = name.lower()
            if not is_valid_vn_phone(phone):
                return match.group(0)
            if (
                _is_generic_contact_phrase(low_name)
                or low_name in STANDALONE_PRONOUNS
                or any(low_name.startswith(p + " ") for p in GENERIC_CONTACT_PHRASES)
                or any(w in low_name for w in NON_NAME_CONTEXT_WORDS)
                or len(name.split()) > 4
                or clean_name.lower() in low_name
            ):
                return match.group(0)
            if not honorific and not name[0].isupper():
                return match.group(0)
            line_start = match.string.rfind("\n", 0, match.start()) + 1
            line_prefix = match.string[line_start : match.start()]
            if clean_name.lower() in line_prefix.lower():
                return phone
            return f"{phone}{sep}{clean_name}"

        updated = CONTACT_PREFIX_NAME_REGEX.sub(_replace_prefix_name, updated)
        updated = LINE_NAME_BEFORE_PHONE_REGEX.sub(_replace_line_name_before_phone, updated)
        updated = PHONE_PAREN_NAME_REGEX.sub(_replace_paren_name, updated)
        updated = PHONE_DASH_NAME_REGEX.sub(_replace_dash_name, updated)

    clean_ctv_phone = normalize_phone(ctv_phone)
    if not clean_ctv_phone:
        return updated

    had_phone = bool(extract_phone_numbers(updated)) or bool(ZALO_LINK_REGEX.search(updated))
    if had_phone:
        return replace_contact_phone(updated, clean_ctv_phone)

    contact_label = f"{clean_name} - {clean_ctv_phone}" if (replace_name and clean_name) else clean_ctv_phone
    return _insert_missing_contact(updated, contact_label)


def create_unique_image_variant(source_path: Path, output_dir: Path) -> Path:
    """Strip EXIF metadata and apply a 1px micro-crop to produce a unique image hash."""
    output_dir.mkdir(parents=True, exist_ok=True)
    with Image.open(source_path) as img:
        rgb_img = img.convert("RGB")
        width, height = rgb_img.size

        if width > 10 and height > 10:
            left = random.randint(0, 1)
            top = random.randint(0, 1)
            right = width - random.randint(1, 2)
            bottom = height - random.randint(1, 2)
            rgb_img = rgb_img.crop((left, top, right, bottom))

        quality = random.randint(88, 94)
        token = hashlib.sha256(
            f"{source_path.name}:{random.random()}".encode("utf-8")
        ).hexdigest()[:10]
        dest = output_dir / f"{source_path.stem}_{token}.jpg"
        rgb_img.save(dest, format="JPEG", quality=quality, optimize=True)
    return dest
