"""Small signed-cookie gate shared by HTTP and WebSocket connections."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from collections import defaultdict, deque
from urllib.parse import urlsplit

from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, RedirectResponse

from app.config import settings

COOKIE = "anhome_admin"
SESSION_SECONDS = 12 * 60 * 60
login_failures: dict[str, deque[float]] = defaultdict(deque)


def session_key() -> bytes:
    return hmac.digest(
        (settings.dashboard_session_secret or settings.dashboard_admin_password).encode(),
        ("anhome-admin-v1:" + settings.dashboard_admin_username + ":" + settings.dashboard_admin_password).encode(),
        "sha256",
    )


def issue_session() -> str:
    payload = base64.urlsafe_b64encode(json.dumps({
        "user": settings.dashboard_admin_username, "expires": int(time.time()) + SESSION_SECONDS,
    }).encode()).decode().rstrip("=")
    return payload + "." + hmac.digest(session_key(), payload.encode(), "sha256").hex()


def authenticated(connection: HTTPConnection) -> bool:
    token = connection.cookies.get(COOKIE, "")
    try:
        payload, signature = token.split(".")
        expected = hmac.digest(session_key(), payload.encode(), "sha256").hex()
        if not hmac.compare_digest(signature, expected):
            return False
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return data["user"] == settings.dashboard_admin_username and time.time() < data["expires"]
    except (ValueError, KeyError, TypeError, UnicodeError):
        return False


def valid_credentials(username: str, password: str) -> bool:
    # Fixed-size digests also support non-ASCII passwords and compare both fields.
    user_ok = hmac.compare_digest(hashlib.sha256(username.encode()).digest(),
                                  hashlib.sha256(settings.dashboard_admin_username.encode()).digest())
    password_ok = hmac.compare_digest(hashlib.sha256(password.encode()).digest(),
                                      hashlib.sha256(settings.dashboard_admin_password.encode()).digest())
    return user_ok & password_ok


def rate_limited(ip: str) -> bool:
    now = time.monotonic()
    for key in list(login_failures):
        values = login_failures[key]
        while values and values[0] < now - 300:
            values.popleft()
        if not values:
            del login_failures[key]
    return len(login_failures.get(ip, ())) >= 10 or (ip not in login_failures and len(login_failures) >= 4096)


def same_origin(connection: HTTPConnection) -> bool:
    origin = connection.headers.get("origin")
    if not origin:
        return connection.headers.get("sec-fetch-site") != "cross-site"
    expected = settings.public_base_url or str(connection.base_url)
    expected = expected.replace("wss://", "https://", 1).replace("ws://", "http://", 1)
    try:
        actual_url, expected_url = urlsplit(origin), urlsplit(expected)
        return actual_url.scheme in {"http", "https"} and (
            actual_url.scheme, actual_url.netloc
        ) == (expected_url.scheme, expected_url.netloc)
    except ValueError:
        return False


class AdminAuthMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            return await self.app(scope, receive, send)
        connection = HTTPConnection(scope)
        path = scope["path"]
        public = scope["type"] == "http" and (
            path in {"/login", "/webhook/facebook"}
            or (path == "/api/health" and scope["method"] == "GET")
        )
        unsafe = scope["type"] == "websocket" or scope.get("method") not in {"GET", "HEAD", "OPTIONS"}
        if settings.dashboard_admin_password and not public:
            if not authenticated(connection):
                if scope["type"] == "websocket":
                    return await send({"type": "websocket.close", "code": 1008})
                response = JSONResponse({"detail": "Unauthorized"}, 401) if path.startswith('/api/') else RedirectResponse('/login', 303)
                return await response(scope, receive, send)
            if unsafe and not same_origin(connection):
                if scope["type"] == "websocket":
                    return await send({"type": "websocket.close", "code": 1008})
                return await JSONResponse({"detail": "Origin rejected"}, 403)(scope, receive, send)
        # Fail closed if a cloud deployment accidentally starts without a password.
        if not public and not settings.dashboard_admin_password and (settings.in_docker or settings.public_base_url):
            if scope["type"] == "websocket":
                return await send({"type": "websocket.close", "code": 1008})
            return await JSONResponse({"detail": "Cloud admin password is required"}, 503)(scope, receive, send)

        async def secure_headers(message):
            if message["type"] == "http.response.start" and settings.dashboard_admin_password:
                headers = list(message.get("headers", []))
                headers.extend([(b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff"),
                                (b"referrer-policy", b"same-origin")])
                message["headers"] = headers
            await send(message)

        return await self.app(scope, receive, secure_headers)
