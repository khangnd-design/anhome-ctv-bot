from datetime import date, datetime

import pytest

from app.services.commission import (
    calculate_anhome_commission,
    calculate_payout_wednesday,
)


@pytest.mark.parametrize(
    ("price", "expected_gross", "expected_tax", "expected_net"),
    [
        (2_000_000, 300_000, 30_000, 270_000),
        (2_500_000, 300_000, 30_000, 270_000),
        (2_500_001, 500_000, 50_000, 450_000),
        (4_000_000, 500_000, 50_000, 450_000),
        (4_500_000, 750_000, 75_000, 675_000),
        (5_000_000, 750_000, 75_000, 675_000),
        (5_500_000, 1_000_000, 100_000, 900_000),
        (6_500_000, 1_250_000, 125_000, 1_125_000),
        (7_500_000, 1_500_000, 150_000, 1_350_000),
        (8_500_000, 1_750_000, 175_000, 1_575_000),
        (9_500_000, 2_000_000, 200_000, 1_800_000),
        (10_500_000, 2_250_000, 225_000, 2_025_000),
        (11_500_000, 2_500_000, 250_000, 2_250_000),
    ],
)
def test_anhome_commission_tiers(price, expected_gross, expected_tax, expected_net):
    res = calculate_anhome_commission(room_price_vnd=price, contract_months=6)
    assert res.eligible is True
    assert res.gross_commission_vnd == expected_gross
    assert res.pit_tax_vnd == expected_tax
    assert res.net_commission_vnd == expected_net


def test_commission_ineligible_under_6_months():
    res = calculate_anhome_commission(room_price_vnd=4_500_000, contract_months=3)
    assert res.eligible is False
    assert res.net_commission_vnd == 0
    assert res.payout_wednesday_date is None


def test_commission_ineligible_cancelled_deposit():
    res = calculate_anhome_commission(room_price_vnd=5_500_000, contract_months=12, is_cancelled=True)
    assert res.eligible is False
    assert res.gross_commission_vnd == 0


def test_wednesday_9am_cutoff():
    # 2026-12-30 is Wednesday
    before_cutoff = datetime(2026, 12, 30, 8, 59, 0)
    at_cutoff = datetime(2026, 12, 30, 9, 0, 0)
    after_cutoff = datetime(2026, 12, 30, 9, 5, 0)
    tuesday = datetime(2026, 12, 29, 22, 0, 0)

    assert calculate_payout_wednesday(before_cutoff) == date(2026, 12, 30)
    assert calculate_payout_wednesday(tuesday) == date(2026, 12, 30)
    assert calculate_payout_wednesday(at_cutoff) == date(2027, 1, 6)
    assert calculate_payout_wednesday(after_cutoff) == date(2027, 1, 6)
