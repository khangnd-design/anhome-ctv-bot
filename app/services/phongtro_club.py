"""Local group catalog and explicit, one-time queue migration."""

import asyncio
import json
import random
import re
from collections import defaultdict
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import BASE_DIR
from app.db.models import BotSettings, PostQueue, Room
from app.services.golden_hours import next_golden_slot
from app.services.zalo_group_config import source_group_zone

TIER_RANK = {"free": 0, "regular": 1, "vip": 2}
_GROUP = re.compile(
    r"https?://(?:(?:www|web|m)\.)?facebook\.com/groups/([\w.-]+)/?(?:[?#].*)?",
    re.IGNORECASE,
)


def canonical_fb_group_key(url: str) -> str:
    value = (url or "").strip().lower()
    match = _GROUP.fullmatch(value)
    return match[1] if match else value.rstrip("/")


@lru_cache(maxsize=1)
def _catalog() -> dict[str, dict[str, str]]:
    data = json.loads(
        (BASE_DIR / "config/phongtro_club_groups.json").read_text(encoding="utf-8-sig")
    )
    entries = {}
    for row in data["groups"]:
        entry = {k: row[k].strip() for k in ("group_id", "url", "name", "type")}
        key = entry["group_id"].lower()
        if (
            key in entries
            or entry["type"] not in ("free", "vip")
            or not entry["name"]
            or not _GROUP.fullmatch(entry["url"])
            or canonical_fb_group_key(entry["url"]) != key
        ):
            raise ValueError("Invalid or duplicate group in phongtro_club_groups.json")
        entries[key] = entry
    return entries


def load_phongtro_club_groups() -> list[dict[str, str]]:
    return [entry.copy() for entry in _catalog().values()]


def get_phongtro_club_entry(url: str) -> dict[str, str] | None:
    entry = _catalog().get(canonical_fb_group_key(url))
    return entry.copy() if entry else None


def get_group_priority_tier(url: str) -> Literal["free", "regular", "vip"]:
    entry = _catalog().get(canonical_fb_group_key(url))
    if not entry:
        return "regular"
    return "free" if entry["type"] == "free" else "vip"


async def sync_phongtro_club_and_reprioritize(session: AsyncSession) -> dict[str, int]:
    # Only the migration needs the router. The router itself consumes the catalog.
    from app.services.group_router import (
        classify_fb_group,
        detect_source_zone,
        select_target_groups_for_zone,
    )

    cfg = await session.get(BotSettings, 1)
    if cfg is None:
        raise ValueError(
            "Missing BotSettings. Initialize the application database first."
        )
    original = json.loads(cfg.target_fb_groups_json)
    original_meta = json.loads(cfg.target_fb_group_meta_json)
    if not isinstance(original, list) or not isinstance(original_meta, dict):
        raise TypeError("Invalid Facebook target configuration")
    meta = original_meta.copy()
    by_key: dict[str, str] = {}
    for url in original:
        if url.strip():
            by_key.setdefault(canonical_fb_group_key(url), url.strip())
    previous = len(by_key)
    for key, entry in _catalog().items():
        if entry["type"] == "free":
            by_key.setdefault(key, entry["url"])
    urls = sorted(
        by_key.values(), key=lambda url: TIER_RANK[get_group_priority_tier(url)]
    )
    names = {canonical_fb_group_key(url): name for url, name in meta.items() if name}
    for url in [*meta, *urls]:
        key = canonical_fb_group_key(url)
        if key in _catalog():
            meta[url] = names[key] = _catalog()[key]["name"]
        elif key in names and not meta.get(url):
            meta[url] = names[key]
    changed = original != urls or meta != original_meta
    if changed:
        cfg.target_fb_groups_json = json.dumps(urls, ensure_ascii=False)
        cfg.target_fb_group_meta_json = json.dumps(meta, ensure_ascii=False)
    free_urls = [url for url in urls if get_group_priority_tier(url) == "free"]
    stats = {
        "total_groups": len(urls),
        "added_free_groups": len(urls) - previous,
        **{
            f"{tier}_count": sum(get_group_priority_tier(u) == tier for u in urls)
            for tier in TIER_RANK
        },
        "reprioritized_rooms": 0,
        "reprioritized_posts": 0,
        "added_free_posts": 0,
    }

    queued: dict[int, list[PostQueue]] = defaultdict(list)
    active = (
        select(PostQueue)
        .where(
            PostQueue.status.in_(("approved", "pending_approval")),
            PostQueue.target_group_url != "",
            PostQueue.posted_at.is_(None),
        )
        .order_by(PostQueue.scheduled_at, PostQueue.id)
    )
    for post in await session.scalars(active):
        if post.target_group_url.strip():
            queued[post.room_id].append(post)
    history: dict[int, set[str]] = defaultdict(set)
    for rid, url in await session.execute(
        select(PostQueue.room_id, PostQueue.target_group_url).where(
            PostQueue.room_id.in_(queued.keys())
        )
    ):
        history[rid].add(canonical_fb_group_key(url))
    now = datetime.now()
    for room in await session.scalars(
        select(Room).where(Room.id.in_(queued.keys())).order_by(Room.id)
    ):
        posts = queued[room.id]
        zone = source_group_zone(room.source_region.replace("_", " "))
        if not zone:
            # The manual form also supports cities outside the three routing zones.
            region_bucket = classify_fb_group("", room.region).bucket
            if region_bucket == "other_province":
                zone = "all"
            elif region_bucket == "thu_duc_binh_duong":
                zone = region_bucket
            else:
                zone = detect_source_zone(room.raw_caption, room.region, room.district)
        candidates = {
            canonical_fb_group_key(p.target_group_url): p.target_group_url
            for p in posts
        }
        if room.status == "available" and zone in ("sai_gon", "thu_duc_binh_duong"):
            for url in free_urls:
                key = canonical_fb_group_key(url)
                if key not in history[room.id]:
                    candidates[key] = url
        targets = select_target_groups_for_zone(
            list(candidates.values()),
            {url: names.get(key, "") for key, url in candidates.items()},
            zone,
            caption=room.raw_caption,
            district=room.district,
        )
        rank = {canonical_fb_group_key(t.url): i for i, t in enumerate(targets)}
        # For mixed approval states copy the unapproved template to avoid granting new approvals.
        template = next((p for p in posts if p.status == "pending_approval"), posts[0])
        for target in targets:
            if canonical_fb_group_key(target.url) in history[room.id]:
                continue
            extra = PostQueue(
                room_id=room.id,
                target_group_url=target.url,
                status=template.status,
                caption_to_post=template.caption_to_post,
                image_paths_json=template.image_paths_json,
            )
            session.add(extra)
            posts.append(extra)
            stats["added_free_posts"] += 1
        # Keep legacy out-of-zone destinations, in their original order, after all matches.
        ordered = sorted(
            posts,
            key=lambda p: rank.get(
                canonical_fb_group_key(p.target_group_url), len(rank)
            ),
        )
        times = [p.scheduled_at for p in posts]
        if (
            not changed
            and ordered == posts
            and None not in times
            and len(set(times)) == len(posts)
        ):
            continue
        scheduled = now
        minimum = max(1, cfg.min_delay_minutes)
        for post in ordered:
            if cfg.golden_hours_enabled:
                scheduled = next_golden_slot(scheduled, cfg.golden_hours_json)
            else:
                scheduled += timedelta(
                    minutes=random.randint(minimum, max(minimum, cfg.max_delay_minutes))
                )
            post.scheduled_at = scheduled
        stats["reprioritized_rooms"] += 1
        stats["reprioritized_posts"] += len(ordered)
    await session.commit()
    return stats


async def _main() -> None:
    from app.db.database import AsyncSessionLocal, engine

    try:
        async with AsyncSessionLocal() as session:
            print(json.dumps(await sync_phongtro_club_and_reprioritize(session)))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_main())
