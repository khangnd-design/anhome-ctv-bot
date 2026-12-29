from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error as PlaywrightError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.database import AsyncSessionLocal
from app.db.models import BotSettings, Commission, Lead, PlatformStatus
from app.services.caption_processor import extract_phone_numbers, normalize_phone
from app.services.commission import calculate_anhome_commission
from app.services.room_matcher import strip_vn_accents
from app.services.room_details import READ_CARD_DETAILS, parse_room_details
from app.workers.browser_manager import BrowserManager, update_platform_status

logger = logging.getLogger(__name__)


_PROVINCE_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Thành phố Hồ Chí Minh", ("ho chi minh", "tphcm", "tp hcm", "sai gon", "hcm")),
    ("Thành phố Hà Nội", ("ha noi", "hanoi")),
    ("Tỉnh Bình Dương", ("binh duong", "di an", "thuan an", "thu dau mot", "ben cat", "tan uyen")),
    ("Thành phố Cần Thơ", ("can tho", "ninh kieu", "binh thuy", "cai rang")),
    ("Thành phố Đà Nẵng", ("da nang", "hai chau", "son tra", "lien chieu", "thanh khe", "ngu hanh son")),
)

_DISTRICT_PATTERNS: tuple[str, ...] = (
    "Thủ Đức",
    "Bình Thạnh",
    "Tân Bình",
    "Tân Phú",
    "Gò Vấp",
    "Phú Nhuận",
    "Bình Tân",
    "Nhà Bè",
    "Bình Chánh",
    "Hóc Môn",
    "Củ Chi",
    "Cần Giờ",
    "Quận 1",
    "Quận 3",
    "Quận 4",
    "Quận 5",
    "Quận 6",
    "Quận 7",
    "Quận 8",
    "Quận 10",
    "Quận 11",
    "Quận 12",
    "Dĩ An",
    "Thuận An",
    "Thủ Dầu Một",
    "Bến Cát",
    "Tân Uyên",
    "Cầu Giấy",
    "Đống Đa",
    "Thanh Xuân",
    "Hà Đông",
    "Hoàng Mai",
    "Hai Bà Trưng",
    "Ba Đình",
    "Hoàn Kiếm",
    "Tây Hồ",
    "Long Biên",
    "Nam Từ Liêm",
    "Bắc Từ Liêm",
    "Gia Lâm",
    "Ninh Kiều",
    "Hải Châu",
    "Sơn Trà",
    "Liên Chiểu",
    "Thanh Khê",
    "Cẩm Lệ",
)


def extract_nhatrovn_search_terms(lead: Lead) -> dict[str, Any]:
    """Extract structured address/room search fields from a Lead for `quanly.nhatrovn.vn`."""
    raw_primary = (lead.room_summary or "").strip()
    raw_area = (lead.preferred_area or "").strip()
    combined = f"{raw_primary} {raw_area}".strip()
    norm_combined = strip_vn_accents(combined)

    province = ""
    for prov_name, keywords in _PROVINCE_PATTERNS:
        if any(k in norm_combined for k in keywords):
            province = prov_name
            break

    district = ""
    for dist_name in _DISTRICT_PATTERNS:
        if strip_vn_accents(dist_name) in norm_combined:
            district = dist_name
            break
    if not district:
        m_q = re.search(r"\bq\.?\s*(\d{1,2})\b", norm_combined)
        if m_q:
            district = f"Quận {m_q.group(1)}"
    if not province and district in {
        "Thủ Đức", "Bình Thạnh", "Tân Bình", "Tân Phú", "Gò Vấp", "Phú Nhuận", "Bình Tân",
        "Nhà Bè", "Bình Chánh", "Hóc Môn", "Củ Chi", "Cần Giờ",
        *(f"Quận {i}" for i in range(1, 13)),
    }:
        province = "Thành phố Hồ Chí Minh"

    ward = ""
    m_ward = re.search(
        r"(?:phường|p\.?|xã)\s+([A-Za-zÀ-ỹ0-9][A-Za-zÀ-ỹ0-9\s]{0,22}?)(?=\s*[,;\-\n]|$)",
        combined,
        re.IGNORECASE,
    )
    if m_ward:
        ward = m_ward.group(1).strip()

    room_code = ""
    m_code = re.match(
        r"^\s*(?:phòng\s+)?([A-Z]{0,3}\.?\d{1,4}[A-Z]?)\s*[-–]\s*",
        raw_primary or raw_area,
        re.IGNORECASE,
    )
    if m_code:
        room_code = m_code.group(1).strip().upper()

    house_number = ""
    m_house = re.search(r"\b(\d+(?:/\d+[A-Za-z]?)+)\b", combined)
    if m_house:
        house_number = m_house.group(1).strip()

    # Build concise street query (strip emojis, prefixes, room code, and trailing ward/district/city)
    base_addr = raw_primary or raw_area
    base_addr = re.sub(r"[^\w\sÀ-ỹà-ỹ/.,\-–]", " ", base_addr)
    base_addr = re.sub(
        r"^\s*(?:địa\s*chỉ|vị\s*trí|khu\s*vực|khu|gần|đường|phòng)\s*[:\-–]?\s*",
        "",
        base_addr,
        flags=re.IGNORECASE,
    )
    if room_code:
        base_addr = re.sub(rf"^{re.escape(room_code)}\s*[-–]\s*", "", base_addr, flags=re.IGNORECASE)
    # Keep segment before first comma if it already has street/house info
    first_seg = base_addr.split(",")[0].strip(" -–")
    street_query = first_seg if len(first_seg) >= 3 else base_addr.strip(" -–")
    street_query = re.sub(r"\s+", " ", street_query).strip()

    return {
        "province": province,
        "district": district,
        "ward": ward,
        "room_code": room_code,
        "house_number": house_number,
        "street_query": street_query,
        "target_price_vnd": int(lead.budget_vnd or 0),
    }


def score_nhatrovn_room_card(card_text: str, terms: dict[str, Any]) -> tuple[int, str]:
    """Score how closely a `BÁN PHÒNG` room card matches the Lead's target room."""
    lines = [ln.strip() for ln in (card_text or "").splitlines() if ln.strip()]
    raw_title = lines[0] if lines else ""
    title = re.sub(r"\[?\s*ẩn\s*/\s*hiện.*?\]?", "", raw_title, flags=re.IGNORECASE).strip()
    norm_text = strip_vn_accents(card_text or "")
    norm_title = strip_vn_accents(title)

    # Reject explicitly sold-out / occupied cards
    if any(
        bad in norm_text
        for bad in ("trang thai: het", "trang thai: da cho thue", "het phong", "da cho thue")
    ):
        return -1, title

    score = 0
    house_number = (terms.get("house_number") or "").strip().lower()
    if house_number and house_number in norm_text:
        score += 120

    room_code = (terms.get("room_code") or "").strip().lower()
    if room_code and re.search(rf"(?<![a-z0-9]){re.escape(room_code)}(?![a-z0-9])", norm_title):
        score += 40

    street_query = strip_vn_accents(terms.get("street_query") or "")
    if street_query and len(street_query) >= 3:
        if street_query in norm_text:
            score += 70
        else:
            tokens = [
                t for t in re.findall(r"[a-z0-9/]{2,}", street_query)
                if t not in {"duong", "phuong", "quan", "thanh", "pho", "tinh", "khu", "vuc", "gan"}
            ]
            overlap = sum(1 for t in tokens if t in norm_text)
            score += min(48, overlap * 12)

    ward = strip_vn_accents(terms.get("ward") or "")
    if ward and ward in norm_text:
        score += 25

    district = strip_vn_accents(terms.get("district") or "")
    if district and district in norm_text:
        score += 20

    target_price = int(terms.get("target_price_vnd") or 0)
    if target_price > 0:
        m_price = re.search(r"gi[aá]\s*(?:cho\s*thu[eê]|t[uư]\s*v[aấ]n)?\s*[:\-]?\s*([\d.,]+)", card_text or "", re.IGNORECASE)
        if m_price:
            card_price = parse_price_vnd(m_price.group(1))
            if card_price > 0:
                diff = abs(card_price - target_price)
                if diff == 0:
                    score += 30
                elif diff <= 300_000:
                    score += 15
                elif diff <= 600_000:
                    score += 5

    return score, title


_FIND_ROOM_CARDS_JS = r"""
(cardSelector) => {
    for (const el of document.querySelectorAll('[data-bot-room-card]')) {
        el.removeAttribute('data-bot-room-card');
    }
    const visible = el => {
        const r = el.getBoundingClientRect();
        return r.width >= 200 && r.height >= 120 && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
    };
    const isCardLike = el => {
        const txt = (el.innerText || '').trim();
        return txt.length >= 40 && (/giá\s*cho\s*thuê/i.test(txt) || /trạng\s*thái/i.test(txt));
    };
    let candidates = [];
    if (cardSelector) {
        try {
            candidates = Array.from(document.querySelectorAll(cardSelector)).filter(el => visible(el) && isCardLike(el));
        } catch (e) {
            candidates = [];
        }
    }
    if (!candidates.length) {
        candidates = Array.from(document.querySelectorAll('div, article, section, li')).filter(el => {
            if (!visible(el) || !isCardLike(el)) return false;
            const r = el.getBoundingClientRect();
            return r.width <= window.innerWidth * 0.96 && r.height <= 900;
        });
    }
    // Keep only leaf-most card containers (exclude outer wrappers containing multiple cards)
    const leafCards = candidates.filter(el => !candidates.some(other => other !== el && el.contains(other)));
    return leafCards.map((el, idx) => {
        el.setAttribute('data-bot-room-card', String(idx));
        return { index: idx, text: (el.innerText || '').trim() };
    });
}
"""


_CLICK_CARD_ADD_ICON_JS = r"""
({cardIndex, triggerSelector}) => {
    const card = document.querySelector(`[data-bot-room-card="${cardIndex}"]`);
    if (!card) return false;
    const isVisible = el => {
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
    };
    if (triggerSelector) {
        try {
            const explicit = Array.from(card.querySelectorAll(triggerSelector)).find(isVisible);
            if (explicit) {
                explicit.scrollIntoView({block: 'center'});
                explicit.click();
                return true;
            }
        } catch (e) {}
    }
    // Fallback: clickable icon/button in the top-right corner of THAT exact card (+👤 icon)
    const cr = card.getBoundingClientRect();
    const clickables = Array.from(
        card.querySelectorAll('button, a, [role="button"], [onclick], [ng-click], i, svg, img')
    ).filter(el => {
        if (!isVisible(el)) return false;
        const r = el.getBoundingClientRect();
        const txt = (el.innerText || '').trim().toLowerCase();
        if (txt.includes('ẩn/hiện') || txt.includes('googlemap')) return false;
        return r.right >= cr.right - 120 && r.top <= cr.top + 100 && r.width <= 95 && r.height <= 95;
    });
    if (!clickables.length) return false;
    // Prefer the right-most, top-most element
    clickables.sort((a, b) => {
        const ra = a.getBoundingClientRect();
        const rb = b.getBoundingClientRect();
        return (rb.right - ra.right) || (ra.top - rb.top);
    });
    const target = clickables[0].closest('button, a, [role="button"], [onclick], [ng-click]') || clickables[0];
    target.scrollIntoView({block: 'center'});
    target.click();
    return true;
}
"""


_SET_FIELD_BY_LABEL_JS = r"""
({rootSelector, labels, value, kind}) => {
    const norm = s => (s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace(/đ/g, 'd').replace(/Đ/g, 'D').toLowerCase().trim();
    const wantedLabels = (labels || []).map(norm).filter(Boolean);
    const wantedVal = norm(String(value || ''));
    if (!wantedLabels.length || !value) return false;

    const root = rootSelector ? (document.querySelector(rootSelector) || document) : document;
    const isVisible = el => {
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
    };
    const tagSel = kind === 'select' ? 'select' : (kind === 'textarea' ? 'textarea' : 'input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"])');

    const labelEls = Array.from(root.querySelectorAll('label, span, div, p, strong')).filter(el => {
        if (!isVisible(el) || el.children.length > 1) return false;
        const t = norm(el.innerText);
        if (!t || t.length > 40) return false;
        return wantedLabels.some(w => t === w || t.startsWith(w + ':') || t === w + ' *');
    });

    for (const lbl of labelEls) {
        let ctrl = null;
        if (lbl.htmlFor) {
            const byId = document.getElementById(lbl.htmlFor);
            if (byId && byId.matches(tagSel) && isVisible(byId)) ctrl = byId;
        }
        let scope = lbl.parentElement;
        for (let depth = 0; !ctrl && scope && depth < 3 && root.contains(scope); depth++) {
            const found = Array.from(scope.querySelectorAll(tagSel)).find(el => isVisible(el) && !el.disabled && !el.readOnly);
            if (found) ctrl = found;
            scope = scope.parentElement;
        }
        if (!ctrl) continue;

        if (kind === 'select') {
            const opts = Array.from(ctrl.options || []);
            const match = opts.find(o => norm(o.text) === wantedVal || norm(o.value) === wantedVal)
                || opts.find(o => norm(o.text).includes(wantedVal) || wantedVal.includes(norm(o.text)));
            if (!match) continue;
            ctrl.value = match.value;
            ctrl.dispatchEvent(new Event('input', {bubbles: true}));
            ctrl.dispatchEvent(new Event('change', {bubbles: true}));
            return true;
        } else {
            ctrl.focus();
            ctrl.value = String(value);
            ctrl.dispatchEvent(new Event('input', {bubbles: true}));
            ctrl.dispatchEvent(new Event('change', {bubbles: true}));
            return true;
        }
    }
    return false;
}
"""


def map_nhatrovn_status(raw_status: str) -> str:
    """Map real `quanly.nhatrovn.vn` viewing outcomes to internal Lead statuses."""
    text = (raw_status or "").lower().strip()
    if any(k in text for k in ("bỏ cọc", "hủy cọc", "huỷ cọc", "hủy", "không ở", "cancel")):
        return "cancelled"
    if any(
        k in text
        for k in ("khách cọc giữ chỗ", "cọc giữ chỗ", "thành công", "đã cọc", "hoàn tất", "chốt")
    ):
        return "success"
    if any(
        k in text
        for k in (
            "chăm sóc thêm",
            "khách suy nghĩ thêm",
            "suy nghĩ thêm",
            "khách không thuê",
            "không thuê",
            "khách không đến xem",
            "không đến xem",
            "khách hẹn giờ khác",
            "hẹn giờ khác",
            "đã dẫn",
            "chưa chốt",
            "chưa ưng",
            "xem xong",
        )
    ):
        return "viewed_not_closed"
    if any(k in text for k in ("đã nhận", "chờ dẫn", "đã xếp lịch", "đang dẫn")):
        return "viewing_scheduled"
    return "submitted"


def parse_price_vnd(raw_price: str) -> int:
    digits = re.sub(r"\D", "", raw_price or "")
    if not digits:
        return 0
    val = int(digits)
    if val < 1000:
        return val * 1_000_000
    return val


def parse_viewing_card_text(card_text: str) -> dict[str, Any]:
    """Parse a card from `quanly.nhatrovn.vn` -> `DANH SÁCH KHÁCH XEM PHÒNG`.

    Extracts customer phone, consult price, assigned guide phone & name
    (`Người nhận tin`), viewing outcome (`Kết quả`), and feedback (`Ghi chú kết quả`).
    """
    result: dict[str, Any] = {
        "customer_phone": "",
        "price_vnd": 0,
        "guide_phone": "",
        "guide_name": "",
        "raw_status": "",
        "result_feedback": "",
    }
    lines = [line.strip() for line in (card_text or "").splitlines() if line.strip()]
    for line in lines:
        low = line.lower()
        if low.startswith("sđt:") or low.startswith("sdt:"):
            phones = extract_phone_numbers(line)
            if phones:
                result["customer_phone"] = phones[0]
        elif low.startswith("giá tư vấn:") or low.startswith("gia tu van:"):
            result["price_vnd"] = parse_price_vnd(line.split(":", 1)[1])
        elif low.startswith("người nhận tin:") or low.startswith("nguoi nhan tin:"):
            val = line.split(":", 1)[1].strip()
            phones = extract_phone_numbers(val)
            if phones:
                result["guide_phone"] = phones[0]
                name_part = re.sub(r"(?:\+?84|0)(?:[.\-\s]?\d){8,9}", "", val).strip(" -–:|")
                result["guide_name"] = name_part
            elif val and "chưa" not in val.lower():
                result["guide_name"] = val
        elif low.startswith("kết quả:") or low.startswith("ket qua:"):
            result["raw_status"] = line.split(":", 1)[1].strip()
        elif low.startswith("ghi chú kết quả:") or low.startswith("ghi chu ket qua:"):
            result["result_feedback"] = line.split(":", 1)[1].strip()

    # Fallback: if no `Kết quả:` line found, check for `Đã nhận` badge
    if not result["raw_status"] and result["guide_phone"]:
        result["raw_status"] = "Đã nhận"
    return result


def format_guide_message_for_customer(lead: Lead) -> str:
    """Format proactive message sending assigned guide's contact to the renter."""
    guide_label = f"{lead.guide_name} ({lead.guide_phone})" if lead.guide_name else lead.guide_phone
    schedule = f"{lead.viewing_date} {lead.viewing_time}".strip()
    schedule_part = f" lúc {schedule}" if schedule else ""
    return (
        f"Dạ em gửi mình SĐT bạn dẫn bên em là {guide_label} sẽ hỗ trợ dẫn mình đi xem phòng{schedule_part} miễn phí ạ. "
        "Trước khi qua bạn sẽ liên hệ lại với mình nhé!"
    )


def format_nhatrovn_datetime(viewing_date: str, viewing_time: str) -> str:
    """Combine Lead viewing_date & viewing_time into DD/MM/YYYY HH:mm for quanly.nhatrovn.vn."""
    date_part = (viewing_date or "").strip()
    time_part = (viewing_time or "").strip()
    # Convert YYYY-MM-DD (from HTML date input) to DD/MM/YYYY
    m_iso = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", date_part)
    if m_iso:
        date_part = f"{m_iso.group(3)}/{m_iso.group(2)}/{m_iso.group(1)}"
    return f"{date_part} {time_part}".strip()


async def _try_select_option(locator, value: str) -> bool:
    if not value:
        return False
    try:
        if await locator.count() == 0:
            return False
        await locator.first.select_option(label=value)
        return True
    except Exception:
        try:
            await locator.first.select_option(value=value)
            return True
        except Exception:
            return False


class NhatrovnWorker:
    def __init__(self, manager: BrowserManager) -> None:
        self.manager = manager

    async def _ensure_logged_in(
        self, session: AsyncSession, page: Any, selectors: dict[str, Any], target_url: str,
    ) -> bool:
        """Try one login on the CTV portal. Driver errors must never expose credentials."""
        failure = (
            "Tự động đăng nhập Nhatrovn thất bại. Kiểm tra lại "
            "NHATROVN_USERNAME/NHATROVN_PASSWORD trong .env."
        )

        async def login_wall() -> bool:
            url = page.url if isinstance(page.url, str) else ""
            return bool(re.search(r"/(?:login|checkpoint|captcha)(?:[/?#]|$)", url, re.IGNORECASE)) or (
                await self.manager.detect_login_wall(page, selectors.get("login_wall_indicators", []))
            )

        async def captcha() -> bool:
            url = page.url if isinstance(page.url, str) else ""
            if re.search(r"/(?:checkpoint|captcha)(?:[/?#]|$)", url, re.IGNORECASE):
                return True
            for selector in selectors.get("captcha_indicators", []):
                for locator in await page.locator(selector).all():
                    if await locator.is_visible():
                        return True
            return False

        def portal_url(url: str) -> bool:
            parsed = urlsplit(url)
            return parsed.scheme == "https" and parsed.netloc == "quanly.nhatrovn.vn"

        try:
            if not await login_wall():
                return True
            cfg = await session.get(BotSettings, 1, populate_existing=True)
            if cfg and cfg.emergency_paused:
                return False
            if await captcha():
                await update_platform_status(
                    session, "nhatrovn", "needs_attention", "Nhatrovn yêu cầu CAPTCHA. Vui lòng đăng nhập thủ công.",
                )
                return False
            if not settings.nhatrovn_username.strip() or not settings.nhatrovn_password:
                await update_platform_status(
                    session, "nhatrovn", "needs_attention",
                    "Cổng CTV yêu cầu đăng nhập. Chưa cấu hình NHATROVN_USERNAME/NHATROVN_PASSWORD trong .env.",
                )
                return False
            # Never send credentials to another origin after an unexpected redirect.
            if not portal_url(page.url) or not portal_url(target_url):
                await update_platform_status(
                    session, "nhatrovn", "needs_attention", "Đã dừng đăng nhập do địa chỉ cổng CTV không hợp lệ.",
                )
                return False

            password = page.locator(f":is({selectors['login_password_input']}):visible").first
            form = password.locator("xpath=ancestor::form[1]")
            scope = form if await form.count() else page
            if scope is form:
                action = await form.get_attribute("action")
                if action and not portal_url(urljoin(page.url, action)):
                    await update_platform_status(
                        session, "nhatrovn", "needs_attention", "Đã dừng đăng nhập do form chuyển tới địa chỉ không hợp lệ.",
                    )
                    return False
            username = scope.locator(f":is({selectors['login_username_input']}):visible").first
            await username.fill(settings.nhatrovn_username.strip(), timeout=4000)
            await password.fill(settings.nhatrovn_password, timeout=4000)
            remember_selector = selectors.get("login_remember_checkbox")
            if remember_selector:
                remember = scope.locator(f":is({remember_selector}):visible").first
                if await remember.count() and not await remember.is_checked():
                    await remember.check(timeout=2000)
            # A challenge may appear while the form is being filled.
            if await captcha():
                await update_platform_status(
                    session, "nhatrovn", "needs_attention", "Nhatrovn yêu cầu CAPTCHA. Vui lòng đăng nhập thủ công.",
                )
                return False
            await scope.locator(f":is({selectors['login_submit_button']}):visible").first.click(timeout=5000)
            await page.wait_for_load_state("domcontentloaded", timeout=15000)
            await password.wait_for(state="hidden", timeout=5000)
            if await captcha() or await login_wall():
                await update_platform_status(session, "nhatrovn", "needs_attention", failure)
                return False
            if page.url.rstrip("/") != target_url.rstrip("/"):
                await page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
            if not portal_url(page.url) or await captcha() or await login_wall():
                await update_platform_status(session, "nhatrovn", "needs_attention", failure)
                return False
        except (PlaywrightError, OSError, RuntimeError, ValueError, TypeError, KeyError):
            # Playwright error messages can include fill() values. Do not store/log the exception.
            logger.warning("Không thể tự động đăng nhập Nhatrovn. Đã dừng lượt thử.")
            await update_platform_status(session, "nhatrovn", "needs_attention", failure)
            return False
        await update_platform_status(session, "nhatrovn", "ready", "Đã tự động đăng nhập lại Nhatrovn.")
        return True

    async def keep_alive(self, session: AsyncSession) -> bool:
        cfg = await session.get(BotSettings, 1, populate_existing=True)
        if cfg is None or cfg.emergency_paused:
            return False
        async with self.manager.nhatrovn_lock:
            cfg = await session.get(BotSettings, 1, populate_existing=True)
            if cfg is None or cfg.emergency_paused:
                return False
            selectors = settings.load_selectors().get("nhatrovn", {})
            url = selectors.get("lead_submit_url", settings.nhatrovn_base_url)
            try:
                page = await self.manager.get_page("nhatrovn", url)
                # BrowserManager reuses pages at the same URL. Explicit navigation refreshes the session.
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                if not await self._ensure_logged_in(session, page, selectors, url):
                    return False
                status = await session.get(PlatformStatus, "nhatrovn")
                if status is None or status.status != "ready":
                    await update_platform_status(session, "nhatrovn", "ready", "Đã duy trì phiên đăng nhập Nhatrovn.")
                return True
            except (PlaywrightError, OSError, RuntimeError, ValueError):
                logger.warning("Không thể duy trì phiên Nhatrovn. Sẽ kiểm tra lại ở chu kỳ tiếp theo.")
                await update_platform_status(
                    session, "nhatrovn", "needs_attention", "Không thể kết nối cổng CTV để duy trì phiên đăng nhập.",
                )
                return False

    async def lookup_room_details(
        self, query: str, *, session: AsyncSession | None = None,
    ) -> dict[str, Any] | None:
        """Read a sales card without opening a lead form or accepting a registration."""
        try:
            async with self.manager.nhatrovn_lock:
                if session is not None:
                    return await self._lookup_room_details(query, session)
                async with AsyncSessionLocal() as lookup_session:
                    return await self._lookup_room_details(query, lookup_session)
        except (PlaywrightError, OSError, RuntimeError, ValueError) as exc:
            logger.warning("Room lookup unavailable (%s)", type(exc).__name__)
            return None

    async def _lookup_room_details(self, query: str, session: AsyncSession) -> dict[str, Any] | None:
        terms = extract_nhatrovn_search_terms(Lead(room_summary=query))
        code_only = re.fullmatch(r'[A-Z]{1,3}\d{1,4}[A-Z]?', query.strip(), re.IGNORECASE)
        if code_only:
            terms.update(room_code=query.strip().upper(), street_query='')
        search = terms['street_query'] or terms['room_code']
        if not search:
            return None
        selectors = settings.load_selectors()['nhatrovn']
        url = selectors.get('lead_submit_url', settings.nhatrovn_base_url)
        page = await self.manager.get_page('nhatrovn', url)

        async def blocked() -> bool:
            return bool(re.search(r'/(?:login|checkpoint|captcha)(?:[/?#]|$)', page.url, re.IGNORECASE)) or (
                await self.manager.detect_login_wall(page, selectors.get('login_wall_indicators', []))
            )

        if not await blocked():
            await page.goto(url, wait_until='domcontentloaded', timeout=15000)
        if not await self._ensure_logged_in(session, page, selectors, url):
            return None
        for key, labels in (
            ('province', ['Tỉnh/Thành phố', 'Tỉnh / Thành phố']),
            ('district', ['Quận/Huyện', 'Quận / Huyện']),
            ('ward', ['Phường/Xã', 'Phường / Xã']),
        ):
            if terms[key]:
                await page.evaluate(_SET_FIELD_BY_LABEL_JS, {
                    'rootSelector':'', 'labels':labels, 'value':terms[key], 'kind':'select',
                })
        search_input = page.locator(selectors['room_address_filter']).first
        await search_input.fill(search, timeout=4000)
        await page.locator(selectors['room_search_button']).first.click(timeout=4000)
        await page.wait_for_timeout(600)
        if await blocked():
            return None
        cards = await page.evaluate(_FIND_ROOM_CARDS_JS, selectors['room_card'])
        matched = []
        required = re.findall(r'[a-z0-9/]+', strip_vn_accents(search))
        required = [word for word in required if word not in {'duong','phuong','quan','thanh','pho','tinh'}]
        for candidate in cards:
            details = parse_room_details(candidate['text'])
            title = strip_vn_accents(details.get('address', details['title']))
            if terms['room_code'] and details.get('room_code','').casefold() != terms['room_code'].casefold():
                continue
            if not code_only and (not required or not all(re.search(rf'(?<![\w/]){re.escape(word)}(?![\w/])', title) for word in required)):
                continue
            matched.append((candidate, details))
        if not matched:
            return None
        chosen, details = next((item for item in matched if strip_vn_accents(item[1].get('status','')) == 'trong'), matched[0])
        node = page.locator(f'[data-bot-room-card="{chosen["index"]}"]')
        toggle = node.locator(selectors['furniture_toggle']).first
        # Expand only when the card has hidden details or explicitly advertises a collapsed state.
        hidden = await node.evaluate("el => Array.from(el.querySelectorAll('section,div,table,ul,[hidden]')).some(n=>n.hidden || getComputedStyle(n).display==='none')")
        if await toggle.count() and (hidden or await toggle.get_attribute('aria-expanded') == 'false'):
            await toggle.click(timeout=3000)
        if await blocked():
            return None
        details = parse_room_details(await node.evaluate(READ_CARD_DETAILS))
        details['source_url'] = url
        return details

    async def submit_approved_leads(self, session: AsyncSession, dry_run: bool = False) -> int:
        cfg = await session.get(BotSettings, 1)
        if cfg is None or cfg.emergency_paused:
            return 0

        leads = (
            await session.execute(
                select(Lead).where(Lead.nhatrovn_status == "approved").order_by(Lead.created_at.asc())
            )
        ).scalars().all()
        if not leads:
            return 0

        submitted = 0
        for lead in leads:
            if not (lead.customer_phone or "").strip():
                continue
            if not ((lead.viewing_time or "").strip() or (lead.viewing_date or "").strip()):
                continue
            ok, _ = await self._submit_single_lead(session, lead, dry_run=dry_run)
            if ok:
                submitted += 1
        return submitted

    async def submit_lead_by_id(
        self, session: AsyncSession, lead_id: int, dry_run: bool = False
    ) -> tuple[bool, dict[str, Any]]:
        lead = await session.get(Lead, lead_id)
        if lead is None:
            return False, {"ok": False, "dry_run": dry_run, "clicked_submit": False, "message": "Không tìm thấy đơn khách."}
        return await self._submit_single_lead(session, lead, dry_run=dry_run)

    async def _submit_single_lead(
        self, session: AsyncSession, lead: Lead, dry_run: bool = False
    ) -> tuple[bool, dict[str, Any]]:
        async with self.manager.nhatrovn_lock:
            return await self._submit_single_lead_locked(session, lead, dry_run=dry_run)

    async def _submit_single_lead_locked(
        self, session: AsyncSession, lead: Lead, dry_run: bool = False
    ) -> tuple[bool, dict[str, Any]]:
        selectors = settings.load_selectors().get("nhatrovn", {})
        submit_url = selectors.get("lead_submit_url", settings.nhatrovn_base_url)
        terms = extract_nhatrovn_search_terms(lead)
        search_query = terms["street_query"] or terms["house_number"] or terms["district"]
        report: dict[str, Any] = {
            "dry_run": dry_run,
            "lead_id": lead.id,
            "search_query": search_query,
            "matched_room_title": "",
            "matched_room_score": 0,
            "modal_opened": False,
            "clicked_submit": False,
            "filled_fields": [],
            "submit_button_ready": False,
            "message": "",
        }
        page = await self.manager.get_page("nhatrovn", submit_url)
        async def _safe_eval(script: str, arg: Any = None) -> Any:
            eval_fn = getattr(page, "evaluate", None)
            if eval_fn is None:
                return None
            try:
                res = eval_fn(script, arg) if arg is not None else eval_fn(script)
                if hasattr(res, "__await__"):
                    return await res
                return None
            except Exception:
                return None

        try:
            await page.goto(submit_url, wait_until="domcontentloaded", timeout=20000)
            if not await self._ensure_logged_in(session, page, selectors, submit_url):
                report["message"] = "Chưa đăng nhập được cổng CTV. Vui lòng kiểm tra trạng thái Nhatrovn."
                return False, report
            status = await session.get(PlatformStatus, "nhatrovn")
            if status is None or status.status != "ready":
                await update_platform_status(session, "nhatrovn", "ready", "Đã kết nối quanly.nhatrovn.vn")

            # 1. Filter & search for the exact room on BÁN PHÒNG
            if terms["province"]:
                await _safe_eval(
                    _SET_FIELD_BY_LABEL_JS,
                    {"rootSelector": "", "labels": ["Tỉnh/Thành phố", "Tỉnh / Thành phố"], "value": terms["province"], "kind": "select"},
                )
            if terms["district"]:
                await _safe_eval(
                    _SET_FIELD_BY_LABEL_JS,
                    {"rootSelector": "", "labels": ["Quận/Huyện", "Quận / Huyện"], "value": terms["district"], "kind": "select"},
                )
            if terms["ward"]:
                await _safe_eval(
                    _SET_FIELD_BY_LABEL_JS,
                    {"rootSelector": "", "labels": ["Phường/Xã", "Phường / Xã"], "value": terms["ward"], "kind": "select"},
                )
            if search_query:
                filled_search = False
                filter_sel = selectors.get("room_address_filter", "")
                if filter_sel:
                    filter_loc = page.locator(filter_sel).first
                    try:
                        if await filter_loc.count() > 0 and await filter_loc.is_visible(timeout=1500):
                            await filter_loc.fill(search_query)
                            filled_search = True
                    except Exception:
                        filled_search = False
                if not filled_search:
                    await _safe_eval(
                        _SET_FIELD_BY_LABEL_JS,
                        {"rootSelector": "", "labels": ["Tìm kiếm", "Địa chỉ", "Đường", "Từ khóa"], "value": search_query, "kind": "input"},
                    )
                search_btn_sel = selectors.get("room_search_button", "button:has-text('Tìm kiếm')")
                search_btn = page.locator(search_btn_sel).first
                try:
                    if await search_btn.count() > 0 and await search_btn.is_visible(timeout=1500):
                        await search_btn.click(timeout=5000)
                        await page.wait_for_timeout(600)
                except Exception:
                    pass

            # 2. Match the EXACT room card and click its +👤 icon (fail-closed if no match)
            trigger_sel = selectors.get("add_customer_trigger", "")
            cards_data = await _safe_eval(_FIND_ROOM_CARDS_JS, selectors.get("room_card", ""))
            if isinstance(cards_data, list) and len(cards_data) > 0:
                best_idx = -1
                best_score = -1
                best_title = ""
                for card in cards_data:
                    sc, title = score_nhatrovn_room_card(card.get("text", ""), terms)
                    if sc > best_score:
                        best_score = sc
                        best_idx = int(card.get("index", -1))
                        best_title = title

                has_search_criteria = bool(terms["house_number"] or terms["street_query"] or terms["district"])
                house_num = (terms.get("house_number") or "").lower()
                best_card_norm = (
                    strip_vn_accents(cards_data[best_idx].get("text", ""))
                    if 0 <= best_idx < len(cards_data)
                    else ""
                )
                street_norm = strip_vn_accents(terms.get("street_query") or "")
                house_mismatch = bool(
                    house_num and house_num not in best_card_norm and (not street_norm or street_norm not in best_card_norm)
                )

                if best_idx < 0 or (has_search_criteria and (best_score < 20 or house_mismatch)):
                    msg = (
                        f"Không tìm thấy đúng căn trọ khớp '{search_query or lead.preferred_area}' "
                        "trên quanly.nhatrovn.vn. Đã dừng để tránh gán nhầm căn."
                    )
                    report["message"] = msg
                    if not dry_run:
                        lead.notes = f"{lead.notes} [{msg}]".strip()
                        await session.commit()
                    return False, report

                report["matched_room_title"] = best_title
                report["matched_room_score"] = best_score
                clicked_icon = await _safe_eval(
                    _CLICK_CARD_ADD_ICON_JS, {"cardIndex": best_idx, "triggerSelector": trigger_sel}
                )
                if not clicked_icon:
                    msg = f"Đã tìm thấy căn '{best_title}' nhưng không bấm được icon + người."
                    report["message"] = msg
                    return False, report
                await page.wait_for_timeout(700)
                report["modal_opened"] = True
            elif trigger_sel:
                # Fallback for direct/simple form pages without room cards
                trigger = page.locator(trigger_sel).first
                try:
                    if await trigger.is_visible(timeout=2000):
                        await trigger.click(timeout=5000)
                        await page.wait_for_timeout(800)
                        report["modal_opened"] = True
                except Exception:
                    pass

            # 3. Scope field filling to the opened THÊM KHÁCH XEM PHÒNG modal when present
            modal_sel = selectors.get("modal_container", ".modal.show, .modal-dialog, div[role='dialog']")
            modal_root_sel = ""
            scope = page
            has_real_modal = await _safe_eval(
                "(sel) => { const el = document.querySelector(sel); if (!el) return false; "
                "const r = el.getBoundingClientRect(); const st = getComputedStyle(el); "
                "return r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden'; }",
                modal_sel,
            )
            if has_real_modal:
                scope = page.locator(modal_sel).first
                modal_root_sel = modal_sel
                report["modal_opened"] = True

            async def _fill_if_present(
                sel_key: str, default_sel: str, value: str, field_name: str, labels: list[str], kind: str = "input"
            ) -> None:
                if not value:
                    return
                if await _safe_eval(
                    _SET_FIELD_BY_LABEL_JS,
                    {"rootSelector": modal_root_sel, "labels": labels, "value": value, "kind": kind},
                ):
                    report["filled_fields"].append(field_name)
                    return
                loc = scope.locator(selectors.get(sel_key, default_sel)).first
                if await loc.count() > 0:
                    try:
                        if not await loc.is_visible(timeout=500):
                            return
                    except Exception:
                        pass
                    if kind == "select":
                        if await _try_select_option(scope.locator(selectors.get(sel_key, default_sel)), value):
                            report["filled_fields"].append(field_name)
                    else:
                        await loc.fill(value)
                        report["filled_fields"].append(field_name)

            await _fill_if_present(
                "form_customer_name", "input[name='customer_name']", lead.customer_name,
                "customer_name", ["Tên khách hàng", "Họ tên khách"],
            )
            await _fill_if_present(
                "form_customer_phone", "input[name='phone']", lead.customer_phone,
                "customer_phone", ["Số điện thoại", "SĐT"],
            )

            schedule_str = format_nhatrovn_datetime(lead.viewing_date, lead.viewing_time)
            await _fill_if_present(
                "form_viewing_time", "input[name='viewing_time']", schedule_str,
                "viewing_time", ["Ngày giờ xem", "Thời gian xem"],
            )

            if lead.budget_vnd > 0:
                await _fill_if_present(
                    "form_consult_price", "input[name='price']", str(lead.budget_vnd),
                    "consult_price", ["Giá tư vấn"],
                )

            await _fill_if_present(
                "form_lead_source", "select[name='source']", lead.lead_source or "Facebook",
                "lead_source", ["Nguồn khách hàng", "Nguồn"], kind="select",
            )
            await _fill_if_present(
                "form_occupants", "input[name='occupants']", str(lead.occupants_count or 2),
                "occupants_count", ["Số người"],
            )
            await _fill_if_present(
                "form_vehicles", "input[name='vehicles']", str(lead.vehicles_count or 2),
                "vehicles_count", ["Số xe"],
            )
            await _fill_if_present(
                "form_move_in", "select[name='move_in']", lead.move_in_timeline or "Xem xong mới chọn",
                "move_in_timeline", ["Thời gian ở"], kind="select",
            )
            await _fill_if_present(
                "form_pet", "select[name='pet']", lead.pet_status or "Chưa biết",
                "pet_status", ["Nuôi thú cưng", "Thú cưng"], kind="select",
            )

            note_text = f"Khu vực: {lead.preferred_area}. {lead.room_summary} {lead.notes}".strip()
            await _fill_if_present(
                "form_room_note", "textarea", note_text,
                "notes", ["Ghi chú"], kind="textarea",
            )

            submit_sel = selectors.get("form_submit_button", "button:has-text('Chấp nhận'), button[type='submit']")
            submit_btn = scope.locator(submit_sel).first
            if await submit_btn.count() == 0:
                submit_btn = page.locator(submit_sel).first
            submit_ready = await submit_btn.count() > 0 and await submit_btn.is_visible(timeout=2000)
            report["submit_button_ready"] = bool(submit_ready)

            if dry_run:
                room_note = f"Khớp căn '{report['matched_room_title']}' · " if report["matched_room_title"] else ""
                report["message"] = f"{room_note}Dry-Run hoàn tất ({len(report['filled_fields'])} trường, chưa bấm Chấp nhận)."
                return True, report

            await submit_btn.click(timeout=10000)
            await page.wait_for_timeout(1500)
            report["clicked_submit"] = True
            lead.nhatrovn_status = "submitted"
            await session.commit()
            room_note = f" cho căn '{report['matched_room_title']}'" if report["matched_room_title"] else ""
            report["message"] = f"Đã đẩy đơn lên quanly.nhatrovn.vn{room_note}."
            return True, report
        except Exception as exc:
            report["message"] = str(exc)
            if not dry_run:
                lead.notes = f"{lead.notes} [Lỗi đẩy Nhatrovn: {exc}]".strip()
                await session.commit()
            return False, report

    async def sync_lead_statuses(self, session: AsyncSession) -> int:
        async with self.manager.nhatrovn_lock:
            return await self._sync_lead_statuses_locked(session)

    async def _sync_lead_statuses_locked(self, session: AsyncSession) -> int:
        cfg = await session.get(BotSettings, 1)
        if cfg is None or cfg.emergency_paused:
            return 0

        selectors = settings.load_selectors().get("nhatrovn", {})
        list_url = selectors.get("lead_list_url", "https://quanly.nhatrovn.vn/main/customer-viewing/init")
        page = await self.manager.get_page("nhatrovn", list_url)

        if not await self._ensure_logged_in(session, page, selectors, list_url):
            return 0

        updated = 0
        parsed_entries: list[dict[str, Any]] = []

        # 1. Primary: Card grid layout on DANH SÁCH KHÁCH XEM PHÒNG
        cards = page.locator(selectors.get("viewing_card", ".customer-card, .viewing-card, .card"))
        card_count = await cards.count()
        for idx in range(card_count):
            try:
                text = await cards.nth(idx).inner_text()
            except Exception:
                continue
            info = parse_viewing_card_text(text)
            if info["customer_phone"]:
                parsed_entries.append(info)

        # 2. Fallback: Legacy table rows if no cards matched
        if not parsed_entries:
            rows = page.locator(selectors.get("lead_table_row", "table tbody tr"))
            row_count = await rows.count()
            for idx in range(row_count):
                row = rows.nth(idx)
                try:
                    phone_text = await row.locator(selectors.get("lead_row_phone_col", "td:nth-child(2)")).inner_text()
                    status_text = await row.locator(selectors.get("lead_row_status_col", "td:nth-child(4)")).inner_text()
                    price_text = await row.locator(selectors.get("lead_row_price_col", "td:nth-child(5)")).inner_text()
                except Exception:
                    continue
                parsed_entries.append(
                    {
                        "customer_phone": normalize_phone(phone_text),
                        "raw_status": status_text,
                        "price_vnd": parse_price_vnd(price_text),
                        "guide_phone": "",
                        "guide_name": "",
                        "result_feedback": "",
                    }
                )

        for entry in parsed_entries:
            clean_phone = normalize_phone(entry["customer_phone"])
            if not clean_phone:
                continue
            lead = (
                await session.execute(select(Lead).where(Lead.customer_phone == clean_phone))
            ).scalar_one_or_none()
            if lead is None:
                continue

            changed = False
            if entry["guide_phone"] and lead.guide_phone != entry["guide_phone"]:
                lead.guide_phone = entry["guide_phone"]
                changed = True
            if entry["guide_name"] and lead.guide_name != entry["guide_name"]:
                lead.guide_name = entry["guide_name"]
                changed = True
            if entry["result_feedback"] and lead.result_feedback != entry["result_feedback"]:
                lead.result_feedback = entry["result_feedback"]
                changed = True

            new_status = map_nhatrovn_status(entry["raw_status"])
            if lead.nhatrovn_status != new_status:
                lead.nhatrovn_status = new_status
                changed = True

                if new_status == "viewed_not_closed" and lead.followup_scheduled_at is None:
                    lead.followup_scheduled_at = datetime.now() + timedelta(hours=2)

                if new_status == "success":
                    price_vnd = entry["price_vnd"] or lead.budget_vnd or 3_500_000
                    await record_commission_for_lead(session, lead, price_vnd)

            if changed:
                updated += 1

        await session.commit()
        return updated


async def record_commission_for_lead(
    session: AsyncSession,
    lead: Lead,
    room_price_vnd: int,
    contract_months: int = 6,
    confirmed_at: datetime | None = None,
) -> Commission | None:
    existing = (
        await session.execute(select(Commission).where(Commission.lead_id == lead.id))
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    calc = calculate_anhome_commission(
        room_price_vnd=room_price_vnd,
        contract_months=contract_months,
        is_cancelled=(lead.nhatrovn_status == "cancelled"),
        confirmed_at=confirmed_at,
    )
    if not calc.eligible or calc.payout_wednesday_date is None:
        return None

    comm = Commission(
        lead_id=lead.id,
        room_price_vnd=calc.room_price_vnd,
        contract_months=calc.contract_months,
        gross_commission_vnd=calc.gross_commission_vnd,
        pit_tax_vnd=calc.pit_tax_vnd,
        net_commission_vnd=calc.net_commission_vnd,
        confirmed_at=confirmed_at or datetime.now(),
        payout_wednesday_date=calc.payout_wednesday_date,
    )
    session.add(comm)
    return comm
