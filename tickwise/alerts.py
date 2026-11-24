"""Slack alerts to each tenant's own channel (the incoming webhook from their install)."""
import json
import logging
import time
import urllib.request

log = logging.getLogger("tickwise.alerts")
COLOURS = {"good": "#10b981", "info": "#3b82f6", "warning": "#f59e0b", "danger": "#ef4444", "neutral": "#6b7280"}


def build(title, message="", fields=None, level="info", bot=None):
    money = "REAL MONEY" if bot and bot.get("mode") == "live" else "PAPER"
    who = f"{bot['name']} · {bot['series_ticker']} · {money}" if bot else "Tickwise"
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": f"{who} · {title}"[:150]}}]
    if message:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": message[:2900]}})
    if fields:
        blocks.append({"type": "section", "fields": [
            {"type": "mrkdwn", "text": f"*{k}*\n{v}"[:1900]} for k, v in list(fields.items())[:10]]})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())}]})
    return {"attachments": [{"color": COLOURS.get(level, COLOURS["info"]), "fallback": f"[{who}] {title}", "blocks": blocks}]}


class Alerter:
    def __init__(self, db, box, post=None):
        self.db, self.box = db, box
        self._post = post or self._http_post

    @staticmethod
    def _http_post(url, payload):
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200 and resp.read(10).strip() == b"ok"

    def send(self, tenant_id, payload) -> bool:
        install = self.db.slack_install(tenant_id)
        if not install or not install.get("webhook_url_sealed"):
            return False
        try:
            return bool(self._post(self.box.open(install["webhook_url_sealed"]), payload))
        except Exception as exc:
            log.warning("alert for tenant %s not delivered: %s", tenant_id, type(exc).__name__)
            return False
