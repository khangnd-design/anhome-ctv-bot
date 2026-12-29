from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

from app.services.room_matcher import strip_vn_accents


def source_group_key(group: dict[str, Any]) -> str:
    url = urlsplit(str(group.get("url", "")).strip())
    if url.hostname in {"zalo.me", "www.zalo.me"} and url.path.startswith("/g/"):
        return "zalo:" + url.path.rstrip("/").split("/")[-1]
    return "zalo:" + " ".join(strip_vn_accents(str(group.get("name", ""))).split())


def source_group_zone(name: str) -> str:
    normalized = strip_vn_accents(name)
    if "ha noi" in normalized:
        return "ha_noi"
    if "binh duong" in normalized or "thu duc" in normalized:
        return "thu_duc_binh_duong"
    if "sai gon" in normalized:
        return "sai_gon"
    return ""


def load_source_groups(raw: str) -> list[dict[str, Any]]:
    data = json.loads(raw or "[]")
    if not isinstance(data, list):
        raise TypeError("Danh sách group Zalo nguồn phải là một danh sách JSON.")
    groups = []
    seen = set()
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise TypeError("Mỗi group Zalo phải có tên hợp lệ.")
        group = dict(item)
        zone = source_group_zone(group["name"])
        group["key"] = source_group_key(group)
        group["zone"] = zone
        group["source_region"] = {
            "sai_gon": "KHU SÀI GÒN",
            "ha_noi": "KHU HÀ NỘI",
            "thu_duc_binh_duong": "KHU THỦ ĐỨC & BÌNH DƯƠNG",
        }.get(zone, group["name"])
        enabled = group.get("enabled", zone in {"sai_gon", "ha_noi"})
        group["enabled"] = enabled is True or str(enabled).lower() in {"true", "on", "1"}
        if group["key"] not in seen:
            groups.append(group)
            seen.add(group["key"])
    return groups
