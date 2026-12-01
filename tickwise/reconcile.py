"""Compare what the engine recorded for real-money trades with Kalshi's own settlements.

The engine's profit figures come from its own records. Kalshi's settlement list is the
account's truth: for each settled market it gives the contracts held, what they cost, the
payout and the fees. Lining the two up market by market shows anything the engine missed,
double-counted or mispriced, and anything traded in the account outside Tickwise.

Markets the bot sold out of before settlement are listed but not compared: Kalshi's
settlement row describes what was held at settlement, not the earlier sale.
"""
TOLERANCE = 0.011          # dollars; a cent of rounding per market


def kalshi_market(row: dict) -> dict:
    """Profit and size of one settlement row, in dollars."""
    cost = float(row.get("yes_total_cost_dollars") or 0) + float(row.get("no_total_cost_dollars") or 0)
    fee = float(row.get("fee_cost") or 0)
    payout = float(row.get("revenue") or 0) / 100.0
    return {"contracts": float(row.get("yes_count_fp") or 0) + float(row.get("no_count_fp") or 0),
            "cost": cost, "fee": fee, "payout": payout, "pnl": payout - cost - fee,
            "result": row.get("market_result")}


def _engine_markets(positions: list) -> dict:
    markets = {}
    for p in positions:
        m = markets.setdefault(p["market_ticker"], {"pnl": 0.0, "contracts": 0.0, "early": False})
        m["pnl"] += float(p.get("pnl_dollars") or 0.0)
        m["contracts"] += float(p.get("contracts") or 0.0)
        if not str(p.get("exit_reason") or "").startswith("settled"):
            m["early"] = True
    return markets


SOLD_EARLY = ("sold early", "Sold before settlement; not compared.")
DIFFERS = ("differs", "The engine's record and Kalshi's settlement disagree.")
NOT_AT_KALSHI = ("not at Kalshi", "No settlement at Kalshi for this market in the period (it may not have settled there yet).")
NOT_FROM_TICKWISE = ("not from Tickwise", "Settled in your Kalshi account with no Tickwise position: traded elsewhere, or not recorded.")
MATCH = ("match", "")


def _agree(engine, kalshi) -> bool:
    return abs(engine["pnl"] - kalshi["pnl"]) <= TOLERANCE and abs(engine["contracts"] - kalshi["contracts"]) < 1e-6


def _verdict(engine, kalshi):
    if engine is None:
        return NOT_FROM_TICKWISE
    if engine["early"]:
        return SOLD_EARLY
    if kalshi is None:
        return NOT_AT_KALSHI
    return MATCH if _agree(engine, kalshi) else DIFFERS


def _row(ticker, engine, kalshi) -> dict:
    verdict, note = _verdict(engine, kalshi)
    engine, kalshi = engine or {}, kalshi or {}
    compared = verdict in (MATCH[0], DIFFERS[0])
    return {"market": ticker, "verdict": verdict, "note": note,
            "engine_pnl": engine.get("pnl"), "kalshi_pnl": kalshi.get("pnl"),
            "engine_contracts": engine.get("contracts"), "kalshi_contracts": kalshi.get("contracts"),
            "difference": engine["pnl"] - kalshi["pnl"] if compared else None}


def _kalshi_markets(settlements: list) -> dict:
    """Settlement rows that held something, by market."""
    markets = {row["ticker"]: kalshi_market(row) for row in settlements}
    return {ticker: m for ticker, m in markets.items() if m["contracts"] > 0 or abs(m["pnl"]) > 1e-9}


def _with(rows, *verdicts) -> list:
    return [r for r in rows if r["verdict"] in verdicts]


def compare(positions: list, settlements: list) -> dict:
    """Rows per market (newest ticker first) and totals. `positions` are closed real-money positions."""
    engine, kalshi = _engine_markets(positions), _kalshi_markets(settlements)
    tickers = sorted(set(engine) | set(kalshi), reverse=True)
    rows = [_row(ticker, engine.get(ticker), kalshi.get(ticker)) for ticker in tickers]
    compared = _with(rows, MATCH[0], DIFFERS[0])
    return {
        "rows": rows,
        "compared": len(compared),
        "matching": len(_with(rows, MATCH[0])),
        "problems": _with(rows, DIFFERS[0], NOT_AT_KALSHI[0]),
        "outside": len(_with(rows, NOT_FROM_TICKWISE[0])),
        "engine_total": sum(r["engine_pnl"] for r in compared),
        "kalshi_total": sum(r["kalshi_pnl"] for r in compared),
    }
