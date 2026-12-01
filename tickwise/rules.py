"""Configurable strategy rules. Users choose a rule type and its parameters; no user code
ever runs on the server.

Rule type `price_band`: in each market of the chosen series, when the chosen side's ask is
inside [min_price, max_price] (and has been for `hold_seconds`), inside the entry window,
with an acceptable spread, buy `contracts`, once per market. Exits: settlement, or a
take-profit / stop-loss / timed exit if set.

Defaults are deliberately neutral starting points, not recommendations.
"""
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

MARKET_SECONDS_DEFAULT = 900


class PriceBandRule(BaseModel):
    rule_type: Literal["price_band"] = "price_band"
    side: Literal["favourite", "underdog", "yes", "no"] = "favourite"
    min_price: float = Field(0.55, ge=0.01, le=0.99)
    max_price: float = Field(0.75, ge=0.01, le=0.99)
    hold_seconds: int = Field(0, ge=0, le=600)
    start_shield_seconds: int = Field(60, ge=0, le=3600)
    end_shield_seconds: int = Field(300, ge=60, le=3600)
    order_type: Literal["resting", "taker"] = "resting"
    rest_seconds: int = Field(30, ge=5, le=300)
    contracts: int = Field(1, ge=1, le=10000)
    max_spread: float = Field(0.04, ge=0.0, le=0.25)
    take_profit: float = Field(0.0, ge=0.0, le=0.99)
    stop_loss: float = Field(0.0, ge=0.0, le=0.99)
    exit_seconds_before_close: int = Field(0, ge=0, le=3600)
    max_daily_loss_dollars: float = Field(0.0, ge=0.0, le=1_000_000)

    @model_validator(mode="after")
    def _band(self):
        if self.min_price > self.max_price:
            raise ValueError("min_price must not exceed max_price")
        return self

    @property
    def holds_to_settlement(self) -> bool:
        return not (self.take_profit or self.stop_loss or self.exit_seconds_before_close)


RULE_TYPES = {"price_band": PriceBandRule}


def parse_rule(data: dict) -> PriceBandRule:
    rule_type = (data or {}).get("rule_type", "price_band")
    if rule_type not in RULE_TYPES:
        raise ValueError(f"unknown rule type {rule_type!r}")
    return RULE_TYPES[rule_type].model_validate(data)


def watched(rule: PriceBandRule, quote: dict) -> Optional[tuple]:
    """(side, ask) the rule is looking at now, whether or not that ask is inside the band."""
    yes_ask, no_ask = quote.get("yes_ask"), quote.get("no_ask")
    if yes_ask is None or no_ask is None:
        return None
    if rule.side in ("yes", "no"):
        side = rule.side
    elif yes_ask == no_ask:
        return None
    else:
        side = "yes" if (yes_ask > no_ask) == (rule.side == "favourite") else "no"
    return side, (yes_ask if side == "yes" else no_ask)


def choose_side(rule: PriceBandRule, quote: dict) -> Optional[str]:
    """The outcome ('yes'/'no') the rule would buy now, if its ask is inside the band."""
    yes_ask, no_ask = quote.get("yes_ask"), quote.get("no_ask")
    if yes_ask is None or no_ask is None:
        return None
    if rule.side == "yes":
        side = "yes"
    elif rule.side == "no":
        side = "no"
    elif yes_ask == no_ask:
        return None
    elif rule.side == "favourite":
        side = "yes" if yes_ask > no_ask else "no"
    else:
        side = "yes" if yes_ask < no_ask else "no"
    ask = yes_ask if side == "yes" else no_ask
    return side if rule.min_price - 1e-9 <= ask <= rule.max_price + 1e-9 else None


def entry_block(rule: PriceBandRule, quote: dict, seconds_left: float, seconds_open: float) -> Optional[str]:
    """Why no entry may be made now, or None."""
    if seconds_left is None or seconds_left <= rule.end_shield_seconds:
        return "end shield"
    if seconds_open is not None and seconds_open < rule.start_shield_seconds:
        return "start shield"
    yes_ask, no_ask = quote.get("yes_ask"), quote.get("no_ask")
    if yes_ask is None or no_ask is None:
        return "no quote"
    if yes_ask + no_ask - 1.0 > rule.max_spread + 1e-9:
        return "spread too wide"
    return None


class HoldClock:
    """Seconds the same side has stayed inside the band, restarting on any change and after
    an unobserved gap (the price may have left and come back)."""

    MAX_GAP = 10.0

    def __init__(self):
        self.state = None    # (market, side, since, last_seen)

    def update(self, market, side, now) -> float:
        if side is None:
            self.state = None
            return 0.0
        s = self.state
        if s and s[0] == market and s[1] == side and now - s[3] <= self.MAX_GAP:
            self.state = (market, side, s[2], now)
            return now - s[2]
        self.state = (market, side, now, now)
        return 0.0


def entry_price(rule: PriceBandRule, side: str, quote: dict) -> Optional[float]:
    """Limit price: the ask for a taker order; for a resting order the whole cent at or below
    the best bid (never crossing the ask)."""
    ask = quote.get(f"{side}_ask")
    bid = quote.get(f"{side}_bid")
    if rule.order_type == "taker":
        return round(ask, 4) if ask else None
    if not bid or not ask:
        return None
    import math
    price = math.floor(bid * 100 + 1e-6) / 100
    return price if 0.01 <= price < ask - 1e-9 else None


def exit_signal(rule: PriceBandRule, position: dict, bid: Optional[float], seconds_left: Optional[float]) -> Optional[str]:
    """Why an open position should be sold now, or None (held to settlement)."""
    if bid is None:
        return None
    entry = float(position["entry_price"])
    if rule.take_profit and bid >= entry + rule.take_profit - 1e-9:
        return "take profit"
    if rule.stop_loss and bid <= entry - rule.stop_loss + 1e-9:
        return "stop loss"
    if rule.exit_seconds_before_close and seconds_left is not None and seconds_left <= rule.exit_seconds_before_close:
        return "timed exit"
    return None
