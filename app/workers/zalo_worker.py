from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import re
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from playwright.async_api import Error as PlaywrightError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import BotSettings, Conversation, Lead, Message
from app.services.llm_provider import LLMService, ManualInterventionRequired
from app.services.room_context import get_passive_room_context
from app.services.rental_trigger import matches_rental_trigger, split_trigger_keywords
from app.workers.browser_manager import BrowserManager, update_platform_status
from app.workers.facebook_worker import _find_matching_rooms, _upsert_lead_from_consultation, human_type

logger = logging.getLogger(__name__)


def is_rental_inquiry(
    text: str,
    is_existing_customer: bool = False,
    *,
    cfg: BotSettings | None = None,
    has_incoming_image: bool = False,
    is_non_friend: bool = False,
) -> bool:
    return matches_rental_trigger(
        text,
        is_existing_customer=is_existing_customer,
        has_incoming_image=has_incoming_image,
        is_non_friend=is_non_friend,
        custom_keywords=split_trigger_keywords(cfg.rental_trigger_keywords) if cfg else None,
        trigger_enabled=cfg.rental_trigger_enabled if cfg else True,
    )


def is_group_chat_header(header_text: str) -> bool:
    """Detect Zalo Web group chats (which display 'X thành viên' under the title)."""
    lowered = (header_text or "").lower()
    return "thành viên" in lowered or "members" in lowered


ZALO_REACTION_TOKENS = {
    "/-strong",
    "/-heart",
    ":>",
    ":o",
    ":-((",
    ":-h",
    ":d",
    ":-*",
    ";-)",
    "/-ok",
    "/-thanks",
    "/-rose",
}


def clean_zalo_bubble_text(raw: str, customer_name: str = "") -> str:
    """Strip Zalo Web reaction-toolbar tokens, timestamp/date dividers, and typing indicators."""
    cleaned_lines: list[str] = []
    norm_customer = (customer_name or "").strip().lower()
    for line in (raw or "").splitlines():
        s = line.strip()
        if not s:
            continue
        low = s.lower()
        if re.fullmatch(
            r"\d{1,2}:\d{2}(?:\s+(?:hôm nay|hôm qua|t[2-7]|cn)(?:\s+\d{1,2}/\d{1,2}/\d{4})?)?",
            low,
        ):
            continue
        if low in ZALO_REACTION_TOKENS:
            continue
        if any(tok in low for tok in ("đang soạn tin", "đang nhập", "is typing")):
            if cleaned_lines:
                prev_low = cleaned_lines[-1].strip().lower()
                if (norm_customer and prev_low == norm_customer) or (
                    len(prev_low.split()) <= 3 and len(prev_low) <= 30
                ):
                    cleaned_lines.pop()
            continue
        cleaned_lines.append(s)
    return "\n".join(cleaned_lines).strip()


def is_outgoing_preview(preview_text: str) -> bool:
    """Return True if the conversation list preview was sent by the CTV ('Bạn: ...')."""
    return (preview_text or "").strip().lower().startswith("bạn:")


def format_coordinator_message(lead: Lead) -> str:
    return (
        "📋 BÁO LỊCH DẪN KHÁCH MỚI (CTV)\n"
        f"- Khách hàng: {lead.customer_name}\n"
        f"- SĐT: {lead.customer_phone}\n"
        f"- Ngày đi xem: {lead.viewing_date or 'Cần xác nhận lại'}\n"
        f"- Giờ đi xem: {lead.viewing_time or 'Cần xác nhận lại'}\n"
        f"- Khu vực / Phòng: {lead.preferred_area or lead.room_summary or 'Theo tư vấn'}\n"
        f"- Ghi chú: {lead.notes or 'Đã đẩy thông tin lên hệ thống Nhatrovn'}"
    )


_SCAN_CONVERSATIONS_JS = """
() => {
    const extractRow = (el, idx) => {
        const rect = el.getBoundingClientRect();
        const textLines = (el.innerText || '')
            .split('\\n')
            .map(s => s.trim())
            .filter(Boolean);
        const nameEl = el.querySelector('.conv-item-title__name, .conv-dbname, .truncate');
        const name = (nameEl && nameEl.innerText ? nameEl.innerText.trim() : (textLines[0] || ''));

        const timeEl = el.querySelector('.conv-item-title__time, .conv-item__time');
        let timeText = (timeEl && timeEl.innerText ? timeEl.innerText.trim() : '');
        if (!timeText) {
            const foundTime = textLines.find(l => /(giây|phút|giờ|ngày|hôm qua)/i.test(l));
            timeText = foundTime || '';
        }

        const previewEl = el.querySelector('.conv-message, .conv-item-body__main');
        let preview = (previewEl && previewEl.innerText ? previewEl.innerText.trim() : '');
        if (!preview || preview === name) {
            preview = textLines.filter(l => l !== name && l !== timeText).join(' ');
        }

        let hasUnread = Boolean(
            el.querySelector(
                '.unread-badge, .conv-unread, .conv-item-title__unread, .z-noti-badge, [class*="unread"]'
            )
        );
        if (!hasUnread) {
            const dots = el.querySelectorAll('span, div, i');
            for (const d of dots) {
                const bg = window.getComputedStyle(d).backgroundColor || '';
                if (bg.startsWith('rgb(')) {
                    const m = bg.match(/\\d+/g);
                    if (m && Number(m[0]) > 180 && Number(m[1]) < 80 && Number(m[2]) < 80) {
                        hasUnread = true;
                        break;
                    }
                }
            }
        }
        return {
            index: idx,
            name,
            preview,
            time_text: timeText,
            has_unread: hasUnread,
            top: rect.top,
            center_x: Math.round(rect.left + rect.width / 2),
            center_y: Math.round(rect.top + rect.height / 2),
        };
    };

    let items = Array.from(
        document.querySelectorAll('.msg-item, [data-id="div_Conv_Item"], .conv-item, [id^="conv-item"]')
    ).filter(el => {
        const r = el.getBoundingClientRect();
        return r.width >= 150 && r.height >= 40 && r.top >= 80;
    });

    if (items.length === 0) {
        const seenBuckets = new Set();
        const candidates = [];
        for (const el of document.querySelectorAll('div')) {
            const r = el.getBoundingClientRect();
            if (
                r.left >= 40 &&
                r.right <= 460 &&
                r.top >= 120 &&
                r.height >= 48 &&
                r.height <= 95 &&
                r.width >= 180
            ) {
                const txt = (el.innerText || '').trim();
                if (!txt || txt.includes('zBusiness')) continue;
                const lines = txt.split('\\n').map(s => s.trim()).filter(Boolean);
                if (lines.length < 2) continue;
                const bucket = Math.round(r.top / 15);
                if (seenBuckets.has(bucket)) continue;
                seenBuckets.add(bucket);
                candidates.push(el);
            }
        }
        items = candidates;
    }

    const sorted = items
        .map((el, idx) => extractRow(el, idx))
        .sort((a, b) => a.top - b.top);
    const seenNames = new Set();
    const deduped = [];
    for (const row of sorted) {
        const key = (row.name || '').toLowerCase();
        if (!key || seenNames.has(key)) continue;
        seenNames.add(key);
        deduped.push(row);
        if (deduped.length >= 10) break;
    }
    return deduped;
}
"""

_EXTRACT_OPEN_CHAT_JS = """
() => {
    const chatLeft = 420;
    const chatRight = window.innerWidth;
    const chatCenterX = chatLeft + (chatRight - chatLeft) / 2;
    for (const el of document.querySelectorAll('[data-bot-incoming-img]')) {
        el.removeAttribute('data-bot-incoming-img');
    }

    // 1. Header text & customer name
    let headerText = '';
    let customerName = '';
    const titleEl = document.querySelector('.header-title, #header .truncate, .threadChat__title');
    if (titleEl && titleEl.innerText) {
        customerName = titleEl.innerText.trim().split('\\n')[0].trim();
    }
    const headerContainer = document.querySelector('#header, header, .chat-header');
    if (headerContainer && headerContainer.innerText) {
        headerText = headerContainer.innerText.trim();
        if (!customerName) {
            customerName = headerText.split('\\n').map(s => s.trim()).filter(Boolean)[0] || '';
        }
    } else {
        const topTexts = [];
        for (const el of document.querySelectorAll('div, span, h1, h2')) {
            const r = el.getBoundingClientRect();
            if (r.left >= chatLeft && r.top >= 40 && r.bottom <= 170 && el.children.length === 0) {
                const t = (el.innerText || '').trim();
                if (t) topTexts.push(t);
            }
        }
        headerText = topTexts.join('\\n');
        if (!customerName && topTexts.length > 0) customerName = topTexts[0];
    }

    // 2. Bottom-most visible message text in right chat pane
    const ignoredExact = new Set([
        'hôm nay', 'hôm qua', 'đã nhận', 'đã xem', 'đang gửi',
        'đang soạn tin', 'đang nhập', 'is typing',
        'gửi kết bạn', 'gửi yêu cầu kết bạn tới người này', 'gọi lại',
        'chào mừng đến với zalo pc!', 'người lạ', 'không có nhóm chung'
    ]);
    const timeOnlyRe = /^\\d{1,2}:\\d{2}(\\s+(hôm nay|hôm qua|t[2-7]|cn).*)?$/i;
    const dateBannerRe = /^(t[2-7]|cn)\\s+\\d{1,2}\\/\\d{1,2}\\/\\d{4}$/i;

    let isStrangerChat = headerText.toLowerCase().includes('người lạ') || headerText.toLowerCase().includes('stranger');
    if (!isStrangerChat) {
        for (const el of document.querySelectorAll('div, span, button, p')) {
            const r = el.getBoundingClientRect();
            if (r.left < chatLeft || r.top < 40 || r.bottom > 240 || r.width < 10 || r.height < 10) continue;
            const t = (el.innerText || '').trim().toLowerCase();
            if (!t || t.length > 120) continue;
            if (
                t.includes('gửi yêu cầu kết bạn') ||
                t === 'gửi kết bạn' ||
                t === 'người lạ' ||
                t === 'add friend'
            ) {
                isStrangerChat = true;
                break;
            }
        }
    }

    const sentByMe = (el, r) => Boolean(el.closest('[class*="card--me"], [class*="message-action-me"], .me')) ||
        r.left + r.width / 2 > chatCenterX + 80 || (r.right > chatRight - 70 && r.left > chatCenterX);
    const bubbles = [];
    const maxY = window.innerHeight - 90;
    const allEls = document.querySelectorAll('span, div, p');
    for (const el of allEls) {
        if (el.children.length > 1) continue;
        if (el.closest('[class*="typing"]')) continue;
        const r = el.getBoundingClientRect();
        if (r.left < chatLeft || r.top < 170 || r.bottom > maxY || r.width < 8 || r.height < 10) {
            continue;
        }
        const t = (el.innerText || '').trim();
        if (t.length < 2) continue;
        const low = t.toLowerCase();
        if (
            ignoredExact.has(low) ||
            timeOnlyRe.test(low) ||
            dateBannerRe.test(low) ||
            low.includes('đang soạn tin') ||
            low.includes('đang nhập') ||
            low.includes('is typing')
        ) continue;

        bubbles.push({text: t, bottom: r.bottom, is_outgoing: sentByMe(el, r)});
    }

    // The most recent CTV message can itself be a photo, with no text bubble.
    let lastOutgoing = 0;
    for (const bubble of bubbles) {
        if (bubble.is_outgoing) lastOutgoing = Math.max(lastOutgoing, bubble.bottom);
    }
    const photos = [];
    for (const el of document.querySelectorAll('img')) {
        const r = el.getBoundingClientRect();
        if (r.left < chatLeft || r.top < 170 || r.bottom > maxY || r.width < 100 || r.height < 80) continue;
        if (getComputedStyle(el).visibility !== 'visible') continue;
        if (sentByMe(el, r) || r.left + r.width / 2 >= chatCenterX) {
            lastOutgoing = Math.max(lastOutgoing, r.bottom);
        } else {
            photos.push({el, top: r.top});
        }
    }
    const incomingImages = photos.filter(p => p.top >= lastOutgoing)
        .sort((a, b) => a.top - b.top).slice(-2);
    for (const {el} of incomingImages) el.setAttribute('data-bot-incoming-img', '1');

    const incomingBatch = bubbles.filter(b => !b.is_outgoing && b.bottom > lastOutgoing)
        .sort((a, b) => a.bottom - b.bottom).map(b => b.text);

    // Deduplicate nested identical or contained DOM substrings
    const deduped = [];
    for (const txt of incomingBatch) {
        if (deduped.some(existing => existing === txt || existing.includes(txt))) continue;
        // Replace shorter already-added substring if current is a superset
        const filtered = deduped.filter(existing => !txt.includes(existing));
        deduped.length = 0;
        deduped.push(...filtered, txt);
    }

    return {
        header_text: headerText,
        customer_name: customerName,
        is_stranger_chat: isStrangerChat,
        incoming_image_count: incomingImages.length,
        is_outgoing: lastOutgoing > 0 && !incomingBatch.length && !incomingImages.length,
        text: deduped.join('\\n'),
        bubble_count: bubbles.length,
    };
}
"""


class ZaloWorker:
    def __init__(self, manager: BrowserManager) -> None:
        self.manager = manager
        self._last_image_batch: dict[int, bytes] = {}

    async def poll_zalo_messages(
        self, session: AsyncSession, llm: LLMService, trace: list[str] | None = None
    ) -> int:
        async with self.manager.zalo_lock:
            return await self._poll_zalo_messages_locked(session, llm, trace)

    async def _poll_zalo_messages_locked(
        self, session: AsyncSession, llm: LLMService, trace: list[str] | None = None
    ) -> int:
        def _log(msg: str) -> None:
            logger.info("[Zalo] %s", msg)
            if trace is not None:
                trace.append(msg)

        cfg = await session.get(BotSettings, 1)
        if cfg is None or cfg.emergency_paused:
            _log("Skipped: settings missing or emergency_paused")
            return 0

        selectors = settings.load_selectors().get("zalo_web", {})
        page = await self.manager.get_page("zalo", selectors.get("url", "https://chat.zalo.me/"))
        if "id.zalo.me" in str(getattr(page, "url", "") or "") or await self.manager.detect_login_wall(
            page, selectors.get("login_wall_indicators", [])
        ):
            await update_platform_status(
                session, "zalo", "needs_attention", "Zalo Web yêu cầu quét mã QR đăng nhập lại."
            )
            _log("Login wall detected on Zalo Web")
            return 0

        await update_platform_status(session, "zalo", "ready", "Zalo Web đang kết nối ổn định")
        replied = 0
        seen_names: set[str] = set()

        # 0. Check currently open chat first (in case customer chat is already open on screen)
        try:
            replied += await self._handle_open_chat(
                page, session, cfg, llm, selectors, is_stranger_view=False, log=_log
            )
        except ManualInterventionRequired as exc:
            await update_platform_status(session, "muse_web", "needs_attention", str(exc))
            _log(f"Muse manual intervention required: {exc}")
            return replied
        except Exception as exc:
            _log(f"Open-chat check error: {exc}")

        tabs = (
            ("Ưu tiên", selectors.get("priority_tab", "div:text-is('Ưu tiên'), span:text-is('Ưu tiên')")),
            ("Khác", selectors.get("other_tab", "div:text-is('Khác'), span:text-is('Khác')")),
        )

        for tab_name, tab_sel in tabs:
            try:
                tab_loc = page.locator(tab_sel).first
                if await tab_loc.is_visible(timeout=800):
                    await tab_loc.click(timeout=3000)
                    await asyncio.sleep(0.8)
            except Exception:
                pass

            try:
                replied += await self._process_candidates_in_current_view(
                    page, session, cfg, llm, selectors, is_stranger_view=False, tab_name=tab_name, log=_log,
                    seen_names=seen_names,
                )
            except ManualInterventionRequired as exc:
                await update_platform_status(session, "muse_web", "needs_attention", str(exc))
                _log(f"Muse manual intervention required: {exc}")
                return replied

            # Check "Tin nhắn từ người lạ" folder if present in this tab
            stranger_entry = page.locator(
                selectors.get(
                    "stranger_messages_entry",
                    "text=Tin nhắn từ người lạ, text=Người lạ",
                )
            ).first
            try:
                if await stranger_entry.is_visible(timeout=700):
                    await stranger_entry.click(timeout=3000)
                    await asyncio.sleep(1.0)
                    replied += await self._process_candidates_in_current_view(
                        page,
                        session,
                        cfg,
                        llm,
                        selectors,
                        is_stranger_view=True,
                        tab_name=f"{tab_name}/Người lạ",
                        log=_log,
                        seen_names=seen_names,
                    )
                    back_btn = page.locator(
                        selectors.get(
                            "stranger_back_button",
                            "i.fa-chevron-left, button[title*='Quay lại'], .conv-back-btn",
                        )
                    ).first
                    if await back_btn.is_visible(timeout=800):
                        await back_btn.click(timeout=3000)
            except ManualInterventionRequired as exc:
                await update_platform_status(session, "muse_web", "needs_attention", str(exc))
                _log(f"Muse manual intervention required: {exc}")
                return replied
            except Exception:
                pass

        # Return to Priority tab at end of poll
        try:
            prio_loc = page.locator(
                selectors.get("priority_tab", "div:text-is('Ưu tiên'), span:text-is('Ưu tiên')")
            ).first
            if await prio_loc.is_visible(timeout=800):
                await prio_loc.click(timeout=3000)
        except Exception:
            pass

        return replied

    async def _process_candidates_in_current_view(
        self,
        page,
        session: AsyncSession,
        cfg: BotSettings,
        llm: LLMService,
        selectors: dict,
        is_stranger_view: bool = False,
        tab_name: str = "Ưu tiên",
        log=None,
        seen_names: set[str] | None = None,
    ) -> int:
        _log = log or (lambda _m: None)
        replied = 0
        try:
            rows_data = await page.evaluate(_SCAN_CONVERSATIONS_JS)
        except Exception as exc:
            _log(f"Tab [{tab_name}] scan error: {exc}")
            return 0

        _log(f"Tab [{tab_name}] found {len(rows_data)} rows")

        existing_names = set(
            (
                await session.execute(
                    select(Conversation.external_user_id).where(
                        Conversation.channel == "zalo",
                        Conversation.bot_paused.is_(False),
                    )
                )
            ).scalars().all()
        )

        for row in rows_data:
            name = (row.get("name") or "").strip()
            preview = (row.get("preview") or "").strip()
            time_text = (row.get("time_text") or "").strip().lower()
            has_unread = bool(row.get("has_unread", False))
            cx = int(row.get("center_x", 0))
            cy = int(row.get("center_y", 0))

            if not name or cx <= 0 or cy <= 0:
                continue
            if cfg.coordinator_zalo_name and cfg.coordinator_zalo_name.lower() in name.lower():
                continue
            if is_outgoing_preview(preview):
                continue

            if not is_stranger_view:
                is_recent = "giây" in time_text or "phút" in time_text
                if not (has_unread or is_recent):
                    continue
                preview_low = preview.lower()
                preview_is_image = any(
                    tok in preview_low for tok in ("hình ảnh", "[hình ảnh]", "ảnh", "photo", "image")
                )
                preview_matches = (
                    is_rental_inquiry(preview, is_existing_customer=(name in existing_names), cfg=cfg)
                    or preview_is_image
                )
                if not preview_matches:
                    continue
            if seen_names is not None:
                name_key = " ".join(name.casefold().split())
                if name_key in seen_names:
                    continue
                seen_names.add(name_key)

            _log(f"Clicking candidate '{name}' (unread={has_unread}, time='{time_text}', preview='{preview[:40]}')")
            try:
                await page.mouse.click(cx, cy)
                await asyncio.sleep(1.0)
                replied += await self._handle_open_chat(
                    page,
                    session,
                    cfg,
                    llm,
                    selectors,
                    is_stranger_view=is_stranger_view,
                    fallback_name=name,
                    log=_log,
                )
            except ManualInterventionRequired:
                raise
            except Exception as exc:
                _log(f"Candidate '{name}' error: {exc}")
                continue

        return replied

    async def _handle_open_chat(
        self,
        page,
        session: AsyncSession,
        cfg: BotSettings,
        llm: LLMService,
        selectors: dict,
        is_stranger_view: bool = False,
        fallback_name: str = "",
        log=None,
    ) -> int:
        _log = log or (lambda _m: None)
        chat_info = await page.evaluate(_EXTRACT_OPEN_CHAT_JS)
        header_text = (chat_info.get("header_text") or "").strip()
        customer_name = (chat_info.get("customer_name") or fallback_name or "").strip()
        latest_text = clean_zalo_bubble_text(chat_info.get("text") or "", customer_name=customer_name)
        is_outgoing = bool(chat_info.get("is_outgoing", False))
        image_count = min(2, int(chat_info.get("incoming_image_count") or 0))
        stranger = is_stranger_view or bool(chat_info.get("is_stranger_chat"))

        if not customer_name or not (latest_text or image_count):
            _log(f"Open chat empty (customer='{customer_name}', bubbles={chat_info.get('bubble_count', 0)})")
            return 0
        if is_group_chat_header(header_text):
            _log(f"Skipped group chat '{customer_name}'")
            return 0
        if cfg.coordinator_zalo_name and cfg.coordinator_zalo_name.lower() in customer_name.lower():
            _log(f"Skipped coordinator '{customer_name}'")
            return 0
        if is_outgoing:
            _log(f"Skipped '{customer_name}': latest message is outgoing")
            return 0
        if not stranger:
            _log(f"Skipped '{customer_name}': friend/connected account (not NGƯỜI LẠ)")
            return 0

        conv = (
            await session.execute(
                select(Conversation).where(
                    Conversation.channel == "zalo",
                    Conversation.external_user_id == customer_name,
                )
            )
        ).scalar_one_or_none()

        if conv and conv.bot_paused:
            _log(f"Skipped '{customer_name}': bot_paused=True")
            return 0
        if not is_rental_inquiry(
            latest_text, is_existing_customer=conv is not None, cfg=cfg,
            has_incoming_image=bool(image_count), is_non_friend=stranger,
        ):
            _log(f"Skipped '{customer_name}': not a rental inquiry ('{latest_text[:40]}')")
            return 0

        incoming_image_paths: list[str] = []
        batch = hashlib.sha256(latest_text.encode())
        if image_count:
            folder = settings.images_dir / "incoming"
            folder.mkdir(parents=True, exist_ok=True)
            images = page.locator('img[data-bot-incoming-img="1"]')
            for idx in range(image_count):
                path = folder / f"{uuid4().hex}.png"
                try:
                    screenshot = await images.nth(idx).screenshot(path=str(path), timeout=4000)
                except (PlaywrightError, OSError) as exc:
                    _log(f"Zalo image {idx + 1} capture failed: {exc}")
                    continue
                batch.update(screenshot)
                incoming_image_paths.append(str(path))

        if incoming_image_paths:
            # Two different screenshots may have exactly the same accompanying text.
            if conv and self._last_image_batch.get(conv.id) == batch.digest():
                for filename in incoming_image_paths:
                    Path(filename).unlink(missing_ok=True)
                return 0
            if not latest_text:
                latest_text = "[Khách gửi ảnh căn phòng / ảnh chụp màn hình bài đăng]"
        elif not latest_text or (image_count and not is_rental_inquiry(
            latest_text, is_existing_customer=conv is not None, cfg=cfg, is_non_friend=stranger,
        )):
            return 0

        if is_stranger_view:
            accept_btn = page.locator(
                selectors.get(
                    "stranger_accept_button",
                    "button:has-text('Đồng ý'), button:has-text('Chấp nhận')",
                )
            ).first
            if await accept_btn.is_visible(timeout=500):
                await accept_btn.click(timeout=2500)
                await asyncio.sleep(0.7)

        if conv is None:
            conv = Conversation(
                channel="zalo",
                external_user_id=customer_name,
                customer_name=customer_name,
            )
            session.add(conv)
            await session.flush()

        recent_msgs = (
            await session.execute(
                select(Message)
                .where(Message.conversation_id == conv.id)
                .order_by(Message.id.desc())
                .limit(5)
            )
        ).scalars().all()
        if recent_msgs and not incoming_image_paths:
            last_saved = recent_msgs[0]
            if last_saved.role == "user" and last_saved.content == latest_text:
                _log(f"Skipped '{customer_name}': duplicate user message")
                return 0
            if last_saved.role == "assistant" and any(
                m.role == "user" and m.content == latest_text for m in recent_msgs
            ):
                _log(f"Skipped '{customer_name}': already replied to this message")
                return 0

        session.add(Message(conversation_id=conv.id, role="user", content=latest_text))
        conv.last_message_at = datetime.now()
        await session.flush()

        history_rows = (
            await session.execute(
                select(Message)
                .where(Message.conversation_id == conv.id)
                .order_by(Message.created_at.asc())
            )
        ).scalars().all()
        history = [{"role": m.role, "content": m.content} for m in history_rows[-8:]]
        rooms = await _find_matching_rooms(session, query_text=latest_text)

        _log(f"Consulting Muse AI for '{customer_name}': '{latest_text[:50]}'")
        room_context = await get_passive_room_context(
            session, self.manager, conv, latest_text, rooms, incoming_image_paths, llm
        )
        result = await llm.consult_customer(
            history, rooms, latest_text, image_paths=incoming_image_paths, room_context=room_context
        )
        input_box = page.locator(
            selectors.get("message_input", "#richInput, div[contenteditable='true']")
        ).last

        if result.needs_human_handoff:
            if result.reply_messages:
                holding = result.reply_messages[0]
                await human_type(input_box, holding)
                await input_box.press("Enter")
                session.add(Message(conversation_id=conv.id, role="assistant", content=holding))
            conv.bot_paused = True
            conv.handoff_reason = result.handoff_reason or "AI yêu cầu người thật tiếp quản"
            await session.commit()
            _log(f"Handoff triggered for '{customer_name}': {conv.handoff_reason}")
            return 1 if result.reply_messages else 0

        for reply in result.reply_messages:
            await human_type(input_box, reply)
            await input_box.press("Enter")
            session.add(Message(conversation_id=conv.id, role="assistant", content=reply))
            await asyncio.sleep(random.uniform(0.4, 0.8))

        if result.image_paths:
            sent_images = await self._send_zalo_images(page, selectors, result.image_paths)
            if sent_images:
                session.add(
                    Message(
                        conversation_id=conv.id,
                        role="assistant",
                        content=f"[Đã gửi {sent_images} ảnh phòng]",
                    )
                )
                _log(f"Sent {sent_images} room photo(s) to '{customer_name}' on Zalo")

        if result.extracted_phone:
            await _upsert_lead_from_consultation(
                session, cfg, conv, result, matched_room=(rooms[0] if rooms else None)
            )

        await session.commit()
        if incoming_image_paths:
            self._last_image_batch[conv.id] = batch.digest()
        else:
            self._last_image_batch.pop(conv.id, None)
        _log(f"Replied to '{customer_name}' with {len(result.reply_messages)} message(s)")
        return 1

    async def _send_zalo_images(self, page, selectors: dict, image_paths: list[str]) -> int:
        root = settings.images_dir.resolve()
        allowed = {".jpg", ".jpeg", ".png", ".webp"}
        files: list[str] = []
        for raw in image_paths or []:
            try:
                path = Path(str(raw)).resolve()
                path.relative_to(root)
            except (OSError, ValueError, RuntimeError):
                continue
            if path.suffix.lower() in allowed and path.is_file() and str(path) not in files:
                files.append(str(path))
        files = files[:6]
        if not files:
            return 0
        file_input = page.locator(
            selectors.get(
                "message_file_input", "input[type='file'][accept*='image'], input[type='file']"
            )
        )
        if await file_input.count() == 0:
            logger.warning("Zalo image attach skipped: file input not found")
            return 0
        target = file_input.last
        preview_sel = selectors.get("message_attachment_preview", "img[src^='blob:']")
        input_box = page.locator(
            selectors.get("message_input", "#richInput, div[contenteditable='true']")
        ).last
        try:
            is_multiple = bool(await target.evaluate("el => Boolean(el.multiple)"))
        except PlaywrightError:
            is_multiple = False
        batches = [files] if is_multiple else [[path] for path in files]
        sent = 0
        for batch_files in batches:
            try:
                await target.set_input_files(batch_files)
                await page.locator(preview_sel).first.wait_for(state="visible", timeout=8000)
            except PlaywrightError:
                logger.warning("Zalo image attach aborted: preview not found")
                break
            await asyncio.sleep(min(3.0, 1.0 + 0.35 * len(batch_files)))
            try:
                await input_box.click(timeout=2000)
            except PlaywrightError:
                pass
            await input_box.press("Enter")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 8.0
            cleared = False
            while loop.time() < deadline:
                await asyncio.sleep(0.4)
                try:
                    if await page.locator(preview_sel).count() == 0:
                        cleared = True
                        break
                except PlaywrightError:
                    cleared = True
                    break
            if not cleared:
                logger.warning("Zalo image preview still visible after Enter; stopping image send")
                try:
                    await page.keyboard.press("Escape")
                except PlaywrightError:
                    pass
                break
            sent += len(batch_files)
            if len(batches) > 1:
                await asyncio.sleep(0.6)
        return sent

    async def send_direct_message(self, session: AsyncSession, contact_name: str, text: str) -> bool:
        async with self.manager.zalo_lock:
            return await self._send_direct_message_locked(session, contact_name, text)

    async def _send_direct_message_locked(self, session: AsyncSession, contact_name: str, text: str) -> bool:
        selectors = settings.load_selectors().get("zalo_web", {})
        page = await self.manager.get_page("zalo", selectors.get("url", "https://chat.zalo.me/"))
        if "id.zalo.me" in str(getattr(page, "url", "") or "") or await self.manager.detect_login_wall(
            page, selectors.get("login_wall_indicators", [])
        ):
            await update_platform_status(
                session, "zalo", "needs_attention", "Zalo Web yêu cầu quét mã QR đăng nhập lại."
            )
            return False

        search = page.locator(selectors.get("search_input", "#contact-search-input")).first
        await search.click(timeout=5000)
        await search.fill(contact_name)
        await asyncio.sleep(1.5)

        first_result = page.locator(selectors.get("search_result_item", ".search-list-item")).first
        await first_result.click(timeout=5000)
        await asyncio.sleep(1.0)

        input_box = page.locator(selectors.get("message_input", "#richInput")).first
        await human_type(input_box, text)
        await input_box.press("Enter")
        return True

    async def notify_coordinator(self, session: AsyncSession, lead: Lead) -> bool:
        cfg = await session.get(BotSettings, 1)
        if cfg is None or not cfg.coordinator_zalo_name:
            return False
        sent = await self.send_direct_message(
            session, cfg.coordinator_zalo_name, format_coordinator_message(lead)
        )
        if sent:
            lead.coordinator_notified_at = datetime.now()
            await session.commit()
        return sent
