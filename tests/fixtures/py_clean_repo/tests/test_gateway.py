"""Direct unit tests for gateway functions in py_clean_repo."""

from __future__ import annotations

from billing import UserAccount
from billing.gateway import fetch_coupon, get_user_account, send_receipt


def test_gateway_functions_directly():
    assert get_user_account(3) == UserAccount(id=3, email="u3@example.com", is_vip=False)
    assert fetch_coupon("NEW") == {"code": "NEW", "discount_cents": 100, "status": "active"}
    assert send_receipt(10) is True
    assert send_receipt(0) is False
