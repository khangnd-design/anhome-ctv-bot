"""Collect and cache room facts for a conversation without submitting a viewing request."""

import json
import logging
import re

import httpx

from app.db.models import PlatformStatus
from app.services.llm_provider import ManualInterventionRequired
from app.services.room_matcher import strip_vn_accents
from app.workers.nhatrovn_worker import NhatrovnWorker

logger = logging.getLogger(__name__)
CODE = re.compile(r'\b([A-Z]{1,3}\d{1,4}[A-Z]?)\b', re.IGNORECASE)


def room_reference(message: str, matched_rooms: list[dict]) -> str:
    code = CODE.search(message) or re.search(r'(?:phòng|phong)\s+(\d{1,4})\b', message, re.IGNORECASE)
    code_text = code[1].upper() if code else ''
    # House numbers, street names and explicit room codes provide a search target.
    address = re.search(r'\b\d{1,4}(?:/\d{1,4}[a-zA-Z]?)*\s+(?:(?:đường|duong)\s+)?[A-Za-zÀ-ỹ][^\n?!,]*', message)
    if address and re.match(r'\d+\s+(?:người|nguoi|xe|tháng|thang|ngày|ngay|phút|phut|giờ|gio|triệu|trieu)\b', address[0], re.IGNORECASE):
        address = None
    if not address:
        address = re.search(r'(?:đường|duong|địa chỉ|dia chi)\s*:?\s+([^\n?!,]+)', message, re.IGNORECASE)
    address_text = address[1] if address and address.lastindex else address[0] if address else ''
    if address_text:
        address_text = re.split(r'\s+(?:còn|con ko|giá|gia bn|điện|nước|cho (?:em|minh)|không|khong)\b', address_text, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    if not address_text:
        tokens = set(re.findall(r'[a-z0-9/]+', strip_vn_accents(message))) - {'phong','tro','gia','duong','quan','con','khong','o','co','khach','gui','anh'}
        for room in matched_rooms:
            location = room.get('exact_address') or ''
            local = set(re.findall(r'[a-z0-9/]+', strip_vn_accents(location)))
            if len(tokens & local) >= 2 or (code_text and re.search(rf'\b{re.escape(code_text)}\b', room.get('summary',''),re.IGNORECASE)):
                address_text = location
                break
    return f'{code_text} - {address_text}'.strip(' -')


async def get_passive_room_context(session, manager, conv, message, matched_rooms, image_paths, llm):
    cached = {}
    if conv and conv.room_context_json:
        try:
            cached = json.loads(conv.room_context_json)
            if not isinstance(cached, dict):
                cached = {}
        except (ValueError, TypeError):
            logger.warning('Ignoring invalid cached room context')
    reference = room_reference(message, matched_rooms)
    if cached and (not reference or strip_vn_accents(reference) == strip_vn_accents(cached.get('_reference',''))):
        return cached
    platform = await session.get(PlatformStatus, 'nhatrovn')
    if not platform or platform.status != 'ready':
        return None
    if not reference and image_paths and llm:
        try:
            reference = await llm.extract_room_reference(message, image_paths)
        except ManualInterventionRequired:
            raise
        except (httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
            logger.warning('Room image reference unavailable (%s)', type(exc).__name__)
            return None
    if not isinstance(reference, str) or not reference:
        return None
    details = await NhatrovnWorker(manager).lookup_room_details(reference, session=session)
    if details:
        details['_reference'] = reference
        if conv:
            conv.room_context_json = json.dumps(details, ensure_ascii=False)
            await session.flush()
    return details
