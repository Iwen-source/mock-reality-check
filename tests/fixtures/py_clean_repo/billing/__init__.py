"""Domain models for py_clean_repo fixture."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypedDict


@dataclass
class UserAccount:
    id: int
    email: str
    is_vip: bool = False


class CouponInfo(TypedDict):
    code: str
    discount_cents: int
    status: Literal["active", "expired"]
