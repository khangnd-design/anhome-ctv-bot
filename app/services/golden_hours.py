from __future__ import annotations

import json
import re
from datetime import datetime, timedelta


DEFAULT_GOLDEN_HOURS = ("06:30", "11:45", "20:45", "00:00")
_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def parse_golden_hours(raw: str | list[str] | tuple[str, ...] | None) -> list[tuple[int, int]]:
    """Parse HH:MM golden posting times into sorted unique (hour, minute) pairs."""
    items: list[str] = []
    if isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw if str(x).strip()]
    elif isinstance(raw, str) and raw.strip():
        s = raw.strip()
        if s.startswith("["):
            try:
                loaded = json.loads(s)
                if isinstance(loaded, list):
                    items = [str(x).strip() for x in loaded if str(x).strip()]
            except json.JSONDecodeError:
                items = []
        if not items:
            items = [part.strip() for part in re.split(r"[,;\n\s]+", s) if part.strip()]

    parsed: set[tuple[int, int]] = set()
    for item in items:
        m = _HHMM_RE.match(item)
        if m:
            parsed.add((int(m.group(1)), int(m.group(2))))

    if not parsed:
        for item in DEFAULT_GOLDEN_HOURS:
            h, mn = item.split(":")
            parsed.add((int(h), int(mn)))

    return sorted(parsed)


def format_golden_hours(raw: str | list[str] | tuple[str, ...] | None) -> list[str]:
    return [f"{h:02d}:{m:02d}" for h, m in parse_golden_hours(raw)]


def next_golden_slot(
    now: datetime,
    golden_hours: str | list[str] | tuple[str, ...] | None = None,
    slot_index: int = 0,
) -> datetime:
    """Return the N-th upcoming golden posting datetime strictly after `now`."""
    slots = parse_golden_hours(golden_hours)
    candidates: list[datetime] = []
    base_day = now.replace(hour=0, minute=0, second=0, microsecond=0)

    # Generate enough days to satisfy any slot_index
    days_needed = max(2, (slot_index // max(1, len(slots))) + 3)
    for day_offset in range(days_needed):
        day = base_day + timedelta(days=day_offset)
        for hour, minute in slots:
            dt = day.replace(hour=hour, minute=minute)
            if dt > now:
                candidates.append(dt)

    candidates.sort()
    return candidates[min(slot_index, len(candidates) - 1)]
