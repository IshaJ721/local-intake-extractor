"""Minimal local login with idle session timeout.

Users are defined in users.json as {"username": {"salt": hex, "hash": hex, "role": "..."}}.
Create them with: python -m scripts.add_user <username> [--role reviewer]
"""
import hashlib
import hmac
import json
import secrets
import time

from . import config, store

USERS_FILE = config.BASE_DIR / "users.json"
# Sessions are kept in the database so a restart doesn't sign everyone out. Only a SHA-256 of the
# token is stored: someone with a copy of the database can't use it to sign in.


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def hash_password(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def _load_users() -> dict:
    if not USERS_FILE.exists():
        return {}
    return json.loads(USERS_FILE.read_text())


def has_users() -> bool:
    return bool(_load_users())


def login(username: str, password: str) -> str | None:
    user = _load_users().get(username)
    if not user:
        hash_password(password, b"0" * 16)  # equalize timing
        return None
    candidate = hash_password(password, bytes.fromhex(user["salt"]))
    if not hmac.compare_digest(candidate, user["hash"]):
        return None
    token = secrets.token_urlsafe(32)
    now = time.time()
    with store._lock, store._connect() as conn:
        conn.execute("DELETE FROM sessions WHERE last_seen < ?", (now - config.SESSION_TTL_S,))
        conn.execute("INSERT INTO sessions (token_hash, user, role, last_seen) VALUES (?,?,?,?)",
                     (_h(token), username, user.get("role", "reviewer"), now))
    return token


def session(token: str | None) -> dict | None:
    if not token:
        return None
    now = time.time()
    with store._lock, store._connect() as conn:
        r = conn.execute("SELECT user, role, last_seen FROM sessions WHERE token_hash = ?", (_h(token),)).fetchone()
        if not r:
            return None
        if now - r["last_seen"] > config.SESSION_TTL_S:  # idle too long
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_h(token),))
            return None
        conn.execute("UPDATE sessions SET last_seen = ? WHERE token_hash = ?", (now, _h(token)))
    return {"user": r["user"], "role": r["role"], "last_seen": now}


def logout(token: str | None) -> None:
    if token:
        with store._lock, store._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_h(token),))
