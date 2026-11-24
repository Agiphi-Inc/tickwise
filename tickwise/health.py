"""Service health for /status and /status.json. Reads only engine heartbeats and the backup
status file; never tenant data."""
import json
import time

STALE_WORKER = 30.0          # seconds without a heartbeat before a worker counts as down
KALSHI_STALE = 180.0         # seconds without a successful exchange-status read
BACKUP_STALE = 26 * 3600.0   # a nightly backup older than this counts as missed


def _age(now, ts):
    return None if ts is None else max(0.0, now - float(ts))


def snapshot(settings, db, now=None) -> dict:
    now = time.time() if now is None else now
    beats = {b["worker"]: b for b in db.heartbeats()}
    workers = [b for name, b in beats.items() if name.startswith("w")]
    expected = settings.engine_workers
    alive = [b for b in workers if _age(now, b["at"]) <= STALE_WORKER]
    if len(alive) >= expected:
        engine = "ok"
    elif alive:
        engine = "degraded"
    else:
        engine = "down"
    kalshi_ages = [a for a in (_age(now, b["kalshi_ok_at"]) for b in alive) if a is not None]
    if kalshi_ages and min(kalshi_ages) <= KALSHI_STALE:
        paused = all(not b["kalshi_trading"] for b in alive if b["kalshi_trading"] is not None)
        kalshi = "paused" if paused else "ok"
    else:
        kalshi = "unreachable" if alive else "unknown"
    backup = {"status": "unknown", "last": None}
    try:
        data = json.loads((settings.data_dir / "backup_status.json").read_text())
        age = _age(now, data.get("at"))
        backup = {"status": "ok" if data.get("ok") and age is not None and age <= BACKUP_STALE else "failed" if not data.get("ok") else "late",
                  "last": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(data["at"]))) if data.get("at") else None,
                  "off_machine": data.get("offsite") == "yes"}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    parent = beats.get("parent")
    if engine == "down":
        overall = "down"
    elif engine == "degraded" or kalshi == "unreachable" or backup["status"] in ("failed", "late"):
        overall = "degraded"
    else:
        overall = "ok"
    return {
        "status": overall,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "components": {
            "web": "ok",
            "engine": {"status": engine, "workers_running": len(alive), "workers_expected": expected,
                       "restarts": int(parent["restarts"]) if parent else 0},
            "kalshi_market_data": kalshi,
            "backups": backup,
        },
    }
