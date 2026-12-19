"""Business checkout logic for py_bad_repo fixture."""

from __future__ import annotations

from .gateway import fetch_coupon, get_user_account, send_receipt


def calculate_final_cents(subtotal_cents: int, is_vip: bool) -> int:
    if subtotal_cents >= 1000 and is_vip:
        return subtotal_cents - 200
    return subtotal_cents


def process_checkout(user_id: int, subtotal_cents: int, coupon_code: str | None = None) -> dict[str, int | bool]:
    user = get_user_account(user_id)
    # Note: in prod `user` is UserAccount (.is_vip), if mocked as dict or drifted mock it breaks
    vip_flag = getattr(user, "is_vip", False)
    total = calculate_final_cents(subtotal_cents, vip_flag)
    if coupon_code:
        coupon = fetch_coupon(coupon_code)
        if coupon.get("status") == "active":
            total = max(0, total - int(coupon.get("discount_cents", 0)))
    # Bug hidden by unconstrained mock: passes obsolete `email` kwarg!
    send_receipt(order_id=99, email=getattr(user, "email", "none@example.com"))  # type: ignore[call-arg]
    return {"total_cents": total, "ok": True}
