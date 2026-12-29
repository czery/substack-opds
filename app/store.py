"""SQLite storage, password hashing and cookie encryption."""
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import time
from datetime import date, datetime, timedelta

from cryptography.fernet import Fernet, InvalidToken

from . import substack

DATA = os.environ.get("DATA_DIR", "data")
os.makedirs(DATA, mode=0o700, exist_ok=True)
DB = os.path.join(DATA, "app.db")

DEFAULT_DIGEST_SIZE = 10
MAX_DIGEST_SIZE = 30
DIGEST_RETENTION_DAYS = max(1, int(os.environ.get("DIGEST_RETENTION_DAYS", "7")))
_LEGACY_DIGEST_FILE_RE = re.compile(r"^digest_.+_(full|text)_\d{4}-\d{2}-\d{2}_[a-zA-Z0-9_-]+\.epub$")
_DIGEST_FILE_RE = re.compile(r"^digest_(.+)_(\d{4}-\d{2}-\d{2})_([a-zA-Z0-9_-]+)\.epub$")


def _load_keys():
    f, s = os.environ.get("FERNET_KEY"), os.environ.get("SECRET_KEY")
    if f and s:
        return f, s
    p = os.path.join(DATA, "keys.json")
    if os.path.exists(p):
        with open(p) as fh:
            d = json.load(fh)
    else:
        d = {
            "fernet": Fernet.generate_key().decode(),
            "secret": secrets.token_urlsafe(48),
        }
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(d, fh)
    return f or d["fernet"], s or d["secret"]


_F, SECRET = _load_keys()
fernet = Fernet(_F)


def _run(sql, args=()):
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    try:
        cur = c.execute(sql, args)
        rows = cur.fetchall()
        c.commit()
        return rows, cur.lastrowid
    finally:
        c.close()


def init():
    _run(
        """CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY,
            email TEXT UNIQUE NOT NULL,
            pw TEXT NOT NULL,
            opds_token TEXT UNIQUE NOT NULL,
            sync_token TEXT UNIQUE NOT NULL,
            cookie_enc BLOB,
            cookie_at INTEGER,
            created INTEGER NOT NULL)"""
    )
    cols = [r["name"] for r in _run("PRAGMA table_info(users)")[0]]
    if "feeds" not in cols:  # migration for existing databases
        _run("ALTER TABLE users ADD COLUMN feeds TEXT")
    if "author_prefix" not in cols:
        _run("ALTER TABLE users ADD COLUMN author_prefix TEXT")
    if "digest_size" not in cols:
        _run("ALTER TABLE users ADD COLUMN digest_size INTEGER")
    os.makedirs(os.path.join(DATA, "cache"), exist_ok=True)


def _default_feeds() -> list[dict]:
    return [{**f, "limit": substack.DEFAULT_LIMIT, "enabled": True} for f in substack.DEFAULT_FEEDS]


def get_feeds(uid: int) -> list[dict]:
    """Catalogs of a user. Without custom settings the default catalogs apply."""
    u = get_user(uid)
    raw = u["feeds"] if u else None
    if raw is None:
        return _default_feeds()
    try:
        out = []
        for f in json.loads(raw):
            out.append({
                "key": str(f["key"]), "name": str(f["name"]), "path": str(f["path"]),
                "limit": max(1, min(substack.MAX_LIMIT, int(f.get("limit", substack.DEFAULT_LIMIT)))),
                "enabled": bool(f.get("enabled", True)),
            })
        return out
    except (ValueError, KeyError, TypeError):
        return _default_feeds()


def set_feeds(uid: int, feeds: list[dict] | None):
    """None resets to the default catalogs."""
    _run("UPDATE users SET feeds=? WHERE id=?", (None if feeds is None else json.dumps(feeds), uid))


def set_author_prefix(uid: int, prefix: str):
    _run("UPDATE users SET author_prefix=? WHERE id=?", (prefix or None, uid))


def get_digest_size(u) -> int:
    raw = u["digest_size"] if (u is not None and "digest_size" in u.keys()) else None
    try:
        val = int(raw) if raw is not None else DEFAULT_DIGEST_SIZE
    except (TypeError, ValueError):
        val = DEFAULT_DIGEST_SIZE
    return max(1, min(MAX_DIGEST_SIZE, val))


def set_digest_size(uid: int, size: int):
    clamped = max(1, min(MAX_DIGEST_SIZE, int(size)))
    _run("UPDATE users SET digest_size=? WHERE id=?", (clamped, uid))


def list_active_users():
    rows, _ = _run("SELECT * FROM users WHERE cookie_enc IS NOT NULL ORDER BY id")
    return rows


def _hash(pw: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return salt.hex() + "$" + h.hex()


def _check(pw: str, stored: str) -> bool:
    salt, h = stored.split("$")
    return hmac.compare_digest(_hash(pw, bytes.fromhex(salt)), stored)


def create_user(email: str, pw: str):
    try:
        _, uid = _run(
            "INSERT INTO users(email,pw,opds_token,sync_token,created) VALUES(?,?,?,?,?)",
            (email, _hash(pw), secrets.token_urlsafe(24), secrets.token_urlsafe(24), int(time.time())),
        )
        return uid
    except sqlite3.IntegrityError:
        return None


_DUMMY = _hash("dummy")


def verify_user(email: str, pw: str):
    rows, _ = _run("SELECT * FROM users WHERE email=?", (email,))
    if not rows:
        _check(pw, _DUMMY)  # same runtime, no user-enumeration timing
        return None
    return rows[0] if _check(pw, rows[0]["pw"]) else None


def get_user(uid: int):
    rows, _ = _run("SELECT * FROM users WHERE id=?", (uid,))
    return rows[0] if rows else None


def user_by_token(col: str, token: str):
    assert col in ("opds_token", "sync_token")
    rows, _ = _run(f"SELECT * FROM users WHERE {col}=?", (token,))
    return rows[0] if rows else None


def rotate_tokens(uid: int):
    _run(
        "UPDATE users SET opds_token=?, sync_token=? WHERE id=?",
        (secrets.token_urlsafe(24), secrets.token_urlsafe(24), uid),
    )


def set_cookie(uid: int, cookie: str | None):
    enc = fernet.encrypt(cookie.encode()) if cookie else None
    _run(
        "UPDATE users SET cookie_enc=?, cookie_at=? WHERE id=?",
        (enc, int(time.time()) if cookie else None, uid),
    )


def get_cookie(uid: int) -> str | None:
    u = get_user(uid)
    if not u or not u["cookie_enc"]:
        return None
    try:
        return fernet.decrypt(bytes(u["cookie_enc"])).decode()
    except InvalidToken:
        return None


def cache_dir(uid: int) -> str:
    d = os.path.join(DATA, "cache", str(uid))
    os.makedirs(d, exist_ok=True)
    return d


def _safe_key(key: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", str(key))[:64] or "feed"


def _write_json_atomic(path: str, payload: dict):
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    os.replace(tmp, path)


def feed_cache_path(uid: int, key: str) -> str:
    return os.path.join(cache_dir(uid), f"feed_{_safe_key(key)}.json")


def read_feed_cache(uid: int, key: str, expected_path: str, expected_limit: int) -> tuple[float, list[dict]] | None:
    p = feed_cache_path(uid, key)
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("path") != expected_path or int(data.get("limit", -1)) != int(expected_limit):
            return None
        ts = float(data["ts"])
        posts = data["posts"]
        if not isinstance(posts, list):
            return None
        return ts, posts
    except (OSError, ValueError, KeyError, TypeError):
        return None


def write_feed_cache(uid: int, key: str, path: str, limit: int, posts: list[dict]) -> float:
    ts = time.time()
    _write_json_atomic(feed_cache_path(uid, key), {
        "ts": ts,
        "path": path,
        "limit": int(limit),
        "posts": posts,
    })
    return ts


def clear_feed_caches(uid: int):
    d = cache_dir(uid)
    for f in os.listdir(d):
        if f.startswith("feed_") and f.endswith(".json"):
            try:
                os.remove(os.path.join(d, f))
            except OSError:
                pass


def post_json_path(uid: int, pid: int) -> str:
    return os.path.join(cache_dir(uid), f"post_{int(pid)}.json")


def read_post_json(uid: int, pid: int) -> dict | None:
    p = post_json_path(uid, pid)
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_post_json(uid: int, pid: int, post: dict):
    _write_json_atomic(post_json_path(uid, pid), post)


def _digest_cutoff_date(days: int = DIGEST_RETENTION_DAYS) -> date:
    today = datetime.now().astimezone().date()
    return today - timedelta(days=max(1, int(days)) - 1)


def _parse_digest_filename(name: str) -> tuple[str, str, str] | None:
    if _LEGACY_DIGEST_FILE_RE.match(name):
        return None
    m = _DIGEST_FILE_RE.match(name)
    if not m:
        return None
    key, date_str, sig = m.groups()
    try:
        date.fromisoformat(date_str)
    except ValueError:
        return None
    return key, date_str, sig


def digest_cache_path(uid: int, key: str, date_str: str, sig: str) -> str:
    safe_date = _safe_key(date_str)
    safe_sig = _safe_key(sig)
    return os.path.join(cache_dir(uid), f"digest_{_safe_key(key)}_{safe_date}_{safe_sig}.epub")


def cleanup_old_digests(uid: int, key: str, date_str: str, keep_path: str):
    d = cache_dir(uid)
    prefix = f"digest_{_safe_key(key)}_{_safe_key(date_str)}_"
    keep_name = os.path.basename(keep_path)
    for f in os.listdir(d):
        if f.startswith(prefix) and f.endswith(".epub") and f != keep_name:
            try:
                os.remove(os.path.join(d, f))
            except OSError:
                pass


def purge_expired_digests(uid: int | None = None, days: int = DIGEST_RETENTION_DAYS):
    cutoff = _digest_cutoff_date(days)
    if uid is not None:
        dirs = [cache_dir(uid)]
    else:
        root = os.path.join(DATA, "cache")
        if not os.path.isdir(root):
            return
        dirs = [
            os.path.join(root, name)
            for name in os.listdir(root)
            if os.path.isdir(os.path.join(root, name))
        ]
    for d in dirs:
        try:
            files = os.listdir(d)
        except OSError:
            continue
        for f in files:
            if _LEGACY_DIGEST_FILE_RE.match(f):
                try:
                    os.remove(os.path.join(d, f))
                except OSError:
                    pass
                continue
            parsed = _parse_digest_filename(f)
            if not parsed:
                continue
            _, date_str, _ = parsed
            if date.fromisoformat(date_str) < cutoff:
                try:
                    os.remove(os.path.join(d, f))
                except OSError:
                    pass


def list_daily_digests(uid: int, days: int = DIGEST_RETENTION_DAYS) -> list[dict]:
    d = cache_dir(uid)
    cutoff = _digest_cutoff_date(days)
    out: list[dict] = []
    for f in os.listdir(d):
        parsed = _parse_digest_filename(f)
        if not parsed:
            continue
        key, date_str, sig = parsed
        if date.fromisoformat(date_str) < cutoff:
            continue
        p = os.path.join(d, f)
        try:
            st = os.stat(p)
        except OSError:
            continue
        out.append({
            "key": key,
            "date": date_str,
            "sig": sig,
            "path": p,
            "size": st.st_size,
            "mtime": st.st_mtime,
        })
    out.sort(key=lambda item: (item["date"], item["mtime"]), reverse=True)
    out.sort(key=lambda item: (item["date"], item["key"]), reverse=True)
    return out


def find_daily_digest(uid: int, key: str, date_str: str) -> str | None:
    d = cache_dir(uid)
    prefix = f"digest_{_safe_key(key)}_{_safe_key(date_str)}_"
    matches: list[tuple[float, str]] = []
    for f in os.listdir(d):
        if f.startswith(prefix) and f.endswith(".epub"):
            p = os.path.join(d, f)
            try:
                matches.append((os.path.getmtime(p), p))
            except OSError:
                continue
    if not matches:
        return None
    matches.sort(reverse=True)
    return matches[0][1]


def clear_user_epubs(uid: int, only_digests: bool = False):
    d = cache_dir(uid)
    for f in os.listdir(d):
        if not f.endswith(".epub"):
            continue
        if only_digests and not f.startswith("digest_"):
            continue
        try:
            os.remove(os.path.join(d, f))
        except OSError:
            pass


def delete_user(uid: int):
    _run("DELETE FROM users WHERE id=?", (uid,))
    shutil.rmtree(os.path.join(DATA, "cache", str(uid)), ignore_errors=True)


def purge_cache(days: int = 30):
    root = os.path.join(DATA, "cache")
    limit = time.time() - days * 86400
    for dp, _, files in os.walk(root):
        for f in files:
            if f.endswith(".tmp"):
                continue
            p = os.path.join(dp, f)
            try:
                if os.path.getmtime(p) < limit:
                    os.remove(p)
            except OSError:
                pass
    purge_expired_digests()
