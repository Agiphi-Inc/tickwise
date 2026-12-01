# Security

**Hosted mode holds no Kalshi keys at all.** Key storage and real-money trading exist only in
self-hosted mode, where the only key is the owner's own, on the owner's machine.

- **Secrets at rest**: Kalshi key IDs and private keys, Slack bot tokens and webhook URLs are
  Fernet-encrypted with `TICKWISE_MASTER_KEY`, which lives only in the server's `data/.env`
  (mode 600) and never in the database. A copy of the database alone reveals no secret.
- **Secrets in use**: (self-hosted only) the Kalshi key is decrypted only inside the engine,
  only for live bots, and only while `TICKWISE_LIVE_TRADING_ENABLED=true`. It is never logged, never
  returned by any page, and `repr()` of the client hides it.
- **Key entry**: through the dashboard over HTTPS, never through Slack messages (which would keep
  the key in Slack history). The key is verified with a read-only balance call before it is saved.
- **Sign-in (hosted)**: single-use links valid for 10 minutes, issued only inside the tenant's
  Slack workspace. **Sign-in (self-hosted)**: owner password, stored only as an scrypt hash;
  after 5 wrong tries from one address each further try must wait longer. Both: 12-hour
  HttpOnly, SameSite=Lax cookies (Secure behind HTTPS); CSRF token on every form.
- **Hosted guard rails**: start-up refuses `TICKWISE_LIVE_TRADING_ENABLED=true`, deletes any
  stored Kalshi key and returns live bots to paper; the key pages answer 404 to writes; the
  engine never builds a real-money broker.
- **Slack requests**: v0 signature checked, 5-minute replay window; OAuth `state` is signed.
- **Tenant isolation**: every query filters on the tenant id; another tenant's bot answers
  404, exactly like a bot that does not exist. Tests cover each mutating call.
- **No user code**: strategies are parameters of built-in rule types.
- **Headers**: no framing, no sniffing, strict CSP, HSTS behind HTTPS; API docs disabled.
- **Real money** (self-hosted): off by default; per bot it needs a verified key and the typed
  confirmation REAL MONEY; switching mode stops the bot.
- **Self-hosted dashboard** listens on 127.0.0.1 only; reach it by SSH tunnel or a private
  network, or behind HTTPS.
- **Self-hosted sessions**: a session carries a fingerprint of the owner password hash, so
  changing the password ends older sessions; signing out records a time before which no session is
  accepted, so a copied cookie stops working too. Password guessing is slowed per address and,
  after 30 failures in 15 minutes, for every address (a forged `X-Forwarded-For` gains nothing).
- **Settings file**: `data/.env` holds the master key. The dashboard warns when other users on
  the machine can read it. Anyone who can read both `data/.env` and the database can decrypt the
  stored Kalshi key; that is inherent in running unattended.
- **Real orders are never doubled or lost silently**: an order with no answer from Kalshi is
  marked unknown and its market is not entered again; orders left open by a restart are resolved
  with Kalshi before the bot trades; one entry per market is enforced from the database.
- **Review status**: the key handling and sign-in were reviewed internally on 2026-11-30. An
  independent review has not been done.

Report a vulnerability privately to the maintainers; do not open a public issue.
