from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

from app.services.group_router import strip_internal_posting_hints
from app.services.room_matcher import (
    extract_address_line,
    parse_budget_vnd,
    strip_vn_accents,
)


def _normalized(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text or "").split()).casefold()


def group_post_fingerprint(source_group_key: str, caption: str) -> str:
    return hashlib.sha256(f"{source_group_key}\0{_normalized(caption)}".encode()).hexdigest()


def is_emoji_separator(text: str) -> bool:
    value = (text or "").strip()
    return bool(value) and not any(unicodedata.category(char)[0] in {"L", "N"} for char in value)


def parse_group_price(text: str) -> int:
    """Recognize group price spellings without changing the saved source caption."""
    value = re.sub(r"(?i)(\d{1,2})[.,](\d{3})\s*k\b", r"\1\2k", text)
    value = re.sub(r"(?i)(\d{1,2}\s*tr\d{3})k\b", r"\1", value)
    return parse_budget_vnd(value)


def _valid_caption(text: str) -> bool:
    value = _normalized(text)
    if len(value) < 20:
        return False
    if "?" in value and len(value) < 160:
        return False
    low = strip_vn_accents(value)
    rental = bool(re.search(r"\b(?:phong|can ho|studio|cho thue|nha tro)\b", low))
    price = parse_group_price(value) > 0
    address = bool(extract_address_line(text)) or bool(
        re.search(r"(?m)^\s*\d+[a-z]?(?:/\d+[a-z]?)*[ \t]+[a-z]+[ \t]+[a-z]+\b", strip_vn_accents(text))
    )
    if (rental and (price or address)) or (price and address):
        return True
    # Source captions can list only an address, utilities and furniture, without a rent price.
    amenities = set(re.findall(
        r"\b(?:dien(?! thoai)|nuoc|xe|dich vu|quan ly|wifi|noi that|ke bep|gac|"
        r"may lanh|thang may|ban cong|cua so|thu cung|nuoi thu|wc rieng|gio giac)\b",
        low,
    ))
    return len(amenities) >= 2 or (address and bool(amenities))


@dataclass
class ParsedGroupPost:
    raw_caption: str
    messages: list[dict[str, Any]]
    sold_out: bool = False

    @property
    def message_ids(self) -> list[str]:
        return list(dict.fromkeys(str(msg["msg_id"]) for msg in self.messages if msg.get("msg_id")))

    @property
    def image_urls(self) -> list[str]:
        return list(dict.fromkeys(url for msg in self.messages for url in msg.get("image_urls", []) if url))

    @property
    def image_paths(self) -> list[str]:
        return list(
            dict.fromkeys(path for msg in self.messages for path in msg.get("image_paths", []) if path)
        )


def is_sold_out_reply(message: dict[str, Any]) -> bool:
    if not any(
        message.get(key)
        for key in (
            "quoted_msg_id",
            "quoted_text",
            "quoted_image_urls",
            "quoted_image_hashes",
        )
    ):
        return False
    low = strip_vn_accents(_normalized(message.get("text", "")))
    if not low or len(low) > 180 or "?" in low:
        return False
    if re.search(r"\b(?:khong|chua)\b|\b(?:bao gio|khi nao|bao nhieu)\b", low):
        return False
    if re.fullmatch(r"het(?:\s+(?:r|roi|nha|nhe|a|ak|nhe a))*[.!…\s]*", low):
        return True
    return bool(
        re.search(
            r"\b(?:het (?:phong|can|nha|roi|nhe)|da (?:coc|chot)|full phong|"
            r"ngung (?:nhan|ban)|tam het)\b",
            low,
        )
    )


def _image_identity(url: str) -> str:
    parts = urlsplit(url)
    path = unquote(parts.path)
    path = re.sub(r"/(?:thumb(?:nail)?s?|original|large|small)/", "/", path, flags=re.IGNORECASE)
    # Image IDs may live in the query. Discard only known signing/resize fields.
    volatile = {
        "token",
        "key",
        "expires",
        "time",
        "sign",
        "signature",
        "w",
        "h",
        "width",
        "height",
        "size",
        "quality",
    }
    query = urlencode(
        [
            (name, value)
            for name, value in parse_qsl(parts.query, keep_blank_values=True)
            if name.casefold() not in volatile
        ]
    )
    return f"{parts.netloc.casefold()}{path}" + (f"?{query}" if query else "")


def quote_matches(messages: list[dict[str, Any]], reply: dict[str, Any]) -> bool:
    """Check one candidate. The caller must require exactly one matching post."""
    quoted_id = str(reply.get("quoted_msg_id") or "")
    if quoted_id:
        return any(
            quoted_id in {str(msg.get("msg_id") or ""), *map(str, msg.get("msg_id_aliases", []))}
            for msg in messages
        )
    sender = _normalized(reply.get("quoted_sender", ""))
    candidates = [msg for msg in messages if not sender or _normalized(msg.get("sender", "")) == sender]
    quoted_images = {_image_identity(url) for url in reply.get("quoted_image_urls", []) if url}
    images = {_image_identity(url) for msg in candidates for url in msg.get("image_urls", []) if url}
    if quoted_images & images:
        return True
    hashes = {value for msg in candidates for value in msg.get("image_hashes", []) if value}
    if hashes.intersection(reply.get("quoted_image_hashes", [])):
        return True
    snippet = _normalized(reply.get("quoted_text", ""))
    if len(snippet) < 16 or strip_vn_accents(snippet) in {
        "[hinh anh]",
        "[anh]",
        "[image]",
    }:
        return False
    return any(snippet in _normalized(msg.get("text", "")) for msg in candidates)


def parse_group_posts(messages: list[dict[str, Any]]) -> list[ParsedGroupPost]:
    """Split chronological messages. Without separators, preserve the initial media order."""
    posts: list[ParsedGroupPost] = []
    block: list[dict[str, Any]] = []
    caption = ""
    image_first = False

    def flush() -> None:
        nonlocal block, caption, image_first
        if caption:
            angry = any(
                "😡" in str(reaction) or re.search(r"\bangry\b", str(reaction), re.IGNORECASE)
                for msg in block
                for reaction in msg.get("reactions", [])
            )
            posts.append(ParsedGroupPost(caption, block, bool(angry)))
        block, caption, image_first = [], "", False

    for message in messages:
        if message.get("is_system") or is_sold_out_reply(message):
            continue
        text = (message.get("text") or "").strip()
        has_images = bool(message.get("image_urls") or message.get("image_paths"))
        if not has_images and is_emoji_separator(text):
            flush()
            continue
        if block and text and not strip_internal_posting_hints(text).strip():
            # Source admins can send posting directions after the album as a separate message.
            block.append(message)
            if caption:
                caption += "\n" + text
            continue
        is_caption = _valid_caption(text)
        if not (has_images or is_caption):
            continue
        if caption and (is_caption or (image_first and has_images)):
            flush()
        if not block:
            image_first = has_images and not is_caption
        block.append(message)
        if is_caption:
            hints = [
                msg["text"].strip() for msg in block[:-1]
                if msg.get("text") and not strip_internal_posting_hints(msg["text"]).strip()
            ]
            caption = "\n".join([*hints, text])
    flush()

    for reply in messages:
        if is_sold_out_reply(reply):
            matched = [post for post in posts if quote_matches(post.messages, reply)]
            if len(matched) == 1:
                matched[0].sold_out = True
    return posts
