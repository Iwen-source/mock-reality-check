"""Tests that pass 100% GREEN in pytest yet harbor fatal mock hallucinations and fake assertions."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from billing.checkout import calculate_final_cents, process_checkout


@patch("billing.checkout.legacy_audit_log", create=True)  # MRC001: ghost target!
@patch("billing.checkout.send_receipt")  # MRC004: missing autospec
@patch("billing.checkout.fetch_coupon")
@patch("billing.checkout.get_user_account")
def test_checkout_with_drifted_mocks(mock_user, mock_coupon, mock_receipt, _mock_ghost):
    # MRC002: returns raw dict for @dataclass UserAccount + hallucinated key `user_id`
    mock_user.return_value = {"user_id": 7, "email": "vip@example.com", "is_vip": True}
    # MRC002: hallucinated key `coupon_code`, missing `code`, wrong type "150" for int, invalid Literal "valid"
    mock_coupon.return_value = {"coupon_code": "SAVE", "discount_cents": "150", "status": "valid"}
    mock_receipt.return_value = True

    res = process_checkout(7, 1200, coupon_code="SAVE")

    # MRC003: asserts obsolete `email` kwarg that real `send_receipt(order_id: int)` no longer accepts!
    mock_receipt.assert_called_once_with(order_id=99, email="none@example.com")
    # MRC006 (weak) avoided here only if we assert value, let's test MRC006 separately below
    assert res["ok"] is True


@patch("billing.checkout.send_receipt", return_value=True)
@patch("billing.checkout.get_user_account")
def test_hollow_existence_only(mock_user, _mock_receipt):
    mock_user.return_value = MagicMock(id=1, email="a@b.com", is_vip=False)
    res = process_checkout(1, 500)
    # MRC006: only checks `is not None` without checking computed total_cents!
    assert res is not None


@patch("billing.checkout.calculate_final_cents")
def test_tautological_self_mock(mock_calc):
    # MRC005: mocks the SUT itself and invokes the mock directly!
    mock_calc.return_value = 800
    assert mock_calc(1000, True) == 800


def test_incomplete_branch_coverage_leaves_surviving_mutant():
    # Only tests non-VIP small order; VIP discount branch (`>= 1000 and is_vip` -> `- 200`) is untested!
    assert calculate_final_cents(500, False) == 500
