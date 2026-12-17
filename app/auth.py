import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, StringConstraints
import sqlite3

from .db import connect

TOKEN_TTL = 24 * 3600
# Set SECRET_KEY in production; otherwise tokens are invalidated on every restart.
SECRET = (os.environ.get("SECRET_KEY") or secrets.token_hex(32)).encode()

router = APIRouter(prefix="/auth", tags=["auth"])

Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Password = Annotated[str, StringConstraints(min_length=8, max_length=200)]


class Credentials(BaseModel):
    username: Username
    password: Password


class LoginIn(BaseModel):
    username: str
    password: str


class UserOut(BaseModel):
    id: int
    username: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"


def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return salt.hex() + "$" + digest.hex()


def verify_password(password: str, stored: str) -> bool:
    salt_hex, _, digest_hex = stored.partition("$")
    expected = hash_password(password, bytes.fromhex(salt_hex)).partition("$")[2]
    return hmac.compare_digest(expected, digest_hex)


_DUMMY_HASH = hash_password("dummy-password")


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def make_token(user_id: int) -> str:
    payload = _b64(json.dumps({"sub": user_id, "exp": int(time.time()) + TOKEN_TTL}).encode())
    sig = _b64(hmac.new(SECRET, payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def read_token(token: str) -> Optional[int]:
    try:
        payload, sig = token.split(".")
        good = _b64(hmac.new(SECRET, payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, good):
            return None
        data = json.loads(_unb64(payload))
        if data["exp"] < time.time():
            return None
        return int(data["sub"])
    except (ValueError, KeyError, TypeError):
        return None


def current_user(authorization: Annotated[Optional[str], Header()] = None) -> int:
    unauthorized = HTTPException(401, "Not authenticated", headers={"WWW-Authenticate": "Bearer"})
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise unauthorized
    user_id = read_token(token.strip())
    if user_id is None:
        raise unauthorized
    with connect() as db:
        if db.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is None:
            raise unauthorized
    return user_id


CurrentUser = Annotated[int, Depends(current_user)]


def is_admin(user_id: int) -> bool:
    admin = os.environ.get("ADMIN_USERNAME")
    if not admin:
        return False
    with connect() as db:
        row = db.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    return row is not None and row["username"] == admin


def require_admin(user_id: CurrentUser) -> int:
    if not is_admin(user_id):
        raise HTTPException(403, "Admin only")
    return user_id


@router.post("/register", status_code=201, response_model=UserOut)
def register(body: Credentials):
    pw = hash_password(body.password)
    try:
        with connect() as db:
            cur = db.execute("INSERT INTO users (username, password_hash) VALUES (?, ?)", (body.username, pw))
            return {"id": cur.lastrowid, "username": body.username}
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Username already taken")


@router.post("/login", response_model=TokenOut)
def login(body: LoginIn):
    with connect() as db:
        row = db.execute("SELECT id, password_hash FROM users WHERE username = ?", (body.username.strip(),)).fetchone()
    ok = verify_password(body.password, row["password_hash"] if row else _DUMMY_HASH)
    if row is None or not ok:
        raise HTTPException(401, "Invalid username or password", headers={"WWW-Authenticate": "Bearer"})
    return {"access_token": make_token(row["id"]), "token_type": "bearer"}
