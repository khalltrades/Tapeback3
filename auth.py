"""Passwords and login sessions."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
from collections import defaultdict, deque

from fastapi import Request
from itsdangerous import BadSignature, URLSafeTimedSerializer

from . import config

COOKIE = "tb_session"
MAX_AGE = 60 * 60 * 24 * 30
_signer = URLSafeTimedSerializer(config.SECRET_KEY, salt="session")


def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, salt_b64, dk_b64 = stored.split("$")
        salt, dk = base64.b64decode(salt_b64), base64.b64decode(dk_b64)
    except ValueError:
        return False
    test = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=len(dk))
    return hmac.compare_digest(test, dk)


def make_session(user_id: int) -> str:
    return _signer.dumps({"uid": user_id})


def read_session(request: Request) -> int | None:
    raw = request.cookies.get(COOKIE)
    if not raw:
        return None
    try:
        return int(_signer.loads(raw, max_age=MAX_AGE)["uid"])
    except (BadSignature, KeyError, ValueError, TypeError):
        return None


def set_login(response, user_id: int) -> None:
    response.set_cookie(COOKIE, make_session(user_id), max_age=MAX_AGE, httponly=True,
                        samesite="lax", secure=config.SECURE_COOKIES)


def clear_login(response) -> None:
    response.delete_cookie(COOKIE)


class RateLimiter:
    """Tiny in-memory limiter (per process). Good enough for login brute force."""

    def __init__(self, limit: int, window_s: int):
        self.limit, self.window = limit, window_s
        self.hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.time()
        q = self.hits[key]
        while q and q[0] < now - self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True


login_limiter = RateLimiter(10, 300)
mcp_limiter = RateLimiter(120, 60)
