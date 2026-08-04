"""
core/auth.py — lightweight username/password auth + per-day usage quota.

This implementation now uses MongoDB for users, usage, and session storage.
Set MONGO_URI and MONGO_DB in .env or the environment before running the app.
"""

import os
from dotenv import load_dotenv
load_dotenv()
import time
import hashlib
import secrets
import threading
from datetime import datetime, timezone
from pymongo import MongoClient

MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB = os.getenv("MONGO_DB", "video_agent")
USERS_COLLECTION = "users"
USAGE_COLLECTION = "usage"
SESSIONS_COLLECTION = "sessions"

# How many videos a single user may submit for transcription per UTC day.
DAILY_VIDEO_LIMIT = int(os.getenv("DAILY_VIDEO_LIMIT", "2"))

_lock = threading.Lock()
_client = None


def _get_client():
    global _client
    if _client is None:
        _client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
    return _client


def _get_db():
    return _get_client()[MONGO_DB]


# ── Password hashing ──────────────────────────────────────────────────────
def _hash_password(password: str, salt: str = None) -> tuple:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.sha256((salt + password).encode("utf-8")).hexdigest()
    return digest, salt


# ── Users ──────────────────────────────────────────────────────────────────
def _normalize_username(username: str) -> str:
    return (username or "").strip().lower()


def _session_db():
    return _get_db()[SESSIONS_COLLECTION]


def _users_db():
    return _get_db()[USERS_COLLECTION]


def _usage_db():
    return _get_db()[USAGE_COLLECTION]


def signup(username: str, password: str) -> tuple:
    """Create a new account and return (token, username)."""
    username = _normalize_username(username)
    password = password or ""

    if not username or len(username) < 3:
        raise ValueError("Username must be at least 3 characters.")
    if not password or len(password) < 6:
        raise ValueError("Password must be at least 6 characters.")

    with _lock:
        users = _users_db()
        if users.find_one({"username": username}):
            raise ValueError("That username is already taken.")

        password_hash, salt = _hash_password(password)
        users.insert_one({
            "username": username,
            "password_hash": password_hash,
            "salt": salt,
            "created_at": time.time(),
        })

    token = secrets.token_hex(24)
    _session_db().insert_one({
        "token": token,
        "username": username,
        "created_at": time.time(),
    })
    return token, username


def login(username: str, password: str) -> tuple:
    """Validate credentials and return (token, username)."""
    username = _normalize_username(username)
    password = password or ""

    users = _users_db()
    user = users.find_one({"username": username})
    if not user:
        raise ValueError("Invalid username or password.")

    digest, _ = _hash_password(password, user["salt"])
    if not secrets.compare_digest(digest, user["password_hash"]):
        raise ValueError("Invalid username or password.")

    token = secrets.token_hex(24)
    _session_db().insert_one({
        "token": token,
        "username": username,
        "created_at": time.time(),
    })
    return token, username


def logout(token: str) -> None:
    if not token:
        return
    _session_db().delete_one({"token": token})


def get_username_from_token(token: str):
    if not token:
        return None
    session = _session_db().find_one({"token": token})
    return session.get("username") if session else None


# ── Daily usage quota ────────────────────────────────────────────────────
def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def get_quota_status(username: str) -> dict:
    with _lock:
        usage_coll = _usage_db()
        today = _today()
        entry = usage_coll.find_one({"username": username})
        if not entry or entry.get("date") != today:
            usage_coll.update_one(
                {"username": username},
                {"$set": {"date": today, "count": 0}},
                upsert=True,
            )
            entry = usage_coll.find_one({"username": username})

    used = entry["count"]
    return {
        "used": used,
        "limit": DAILY_VIDEO_LIMIT,
        "remaining": max(0, DAILY_VIDEO_LIMIT - used),
        "date": entry["date"],
    }


def can_process(username: str) -> bool:
    return get_quota_status(username)["remaining"] > 0


def record_usage(username: str) -> dict:
    """Increment today's usage counter and return the updated quota status."""
    with _lock:
        usage_coll = _usage_db()
        today = _today()
        usage_coll.update_one(
            {"username": username, "date": today},
            {
                "$inc": {"count": 1},
                "$setOnInsert": {"username": username, "date": today},
            },
            upsert=True,
        )
    return get_quota_status(username)
