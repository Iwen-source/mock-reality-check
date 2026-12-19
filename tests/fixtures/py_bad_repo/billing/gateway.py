"""Downstream gateway functions for py_bad_repo fixture."""

from __future__ import annotations

from . import CouponInfo, UserAccount


def get_user_account(user_id: int) -> UserAccount:
    return UserAccount(id=user_id, email=f"u{user_id}@example.com", is_vip=False)


def fetch_coupon(code: str) -> CouponInfo:
    return {"code": code, "discount_cents": 100, "status": "active"}


def send_receipt(order_id: int) -> bool:
    # Refactored: `email` parameter was removed!
    return order_id > 0
