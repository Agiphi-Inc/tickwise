"""What the dashboard shows about a bot: results, a profit line, plain-language activity,
starter rules and field hints. Pure functions; the routes in web.py pass database rows in.
"""
from typing import Optional

from .rules import PriceBandRule

# Example rules to edit. They are illustrations of the settings, not recommendations.
STARTERS = [
    {"key": "favourite", "name": "Favourite, mid band", "series": "KXBTC15M",
     "about": "Buys the higher-priced side when it costs 60 to 75 cents, and holds to settlement.",
     "rule": {"side": "favourite", "min_price": 0.60, "max_price": 0.75}},
    {"key": "underdog", "name": "Underdog with a take-profit", "series": "KXETH15M",
     "about": "Buys the lower-priced side at 20 to 35 cents and sells if it gains 15 cents.",
     "rule": {"side": "underdog", "min_price": 0.20, "max_price": 0.35, "take_profit": 0.15}},
    {"key": "late", "name": "Late favourite with a stop", "series": "KXBTC15M",
     "about": "Waits five minutes, buys the favourite at 80 to 90 cents, and sells if it drops 20 cents.",
     "rule": {"side": "favourite", "min_price": 0.80, "max_price": 0.90, "start_shield_seconds": 300,
              "hold_seconds": 10, "stop_loss": 0.20}},
    {"key": "polymarket_btc", "name": "Polymarket BTC 15m (paper)", "series": "POLY:btc-up-or-down-15m",
     "about": "Paper-tests a mid-band favourite rule against Polymarket's live public CLOB order book.",
     "rule": {"side": "favourite", "min_price": 0.60, "max_price": 0.75}},
]

HINTS = {
    "side": "Which outcome the bot buys in each market.",
    "min_price": "The bot only buys when the ask is at or above this.",
    "max_price": "The bot only buys when the ask is at or below this.",
    "hold_seconds": "How long the price must stay inside the band first. 0 buys at once.",
    "start_shield_seconds": "Skips the opening of each market.",
    "end_shield_seconds": "Stops new entries near the close.",
    "order_type": "A resting bid waits for a seller; a taker order buys at the ask.",
    "rest_seconds": "A resting bid is cancelled after this long.",
    "contracts": "Each contract pays $1 if it wins.",
    "max_spread": "Skips markets where bid and ask are further apart than this.",
    "take_profit": "Sells when the bid is this far above your entry.",
    "stop_loss": "Sells when the bid is this far below your entry.",
    "exit_seconds_before_close": "Sells before settlement. 0 holds to the end.",
    "max_daily_loss_dollars": "Stops this bot's entries after losing this much in 24 hours.",
}


def starter(key) -> Optional[dict]:
    return next((s for s in STARTERS if s["key"] == key), None)


def starter_rule(key) -> dict:
    """A full rule for the form: the defaults with the starter's settings on top."""
    chosen = starter(key)
    return PriceBandRule(**(chosen["rule"] if chosen else {})).model_dump()


def stats(closed: list) -> dict:
    """Totals for a list of closed positions (any order)."""
    pnls = [float(p.get("pnl_dollars") or 0.0) for p in closed]
    wins = sum(1 for value in pnls if value > 0)
    return {
        "trades": len(pnls),
        "wins": wins,
        "losses": len(pnls) - wins,
        "win_rate": (100.0 * wins / len(pnls)) if pnls else None,
        "pnl": sum(pnls),
        "average": (sum(pnls) / len(pnls)) if pnls else None,
        "worst": min(pnls) if pnls else None,
    }


def profit_line(closed: list, width=560, height=120, pad=6) -> Optional[dict]:
    """Points for an SVG polyline of running profit, oldest trade first; None below two trades."""
    ordered = sorted(closed, key=lambda p: float(p.get("closed_at") or 0))
    if len(ordered) < 2:
        return None
    running, total = [0.0], 0.0
    for position in ordered:
        total += float(position.get("pnl_dollars") or 0.0)
        running.append(total)
    low, high = min(running), max(running)
    span = (high - low) or 1.0
    step = (width - 2 * pad) / (len(running) - 1)
    y = lambda value: round(height - pad - (value - low) / span * (height - 2 * pad), 1)
    points = " ".join(f"{round(pad + i * step, 1)},{y(value)}" for i, value in enumerate(running))
    return {"points": points, "zero_y": y(0.0), "width": width, "height": height, "low": low, "high": high,
            "final": total}


_ACTIONS = {
    "bot_created": "created the bot {bot}",
    "bot_started": "started {bot}",
    "bot_stopped": "stopped {bot}",
    "bot_rule_updated": "changed the rule of {bot}",
    "bot_deleted": "deleted {bot}",
    "bot_mode_paper": "switched {bot} to paper",
    "bot_mode_live": "switched {bot} to real money",
    "emergency_stop_on": "turned the emergency stop on",
    "emergency_stop_off": "turned the emergency stop off",
    "account_daily_loss": "set the account daily loss limit to ${detail}",
    "signed_in": "signed in",
    "sign_in_failed": "failed to sign in",
    "slack_installed": "connected Slack ({detail})",
    "alert_webhook_saved": "saved the Slack alert webhook",
    "alert_webhook_removed": "removed the Slack alert webhook",
    "kalshi_key_saved": "saved a Kalshi key ({detail})",
    "kalshi_key_deleted": "deleted the Kalshi key",
    "plan_changed": "changed the plan to {detail}",
    "payment_failed": "could not take a payment ({detail})",
    "checkout_started": "opened checkout for the {detail} plan",
}


def _who(actor) -> str:
    actor = str(actor or "")
    if actor.startswith("email:"):
        return actor[6:]
    if actor.startswith("slack:"):
        return "Slack user " + actor[6:]
    return {"owner": "You", "system": "Tickwise", "stripe": "Stripe"}.get(actor, actor or "Someone")


def describe(entry: dict, bot_names: dict) -> dict:
    """An activity row in plain words. Unknown actions fall back to the stored code."""
    action, detail = str(entry.get("action") or ""), str(entry.get("detail") or "")
    bot_id = detail.split(" ")[0] if action.startswith("bot_") else ""
    bot = bot_names.get(bot_id) or ("a bot that was later deleted" if bot_id else "")
    template = _ACTIONS.get(action)
    text = template.format(bot=bot, detail=detail) if template else f"{action} {detail}".strip()
    return {"at": entry.get("at"), "who": _who(entry.get("actor")), "text": text}


def compare(first: list, second: list) -> dict:
    """Two bots' closed positions lined up by market: where both traded, and each one's total."""
    by_market = lambda rows: {p["market_ticker"]: float(p.get("pnl_dollars") or 0.0) for p in rows}
    a, b = by_market(first), by_market(second)
    rows = [{"market": market, "first": a.get(market), "second": b.get(market)} for market in sorted(set(a) | set(b), reverse=True)]
    return {"rows": rows[:30], "first": stats(first), "second": stats(second),
            "both": sum(1 for row in rows if row["first"] is not None and row["second"] is not None)}


# ---- the public demonstration bot (hosted home page) --------------------------------------
DEMO = {"name": "Demo: favourite at 60 to 75 cents", "series": "KXBTC15M",
        "about": "Buys the higher-priced side of Kalshi's 15-minute Bitcoin market when it costs 60 to 75 cents, "
                 "one contract at a time, and holds to settlement.",
        "rule": {"side": "favourite", "min_price": 0.60, "max_price": 0.75}}
DEMO_DAYS = 30


def ensure_demo(db) -> str:
    return db.ensure_demo(DEMO["name"], DEMO["series"], PriceBandRule(**DEMO["rule"]).model_dump())


def demo_snapshot(db, now) -> Optional[dict]:
    """Everything the home page shows about the demonstration bot. Only that bot's data."""
    bots = db.bots(db.DEMO_TENANT)
    if not bots:
        return None
    bot = bots[0]
    closed = db.closed_positions(db.DEMO_TENANT, bot["id"], since=now - DEMO_DAYS * 86400, limit=500)
    day = [p for p in closed if float(p.get("closed_at") or 0) >= now - 86400]
    return {
        "name": bot["name"], "series": bot["series_ticker"], "about": DEMO["about"], "days": DEMO_DAYS,
        "running": bool(bot["enabled"]), "status": bot.get("status_text") or "starting",
        "stats": stats(closed), "pnl_24h": sum(float(p.get("pnl_dollars") or 0.0) for p in day),
        "line": profit_line(closed),
        "open": [{"market": p["market_ticker"], "side": p["side"], "entry": p["entry_price"]}
                 for p in db.open_positions(db.DEMO_TENANT, bot["id"])],
        "recent": [{"market": p["market_ticker"], "side": p["side"], "entry": p["entry_price"],
                    "pnl": float(p.get("pnl_dollars") or 0.0), "at": p.get("closed_at")} for p in closed[:6]],
        "at": now,
    }
