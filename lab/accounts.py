"""Local dashboard sessions and MongoDB portfolio storage."""
import hashlib
import hmac
import math
import os
import re
import secrets
import time
from functools import lru_cache
from datetime import timedelta
from pathlib import Path
from threading import Lock

from pymongo import MongoClient
from pymongo.errors import PyMongoError

from . import hosted_state

ROOT = Path(__file__).resolve().parents[1]
SESSION_SECONDS = 8 * 3600
COOKIE = "market_lab_session"
LISTS = ("holdings", "long", "income", "watchlist")
SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9_&-]{0,23}")
_sessions = {}
_lock = Lock()


def setting(name, default=""):
    if name in os.environ:
        return os.environ[name]
    for filename in (".env.local", ".env"):
        path = ROOT / filename
        if path.is_file():
            for line in path.read_text().splitlines():
                key, sep, value = line.strip().removeprefix("export ").partition("=")
                if sep and key.strip() == name:
                    return value.strip().strip("'\x22")
    return default


def has_personal_space(username):
    return username == "rehman"


def owner_password_matches(password):
    stored = setting("MARKET_LAB_REHMAN_PASSWORD_HASH")
    try:
        salt, expected = (bytes.fromhex(value) for value in stored.split(":", 1))
    except ValueError:
        return False
    computed = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)
    return hmac.compare_digest(computed, expected)


def login(username, password):
    if not isinstance(username, str) or not isinstance(password, str):
        return None
    valid_name = hmac.compare_digest(username.encode(), setting("MARKET_LAB_USERNAME", "admin").encode())
    valid_password = hmac.compare_digest(password.encode(), setting("MARKET_LAB_PASSWORD", "admin").encode())
    allowed = owner_password_matches(password) if has_personal_space(username) else valid_name and valid_password
    if not allowed:
        return None
    token = secrets.token_urlsafe(32)
    if hosted_state.enabled():
        hosted_state.put("session:" + hosted_state.hash_token(token), username, SESSION_SECONDS)
        return token
    now = time.monotonic()
    with _lock:
        for old in [key for key, (_, expiry) in _sessions.items() if expiry <= now]:
            del _sessions[old]
        _sessions[token] = (username, now + SESSION_SECONDS)
    return token


def user(token):
    if hosted_state.enabled():
        return hosted_state.get("session:" + hosted_state.hash_token(token)) if token else None
    with _lock:
        record = _sessions.get(token)
        if record and record[1] > time.monotonic():
            return record[0]
    return None


def renew(token):
    if hosted_state.enabled():
        key = "session:" + hosted_state.hash_token(token)
        return bool(hosted_state.ephemeral().update_one(
            {"_id": key, "expires_at": {"$gt": hosted_state.utcnow()}},
            {"$set": {"expires_at": hosted_state.utcnow() + timedelta(seconds=SESSION_SECONDS)}},
        ).matched_count)
    with _lock:
        now = time.monotonic()
        record = _sessions.get(token)
        if not record or record[1] <= now:
            return False
        _sessions[token] = (record[0], now + SESSION_SECONDS)
        return True


def logout(token):
    if hosted_state.enabled():
        if token:
            hosted_state.delete("session:" + hosted_state.hash_token(token))
        return
    with _lock:
        _sessions.pop(token, None)


@lru_cache(maxsize=1)
def portfolios():
    uri = setting("MONGO_URI")
    if not uri:
        raise PyMongoError("MongoDB is not configured")
    client = MongoClient(uri, serverSelectionTimeoutMS=4500, timeoutMS=6000)
    return client.get_default_database(default="market_lab")["personal_portfolios"]


def load(username):
    doc = portfolios().find_one({"_id": username}, {"portfolio": 1})
    return doc["portfolio"] if doc else None


def save(username, payload):
    clean = {}
    for key in LISTS:
        symbols = payload.get(key, [])
        if (not isinstance(symbols, list) or len(symbols) > 12
                or any(not isinstance(s, str) or not SYMBOL.fullmatch(s) for s in symbols)):
            raise ValueError("Use up to 12 valid NSE symbols per list.")
        clean[key] = list(dict.fromkeys(symbols))
    positions = payload.get("positions", {})
    if not isinstance(positions, dict):
        raise ValueError("Invalid position details.")
    clean["positions"] = {}
    for symbol in clean["holdings"]:
        details = positions.get(symbol, {})
        if not isinstance(details, dict):
            raise ValueError("Invalid position details.")
        row = {}
        for field in ("shares", "cost", "stop"):
            if field not in details:
                continue
            value = details[field]
            if type(value) not in (int, float) or not 0 < value <= 10**12 or not math.isfinite(value):
                raise ValueError("Position values must be positive numbers.")
            if field == "shares" and value != int(value):
                raise ValueError("Share quantities must be whole numbers.")
            row[field] = value
        if row:
            clean["positions"][symbol] = row
    portfolios().update_one({"_id": username}, {"$set": {"portfolio": clean}}, upsert=True)
    return clean
