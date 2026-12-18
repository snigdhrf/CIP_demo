"""Signed login tokens (JWT, HS256) and password hashing, standard library only.

Token kinds (claim ``knd``):
- ``tenant``   a tenant user: ``tid`` (tenant id), ``sub`` (user id), ``rol`` (admin|operator|viewer), ``ver``.
- ``platform`` a platform user (Tenant Admin console): ``sub``, ``rol`` (tenant_admin), ``ver``.
- ``gateway``  a plant gateway pushing readings: ``tid``, ``ver`` (the tenant's gateway_key).

``ver`` is checked against the database on every request, so disabling a user, resetting a password or
regenerating gateway tokens revokes the old tokens at once.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time

ALGORITHM = {'alg': 'HS256', 'typ': 'JWT'}
SESSION_SECONDS = 12 * 3600
GATEWAY_SECONDS = 365 * 24 * 3600
DEV_SECRET = 'dev-only-change-me-jwt-secret'


class TokenError(Exception):
    pass


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


class Signer:
    def __init__(self, secret: str):
        if not secret or len(secret) < 16:
            raise ValueError('JWT_SECRET must be at least 16 characters')
        self.key = secret.encode('utf-8')

    def sign(self, claims: dict, seconds: int = SESSION_SECONDS) -> str:
        now = int(time.time())
        payload = {**claims, 'iat': now, 'exp': now + seconds, 'jti': secrets.token_hex(8)}
        head = _b64(json.dumps(ALGORITHM, separators=(',', ':')).encode())
        body = _b64(json.dumps(payload, separators=(',', ':')).encode())
        mac = hmac.new(self.key, f'{head}.{body}'.encode('ascii'), hashlib.sha256).digest()
        return f'{head}.{body}.{_b64(mac)}'

    def verify(self, token: str) -> dict:
        try:
            head, body, mac = token.split('.')
            header = json.loads(_unb64(head))
        except (ValueError, json.JSONDecodeError):
            raise TokenError('Malformed token') from None
        if header != ALGORITHM:   # only HS256: rejects alg=none and algorithm confusion
            raise TokenError('Unsupported token algorithm')
        expected = hmac.new(self.key, f'{head}.{body}'.encode('ascii'), hashlib.sha256).digest()
        try:
            given = _unb64(mac)
        except ValueError:
            raise TokenError('Malformed token') from None
        if not hmac.compare_digest(expected, given):
            raise TokenError('Bad signature')
        try:
            claims = json.loads(_unb64(body))
        except (ValueError, json.JSONDecodeError):
            raise TokenError('Malformed token') from None
        if not isinstance(claims, dict) or int(claims.get('exp', 0)) < time.time():
            raise TokenError('Token expired')
        return claims


# ------------------------------------------------------------ passwords (scrypt)
_N, _R, _P = 2 ** 14, 8, 1
MIN_PASSWORD = 6


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode('utf-8'), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f'scrypt${_N}${_R}${_P}${_b64(salt)}${_b64(digest)}'


def check_password(password: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt, digest = stored.split('$')
        if kind != 'scrypt':
            return False
        got = hashlib.scrypt(password.encode('utf-8'), salt=_unb64(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(_unb64(digest)))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, _unb64(digest))


# A fixed hash so a login for an unknown user costs the same time as a wrong password.
_DUMMY_HASH = hash_password(secrets.token_hex(8))


def burn_time(password: str) -> None:
    check_password(password, _DUMMY_HASH)


class LoginThrottle:
    """At most ``limit`` failed sign-ins per (scope, client address, username) in ``window`` seconds."""

    def __init__(self, limit: int = 10, window: float = 900):
        self.limit, self.window = limit, window
        self.failures: dict[tuple, list[float]] = {}
        self.lock = threading.Lock()

    def _recent(self, key, now):
        return [t for t in self.failures.get(key, []) if now - t < self.window]

    def blocked(self, key) -> bool:
        with self.lock:
            now = time.monotonic()
            recent = self._recent(key, now)
            self.failures[key] = recent
            return len(recent) >= self.limit

    def failed(self, key) -> None:
        with self.lock:
            now = time.monotonic()
            self.failures[key] = [*self._recent(key, now), now]

    def succeeded(self, key) -> None:
        with self.lock:
            self.failures.pop(key, None)
