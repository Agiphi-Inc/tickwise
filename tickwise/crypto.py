"""Encryption of tenant secrets at rest (Kalshi private keys, Slack tokens, webhooks).

Fernet (AES-128-CBC + HMAC-SHA256) with one platform master key. The key comes from the
environment or the data dir's .env, never from the database, so a copy of the database
alone reveals no secret. Rotating the master key: decrypt with the old key and re-encrypt
with the new one (`rotate`).
"""
from cryptography.fernet import Fernet, InvalidToken


class SecretBox:
    def __init__(self, master_key: str):
        if not master_key:
            raise ValueError("TICKWISE_MASTER_KEY is not set")
        self._fernet = Fernet(master_key.encode("ascii") if isinstance(master_key, str) else master_key)

    def seal(self, plaintext: str) -> str:
        return self._fernet.encrypt(str(plaintext).encode("utf-8")).decode("ascii")

    def open(self, token: str) -> str:
        try:
            return self._fernet.decrypt(str(token).encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError("secret could not be decrypted with this master key") from exc

    @staticmethod
    def new_key() -> str:
        return Fernet.generate_key().decode("ascii")

    def rotate(self, token: str, new_box: "SecretBox") -> str:
        return new_box.seal(self.open(token))


def mask(value: str, keep: int = 4) -> str:
    """Show only the last few characters of an identifier (never use on a secret)."""
    value = str(value or "")
    return ("•" * max(0, min(8, len(value) - keep))) + value[-keep:] if value else ""
