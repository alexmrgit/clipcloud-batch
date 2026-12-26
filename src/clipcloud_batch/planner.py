"""Price preview and the free-limit planner.

ClipCloud spends the paid balance first. When it is empty, the key's free images for the day
are used (25 a day). When both are empty, a POST is refused (not charged).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable, Sequence

FREE_PER_DAY = 25


class UnknownPrice(ValueError):
    """A spending limit cannot be kept: the price of a style is not known."""

    def __init__(self, style: str):
        super().__init__(f"The price of {style} could not be read, so the spending limit cannot be kept. "
                         "Nothing was sent. Try again in a minute, or start without a limit.")
        self.style = style


def usd(x: float | None) -> str:
    """Dollars as people read them. Small prices keep their exact value (HD-HQ is $0.00475, not
    $0.0047); rounding is half up, like the ClipCloud price list."""
    if x is None:
        return "unknown"
    if x == 0:
        return "$0"
    d = Decimal(repr(float(x)))
    if d < Decimal("0.01"):
        q = d.quantize(Decimal("0.00001"), ROUND_HALF_UP)
    elif d < 1:
        q = d.quantize(Decimal("0.0001"), ROUND_HALF_UP)
    else:
        return f"${d.quantize(Decimal('0.01'), ROUND_HALF_UP):,}"
    if q == 0:
        return "under $0.00001"
    text = format(q, "f").rstrip("0")
    whole, _, frac = text.partition(".")
    return f"${whole}.{frac.ljust(2, '0')}"


@dataclass
class StyleLine:
    style: str
    rows: int = 0
    images: int = 0
    price: float | None = None      # per image

    @property
    def cost(self) -> float | None:
        return None if self.price is None else round(self.price * self.images, 6)


@dataclass
class Plan:
    rows: int = 0
    images: int = 0
    styles: list[StyleLine] = field(default_factory=list)
    total_usd: float | None = None          # everything at full price
    balance_usd: float | None = None
    free_left: int | None = None
    free_per_day: int = FREE_PER_DAY
    paid_images: int = 0                     # covered by the paid balance
    paid_usd: float = 0.0
    free_today: int = 0                      # covered by today's free images
    left_images: int = 0                     # not covered today
    left_usd: float | None = 0.0
    free_days: int = 0                       # more days of free images for the rest
    route: str = "direct"
    per_job: float = 0.0

    def lines(self) -> list[str]:
        out = [f"{_n(self.rows, 'row')}, {_n(self.images, 'image')}. Full price {usd(self.total_usd)}."]
        for s in self.styles:
            out.append(f"  {s.style}: {_n(s.images, 'image')} x {usd(s.price)} = {usd(s.cost)}")
        if self.per_job:
            out.append(f"  start of each run: {self.rows} x {usd(self.per_job)} = {usd(self.per_job * self.rows)}")
        if self.route != "direct":
            if self.route == "apify":
                out.append("Paid with Apify credits at the actor's price.")
            else:
                out.append("Paid on api.market at its price per image.")
            return out
        if self.balance_usd is None:
            return out
        out.append(f"Your balance: {usd(self.balance_usd)} paid, {_n(self.free_left or 0, 'free image')} "
                   "left today.")
        if self.images == 0:
            return out
        if self.total_usd is None and self.balance_usd > 0:
            out.append("Some prices could not be read, so it is not known if the balance covers everything.")
            return out
        if self.left_images == 0 and self.free_today == 0:
            out.append(f"The paid balance covers everything ({usd(self.paid_usd)}). "
                       "ClipCloud uses the paid balance before free images.")
            return out
        parts = []
        if self.paid_images:
            parts.append(f"{_n(self.paid_images, 'image')} from the paid balance ({usd(self.paid_usd)})")
        if self.free_today:
            parts.append(f"{_n(self.free_today, 'image')} free")
        if parts:
            out.append("Today: " + ", ".join(parts) + ".")
        if self.left_images:
            when = "tomorrow" if self.free_days == 1 else \
                f"over the next {self.free_days} days ({self.free_per_day} a day)"
            out.append(f"The other {_n(self.left_images, 'image')}: top up"
                       + (f" {usd(self.left_usd)}" if self.left_usd is not None else "") + ", "
                       f"or send only free images now and get the rest free {when}.")
        return out


def _n(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def make_plan(jobs: Sequence[tuple[str, int]], prices: dict[str, float | None],
              balance_usd: float | None = None, free_left: int | None = None,
              free_per_day: int = FREE_PER_DAY, route: str = "direct", per_job: float = 0.0) -> Plan:
    """jobs: (style, count) for every row that will be sent, in order. per_job: a fixed price per
    request on top of the images (an Apify run start)."""
    p = Plan(route=route, balance_usd=balance_usd, free_left=free_left, free_per_day=free_per_day,
             per_job=per_job)
    by_style: dict[str, StyleLine] = {}
    for style, count in jobs:
        line = by_style.setdefault(style, StyleLine(style, price=prices.get(style)))
        line.rows += 1
        line.images += count
        p.rows += 1
        p.images += count
    p.styles = sorted(by_style.values(), key=lambda s: -(s.cost or 0))
    known = all(s.price is not None for s in p.styles)
    p.total_usd = round(sum(s.cost or 0 for s in p.styles) + per_job * p.rows, 6) if known else None
    if balance_usd is None:
        return p
    if balance_usd > 0 and not known:
        p.left_usd = None           # what a paid balance covers cannot be told without the prices
        return p
    balance = balance_usd
    free = free_left or 0
    left_usd = 0.0
    for style, count in jobs:
        cost = (prices.get(style) or 0) * count
        if cost and balance >= cost - 1e-9:
            balance -= cost
            p.paid_images += count
            p.paid_usd += cost
        elif free >= count:
            free -= count
            p.free_today += count
        else:
            p.left_images += count
            left_usd += cost
    p.paid_usd = round(p.paid_usd, 6)
    p.left_usd = round(left_usd, 6) if known else None
    p.free_days = math.ceil(p.left_images / free_per_day) if p.left_images else 0
    return p


def take_free(jobs: Iterable[tuple[int, int]], free_left: int) -> list[int]:
    """Rows (row, count) that fit into today's free images, in order. A row is never split."""
    picked = []
    for row, count in jobs:
        if count <= free_left:
            picked.append(row)
            free_left -= count
    return picked


def take_budget(jobs: Iterable[tuple[int, str, int]], prices: dict[str, float | None], max_usd: float,
                per_job: float = 0.0) -> list[int]:
    """Rows (row, style, count) in order until the spending cap is reached. UnknownPrice if a row
    before that point has no price: counting it as free would spend more than the cap."""
    picked, spent = [], 0.0
    for row, style, count in jobs:
        price = prices.get(style)
        if price is None:
            if spent + per_job >= max_usd - 1e-9:
                break               # nothing is left for this row at any price
            raise UnknownPrice(style)
        cost = price * count + per_job
        if spent + cost > max_usd + 1e-9:
            break
        spent += cost
        picked.append(row)
    return picked
