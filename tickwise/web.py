"""Web app: landing page, Slack app endpoints and the tenant dashboard.

Hosted mode: tenants arrive through the Slack app and sign in with single-use links;
paper only, no Kalshi key pages. Self-host mode: one owner signs in with a password,
alerts go to a pasted Slack webhook, and the Kalshi key pages exist.

    uvicorn tickwise.web:app --host 0.0.0.0 --port 8000
"""
import re
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from . import __version__
from .alerts import build as build_alert
from .auth import PasswordGate, Signer, password_mark, verify_password
from .config import config_errors, load_settings, loose_env_file
from .crypto import SecretBox, mask
from .db import Database
from .health import snapshot
from .kalshi import KalshiError, KeyedClient, load_private_key
from .polymarket import is_polymarket, normalize_ticker, valid_ticker
from . import presenting, reconcile
from .rules import PriceBandRule, parse_rule

SESSION_COOKIE = "tw_session"
DAY = 86400.0
OWNER = "owner"
WEBHOOK_RE = re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9]+/[A-Za-z0-9]+/[A-Za-z0-9]+")


class HeadAsGet:
    """Answer HEAD wherever GET is answered (uptime checkers probe with HEAD): route it as GET, send no body."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "HEAD":
            return await self.app(scope, receive, send)

        async def without_body(message):
            if message["type"] == "http.response.body":
                message = {**message, "body": b""}
            await send(message)
        await self.app({**scope, "method": "GET"}, receive, without_body)


def asset_tag(static_dir) -> str:
    """A short tag that changes whenever any stylesheet, script or image changes. Pages add it
    to the address of each static file, so a browser never shows a new page with a stylesheet it
    saved before the change. (The release number alone did not change between deploys.)"""
    import hashlib
    digest = hashlib.sha256()
    for path in sorted(Path(static_dir).rglob("*")):
        if path.is_file():
            digest.update(path.name.encode()); digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def create_app(settings=None, http=None, mailer=None) -> FastAPI:
    settings = settings or load_settings()
    errors = config_errors(settings)
    if errors:
        raise SystemExit("Tickwise will not start: " + "; ".join(errors))
    db = Database(settings.database_path)
    if settings.hosted:
        db.purge_all_kalshi_credentials(keep_oauth=settings.oauth_trading_enabled)
    else:
        db.ensure_local_tenant()
    box = SecretBox(settings.master_key)
    signer = Signer(settings.session_secret)
    gate = PasswordGate()
    http = http or httpx.Client(timeout=15)
    template_dirs = [str(Path(__file__).parent / "templates")]
    hosted_pkg = None
    if settings.hosted:
        try:
            from . import hosted as hosted_pkg
        except ImportError:
            raise SystemExit("Tickwise will not start: TICKWISE_MODE=hosted needs the hosted package, which is not part "
                             "of this edition. Use TICKWISE_MODE=selfhost.")
        template_dirs.append(str(Path(hosted_pkg.__file__).parent / "templates"))
    templates = Jinja2Templates(directory=template_dirs)
    templates.env.filters["utc"] = lambda ts: time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(float(ts or 0)))
    secure_cookie = settings.public_url.startswith("https://")
    app = FastAPI(title="Tickwise", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(HeadAsGet)
    app.state.db, app.state.box, app.state.signer, app.state.settings = db, box, signer, settings
    static_dir = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    assets = asset_tag(static_dir)

    # ---- helpers -------------------------------------------------------------------
    owner_mark = password_mark(settings.admin_password_hash) if settings.selfhost else None

    def session(request):
        data = signer.read_session(request.cookies.get(SESSION_COOKIE))
        if not data or not db.tenant(data["t"]):
            return None
        if settings.selfhost:
            # A session ends when the owner password changes, and when the owner signs out
            # (which signs out every browser, so a copied cookie stops working too).
            if data.get("p") != owner_mark or data["_at"] < float(db.get_meta("sessions_after", 0)):
                return None
        return data

    def require(request):
        data = session(request)
        if not data:
            raise HTTPException(status_code=303, headers={"Location": "/"})
        if "seat_ok" in hooks and not hooks["seat_ok"](data["t"], data["u"]):
            # A teammate still signed in after the workspace moved to a one-person plan.
            raise HTTPException(status_code=303, headers={"Location": "/one-person"})
        return data

    def actor(s):
        u = str(s["u"])
        return OWNER if u == OWNER else u if u.startswith("email:") else "slack:" + u

    def hosted_only():
        if not settings.hosted:
            raise HTTPException(404, "Not found.")

    def selfhost_only():
        if not settings.selfhost:
            raise HTTPException(404, "Not found.")

    def check_csrf(request, token):
        if not signer.csrf_ok(request.cookies.get(SESSION_COOKIE), token):
            raise HTTPException(status_code=403, detail="This form expired. Reload the page and try again.")

    def render(request, name, **context):
        cookie = request.cookies.get(SESSION_COOKIE)
        who = session(request)
        context.setdefault("account_label", (db.tenant(who["t"]) or {}).get("name", "") if who else "")
        context.update(request=request, csrf=signer.csrf_token(cookie) if cookie else "",
                       live_enabled=settings.live_active, version=__version__,
                       assets=assets,
                       hosted=settings.hosted, selfhost=settings.selfhost, keys_allowed=settings.keys_allowed,
                       live_possible=settings.live_possible,
                       public_url=settings.public_url.rstrip("/"), slack_ready=bool(settings.slack_client_id),
                       email_ready=settings.email_signin,
                       billing_on=settings.hosted and settings.billing_mode in ("test", "live"))
        return templates.TemplateResponse(request, name, context)

    def plan_usage(tenant_id):
        """The workspace's plan and how much of it is used (hosted billing only), else None."""
        return hooks["plan_usage"](tenant_id, len(db.bots(tenant_id))) if "plan_usage" in hooks else None

    def bot_room(tenant_id):
        """None if another bot may be created; otherwise (reason, page to show it on). On the
        free plan the reason is shown on the billing page, where the larger plans are."""
        limit = hooks["bot_limit"](tenant_id) if "bot_limit" in hooks else None
        if limit is None or len(db.bots(tenant_id)) < limit:
            return None
        plan = plan_usage(tenant_id)
        step = plan and plan["next"]
        if step:
            return (f"Your plan allows {limit} bots and you have used them all. {step['name']} allows "
                    f"{step['bots']} for ${step['price']} a month; choose it below, or delete a bot to make room. "
                    "Bots you already have keep running.", "/app/billing")
        return (f"Your plan allows {limit} bots. Delete one, or see Billing for a larger plan. "
                "Bots you already have keep running.", None)

    def history_since(tenant_id):
        """Start of the trade history the plan shows (hosted billing only); 0 means all of it."""
        days = hooks["history_days"](tenant_id) if "history_days" in hooks else None
        return time.time() - days * DAY if days else 0

    def back(path, message=None):
        sep = "&" if "?" in path else "?"
        return RedirectResponse(path + ((sep + urlencode({"msg": message})) if message else ""), status_code=303)

    @app.exception_handler(PermissionError)
    async def not_this_tenants(request: Request, exc: PermissionError):
        # Another tenant's object, or one that does not exist: the same answer for both.
        return HTMLResponse("Not found.", status_code=404)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
        private_path = request.url.path.startswith(("/app", "/admin", "/login", "/signin", "/slack"))
        if settings.hosted and not private_path:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' https://www.googletagmanager.com; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' https://platform.slack-edge.com https://www.google-analytics.com https://www.googletagmanager.com; "
                "connect-src 'self' https://www.google-analytics.com https://region1.google-analytics.com https://analytics.google.com"
            )
        else:
            response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' https://platform.slack-edge.com"
        if secure_cookie:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    hooks = {}
    if hosted_pkg is not None:
        from types import SimpleNamespace
        hosted_pkg.register(app, SimpleNamespace(
            settings=settings, db=db, box=box, signer=signer, http=http, mailer=mailer, templates=templates,
            render=render, back=back, session=session, require=require, check_csrf=check_csrf, actor=actor,
            hosted_only=hosted_only, secure_cookie=secure_cookie,
            hooks=hooks, SESSION_COOKIE=SESSION_COOKIE, DAY=DAY))

    # ---- public pages -----------------------------------------------------------
    @app.get("/healthz")
    def healthz():
        return {"ok": True, "version": __version__}

    @app.get("/", response_class=HTMLResponse)
    def landing(request: Request):
        if session(request):
            return back("/app")
        if settings.selfhost or "landing" not in hooks:
            return render(request, "login.html", msg=request.query_params.get("msg", ""))
        return hooks["landing"](request)

    # ---- status (no tenant data) ---------------------------------------------------------
    @app.get("/status.json", include_in_schema=False)
    def status_json():
        data = snapshot(settings, db)
        data["version"] = __version__
        return JSONResponse(data, status_code=200 if data["status"] != "down" else 503,
                            headers={"Cache-Control": "no-store"})

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(static_dir / "favicon.svg", media_type="image/svg+xml")

    @app.get("/robots.txt", include_in_schema=False)
    def robots():
        if "robots" in hooks:
            return hooks["robots"]()
        return PlainTextResponse("User-agent: *\nDisallow: /\n")

    # ---- sign-in -------------------------------------------------------------------
    if not settings.hosted:
        @app.get("/login")
        def login_selfhost():
            return back("/")

    @app.post("/login")
    def password_login(request: Request, password: str = Form("")):
        selfhost_only()
        address = request.client.host if request.client else "unknown"
        wait = gate.wait_seconds(address)
        if wait:
            return back("/", f"Too many wrong passwords. Try again in {wait} seconds.")
        if not verify_password(password, settings.admin_password_hash):
            gate.failed(address)
            db.audit(db.LOCAL_TENANT, address, "sign_in_failed")
            return back("/", "Wrong password.")
        gate.succeeded(address)
        response = back("/app")
        response.set_cookie(SESSION_COOKIE, signer.session_cookie(db.LOCAL_TENANT, OWNER, mark=owner_mark), max_age=12 * 3600,
                            httponly=True, secure=secure_cookie, samesite="lax")
        db.audit(db.LOCAL_TENANT, OWNER, "signed_in")
        return response

    @app.post("/logout")
    def logout(request: Request, csrf: str = Form("")):
        check_csrf(request, csrf)
        if settings.selfhost:
            db.set_meta("sessions_after", time.time() + 1)
        response = back("/")
        response.delete_cookie(SESSION_COOKIE)
        return response

    BALANCE_CACHE = {}

    def kalshi_balance(tenant_id):
        """Cached live balance in dollars for /app, or None if unavailable."""
        now = time.time()
        cached = BALANCE_CACHE.get(tenant_id)
        if cached and now - cached[0] < 60:
            return cached[1]
        client = keyed_client(tenant_id)
        if client is None:
            return None
        from .kalshi_oauth import OAuthError
        try:
            bal = client.balance_dollars()
        except (KalshiError, OAuthError, httpx.HTTPError):
            return None
        BALANCE_CACHE[tenant_id] = (now, bal)
        return bal

    # ---- dashboard ------------------------------------------------------------------
    @app.get("/app", response_class=HTMLResponse)
    def overview(request: Request, msg: str = ""):
        s = require(request)
        tenant = db.tenant(s["t"])
        creds = db.kalshi_credentials(tenant["id"])
        link = db.oauth_link(tenant["id"]) if settings.oauth_ready else None
        bots = db.bots(tenant["id"])
        since = time.time() - DAY
        for b in bots:
            b["pnl_24h"] = db.realized_pnl(tenant["id"], since, bot_id=b["id"])
            b["open"] = len(db.open_positions(tenant["id"], b["id"]))
        has_live_bot = any(b["mode"] == "live" for b in bots)
        balance = kalshi_balance(tenant["id"]) if (link or (creds and creds.get("verified_at"))) else None
        return render(request, "overview.html", tenant=tenant, creds=creds, link=link, balance=balance,
                      has_live_bot=has_live_bot, slack=db.slack_install(tenant["id"]),
                      loose_env=loose_env_file(settings) if settings.selfhost else None,
                      email_account=str(s["u"]).startswith("email:") and not tenant.get("slack_team_id"),
                      plan_name=hooks["plan_name"](tenant["id"]) if "plan_name" in hooks else None,
                      plan=plan_usage(tenant["id"]),
                      bots=bots, msg=msg, pnl_live=db.realized_pnl(tenant["id"], since, mode="live"),
                      pnl_paper=db.realized_pnl(tenant["id"], since, mode="paper"))

    @app.post("/app/emergency-stop")
    def emergency_stop(request: Request, csrf: str = Form(""), on: str = Form("1")):
        s = require(request)
        check_csrf(request, csrf)
        db.set_emergency_stop(s["t"], on == "1", actor(s))
        return back("/app", "Emergency stop is ON." if on == "1" else "Emergency stop is off.")

    @app.post("/app/account-limit")
    def account_limit(request: Request, csrf: str = Form(""), dollars: float = Form(0)):
        s = require(request)
        check_csrf(request, csrf)
        db.set_account_daily_loss(s["t"], dollars, actor(s))
        return back("/app", "Account-wide daily loss limit saved.")

    @app.get("/app/kalshi", response_class=HTMLResponse)
    def kalshi_form(request: Request, msg: str = ""):
        s = require(request)
        if not settings.live_possible:
            return render(request, "message.html", title="Real money is self-host only",
                          body="This hosted Tickwise is for paper trading and never stores a Kalshi key. To trade "
                               "real money, run Tickwise on your own machine with your own key (see docs/SELF_HOST.md "
                               "in the Tickwise repository). Your bots' rules can be copied across.")
        paid_ok = hooks["live_allowed"](s["t"]) if "live_allowed" in hooks else True
        return render(request, "kalshi.html", creds=db.kalshi_credentials(s["t"]) if settings.keys_allowed else None,
                      msg=msg, oauth_ready=settings.oauth_ready,
                      link=db.oauth_link(s["t"]) if settings.oauth_ready else None, paid_ok=paid_ok)

    # ---- Kalshi account linking (OAuth 2.0 + PKCE; self-host or hosted when enabled) -----------
    PKCE_COOKIE = "tw_kalshi_pkce"

    def has_live_access(tenant_id):
        return bool(settings.keys_allowed and (db.kalshi_credentials(tenant_id) or {}).get("verified_at")) or \
            bool(settings.oauth_ready and db.oauth_link(tenant_id))

    def live_plan_ok(tenant_id):
        return hooks["live_allowed"](tenant_id) if (settings.hosted and "live_allowed" in hooks) else True

    def oauth_client():
        from .kalshi_oauth import make_oauth
        return make_oauth(settings, http)

    @app.get("/app/kalshi/link")
    def kalshi_link(request: Request):
        s = require(request)
        if not settings.oauth_ready:
            raise HTTPException(404, "Not found.")
        if not live_plan_ok(s["t"]):
            return back("/app/billing?plan=pro", "Live Kalshi trading requires the Pro or Team plan.")
        url, verifier = oauth_client().start(signer.oauth_state())
        response = RedirectResponse(url, status_code=303)
        response.set_cookie(PKCE_COOKIE, verifier, max_age=600, httponly=True, samesite="lax", secure=secure_cookie)
        return response

    @app.get("/kalshi/oauth/callback")
    def kalshi_callback(request: Request, code: str = "", state: str = "", error: str = ""):
        s = require(request)
        if not settings.oauth_ready:
            raise HTTPException(404, "Not found.")
        verifier = request.cookies.get(PKCE_COOKIE, "")
        if error or not code or not verifier or not signer.oauth_state_ok(state):
            response = back("/app/kalshi", "Linking was cancelled or expired. Nothing was saved.")
        else:
            from .kalshi_oauth import OAuthError, store_tokens
            try:
                tokens = oauth_client().exchange(code, verifier)
            except (OAuthError, httpx.HTTPError):
                response = back("/app/kalshi", "Kalshi did not accept the link. Nothing was saved.")
            else:
                store_tokens(db, box, s["t"], tokens, actor(s))
                if "notify_operator" in hooks:
                    t = db.tenant(s["t"])
                    hooks["notify_operator"](
                        f"[Tickwise] Kalshi OAuth linked: {(t or {}).get('name') or s['t']}",
                        [f"Tenant: {(t or {}).get('name') or s['t']} ({s['t']})", f"Actor: {actor(s)}"],
                    )
                response = back("/app/kalshi", "Kalshi account linked.")
        response.delete_cookie(PKCE_COOKIE)
        return response

    @app.post("/app/kalshi/unlink")
    def kalshi_unlink(request: Request, csrf: str = Form("")):
        s = require(request)
        if not settings.oauth_ready:
            raise HTTPException(404, "Not found.")
        check_csrf(request, csrf)
        from .kalshi_oauth import linked_session
        session_ = linked_session(db, box, oauth_client(), s["t"])
        for bot in db.bots(s["t"]):
            if bot["mode"] == "live":
                db.set_bot_mode(s["t"], bot["id"], "paper", actor(s))
        if session_:
            try:
                oauth_client().revoke(session_.tokens)
            except httpx.HTTPError:
                pass                              # the user can also unlink under Connected apps on kalshi.com
        db.delete_oauth_link(s["t"], actor(s))
        return back("/app", "Kalshi account unlinked. Live bots were switched to paper and stopped.")

    @app.post("/app/kalshi")
    def kalshi_save(request: Request, csrf: str = Form(""), key_id: str = Form(""), private_key: str = Form("")):
        s = require(request)
        if not settings.keys_allowed:
            raise HTTPException(404, "Not found.")
        check_csrf(request, csrf)
        key_id, private_key = key_id.strip(), private_key.strip()
        if not key_id or not private_key:
            return back("/app/kalshi", "Enter both the key ID and the private key.")
        try:
            load_private_key(private_key)
            balance = KeyedClient(settings.kalshi_api_base, key_id, private_key).balance_dollars()
        except ValueError as exc:
            return back("/app/kalshi", str(exc))
        except KalshiError as exc:
            return back("/app/kalshi", f"Kalshi rejected this key ({exc.code}). Nothing was saved.")
        except httpx.HTTPError:
            return back("/app/kalshi", "Kalshi could not be reached. Nothing was saved; try again.")
        db.save_kalshi_credentials(s["t"], box.seal(key_id), box.seal(private_key), mask(key_id), actor(s))
        return back("/app", f"Kalshi key verified (account balance ${balance:,.2f}) and stored encrypted.")

    @app.post("/app/kalshi/delete")
    def kalshi_delete(request: Request, csrf: str = Form("")):
        s = require(request)
        if not settings.keys_allowed:
            raise HTTPException(404, "Not found.")
        check_csrf(request, csrf)
        for bot in db.bots(s["t"]):
            if bot["mode"] == "live":
                db.set_bot_mode(s["t"], bot["id"], "paper", actor(s))
        db.delete_kalshi_credentials(s["t"], actor(s))
        return back("/app", "Kalshi key deleted. Live bots were switched to paper and stopped.")

    RECONCILE_DAYS = 30

    def keyed_client(tenant_id):
        """A client for the owner's stored key or linked Kalshi account, or None."""
        creds = db.kalshi_credentials(tenant_id)
        if creds and creds.get("verified_at"):
            return KeyedClient(settings.kalshi_api_base, box.open(creds["key_id_sealed"]), box.open(creds["private_key_sealed"]))
        if settings.oauth_ready:
            from .kalshi import BearerClient
            from .kalshi_oauth import linked_session
            session_ = linked_session(db, box, oauth_client(), tenant_id)
            if session_:
                return BearerClient(settings.kalshi_api_base, session_, http=http)
        return None

    @app.get("/app/reconcile", response_class=HTMLResponse)
    def reconcile_page(request: Request):
        """The engine's real-money results beside Kalshi's settlements (read-only)."""
        s = require(request)
        if not settings.live_possible:
            raise HTTPException(404, "Not found.")
        since = time.time() - RECONCILE_DAYS * DAY
        client, report, problem = keyed_client(s["t"]), None, None
        if client is None:
            problem = "Connect a Kalshi key or link your Kalshi account first." if settings.oauth_ready else "Connect and verify a Kalshi key first."
        else:
            from .kalshi_oauth import OAuthError
            try:
                report = reconcile.compare(db.live_closed_positions(s["t"], since), client.settlements_since(since))
            except KalshiError as exc:
                problem = f"Kalshi refused the request ({exc.code}). Nothing was changed."
            except OAuthError:
                problem = "Your Kalshi link expired. Link your Kalshi account again."
            except httpx.HTTPError:
                problem = "Kalshi could not be reached. Try again shortly."
        return render(request, "reconcile.html", report=report, problem=problem, days=RECONCILE_DAYS)

    @app.get("/app/alerts", response_class=HTMLResponse)
    def alerts_form(request: Request, msg: str = ""):
        s = require(request)
        selfhost_only()
        return render(request, "alerts.html", slack=db.slack_install(s["t"]), msg=msg)

    @app.post("/app/alerts")
    def alerts_save(request: Request, csrf: str = Form(""), webhook_url: str = Form(""), remove: str = Form("")):
        s = require(request)
        selfhost_only()
        check_csrf(request, csrf)
        if remove:
            db.save_alert_webhook(s["t"], None, None, actor(s))
            return back("/app", "Slack alerts removed.")
        url = webhook_url.strip()
        if not WEBHOOK_RE.fullmatch(url):
            return back("/app/alerts", "That is not a Slack incoming-webhook URL (https://hooks.slack.com/services/T…/B…/…). Nothing was saved.")
        try:
            reply = http.post(url, json=build_alert("Alerts connected", "Tickwise will post bot alerts to this channel.", level="good"))
            delivered = reply.status_code == 200 and reply.text.strip() == "ok"
        except httpx.HTTPError:
            delivered = False
        if not delivered:
            return back("/app/alerts", "Slack did not accept a test message on that webhook. Nothing was saved.")
        db.save_alert_webhook(s["t"], box.seal(url), "your Slack webhook", actor(s))
        return back("/app", "Slack alerts connected; a test message was posted.")

    def rule_from_form(form) -> dict:
        data = {}
        for name, field in PriceBandRule.model_fields.items():
            if name in form and form[name] != "":
                data[name] = form[name]
        data["rule_type"] = "price_band"
        return parse_rule(data).model_dump()

    @app.get("/app/bots/new", response_class=HTMLResponse)
    def bot_new(request: Request, msg: str = ""):
        s = require(request)
        full = bot_room(s["t"])
        if full and full[1] and not msg:                 # say so before the form is filled in, not after
            return back(full[1], full[0])
        chosen = presenting.starter(request.query_params.get("starter"))
        return render(request, "bot_form.html", bot=None, rule=presenting.starter_rule(chosen and chosen["key"]),
                      msg=msg, starters=presenting.STARTERS, chosen=chosen, hints=presenting.HINTS)

    @app.post("/app/bots/new")
    async def bot_create(request: Request):
        s = require(request)
        form = dict(await request.form())
        check_csrf(request, form.get("csrf"))
        name = str(form.get("name", "")).strip()[:60]
        series = normalize_ticker(form.get("series_ticker", ""))[:101]
        if not name or not valid_ticker(series):
            return back("/app/bots/new", "Enter a name and a Kalshi series ticker (e.g. KXETH15M) or Polymarket slug (e.g. POLY:btc-up-or-down-15m).")
        try:
            rule = rule_from_form(form)
        except (ValidationError, ValueError) as exc:
            return back("/app/bots/new", f"Rule not saved: {exc}"[:300])
        full = bot_room(s["t"])
        if full:
            return back(full[1] or "/app/bots/new", full[0])
        bot_id = db.create_bot(s["t"], name, series, rule, actor(s))
        return back(f"/app/bots/{bot_id}", "Bot created in paper mode. Start it when ready.")

    @app.get("/app/bots/{bot_id}", response_class=HTMLResponse)
    def bot_detail(request: Request, bot_id: str, msg: str = ""):
        s = require(request)
        bot = db.bot(s["t"], bot_id)
        if not bot:
            raise HTTPException(404, "No such bot.")
        since = time.time() - DAY
        shadows = [b for b in db.bots(s["t"]) if b.get("shadow_of") == bot_id]
        shown_from = history_since(s["t"])
        closed = db.closed_positions(s["t"], bot_id, since=shown_from, limit=500)
        other = db.bot(s["t"], bot["shadow_of"]) if bot.get("shadow_of") else (shadows[0] if shadows else None)
        versus = presenting.compare(closed, db.closed_positions(s["t"], other["id"], since=shown_from, limit=500)) if other else None
        return render(request, "bot.html", bot=bot, rule=bot["rule"], msg=msg, hints=presenting.HINTS,
                      stats=presenting.stats(closed), line=presenting.profit_line(closed), other=other, versus=versus,
                      history_days=round((time.time() - shown_from) / DAY) if shown_from else None,
                      plan=plan_usage(s["t"]),
                      positions=closed[:50], open=db.open_positions(s["t"], bot_id),
                      orders=db.orders(s["t"], bot_id, limit=30), pnl_24h=db.realized_pnl(s["t"], since, bot_id=bot_id),
                      pnl_all=db.realized_pnl(s["t"], 0, bot_id=bot_id), shadows=shadows,
                      has_key=has_live_access(s["t"]), is_poly=is_polymarket(bot["series_ticker"]))

    @app.post("/app/bots/{bot_id}/edit")
    async def bot_edit(request: Request, bot_id: str):
        s = require(request)
        form = dict(await request.form())
        check_csrf(request, form.get("csrf"))
        bot = db.bot(s["t"], bot_id)
        if not bot:
            raise HTTPException(404, "No such bot.")
        try:
            rule = rule_from_form(form)
        except (ValidationError, ValueError) as exc:
            return back(f"/app/bots/{bot_id}", f"Rule not saved: {exc}"[:300])
        db.update_bot_rule(s["t"], bot_id, str(form.get("name") or bot["name"])[:60], bot["series_ticker"], rule, actor(s))
        return back(f"/app/bots/{bot_id}", "Rule saved. A running bot picks it up within a second.")

    @app.post("/app/bots/{bot_id}/enable")
    def bot_enable(request: Request, bot_id: str, csrf: str = Form(""), on: str = Form("1")):
        s = require(request)
        check_csrf(request, csrf)
        db.set_bot_enabled(s["t"], bot_id, on == "1", actor(s))
        return back(f"/app/bots/{bot_id}", "Bot started." if on == "1" else "Bot stopped. Open positions still settle.")

    @app.post("/app/bots/{bot_id}/mode")
    def bot_mode(request: Request, bot_id: str, csrf: str = Form(""), mode: str = Form("paper"), confirm: str = Form("")):
        s = require(request)
        check_csrf(request, csrf)
        if mode == "live":
            bot = db.bot(s["t"], bot_id)
            if bot and is_polymarket(bot["series_ticker"]):
                return back(f"/app/bots/{bot_id}", "Polymarket bots are paper-only (read-only public order books). Live trading is for Kalshi.")
            if not settings.live_possible:
                return back(f"/app/bots/{bot_id}", "Real-money trading is only available in a self-hosted Tickwise.")
            if not live_plan_ok(s["t"]):
                return back("/app/billing?plan=pro", "Live Kalshi trading requires the Pro or Team plan.")
            if confirm.strip() != "REAL MONEY":
                return back(f"/app/bots/{bot_id}", "Type REAL MONEY to confirm live trading.")
            if not has_live_access(s["t"]):
                return back(f"/app/bots/{bot_id}", "Connect and verify a Kalshi key first.")
        db.set_bot_mode(s["t"], bot_id, mode, actor(s))
        note = "" if settings.live_active or mode == "paper" else (
            " Real-money trading is switched off in this installation's settings "
            "(TICKWISE_LIVE_TRADING_ENABLED), so it will not trade yet.")
        return back(f"/app/bots/{bot_id}", f"Bot switched to {mode} and stopped; start it again when ready.{note}")

    @app.post("/app/bots/{bot_id}/shadow")
    def bot_shadow(request: Request, bot_id: str, csrf: str = Form("")):
        s = require(request)
        check_csrf(request, csrf)
        bot = db.bot(s["t"], bot_id)
        if not bot:
            raise HTTPException(404, "No such bot.")
        full = bot_room(s["t"])
        if full:
            return back(full[1] or f"/app/bots/{bot_id}", full[0])
        shadow_id = db.create_bot(s["t"], f"{bot['name']} (shadow)", bot["series_ticker"], bot["rule"],
                                  actor(s), shadow_of=bot_id)
        db.set_bot_enabled(s["t"], shadow_id, True, actor(s))
        return back(f"/app/bots/{shadow_id}", "Paper shadow created and started with the same rule.")

    @app.post("/app/bots/{bot_id}/delete")
    def bot_delete(request: Request, bot_id: str, csrf: str = Form("")):
        s = require(request)
        check_csrf(request, csrf)
        try:
            db.delete_bot(s["t"], bot_id, actor(s))
        except ValueError as exc:
            return back(f"/app/bots/{bot_id}", str(exc))
        return back("/app", "Bot deleted.")

    @app.get("/app/activity", response_class=HTMLResponse)
    def activity(request: Request):
        s = require(request)
        names = {b["id"]: b["name"] for b in db.bots(s["t"])}
        return render(request, "activity.html",
                      entries=[presenting.describe(e, names) for e in db.audit_entries(s["t"], 100)])

    return app


class _LazyApp:
    """`uvicorn tickwise.web:app` builds the app on first request, after settings exist."""
    _app = None

    async def __call__(self, scope, receive, send):
        if self._app is None:
            self._app = create_app()
        await self._app(scope, receive, send)


app = _LazyApp()
