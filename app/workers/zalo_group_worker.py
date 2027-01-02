from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import random
import re
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from PIL import Image, UnidentifiedImageError
from playwright.async_api import Error as PlaywrightError
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import BotSettings, PostQueue, Room, ZaloGroupImport, ZaloGroupScan
from app.services.caption_processor import (
    create_unique_image_variant,
    replace_contact_info,
)
from app.services.golden_hours import next_golden_slot
from app.services.group_router import (
    DISTRICT_MATCH_TOKENS,
    load_group_meta,
    select_target_groups_for_zone,
    strip_internal_posting_hints,
)
from app.services.room_matcher import extract_address_line, strip_vn_accents
from app.services.zalo_group_config import (
    load_source_groups,
    source_group_key,
    source_group_zone,
)
from app.services.zalo_group_parser import (
    group_post_fingerprint,
    is_sold_out_reply,
    parse_group_posts,
    parse_group_price,
    quote_matches,
)
from app.services.zalo_image_filter import is_internal_system_screenshot
from app.workers.browser_manager import BrowserManager, update_platform_status

logger = logging.getLogger(__name__)
MAX_IMAGE_BYTES = 20 * 1024 * 1024

# Read message content only. Never inspect the reaction picker as actual reactions.
READ_MESSAGES_JS = r"""
(s) => {
    const pane = document.querySelector(s.message_pane);
    if (!pane) return [];
    const all = Array.from(pane.querySelectorAll(s.message_row));
    const rows = all.filter(el => !all.some(other => other !== el && other.contains(el)));
    const excluded = s.media_exclude;
    const imageURL = img => {
        const srcset = (img.getAttribute('srcset') || '').split(',').map(item => item.trim().split(/\s+/))
            .sort((a,b) => parseFloat(b[1] || '0') - parseFloat(a[1] || '0'));
        return img.getAttribute('data-original') || img.getAttribute('data-full-src') ||
            img.getAttribute('data-src') || srcset[0]?.[0] || img.currentSrc || img.src || '';
    };
    const text = el => (el?.innerText || el?.textContent || '').trim();
    let lastSender = '';
    return rows.map(row => {
        const quote = row.querySelector(s.quote);
        const sender = text(row.querySelector(s.sender)) || lastSender;
        if (sender) lastSender = sender;
        const clone = row.cloneNode(true);
        clone.querySelectorAll(s.quote + ',' + s.text_exclude).forEach(el => el.remove());
        const textNodes = Array.from(clone.querySelectorAll(s.message_text));
        const outerText = textNodes.filter(el => !textNodes.some(other => other !== el && other.contains(el)));
        const content = outerText.map(el => el.textContent.trim()).filter(Boolean).join('\n');
        const inExcluded = el => {
            const hit = el.closest(excluded);
            return Boolean(hit && hit !== row && row.contains(hit));
        };
        const isMedia = el => !inExcluded(el) && !el.closest(s.quote) &&
            el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
        const images = Array.from(row.querySelectorAll('img')).filter(img => {
            if (!isMedia(img)) return false;
            const rect = img.getBoundingClientRect();
            return Math.max(img.naturalWidth, Number(img.getAttribute('width')), Math.round(rect.width)) >= 64 &&
                Math.max(img.naturalHeight, Number(img.getAttribute('height')), Math.round(rect.height)) >= 64;
        });
        // HD album tiles can use a CSS background instead of an img element.
        const backgroundURLs = [];
        for (const el of row.querySelectorAll('*')) {
            if (!isMedia(el)) continue;
            const rect = el.getBoundingClientRect();
            if (rect.width < 64 || rect.height < 64) continue;
            const background = getComputedStyle(el).backgroundImage;
            for (const match of background.matchAll(/url\(\s*(?:"([^"]*)"|'([^']*)'|([^\s)]+))\s*\)/g)) {
                const url = match[1] || match[2] || match[3] || '';
                if (/^(?:https?:\/\/|blob:)/i.test(url)) backgroundURLs.push(url);
            }
        }
        const reactions = Array.from(row.querySelectorAll(s.reaction)).filter(el =>
            !el.closest(s.reaction_picker) && !el.hidden && el.getClientRects().length > 0 &&
                getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
        ).map(el => [el.getAttribute('data-reaction'), el.getAttribute('aria-label'), el.getAttribute('alt'),
            el.getAttribute('title'), el.getAttribute('src'), el.className, el.textContent].filter(Boolean).join(' '));
        // Zalo qid is server-message-id@client-id_sender_group. Quote IDs may use either part.
        const frame = row.querySelector('[data-component="message-content-view"]') || row;
        const qids = [row.getAttribute('data-qid'), ...Array.from(row.querySelectorAll('[data-qid]'))
            .map(el => el.getAttribute('data-qid'))].filter(Boolean);
        const rawID = row.getAttribute('data-msg-id') || row.getAttribute('data-message-id') || row.id || frame.id ||
            qids[0]?.split('@')[1]?.split('_')[0] || qids[0]?.split('@')[0] || '';
        const msgID = rawID.replace(/^(?:bb_msg_id_|message-frame_)/, '');
        const aliases = Array.from(new Set([msgID, ...qids.flatMap(qid =>
            [qid, qid.split('@')[0], qid.split('@')[1]?.split('_')[0]])].filter(Boolean)));
        const quotedID = row.getAttribute('data-quoted-msg-id') || quote?.getAttribute('data-quoted-msg-id') ||
            quote?.getAttribute('data-message-id') || quote?.getAttribute('data-msg-id') || '';
        const quotedImages = quote ? Array.from(quote.querySelectorAll('img')).filter(img =>
            !img.closest('.avatar,.zavatar,[class*="sticker"]')).map(imageURL) : [];
        return {
            msg_id: msgID, msg_id_aliases: aliases, sender, text: content,
            image_urls: Array.from(new Set([...images.map(imageURL), ...backgroundURLs].filter(Boolean))),
            image_ids: images.map(img => img.id).filter(Boolean), reactions,
            timestamp: row.getAttribute('data-timestamp') || text(row.querySelector(s.timestamp)),
            is_system: row.matches(s.system_message) || Boolean(row.querySelector(s.system_message)),
            quoted_msg_id: quotedID.replace(/^(?:bb_msg_id_|message-frame_)/, ''),
            quoted_sender: text(quote?.querySelector(s.quoted_sender)),
            quoted_text: text(quote?.querySelector(s.quoted_text)) || text(quote),
            quoted_image_urls: Array.from(new Set(quotedImages.filter(Boolean)))
        };
    });
}
"""

DEFAULT_SELECTORS = {
    "message_pane": "#messageView, #chatView, [data-zalo-messages]",
    "message_row": '[data-component="bubble-message"], [data-msg-id], [data-message-id], [id^="message-frame_"], .message-item, .chat-message, .chat-item[data-qid], [data-component="message-content-view"]',
    "message_text": '[data-component="message-text-content"], .card--text, .text-message__container, [data-message-text], .text',
    "sender": ".message-sender-name, .sender-name, .message-sender, .card__sender",
    "timestamp": ".message-send-time, .send-time, time",
    "quote": ".quote-message, .quoted-message, .message-quote, .chat-quote, .quote, [data-quoted-msg-id]",
    "quoted_sender": ".quote-sender, .quote-name, .quoted-sender",
    "quoted_text": ".quote-text, .quote-content, .quoted-text",
    "reaction": ".reaction-summary, .reaction-summary img, .reaction-summary span, .reaction-item, [data-reaction], .message-reaction-count, .message-reaction-count img, .message-reaction-count span",
    "reaction_picker": '.reaction-picker, .reaction-menu, .emoji-list-wrapper, .reaction-emoji-list, [role="menu"]',
    "media_exclude": '.avatar, .zavatar, [data-ava-uid], [class*="sticker"], [class*="emoji"], [class*="reaction"], [class*="video-message"], [id*="VIDEO_PREVIEW"], .link-preview',
    "text_exclude": ".sender-name, .message-sender-name, .message-reaction-container, .reaction-summary, .reaction-picker, .send-time, time",
    "system_message": '.event-message, .system-message, [data-system="true"]',
    "scroll_container": "#messageViewContainer .transform-gpu, [data-zalo-scroll]",
    "search_result": '.conv-item, .msg-item, .search-list-item, .friend-item, [data-id="div_Conv_Item"]',
    "search_result_name": ".conv-item-title__name, .friend-name, .search-name",
}


def _name_key(value: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", "", strip_vn_accents(value)).split())


def _counts() -> dict[str, int]:
    return dict.fromkeys(("imported", "duplicates", "sold_out", "filtered_images", "incomplete", "errors"), 0)


def _save_image(data: bytes, destination: Path) -> Path | None:
    # The classifier runs before writing any source or variant to the room directory.
    with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as image:
        if image.width * image.height > 40_000_000 or min(image.size) < 80:
            raise ValueError("Ảnh phòng có kích thước không hợp lệ.")
        image.load()
        if is_internal_system_screenshot(image):
            return None
        destination.mkdir(parents=True, exist_ok=True)
        source = destination / f"{uuid4().hex}.png"
        try:
            image.convert("RGB").save(source, format="PNG")
            return create_unique_image_variant(source, destination)
        finally:
            source.unlink(missing_ok=True)


class ZaloGroupWorker:
    """Read source groups and queue drafts. This worker has no publish or send operation."""

    def __init__(self, manager: BrowserManager) -> None:
        self.manager = manager

    def selectors(self) -> dict[str, str]:
        return {**DEFAULT_SELECTORS, **settings.load_selectors().get("zalo_source_groups", {})}

    async def read_messages(self, page: Any) -> list[dict[str, Any]]:
        messages = await page.evaluate(READ_MESSAGES_JS, self.selectors())
        # Canonicalize quoted server IDs to the matching client's message ID when present.
        aliases = {alias: msg["msg_id"] for msg in messages for alias in msg.get("msg_id_aliases", [])}
        for msg in messages:
            msg["quoted_msg_id"] = aliases.get(msg["quoted_msg_id"], msg["quoted_msg_id"])
        return messages

    async def _open_group(self, page: Any, group: dict[str, Any]) -> None:
        cfg = settings.load_selectors().get("zalo_web", {})
        await page.wait_for_function("!document.body.innerText.includes('Đang đăng nhập...')", timeout=20000)
        search = page.locator(cfg.get("search_input", "#contact-search-input")).first
        await search.wait_for(state="visible", timeout=15000)
        await search.fill(" ".join(group["name"].replace("\u00a0", " ").split()))
        expected = _name_key(group["name"])
        contacts = page.locator(
            ":is([role='tab'], [role='button'], button, .tab-item):text-is('Liên hệ'):visible"
        ).first
        if await contacts.is_visible():
            await contacts.click(timeout=1500)
        # Only conversation search results can be opened. Invite/join links are never followed.
        results = page.locator(self.selectors()["search_result"])
        title_selector = self.selectors()["search_result_name"]
        opened = False
        for _ in range(15):
            # Snapshot the first visible results in one browser turn. Virtual message rows
            # farther down can unmount at any time and must never cause a 30-second wait.
            snapshot = await results.evaluate_all(
                """(items, selector) => {
                    const found = [];
                    for (let index = 0; index < items.length && found.length < 15; index++) {
                        const item = items[index];
                        if (!item.getClientRects().length || getComputedStyle(item).visibility !== 'visible') continue;
                        const title = item.querySelector(selector);
                        found.push({index, label: title ? title.textContent : item.innerText.split('\\n')[0]});
                    }
                    return found;
                }""",
                title_selector,
            )
            matches = [item for item in snapshot if _name_key(item["label"]) == expected]
            if len(matches) == 1:
                chosen = None
                try:
                    chosen = await results.nth(matches[0]["index"]).element_handle(timeout=1500)
                    if chosen is not None:
                        label = await chosen.evaluate(
                            "(el, selector) => el.querySelector(selector)?.textContent || el.innerText.split('\\n')[0]",
                            title_selector,
                        )
                        if _name_key(label) == expected:
                            await chosen.click(timeout=1500)
                            opened = True
                            break
                except PlaywrightError as exc:
                    logger.debug("Kết quả tìm group Zalo vừa thay đổi (%s)", type(exc).__name__)
                finally:
                    if chosen is not None:
                        await chosen.dispose()
            await asyncio.sleep(0.2)
        if not opened:
            raise ValueError("Không tìm thấy duy nhất group nguồn trong kết quả tìm kiếm.")
        header = page.locator(cfg.get("chat_header_name", ".header-title")).first
        for _ in range(20):
            if await header.count() and _name_key(await header.inner_text(timeout=1500)) == expected:
                header_text = await page.locator("#header, header, .chat-header").first.inner_text(timeout=1500)
                if re.search(r"thanh vien|members|cong dong", strip_vn_accents(header_text)):
                    return
            await asyncio.sleep(0.2)
        raise ValueError("Tiêu đề hoặc thông tin nhóm không khớp. Dừng đọc để tránh lấy nhầm hội thoại.")

    async def _collect_messages(self, page: Any) -> list[dict[str, Any]]:
        await asyncio.sleep(0.4)
        messages = await self.read_messages(page)
        # At most two gentle scrolls, then restore the newest viewport.
        scroll = page.locator(self.selectors()["scroll_container"]).first
        original = await scroll.evaluate("el=>el.scrollTop") if await scroll.count() else None
        combined = {msg["msg_id"]: msg for msg in messages if msg["msg_id"]}
        try:
            for _ in range(2):
                if len(parse_group_posts(list(combined.values()))) >= 15 or original is None:
                    break
                await scroll.evaluate("el=>el.scrollTop=Math.max(0,el.scrollTop-el.clientHeight)")
                await asyncio.sleep(0.4)
                older = await self.read_messages(page)
                # DOM is chronological. Prepend newly exposed earlier rows, refresh overlapping rows.
                combined = {**{m["msg_id"]: m for m in older if m["msg_id"]}, **combined}
                for msg in older:
                    if msg["msg_id"]:
                        combined[msg["msg_id"]] = msg
        finally:
            if original is not None:
                await scroll.evaluate("(el,top)=>el.scrollTop=top", original)
        return list(combined.values())

    async def _read_image_bytes(self, page: Any, url: str) -> bytes:
        parts = urlsplit(url)
        if url.startswith("blob:https://chat.zalo.me/"):
            encoded = await page.evaluate(
                r"""async ({url,limit}) => {
                const response = await fetch(url);
                if (!response.ok) throw new Error('Không đọc được ảnh blob.');
                const blob = await response.blob();
                if (blob.size > limit) throw new Error('Ảnh vượt giới hạn kích thước.');
                return await new Promise((resolve,reject) => {
                    const reader = new FileReader(); reader.onerror = reject;
                    reader.onload = () => resolve(reader.result.split(',')[1]); reader.readAsDataURL(blob);
                });
            }""",
                {"url": url, "limit": MAX_IMAGE_BYTES},
            )
            data = base64.b64decode(encoded, validate=True)
        elif (
            parts.scheme == "https"
            and parts.hostname
            and any(
                parts.hostname == domain or parts.hostname.endswith("." + domain)
                for domain in ("zdn.vn", "zadn.vn", "zalo.me", "zaloapp.com")
            )
        ):
            # Restrict requests to Zalo CDN hosts and disallow redirects to arbitrary hosts.
            response = await page.context.request.get(url, timeout=20000, max_redirects=0)
            try:
                if response.status != 200:
                    raise ValueError(f"Tải ảnh thất bại, HTTP {response.status}.")
                length = int(response.headers.get("content-length", "0"))
                if length > MAX_IMAGE_BYTES:
                    raise ValueError("Ảnh vượt giới hạn kích thước.")
                data = await response.body()
            finally:
                await response.dispose()
        else:
            raise ValueError("Chỉ nhận ảnh từ Zalo CDN hoặc blob của chat.zalo.me.")
        if not data or len(data) > MAX_IMAGE_BYTES:
            raise ValueError("Ảnh rỗng hoặc vượt giới hạn kích thước.")
        return data

    async def _mark_sold_out(self, session: AsyncSession, room_id: int | None, fingerprint: str) -> None:
        room = await session.get(Room, room_id) if room_id is not None else None
        if room is None or room.source_post_id != "zalo:" + fingerprint:
            return
        room.status = "sold_out"
        await session.execute(
            update(PostQueue)
            .where(
                PostQueue.room_id == room.id,
                PostQueue.status.in_(("pending_approval", "approved", "failed")),
                PostQueue.posted_at.is_(None),
            )
            .values(status="skipped")
        )

    async def import_messages(
        self,
        session: AsyncSession,
        cfg: BotSettings,
        group: dict[str, Any],
        messages: list[dict[str, Any]],
        page: Any,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {"name": group["name"], "status": "ok", **_counts()}
        key = source_group_key(group)
        zone = source_group_zone(group["name"])
        source_region = {
            "sai_gon": "KHU SÀI GÒN",
            "ha_noi": "KHU HÀ NỘI",
            "thu_duc_binh_duong": "KHU THỦ ĐỨC & BÌNH DƯƠNG",
        }.get(zone, "")
        if not zone:
            return {**result, "status": "unsupported", "message": "Group chưa có khu vực nguồn hợp lệ."}
        records = list(await session.scalars(select(ZaloGroupImport).where(ZaloGroupImport.group_key == key)))
        # Blob URLs change after reload. Exact image-byte hashes can link a later quote safely.
        for message in messages:
            if not is_sold_out_reply(message) or message.get("quoted_msg_id"):
                continue
            hashes = set(message.get("quoted_image_hashes", []))
            for url in message.get("quoted_image_urls", []):
                try:
                    hashes.add(hashlib.sha256(await self._read_image_bytes(page, url)).hexdigest())
                except (PlaywrightError, OSError, ValueError) as exc:
                    logger.warning("Zalo quoted image unavailable (%s)", type(exc).__name__)
            message["quoted_image_hashes"] = list(hashes)
        posts = parse_group_posts(messages)
        refs = {record.fingerprint: json.loads(record.messages_json) for record in records}
        for post in posts:
            fingerprint = group_post_fingerprint(key, post.raw_caption)
            refs[fingerprint] = refs.get(fingerprint, []) + post.messages
        sold_fingerprints = set()
        # Replies can refer to a post imported during a previous scan and absent from this viewport.
        for msg in messages:
            if is_sold_out_reply(msg):
                direct_quote = {**msg, 'quoted_image_hashes': []}
                matches = [fingerprint for fingerprint, saved in refs.items() if quote_matches(saved, direct_quote)]
                if not matches:
                    matches = [fingerprint for fingerprint, saved in refs.items() if quote_matches(saved, msg)]
            elif any(
                "😡" in str(r) or re.search(r"\bangry\b", str(r), re.IGNORECASE)
                for r in msg.get("reactions", [])
            ):
                ids = {str(msg.get("msg_id", "")), *msg.get("msg_id_aliases", [])}
                matches = [
                    fingerprint
                    for fingerprint, saved in refs.items()
                    if any(
                        ids.intersection({str(m.get("msg_id", "")), *m.get("msg_id_aliases", [])})
                        for m in saved
                    )
                ]
            else:
                continue
            if len(matches) == 1:
                sold_fingerprints.add(matches[0])
        for record in records:
            if record.fingerprint in sold_fingerprints:
                await self._mark_sold_out(session, record.room_id, record.fingerprint)
        result["sold_out"] = len(sold_fingerprints)
        await session.commit()
        seen = {record.fingerprint: record for record in records}
        scan = await session.get(ZaloGroupScan, key)
        if scan is None:
            # Remember the initial older backlog without importing it on later scans.
            for old in posts[:-15]:
                old_fingerprint = group_post_fingerprint(key, old.raw_caption)
                if old_fingerprint not in seen:
                    record = ZaloGroupImport(
                        fingerprint=old_fingerprint,
                        group_key=key,
                        messages_json=json.dumps(old.messages, ensure_ascii=False),
                    )
                    session.add(record)
                    seen[old_fingerprint] = record
            posts = posts[-15:]
        # Initial sync imports only the latest 15 posts. Dedup persists across later scans/restarts.
        for post in posts:
            fingerprint = group_post_fingerprint(key, post.raw_caption)
            existing = seen.get(fingerprint)
            if fingerprint in sold_fingerprints:
                if existing:
                    await self._mark_sold_out(session, existing.room_id, existing.fingerprint)
                else:
                    # Persist the exclusion even after the sold-out reply leaves the viewport.
                    ignored = ZaloGroupImport(
                        fingerprint=fingerprint,
                        group_key=key,
                        messages_json=json.dumps(post.messages, ensure_ascii=False),
                    )
                    session.add(ignored)
                    seen[fingerprint] = ignored
                continue
            if existing:
                result["duplicates"] += 1
                # Refresh stable IDs and media references, preserving older aliases.
                stored = json.loads(existing.messages_json)
                by_id = {str(m.get("msg_id")): dict(m) for m in stored}
                for message in post.messages:
                    old = by_id.get(str(message.get("msg_id")), {})
                    merged = {**old, **message}
                    for field in ("msg_id_aliases", "image_urls", "image_hashes", "image_ids"):
                        merged[field] = list(dict.fromkeys([*old.get(field, []), *message.get(field, [])]))
                    by_id[str(message.get("msg_id"))] = merged
                existing.messages_json = json.dumps(list(by_id.values()), ensure_ascii=False)
                continue
            if not post.image_urls:
                result["incomplete"] += 1
                continue
            paths: list[Path] = []
            try:
                async with session.begin_nested():
                    caption = replace_contact_info(
                        post.raw_caption,
                        cfg.ctv_phone,
                        cfg.ctv_name,
                        replace_name=cfg.auto_replace_contact_name,
                    )
                    room_caption = strip_internal_posting_hints(post.raw_caption)
                    district = next(
                        (
                            token
                            for token in DISTRICT_MATCH_TOKENS
                            if re.search(r"\b" + re.escape(token) + r"\b", strip_vn_accents(room_caption))
                        ),
                        "",
                    )
                    room = Room(
                        source_post_id="zalo:" + fingerprint,
                        source_group_url=group.get("url", ""),
                        source_region=source_region,
                        region="Hà Nội" if zone == "ha_noi" else "Hồ Chí Minh",
                        district=district,
                        exact_address=extract_address_line(room_caption),
                        price_vnd=parse_group_price(room_caption),
                        raw_caption=post.raw_caption,
                        spun_caption=caption,
                    )
                    session.add(room)
                    await session.flush()
                    for url in post.image_urls:
                        raw = await self._read_image_bytes(page, url)
                        image_hash = hashlib.sha256(raw).hexdigest()
                        for message in post.messages:
                            if url in message.get("image_urls", []):
                                message["image_hashes"] = list(
                                    dict.fromkeys(
                                        [
                                            *message.get("image_hashes", []),
                                            image_hash,
                                        ]
                                    )
                                )
                        path = await asyncio.to_thread(
                            _save_image, raw, settings.images_dir / "rooms" / str(room.id)
                        )
                        if path is None:
                            result["filtered_images"] += 1
                        else:
                            paths.append(path)
                    if not paths:
                        raise ValueError("Bài chưa có ảnh phòng thật sau khi lọc ảnh web nội bộ.")
                    room.image_paths_json = json.dumps([str(p) for p in paths], ensure_ascii=False)
                    targets = select_target_groups_for_zone(
                        list(dict.fromkeys(json.loads(cfg.target_fb_groups_json or "[]"))),
                        load_group_meta(cfg.target_fb_group_meta_json),
                        zone,
                        caption=post.raw_caption,
                        district=district,
                        limit=None,
                    )
                    now = datetime.now()
                    scheduled = now
                    for idx, target in enumerate(targets):
                        scheduled = (
                            next_golden_slot(now, cfg.golden_hours_json, idx)
                            if cfg.golden_hours_enabled
                            else scheduled
                            + timedelta(
                                minutes=random.randint(
                                    cfg.min_delay_minutes, max(cfg.min_delay_minutes, cfg.max_delay_minutes)
                                )
                            )
                        )
                        session.add(
                            PostQueue(
                                room_id=room.id,
                                target_group_url=target.url,
                                caption_to_post=caption,
                                image_paths_json=room.image_paths_json,
                                status="approved",
                                scheduled_at=scheduled,
                            )
                        )
                    if not targets:
                        session.add(
                            PostQueue(
                                room_id=room.id,
                                target_group_url="",
                                caption_to_post=caption,
                                image_paths_json=room.image_paths_json,
                                status="approved",
                            )
                        )
                    imported = ZaloGroupImport(
                        fingerprint=fingerprint,
                        group_key=key,
                        room_id=room.id,
                        messages_json=json.dumps(post.messages, ensure_ascii=False),
                    )
                    session.add(imported)
                await session.commit()
                seen[fingerprint] = imported
                result["imported"] += 1
            except (
                PlaywrightError,
                OSError,
                ValueError,
                UnidentifiedImageError,
                Image.DecompressionBombError,
                Image.DecompressionBombWarning,
            ) as exc:
                for path in paths:
                    path.unlink(missing_ok=True)
                logger.warning("Zalo source media import failed (%s)", type(exc).__name__)
                result["errors"] += 1
                result["status"] = "partial"
                result["message"] = (
                    str(exc)
                    if isinstance(exc, ValueError)
                    else "Không tải được ảnh phòng. Sẽ thử lại ở lần quét sau."
                )
            except IntegrityError:
                for path in paths:
                    path.unlink(missing_ok=True)
                if await session.get(ZaloGroupImport, fingerprint) is None:
                    raise
                result["duplicates"] += 1
        scan = await session.get(ZaloGroupScan, key)
        if scan is None:
            session.add(ZaloGroupScan(group_key=key, last_scanned_at=datetime.now()))
        else:
            scan.last_scanned_at = datetime.now()
        await session.commit()
        return result

    async def scrape_groups(self, session: AsyncSession, *, force: bool = False) -> dict[str, Any]:
        async with self.manager.zalo_lock:
            result: dict[str, Any] = {"ok": True, **_counts(), "groups": []}
            cfg = await session.get(BotSettings, 1, populate_existing=True)
            if cfg is None or cfg.emergency_paused or (not force and not cfg.auto_scrape_zalo_groups):
                return {**result, "message": "Đang tạm dừng hoặc đã tắt quét group tự động."}
            try:
                groups = load_source_groups(cfg.source_zalo_groups_json)
            except (TypeError, ValueError) as exc:
                return {**result, "ok": False, "message": str(exc)}
            page = None
            web = settings.load_selectors().get("zalo_web", {})
            for group in groups:
                if not group["enabled"]:
                    result["groups"].append({"name": group["name"], "status": "disabled", **_counts()})
                    continue
                if not group["zone"]:
                    result["groups"].append({"name": group["name"], "status": "unsupported", **_counts()})
                    continue
                scan = await session.get(ZaloGroupScan, group["key"])
                if (
                    not force
                    and scan
                    and scan.last_scanned_at + timedelta(minutes=cfg.zalo_group_scrape_interval_minutes)
                    > datetime.now()
                ):
                    result["groups"].append({"name": group["name"], "status": "not_due", **_counts()})
                    continue
                try:
                    if page is None:
                        page = await self.manager.get_page("zalo", web.get("url", "https://chat.zalo.me/"))
                    if "id.zalo.me" in str(getattr(page, "url", "") or "") or await self.manager.detect_login_wall(page, web.get("login_wall_indicators", [])):
                        await update_platform_status(
                            session, "zalo", "needs_attention", "Zalo cần đăng nhập lại để quét group nguồn."
                        )
                        result["ok"] = False
                        result["groups"].append(
                            {"name": group["name"], "status": "login_required", **_counts()}
                        )
                        break
                    await self._open_group(page, group)
                    messages = await self._collect_messages(page)
                    reload_succeeded = False
                    if not messages:
                        # Retry only once per empty group. Later scheduled scans remain independent.
                        reload_page = getattr(page, "reload", None)
                        if callable(reload_page):
                            try:
                                await reload_page(wait_until="domcontentloaded", timeout=20000)
                                reload_succeeded = True
                            except (PlaywrightError, OSError, RuntimeError, TypeError) as exc:
                                logger.warning("Không làm mới được Zalo Web (%s)", type(exc).__name__)
                        else:
                            logger.warning("Trang Zalo không hỗ trợ làm mới. Sẽ đọc lại group một lần.")
                        if "id.zalo.me" in str(getattr(page, "url", "") or "") or await self.manager.detect_login_wall(page, web.get("login_wall_indicators", [])):
                            await update_platform_status(
                                session, "zalo", "needs_attention", "Zalo cần đăng nhập lại sau khi làm mới."
                            )
                            result["ok"] = False
                            result["groups"].append(
                                {"name": group["name"], "status": "login_required", **_counts()}
                            )
                            break
                        await self._open_group(page, group)
                        messages = await self._collect_messages(page)
                    header = page.locator(web.get("chat_header_name", ".header-title")).first
                    if await header.count() and _name_key(await header.inner_text()) != _name_key(
                        group["name"]
                    ):
                        raise ValueError(
                            "Hội thoại đã thay đổi trong khi quét. Không nhập bài từ group khác."
                        )
                    await session.refresh(cfg)
                    if cfg.emergency_paused or (not force and not cfg.auto_scrape_zalo_groups):
                        return {**result, "message": "Đã tạm dừng trong khi đọc group."}
                    current = {g["key"]: g for g in load_source_groups(cfg.source_zalo_groups_json)}
                    if not current.get(group["key"], {}).get("enabled"):
                        continue
                    report = await self.import_messages(session, cfg, group, messages, page)
                    report["messages_read"] = len(messages)
                    if not messages:
                        report["message"] = (
                            "Chưa có bài mới trên Zalo Web (đã làm mới 1 lần), bot sẽ tự kéo khi có bài mới."
                            if reload_succeeded
                            else "Chưa có bài mới trên Zalo Web (chưa làm mới được trang), bot sẽ thử lại ở chu kỳ sau."
                        )
                    result["groups"].append(report)
                    for field in _counts():
                        result[field] += report[field]
                    if report["errors"]:
                        result["ok"] = False
                except (PlaywrightError, OSError, TypeError, ValueError) as exc:
                    await session.rollback()
                    logger.warning("Zalo source group scan failed (%s)", type(exc).__name__)
                    result["ok"] = False
                    result["errors"] += 1
                    result["groups"].append(
                        {"name": group["name"], "status": "error", "message": str(exc)[:300], **_counts()}
                    )
                finally:
                    if page is not None:
                        try:
                            search = page.locator(web.get("search_input", "#contact-search-input")).first
                            if await search.count():
                                await search.fill("")
                        except (PlaywrightError, OSError, TypeError, RuntimeError):
                            pass
            return result
