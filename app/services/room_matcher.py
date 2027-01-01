from __future__ import annotations

import json
import re
import unicodedata
from typing import Any


STOP_WORDS = {
    "chao",
    "ban",
    "anh",
    "chi",
    "em",
    "minh",
    "cho",
    "hoi",
    "phong",
    "tro",
    "nay",
    "con",
    "khong",
    "khong",
    "xem",
    "gia",
    "bao",
    "nhieu",
    "voi",
    "nha",
    "a",
    "o",
    "tai",
    "gan",
    "khu",
    "vuc",
    "duong",
    "phuong",
    "quan",
    "muon",
    "thue",
    "tim",
    "co",
    "va",
    "la",
    "di",
}


def strip_vn_accents(text: str) -> str:
    if not text:
        return ""
    replaced = text.replace("đ", "d").replace("Đ", "D")
    nfd = unicodedata.normalize("NFD", replaced)
    return "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn").lower()


def parse_budget_vnd(text: str) -> int:
    """Parse Vietnamese rental prices (#4TR490, 4tr5, 3.800.000, 4500k, 3tr) into VND."""
    if not text:
        return 0

    # Format: 4.5tr / 4,5tr / 4.5 triệu
    m_dec = re.search(
        r"(?<!\w)#?(\d{1,2})[.,](\d{1,2})\s*(?:tr|triệu|trieu)(?:đ\b)?(?!\w)",
        text,
        re.IGNORECASE,
    )
    if m_dec:
        return round(float(f"{m_dec.group(1)}.{m_dec.group(2)}") * 1_000_000)

    # Format: 4tr490, 2tr790k, 4tr5, 3tr (strict boundary excludes '1 trận' / '2 trước').
    m = re.search(
        r"(?<![\w.,])#?(\d{1,2})\s*(?:tr|triệu|trieu)(?:\s*(\d{3})\s*k|\s*(\d{1,3}))?(?:đ\b)?(?!\w)",
        text,
        re.IGNORECASE,
    )
    if m:
        millions = int(m.group(1))
        frac = m.group(2) or m.group(3)
        if not frac:
            return millions * 1_000_000
        if len(frac) == 1:
            return millions * 1_000_000 + int(frac) * 100_000
        if len(frac) == 2:
            return millions * 1_000_000 + int(frac) * 10_000
        return millions * 1_000_000 + int(frac) * 1_000

    # Format: 4500k
    m_k = re.search(r"(?<!\d)(\d{3,5})\s*k(?!\w)", text, re.IGNORECASE)
    if m_k:
        val = int(m_k.group(1)) * 1_000
        if 1_000_000 <= val <= 50_000_000:
            return val

    # Format: 3.800.000 or 3,800,000 or 4500000
    m_full = re.search(r"(?<!\d)(\d{1,2}[.,]\d{3}[.,]\d{3})(?!\d)", text)
    if m_full:
        digits = re.sub(r"\D", "", m_full.group(1))
        val = int(digits)
        if 1_000_000 <= val <= 50_000_000:
            return val

    return 0


def extract_address_line(caption: str) -> str:
    """Extract the exact location/street/landmark line from a Vietnamese room caption."""
    for raw_line in (caption or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        low = strip_vn_accents(line)
        if "📍" in line or any(
            low.startswith(prefix)
            for prefix in ("dia chi", "vi tri", "khu ", "duong ", "gan ", "hem ")
        ):
            return line[:240]
    return ""


def _tokenize(text: str) -> set[str]:
    norm = strip_vn_accents(text)
    words = re.findall(r"[a-z0-9]{2,}", norm)
    return {w for w in words if w not in STOP_WORDS}


def rank_matching_rooms(
    rooms: list[Any],
    query_text: str = "",
    area: str = "",
    budget_vnd: int = 0,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Rank available rooms by exact street/landmark/address, district, price, and features."""
    combined_query = f"{query_text} {area}".strip()
    query_tokens = _tokenize(combined_query)
    inferred_budget = budget_vnd or parse_budget_vnd(query_text)

    scored: list[tuple[int, int, Any]] = []
    for idx, room in enumerate(rooms):
        score = 0
        exact_addr = getattr(room, "exact_address", "") or extract_address_line(
            getattr(room, "raw_caption", "") or ""
        )
        addr_tokens = _tokenize(exact_addr)
        district_tokens = _tokenize(f"{getattr(room, 'region', '')} {getattr(room, 'district', '')}")
        caption_tokens = _tokenize(
            f"{getattr(room, 'spun_caption', '')} {getattr(room, 'raw_caption', '')}"
        )

        if query_tokens:
            score += len(query_tokens & addr_tokens) * 5
            score += len(query_tokens & district_tokens) * 3
            score += len(query_tokens & caption_tokens) * 2

        room_price = int(getattr(room, "price_vnd", 0) or 0)
        if inferred_budget > 0 and room_price > 0:
            diff_ratio = abs(room_price - inferred_budget) / inferred_budget
            if diff_ratio <= 0.20:
                score += 4
            elif diff_ratio <= 0.35:
                score += 2

        scored.append((score, -idx, room))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)

    results: list[dict[str, Any]] = []
    for _score, _neg_idx, room in scored[:limit]:
        images = json.loads(getattr(room, "image_paths_json", "[]") or "[]")
        exact_addr = getattr(room, "exact_address", "") or extract_address_line(
            getattr(room, "raw_caption", "") or ""
        )
        results.append(
            {
                "id": room.id,
                "region": room.region,
                "district": room.district,
                "exact_address": exact_addr,
                "price_vnd": room.price_vnd,
                "image_count": len(images),
                "image_paths": [str(path) for path in images if str(path).strip()],
                "amenities": json.loads(getattr(room, "amenities_json", "[]") or "[]"),
                "summary": (room.spun_caption or room.raw_caption)[:260],
            }
        )
    return results
