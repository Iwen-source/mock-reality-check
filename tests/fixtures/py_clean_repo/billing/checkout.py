"""Clean checkout business logic."""

from __future__ import annotations

from .gateway import fetch_coupon, get_user_account, send_receipt


def calculate_final_cents(subtotal_cents: int, is_vip: bool) -> int:
    if subtotal_cents >= 1000 and is_vip:
        return subtotal_cents - 200
    return subtotal_cents


def process_checkout(user_id: int, subtotal_cents: int, coupon_code: str | None = None) -> dict[str, int | bool]:
    user = get_user_account(user_id)
    total = calculate_final_cents(subtotal_cents, user.is_vip)
    if coupon_code is not None:
        coupon = fetch_coupon(coupon_code)
        if coupon["status"] == "active":
            total = total - coupon["discount_cents"]
    ok = send_receipt(order_id=user.id)
    return {"total_cents": total, "ok": ok}
