"""Contract-aligned, autospec-guarded, mutation-killing unit tests."""

from __future__ import annotations

from unittest.mock import patch

from billing import UserAccount
from billing.checkout import calculate_final_cents, process_checkout


def test_calculate_final_cents_boundaries():
    assert calculate_final_cents(1000, True) == 800
    assert calculate_final_cents(999, True) == 999
    assert calculate_final_cents(1200, False) == 1200
    assert calculate_final_cents(500, False) == 500


@patch("billing.checkout.send_receipt", autospec=True)
@patch("billing.checkout.fetch_coupon", autospec=True)
@patch("billing.checkout.get_user_account", autospec=True)
def test_process_checkout_active_and_expired_coupons(mock_user, mock_coupon, mock_receipt):
    mock_user.return_value = UserAccount(id=7, email="vip@example.com", is_vip=True)
    mock_coupon.return_value = {"code": "SAVE", "discount_cents": 150, "status": "active"}
    mock_receipt.return_value = True

    res = process_checkout(7, 1200, coupon_code="SAVE")
    assert res == {"total_cents": 850, "ok": True}
    mock_receipt.assert_called_once_with(order_id=7)

    # Expired coupon branch + no-coupon branch
    mock_coupon.return_value = {"code": "OLD", "discount_cents": 150, "status": "expired"}
    res_expired = process_checkout(7, 1200, coupon_code="OLD")
    assert res_expired == {"total_cents": 1000, "ok": True}

    res_no_coupon = process_checkout(7, 1200, coupon_code=None)
    assert res_no_coupon == {"total_cents": 1000, "ok": True}
