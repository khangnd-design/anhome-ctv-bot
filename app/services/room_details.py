"""Parse labelled sales-card facts while keeping unknown values absent."""

import re
import unicodedata
from typing import Any

from app.services.room_matcher import strip_vn_accents

FIELDS = {
    'Giá cho thuê': 'price', 'Giá bán': 'price', 'Cọc thuê': 'rental_deposit',
    'Cọc giữ chỗ': 'holding_deposit', 'Hẹn bổ sung cọc': 'deposit_due', 'Hẹn dọn vào': 'move_in_date',
    'Trạng thái': 'status', 'Địa chỉ': 'address', 'Điện': 'costs.electricity', 'Nước': 'costs.water',
    'Wifi': 'costs.wifi', 'M.giặt': 'costs.washing', 'Xe': 'costs.parking', 'Thẻ': 'costs.access_card',
    'Quản lý': 'costs.management', 'Phí DV': 'costs.service', 'Phòng': 'specs.room_type',
    'Vị trí': 'specs.floor', 'Diện tích': 'specs.area', 'Toilet': 'specs.toilet', 'Để xe': 'specs.parking',
    'Sân phơi': 'specs.drying', 'Khóa cổng': 'specs.gate', 'Giờ giấc': 'specs.hours',
    'SL xe': 'specs.vehicle_limit', 'SL người': 'specs.people_limit',
    'Gác': 'furnishings.loft', 'Cửa sổ': 'furnishings.window', 'Ban công': 'furnishings.balcony',
    'Tủ lạnh': 'furnishings.fridge', 'Tivi': 'furnishings.tv', 'Máy giặt': 'furnishings.washing_machine',
    'Kệ bếp': 'furnishings.kitchen', 'Bồn rửa chén': 'furnishings.sink', 'Nước nóng': 'furnishings.hot_water',
    'Giường': 'furnishings.bed', 'Nệm': 'furnishings.mattress', 'Tủ quần áo': 'furnishings.wardrobe',
    'Chung chủ': 'furnishings.live_in_landlord', 'Thang máy': 'furnishings.elevator',
    'Bảo vệ': 'furnishings.security', 'Máy lạnh': 'furnishings.air_conditioner', 'Giếng trời': 'furnishings.skylight',
    'Nuôi thú cưng': 'pets', 'Nhận xe điện': 'electric_vehicles', 'Tiện ích xung quanh': 'nearby',
}
_NORMAL_FIELDS = {strip_vn_accents(label): key for label, key in FIELDS.items()}
LABEL = re.compile(
    r'(?<!\w)(' + '|'.join(re.escape(label) for label in sorted(_NORMAL_FIELDS, key=len, reverse=True))
    + r')[ \t]*(?::|(?=[\n\t✓✔✗✘]))\s*', re.IGNORECASE,
)


def parse_room_details(text: str) -> dict[str, Any]:
    text = unicodedata.normalize('NFC', text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    title = re.sub(r'\[?\s*Ẩn\s*/\s*hiện.*', '', lines[0] if lines else '', flags=re.IGNORECASE).strip()
    head = re.match(r'^([\w.]+)\s*[-–]\s*(.+)', title)
    result: dict[str, Any] = {'title': title, 'costs': {}, 'specs': {}, 'furnishings': {}}
    if head:
        result.update(room_code=head[1], address=head[2])
    # Accent folding preserves character positions for Vietnamese precomposed text.
    normal = strip_vn_accents(text)
    matches = list(LABEL.finditer(normal))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        value = text[match.end():end].strip(' \t\n|')
        value = re.split(r'\[?Ẩn/hiện|\+ người', value, flags=re.IGNORECASE)[0].strip(' \t\n|')
        if not value:
            continue
        key = _NORMAL_FIELDS[match[1].lower()]
        if key == 'price':
            digits = re.sub(r'\D', '', value)
            if digits:
                result['price_vnd'] = int(digits)
        elif '.' in key:
            group, field = key.split('.')
            if group == 'furnishings':
                lowered = value.casefold()
                if lowered in {'✓','✔','✔️','có'}:
                    value = True
                elif lowered in {'✗','✘','✕','×','không'}:
                    value = False
            result[group][field] = value
        else:
            result[key] = value
    return result


READ_CARD_DETAILS = r"""
card => {
    // Read rendered labels and icon states from this card only.
    const clone = card.cloneNode(true);
    clone.removeAttribute('id');
    clone.querySelectorAll('button,a,input,select,textarea').forEach(el=>el.remove());
    for (const icon of clone.querySelectorAll('i,svg,[data-icon]')) {
        const label = [icon.getAttribute('class'),icon.getAttribute('data-icon'),
            icon.getAttribute('aria-label'),icon.getAttribute('title')].filter(Boolean).join(' ');
        if (/(?:^|[\s_-])(check|tick|yes)(?:$|[\s_-])/i.test(label)) icon.replaceWith('✓');
        else if (/(?:^|[\s_-])(times|close|xmark|no)(?:$|[\s_-])/i.test(label)) icon.replaceWith('✗');
    }
    clone.style.cssText='position:fixed;left:-10000px;top:0;width:700px;pointer-events:none';
    document.body.append(clone);
    try {return clone.innerText;} finally {clone.remove();}
}
"""
