"""Risk checks that run before every entry. Exits are never blocked by these."""
import time

DAY = 86400.0


def entry_block(db, settings, tenant, bot, rule, cost, cash, now=None):
    """Reason why this bot may not open a position now, or None."""
    now = time.time() if now is None else now
    if tenant.get("emergency_stop"):
        return "emergency stop is on"
    if bot["mode"] == "live":
        if not settings.live_trading_enabled:
            return "real-money trading is switched off on this platform"
        if not bot.get("live_confirmed_at"):
            return "live mode has not been confirmed for this bot"
    if rule.contracts > settings.max_lot_size:
        return f"lot size above the platform limit of {settings.max_lot_size}"
    if rule.max_daily_loss_dollars > 0:
        if db.realized_pnl(tenant["id"], now - DAY, bot_id=bot["id"]) <= -rule.max_daily_loss_dollars:
            return "this bot's daily loss limit is reached"
    account_cap = float(tenant.get("account_daily_loss_dollars") or 0)
    if account_cap > 0 and bot["mode"] == "live":
        if db.realized_pnl(tenant["id"], now - DAY, mode="live") <= -account_cap:
            return "the account-wide daily loss limit is reached"
    if cash is None or cash < cost:
        return "not enough cash for this order"
    return None
