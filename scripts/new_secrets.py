#!/usr/bin/env python3
"""Print fresh platform secrets for data/.env. Run once per server.

    python3 scripts/new_secrets.py >> data/.env && chmod 600 data/.env              # hosted
    python3 scripts/new_secrets.py --selfhost >> data/.env && chmod 600 data/.env   # self-hosted

--selfhost also asks for an owner password (twice, not echoed) and writes only its hash.
"""
import getpass
import os
import secrets
import sys

from cryptography.fernet import Fernet

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def main(argv):
    lines = [f"TICKWISE_MASTER_KEY={Fernet.generate_key().decode()}",
             f"TICKWISE_SESSION_SECRET={secrets.token_urlsafe(48)}"]
    if "--selfhost" in argv:
        from tickwise.auth import hash_password
        first = getpass.getpass("Owner password (12+ characters): ", stream=sys.stderr)
        if first != getpass.getpass("Repeat it: ", stream=sys.stderr):
            sys.exit("The passwords did not match; nothing was written.")
        try:
            lines.append(f"TICKWISE_ADMIN_PASSWORD_HASH={hash_password(first)}")
        except ValueError as exc:
            sys.exit(f"Password not accepted: {exc}")
        lines += ["TICKWISE_MODE=selfhost", "TICKWISE_LIVE_TRADING_ENABLED=false"]
    else:
        lines += ["TICKWISE_MODE=hosted"]
    print("\n".join(lines))


if __name__ == "__main__":
    main(sys.argv[1:])
