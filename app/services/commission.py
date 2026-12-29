from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta


PIT_TAX_RATE = 0.10
MIN_CONTRACT_MONTHS = 6
CUTOFF_WEEKDAY = 2  # Wednesday (Monday=0, Tuesday=1, Wednesday=2)
CUTOFF_TIME = time(9, 0, 0)


@dataclass(frozen=True)
class CommissionResult:
    eligible: bool
    reason: str
    room_price_vnd: int
    contract_months: int
    gross_commission_vnd: int
    pit_tax_vnd: int
    net_commission_vnd: int
    payout_wednesday_date: date | None


def calculate_payout_wednesday(confirmed_at: datetime) -> date:
    """Return the Wednesday payout date for a confirmed Anhome deal.

    Rule: Deals confirmed AFTER 09:00 Wednesday of the previous week and
    BEFORE 09:00 Wednesday of the current week are paid on this Wednesday.
    Deals confirmed at or after 09:00 Wednesday roll over to next Wednesday.
    """
    weekday = confirmed_at.weekday()
    days_until_wed = (CUTOFF_WEEKDAY - weekday) % 7

    if days_until_wed == 0 and confirmed_at.time() >= CUTOFF_TIME:
        days_until_wed = 7

    return (confirmed_at + timedelta(days=days_until_wed)).date()


def calculate_anhome_commission(
    room_price_vnd: int,
    contract_months: int = 6,
    is_cancelled: bool = False,
    confirmed_at: datetime | None = None,
) -> CommissionResult:
    """Calculate Anhome / Nhatrovn CTV referral commission and 10% PIT deduction.

    Tiers (from official Anhome table, contract >= 6 months):
      - <= 2,500,000 VND      ->   300,000 VND gross (270,000 net)
      - 2,500,001 - 4,000,000 ->   500,000 VND gross (450,000 net)
      - 4,000,001 - 5,000,000 ->   750,000 VND gross (675,000 net)
      - Every +1,000,000 step ->  +250,000 VND gross, 10% PIT tax
    """
    if room_price_vnd <= 0:
        raise ValueError("room_price_vnd must be greater than 0")

    if is_cancelled:
        return CommissionResult(
            eligible=False,
            reason="Khách không ở / bỏ cọc / hủy cọc — giao dịch không thành công",
            room_price_vnd=room_price_vnd,
            contract_months=contract_months,
            gross_commission_vnd=0,
            pit_tax_vnd=0,
            net_commission_vnd=0,
            payout_wednesday_date=None,
        )

    if contract_months < MIN_CONTRACT_MONTHS:
        return CommissionResult(
            eligible=False,
            reason=f"Hợp đồng dưới {MIN_CONTRACT_MONTHS} tháng không đủ điều kiện nhận hoa hồng",
            room_price_vnd=room_price_vnd,
            contract_months=contract_months,
            gross_commission_vnd=0,
            pit_tax_vnd=0,
            net_commission_vnd=0,
            payout_wednesday_date=None,
        )

    if room_price_vnd <= 2_500_000:
        gross = 300_000
    elif room_price_vnd <= 4_000_000:
        gross = 500_000
    else:
        steps = math.ceil((room_price_vnd - 4_000_000) / 1_000_000)
        gross = 500_000 + steps * 250_000

    pit_tax = round(gross * PIT_TAX_RATE)
    net = gross - pit_tax
    payout_date = calculate_payout_wednesday(confirmed_at or datetime.now())

    return CommissionResult(
        eligible=True,
        reason="Đủ điều kiện thanh toán hoa hồng Anhome",
        room_price_vnd=room_price_vnd,
        contract_months=contract_months,
        gross_commission_vnd=gross,
        pit_tax_vnd=pit_tax,
        net_commission_vnd=net,
        payout_wednesday_date=payout_date,
    )
