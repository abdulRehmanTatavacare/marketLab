"""MongoDB state shared by the hosted HTTP service and the feed worker."""
import hashlib
import os
import time
import sys
import zlib
import json
from base64 import urlsafe_b64encode
from datetime import datetime, timedelta, timezone
from functools import lru_cache


def enabled():
    return os.getenv("MARKET_LAB_HOSTED") == "1" or os.getenv("VERCEL") == "1" or any(flag in sys.argv for flag in ("--web", "--worker"))


def utcnow():
    return datetime.now(timezone.utc)


@lru_cache(maxsize=1)
def database():
    from .accounts import portfolios

    return portfolios().database


@lru_cache(maxsize=1)
def ephemeral():
    store = database()["market_lab_ephemeral"]
    store.create_index("expires_at", expireAfterSeconds=0)
    return store


def put(key, value, lifetime):
    ephemeral().replace_one({"_id": key}, {"_id": key, "value": value,
                            "expires_at": utcnow() + timedelta(seconds=lifetime)}, upsert=True)


def get(key, *, consume=False):
    query = {"_id": key, "expires_at": {"$gt": utcnow()}}
    row = ephemeral().find_one_and_delete(query) if consume else ephemeral().find_one(query)
    return row["value"] if row else None


def delete(key):
    ephemeral().delete_one({"_id": key})


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


@lru_cache(maxsize=1)
def cipher():
    from cryptography.fernet import Fernet

    from .accounts import setting

    password = setting("MARKET_LAB_PASSWORD")
    if password.strip() in {"", "admin"}:
        raise ValueError("Set a non-default MARKET_LAB_PASSWORD in both hosted services.")
    return Fernet(urlsafe_b64encode(hashlib.sha256(b"market-lab-oauth-v1:" + password.encode()).digest()))


def encode(value):
    encoded = json.dumps(value, default=str, separators=(",", ":"))
    if any(marker in encoded for marker in ("NaN", "Infinity")):
        encoded = json.dumps(json.loads(encoded, parse_constant=lambda _: None), separators=(",", ":"))
    return zlib.compress(encoded.encode(), level=3)


def decode(value):
    return json.loads(zlib.decompress(value))


def publish(name, value):
    database()["market_lab_snapshots"].replace_one({"_id": name}, {
        "_id": name, "updated_at": time.time(), "payload": encode(value),
    }, upsert=True)


def snapshot(name):
    row = database()["market_lab_snapshots"].find_one({"_id": name})
    return (row["updated_at"], decode(row["payload"])) if row else (None, None)
