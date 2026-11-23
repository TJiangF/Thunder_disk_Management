import base64
import hashlib
import hmac
import json
import time


def load_users(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _pbkdf2(password, salt):
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), 150000
    ).hex()


def verify_admin(email, password, users_file):
    users = load_users(users_file)
    user = users.get((email or "").strip().lower())
    if not user or user.get("role") != "admin":
        return False
    salt = user.get("salt") or ""
    stored = user.get("pw") or ""
    if not salt or not stored:
        return False
    try:
        return hmac.compare_digest(_pbkdf2(password or "", salt), stored)
    except Exception:
        return False


def make_session(email, secret, ttl=30 * 24 * 3600):
    email = (email or "").strip().lower()
    ts = int(time.time())
    payload = f"{email}|{ts}"
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    raw = f"{payload}|{sig}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def check_session(cookie_value, secret, users_file, ttl=30 * 24 * 3600):
    if not cookie_value or not secret:
        return False
    try:
        raw = base64.urlsafe_b64decode(cookie_value.encode("ascii")).decode("utf-8")
        email, ts, sig = raw.split("|", 2)
        if time.time() - int(ts) > ttl:
            return False
        expected = hmac.new(
            secret.encode("utf-8"), f"{email}|{ts}".encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return False
        users = load_users(users_file)
        user = users.get(email)
        return bool(user and user.get("role") == "admin")
    except Exception:
        return False
