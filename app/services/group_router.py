from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass
from typing import Any

from app.services.room_matcher import strip_vn_accents


NUMERIC_GROUP_SLUG_RE = re.compile(r"/groups/(\d+)(?:/|\?|$)", re.IGNORECASE)
READABLE_GROUP_SLUG_RE = re.compile(r"/groups/([^/?#]+)", re.IGNORECASE)
FACEBOOK_UI_TITLES = {
    "thong bao", "notifications", "facebook", "trang chu", "home",
    "ban hien khong xem duoc noi dung nay", "noi dung nay hien khong hien thi",
    "dang nhap", "log in", "log in to facebook",
}

# Keywords normalized (lowercase, no Vietnamese accents)
THU_DUC_BINH_DUONG_KEYWORDS = (
    "thu duc",
    "thuduc",
    "linh trung",
    "linh xuan",
    "linh dong",
    "linh tay",
    "linh chieu",
    "hiep binh",
    "tam binh",
    "lang dai hoc",
    "dhqg",
    "binh duong",
    "binhduong",
    "di an",
    "dian",
    "thuan an",
    "thuanan",
    "thu dau mot",
    "thudaumot",
    "thudau1",
    "ben cat",
    "tan uyen",
    "bau bang",
    "phu giao",
    "dau tieng",
    "vsip",
    "quan 2",
    "quan 9",
    "q2",
    "q9",
)

SAI_GON_KEYWORDS = (
    "sai gon",
    "saigon",
    "tphcm",
    "tp hcm",
    "ho chi minh",
    "hochiminh",
    "binh thanh",
    "binhthanh",
    "tan binh",
    "tanbinh",
    "tan phu",
    "tanphu",
    "go vap",
    "govap",
    "phu nhuan",
    "phunhuan",
    "binh tan",
    "binhtan",
    "nha be",
    "nhabe",
    "binh chanh",
    "binhchanh",
    "hoc mon",
    "hocmon",
    "cu chi",
    "cuchi",
    "can gio",
    "quan 1",
    "quan 3",
    "quan 4",
    "quan 5",
    "quan 6",
    "quan 7",
    "quan 8",
    "quan 10",
    "quan 11",
    "quan 12",
    "q1",
    "q3",
    "q4",
    "q5",
    "q6",
    "q7",
    "q8",
    "q10",
    "q11",
    "q12",
)

SAI_GON_WHOLE_WORDS = ("hcm", "sg")

HA_NOI_KEYWORDS = (
    "ha noi",
    "hanoi",
    "cau giay",
    "caugiay",
    "dong da",
    "dongda",
    "thanh xuan",
    "thanhxuan",
    "ha dong",
    "hadong",
    "hoang mai",
    "hoangmai",
    "hai ba trung",
    "ba dinh",
    "badinh",
    "hoan kiem",
    "tay ho",
    "tayho",
    "long bien",
    "longbien",
    "nam tu liem",
    "bac tu liem",
    "tu liem",
    "my dinh",
    "mydinh",
    "gia lam",
    "dong anh",
    "thanh tri",
    "hoai duc",
    "thach that",
    "hoa lac",
    "hoalac",
    "me linh",
    "soc son",
    "son tay",
    "chuong my",
    "dan phuong",
    "bkhn",
    "nga tu so",
    "nga4so",
    "me tri",
    "cau dien",
    "chua lang",
)

HA_NOI_WHOLE_WORDS = ("hn",)

OTHER_PROVINCE_KEYWORDS = (
    "da nang",
    "danang",
    "can tho",
    "cantho",
    "ninh kieu",
    "hai chau",
    "son tra",
    "dong nai",
    "bien hoa",
    "vung tau",
    "hai phong",
    "nha trang",
    "da lat",
    "long an",
    "tay ninh",
    "binh phuoc",
    "hue",
    "vinh",
    "bac ninh",
    "thai nguyen",
)

DISTRICT_MATCH_TOKENS = (
    "thu duc",
    "binh duong",
    "di an",
    "thuan an",
    "thu dau mot",
    "binh thanh",
    "tan binh",
    "tan phu",
    "go vap",
    "phu nhuan",
    "binh tan",
    "nha be",
    "binh chanh",
    "quan 1",
    "quan 2",
    "quan 3",
    "quan 4",
    "quan 5",
    "quan 6",
    "quan 7",
    "quan 8",
    "quan 9",
    "quan 10",
    "quan 11",
    "quan 12",
    "cau giay",
    "dong da",
    "thanh xuan",
    "ha dong",
    "hoang mai",
    "hai ba trung",
    "ba dinh",
    "tay ho",
    "long bien",
    "my dinh",
    "hoa lac",
)


@dataclass(frozen=True)
class TargetGroupInfo:
    url: str
    name: str
    bucket: str  # thu_duc_binh_duong | sai_gon | ha_noi | other_province | generic | unknown


def _normalize_for_match(text: str) -> str:
    norm = strip_vn_accents(text)
    norm = re.sub(r"[._\-/]+", " ", norm)
    return re.sub(r"\s+", " ", norm).strip()


def _contains_any(norm_text: str, phrases: tuple[str, ...], whole_words: tuple[str, ...] = ()) -> bool:
    if not norm_text:
        return False
    compact = norm_text.replace(" ", "")
    for phrase in phrases:
        if " " in phrase:
            if re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", norm_text):
                return True
        else:
            if len(phrase) <= 3:
                if re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", norm_text):
                    return True
            elif phrase in norm_text or phrase in compact:
                return True
    for word in whole_words:
        if re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", norm_text):
            return True
    return False


def is_numeric_group_url(url: str) -> bool:
    return bool(NUMERIC_GROUP_SLUG_RE.search(url or ""))


def extract_readable_slug(url: str) -> str:
    m = READABLE_GROUP_SLUG_RE.search(url or "")
    if not m:
        return ""
    slug = m.group(1).strip()
    if slug.isdigit():
        return ""
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", slug)
    spaced = re.sub(r"[._\-]+", " ", spaced)
    return spaced.strip()


def clean_scraped_group_title(raw_title: str) -> str:
    title = (raw_title or "").strip()
    title = re.sub(r"^\(\d+\)\s*", "", title)
    title = re.sub(r"\s*\|\s*Facebook\s*$", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s*-\s*Facebook\s*$", "", title, flags=re.IGNORECASE)
    title = " ".join(title.split())
    return "" if strip_vn_accents(title).rstrip(".!…") in FACEBOOK_UI_TITLES else title


def _canonical_fb_group_key(url: str) -> str:
    cleaned = (url or "").strip()
    if "facebook.com/groups/" in cleaned.lower():
        m = READABLE_GROUP_SLUG_RE.search(cleaned)
        if m:
            return f"fb_group:{m.group(1).strip().lower()}"
    return cleaned.rstrip("/").lower()


def parse_target_group_lines(
    raw_text: str, existing_meta: dict[str, str] | None = None
) -> tuple[list[str], dict[str, str]]:
    """Parse Settings textarea supporting bare URLs and `Group Name | URL` lines.

    Ignores blank lines and non-URL headers/comments (e.g. `## Hà Nội - Nhóm Công Khai`),
    strips markdown list bullets, deduplicates across `www.` / `web.` Facebook hosts,
    and carries over cached names from `existing_meta`.
    """
    urls: list[str] = []
    meta: dict[str, str] = dict(existing_meta or {})
    canonical_meta: dict[str, str] = {}
    for k, v in meta.items():
        if v:
            canonical_meta[_canonical_fb_group_key(k)] = v

    seen_keys: dict[str, str] = {}

    for raw_line in (raw_text or "").splitlines():
        line = re.sub(r"^\s*(?:[-*•]+|\d+[.)])\s+", "", raw_line.strip()).strip()
        if not line:
            continue
        name = ""
        url = line
        if "|" in line:
            left, right = line.rsplit("|", 1)
            if right.strip().lower().startswith(("http://", "https://")):
                name = left.strip()
                url = right.strip()
        if not url.lower().startswith(("http://", "https://")):
            continue

        key = _canonical_fb_group_key(url)
        if key in seen_keys:
            existing_url = seen_keys[key]
            if name:
                meta[existing_url] = name
                canonical_meta[key] = name
            continue

        seen_keys[key] = url
        urls.append(url)
        if name:
            meta[url] = name
            canonical_meta[key] = name
        elif url not in meta and key in canonical_meta:
            meta[url] = canonical_meta[key]
    return urls, meta


def format_target_group_lines(urls: list[str], meta: dict[str, str] | None = None) -> str:
    meta_map = meta or {}
    lines: list[str] = []
    for url in urls:
        name = (meta_map.get(url) or "").strip()
        lines.append(f"{name} | {url}" if name else url)
    return "\n".join(lines)


def classify_fb_group(url: str, name: str = "") -> TargetGroupInfo:
    """Classify a Facebook group into its geographic bucket."""
    clean_name = clean_scraped_group_title(name)
    if name.strip() and not clean_name:
        return TargetGroupInfo(url=url, name="", bucket="unknown")
    effective_label = clean_name or extract_readable_slug(url)
    if not effective_label:
        return TargetGroupInfo(url=url, name="", bucket="unknown")

    norm = _normalize_for_match(effective_label)
    if _contains_any(norm, THU_DUC_BINH_DUONG_KEYWORDS):
        return TargetGroupInfo(url=url, name=clean_name or effective_label, bucket="thu_duc_binh_duong")
    if _contains_any(norm, HA_NOI_KEYWORDS, HA_NOI_WHOLE_WORDS):
        return TargetGroupInfo(url=url, name=clean_name or effective_label, bucket="ha_noi")
    if _contains_any(norm, SAI_GON_KEYWORDS, SAI_GON_WHOLE_WORDS):
        return TargetGroupInfo(url=url, name=clean_name or effective_label, bucket="sai_gon")
    if _contains_any(norm, OTHER_PROVINCE_KEYWORDS):
        return TargetGroupInfo(url=url, name=clean_name or effective_label, bucket="other_province")
    return TargetGroupInfo(url=url, name=clean_name or effective_label, bucket="generic")


def detect_source_zone(caption: str = "", region: str = "", district: str = "") -> str:
    """Detect source posting zone (`thu_duc_binh_duong`, `sai_gon`, or `ha_noi`)."""
    combined = _normalize_for_match(f"{district} {caption}")
    region_norm = _normalize_for_match(region)

    if _contains_any(combined, THU_DUC_BINH_DUONG_KEYWORDS) or "binh duong" in region_norm:
        return "thu_duc_binh_duong"
    if _contains_any(combined, HA_NOI_KEYWORDS, HA_NOI_WHOLE_WORDS) or "ha noi" in region_norm:
        return "ha_noi"
    if _contains_any(combined, SAI_GON_KEYWORDS, SAI_GON_WHOLE_WORDS) or "ho chi minh" in region_norm or "sai gon" in region_norm:
        return "sai_gon"
    return "sai_gon"


def _extract_caption_districts(text: str) -> set[str]:
    norm = _normalize_for_match(text)
    return {tok for tok in DISTRICT_MATCH_TOKENS if tok in norm}


def select_target_groups_for_zone(
    urls: list[str],
    meta: dict[str, str] | None,
    zone: str,
    *,
    caption: str = "",
    district: str = "",
    limit: int | None = None,
    shuffle_within_tier: bool = False,
    rng: random.Random | None = None,
) -> list[TargetGroupInfo]:
    """Select and prioritize target Facebook groups for the given source zone."""
    meta_map = meta or {}
    infos = [classify_fb_group(url, meta_map.get(url, "")) for url in urls if url.strip()]
    if zone == "all":
        return infos[:limit] if limit else infos

    caption_districts = _extract_caption_districts(f"{district} {caption}")
    tiers: dict[int, list[TargetGroupInfo]] = {0: [], 1: [], 2: [], 3: []}

    for info in infos:
        if info.bucket == "unknown":
            continue
        group_norm = _normalize_for_match(info.name)
        exact_district_hit = bool(caption_districts and any(d in group_norm for d in caption_districts))

        if zone == "thu_duc_binh_duong":
            if info.bucket != "thu_duc_binh_duong":
                continue
            tiers[0 if exact_district_hit else 1].append(info)
        elif zone == "sai_gon":
            if info.bucket not in ("sai_gon", "thu_duc_binh_duong", "generic"):
                continue
            if exact_district_hit:
                tiers[0].append(info)
            elif info.bucket == "sai_gon":
                tiers[1].append(info)
            elif info.bucket == "thu_duc_binh_duong":
                tiers[2].append(info)
            else:
                tiers[3].append(info)
        elif zone == "ha_noi":
            if info.bucket not in ("ha_noi", "generic"):
                continue
            if exact_district_hit:
                tiers[0].append(info)
            elif info.bucket == "ha_noi":
                tiers[1].append(info)
            else:
                tiers[2].append(info)

    shuffler = rng or random
    ordered: list[TargetGroupInfo] = []
    for tier_idx in (0, 1, 2, 3):
        bucket_items = list(tiers[tier_idx])
        if shuffle_within_tier and len(bucket_items) > 1:
            shuffler.shuffle(bucket_items)
        ordered.extend(bucket_items)

    return ordered[:limit] if limit else ordered


def summarize_group_buckets(urls: list[str], meta: dict[str, str] | None = None) -> dict[str, Any]:
    meta_map = meta or {}
    infos = [classify_fb_group(url, meta_map.get(url, "")) for url in urls if url.strip()]
    counts = {
        "total": len(infos),
        "thu_duc_binh_duong": 0,
        "sai_gon": 0,
        "ha_noi": 0,
        "generic": 0,
        "other_province": 0,
        "unknown": 0,
    }
    for info in infos:
        counts[info.bucket] = counts.get(info.bucket, 0) + 1
    return {
        **counts,
        "eligible_thu_duc_binh_duong": counts["thu_duc_binh_duong"],
        "eligible_sai_gon": counts["sai_gon"] + counts["thu_duc_binh_duong"] + counts["generic"],
        "eligible_ha_noi": counts["ha_noi"] + counts["generic"],
    }


def load_group_meta(raw_json: str | None) -> dict[str, str]:
    try:
        data = json.loads(raw_json or "{}")
        if not isinstance(data, dict):
            return {}
        return {str(k): title for k, v in data.items() if (title := clean_scraped_group_title(str(v)))}
    except json.JSONDecodeError:
        return {}
