"""OAuth authorization for the local dashboard's read-only feed."""
import json
import os
import secrets
import threading
import time
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import urllib3

from . import hosted_state

CALLBACK = "/auth/upstox/callback"
BASE = "https://api.upstox.com/v2/login/authorization"
ROOT = Path(__file__).resolve().parent.parent
LOCK = threading.Lock()
IST = ZoneInfo("Asia/Kolkata")
_pending = None
_session = None


HTTP = urllib3.PoolManager()


def settings():
    values = {}
    names = ("UPSTOX_API_KEY", "UPSTOX_API_SECRET", "UPSTOX_REDIRECT_URI")
    for path in (ROOT / ".env", ROOT / ".env.local"):
        if path.is_file():
            for line in path.read_text().splitlines():
                name, sep, value = line.strip().removeprefix("export ").partition("=")
                if sep and name.strip() in names:
                    values[name.strip()] = value.strip().strip("'\x22")
    key, secret, redirect = (os.getenv(name, values.get(name, "")).strip() for name in names)
    parsed = urlsplit(redirect)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.netloc != parsed.hostname
            or parsed.path != CALLBACK or parsed.query or parsed.fragment):
        raise ValueError("Configure UPSTOX_REDIRECT_URI with the registered HTTPS callback.")
    return key, secret, redirect


def start():
    global _pending
    key, secret, redirect = settings()
    if not key or not secret:
        raise ValueError("Configure the Upstox app key and secret.")
    state = secrets.token_urlsafe(32)
    if hosted_state.enabled():
        hosted_state.put("oauth-state:" + hosted_state.hash_token(state), redirect, 600)
    else:
        with LOCK:
            _pending = (state, time.monotonic() + 600, key, secret, redirect)
    return BASE + "/dialog?" + urlencode({
        "client_id": key, "redirect_uri": redirect, "response_type": "code", "state": state,
    })


def complete(host, query):
    global _pending, _session
    try:
        key, secret, redirect = settings()
    except ValueError:
        return "Upstox callback is unavailable.", 503
    if host != urlsplit(redirect).netloc:
        return "Use the registered Upstox callback domain.", 404
    state = query.get("state", "")
    invalid = "Missing, expired, or invalid sign-in state. Start again from Market Lab."
    if not state or len(state) > 128 or not state.isascii():
        return invalid, 400
    if hosted_state.enabled():
        saved = hosted_state.get("oauth-state:" + hosted_state.hash_token(state), consume=True)
        if saved != redirect:
            return invalid, 400
    else:
        with LOCK:
            pending = _pending
            if (not pending or pending[1] <= time.monotonic()
                    or not secrets.compare_digest(state, pending[0]) or pending[4] != redirect):
                return invalid, 400
            _pending = None
        key, secret = pending[2:4]
    code = query.get("code", "")
    if not code or len(code) > 4096 or query.get("error"):
        return "Upstox did not return an authorization code. Start again from Market Lab.", 400
    body = urlencode({
        "code": code, "client_id": key, "client_secret": secret,
        "redirect_uri": redirect, "grant_type": "authorization_code",
    }).encode()
    try:
        response = HTTP.request(
            "POST", BASE + "/token", body=body, retries=False, redirect=False, timeout=10,
            headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
        )
        if response.status != 200:
            return f"Upstox token exchange returned HTTP {response.status}. Start again from Market Lab.", 502
        token = json.loads(response.data)["access_token"]
        if not isinstance(token, str) or not token:
            raise ValueError("Invalid access token")
    except (urllib3.exceptions.HTTPError, OSError, ValueError, TypeError, KeyError):
        return "Upstox token exchange failed. Check broker connectivity and start again from Market Lab.", 502
    now = datetime.now(IST)
    expiry = datetime.combine(now.date(), clock_time(3, 30), IST)
    if now >= expiry:
        expiry += timedelta(days=1)
    if hosted_state.enabled():
        encrypted = hosted_state.cipher().encrypt(token.encode())
        hosted_state.put("upstox-oauth", encrypted, (expiry - now).total_seconds())
    else:
        with LOCK:
            _session = (token, expiry)
    return "Upstox sign-in succeeded. Return to Market Lab.", 200


def access_token():
    if hosted_state.enabled():
        from cryptography.fernet import InvalidToken
        from pymongo.errors import PyMongoError

        try:
            encrypted = hosted_state.get("upstox-oauth")
            return hosted_state.cipher().decrypt(encrypted).decode() if encrypted else None
        except (InvalidToken, PyMongoError):
            return None
    with LOCK:
        if _session and datetime.now(IST) < _session[1]:
            return _session[0]
    return ""
