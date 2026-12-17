import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Optional

from fastapi import Depends, Header, HTTPException

from .db import get_db

SECRET_KEY = (os.environ.get("SECRET_KEY") or secrets.token_hex(32)).encode()
TOKEN_TTL_SECONDS = 24 * 3600

_SCRYPT = dict(n=2**14, r=8, p=1, dklen=32)


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return f"{salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    salt_hex, _, dk_hex = stored.partition("$")
    dk = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), **_SCRYPT)
    return hmac.compare_digest(dk, bytes.fromhex(dk_hex))


_DUMMY_HASH = hash_password("dummy")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign(msg: str) -> str:
    return _b64(hmac.new(SECRET_KEY, msg.encode(), hashlib.sha256).digest())


def create_token(user_id: int) -> str:
    payload = _b64(json.dumps({"sub": user_id, "exp": int(time.time()) + TOKEN_TTL_SECONDS}).encode())
    return f"{payload}.{_sign(payload)}"


def _user_id_from_token(token: str) -> Optional[int]:
    try:
        payload, _, sig = token.partition(".")
        if not hmac.compare_digest(sig, _sign(payload)):
            return None
        data = json.loads(_unb64(payload))
        if data["exp"] < time.time():
            return None
        uid = data["sub"]
        return uid if isinstance(uid, int) else None
    except Exception:
        return None


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )


def current_user_id(authorization: Optional[str] = Header(default=None)) -> int:
    if not authorization:
        raise _unauthorized()
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _unauthorized()
    uid = _user_id_from_token(token.strip())
    if uid is None:
        raise _unauthorized()
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM users WHERE id = ?", (uid,)).fetchone() is None:
            raise _unauthorized()
    return uid


def is_admin(user_id: int) -> bool:
    admin_username = os.environ.get("ADMIN_USERNAME")
    if not admin_username:
        return False
    with get_db() as conn:
        row = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    return row is not None and hmac.compare_digest(
        row["username"].encode(), admin_username.encode()
    )


def require_admin(user_id: int = Depends(current_user_id)) -> int:
    if not is_admin(user_id):
        raise HTTPException(status_code=403, detail="Admin only")
    return user_id
