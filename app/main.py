"""Substack -> OPDS: multi-user server with web interface, OPDS catalog and EPUB export."""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import html
import io
import json
import os
import re
import secrets
import time
import unicodedata
import zipfile
from pathlib import Path
from datetime import datetime, timezone

import httpx
from fastapi import FastAPI, Form, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.middleware.sessions import SessionMiddleware

from . import store, substack
from .epub import build_digest_epub, build_epub

REGISTRATION_OPEN = os.environ.get("REGISTRATION_OPEN", "1") == "1"
INVITE_CODE = os.environ.get("INVITE_CODE", "")
MAX_FEEDS = 12
SYNC_INTERVAL_SECONDS = max(60, int(os.environ.get("SYNC_INTERVAL_SECONDS", "21600")))
FEED_CACHE_TTL = max(60, int(os.environ.get("FEED_CACHE_TTL", "21600")))
PREFETCH_POSTS_PER_FEED = max(1, int(os.environ.get("PREFETCH_POSTS_PER_FEED", "10")))
SYNC_REQUEST_DELAY = max(0.0, float(os.environ.get("SYNC_REQUEST_DELAY", "5.0")))
SYNC_FEED_DELAY = max(0.0, float(os.environ.get("SYNC_FEED_DELAY", "8.0")))
OPDS_NAV = "application/atom+xml;profile=opds-catalog;kind=navigation"
OPDS_ACQ = "application/atom+xml;profile=opds-catalog;kind=acquisition"

_feed_cache: dict = {}
_attempts: dict = {}
_user_sync_locks: dict[int, asyncio.Lock] = {}
_digest_locks: dict[tuple[int, str, str, str], asyncio.Lock] = {}
_inflight_feeds: set[tuple[int, str]] = set()
_inflight_digests: set[tuple[int, str, str]] = set()
_sync_status: dict[int, dict] = {}
_bg_tasks: set[asyncio.Task] = set()
_last_purge_at: float = 0.0


def _user_lock(uid: int) -> asyncio.Lock:
    lock = _user_sync_locks.get(uid)
    if lock is None:
        lock = asyncio.Lock()
        _user_sync_locks[uid] = lock
    return lock


def _digest_lock(uid: int, key: str, mode: str, sig: str) -> asyncio.Lock:
    k = (uid, key, mode, sig)
    lock = _digest_locks.get(k)
    if lock is None:
        lock = asyncio.Lock()
        _digest_locks[k] = lock
    return lock


def _write_bytes_atomic(path: str, data: bytes):
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def _track_task(task: asyncio.Task) -> asyncio.Task:
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task


async def _background_sync_loop():
    global _last_purge_at
    await asyncio.sleep(5)
    while True:
        try:
            now = time.time()
            if now - _last_purge_at >= 86400:
                store.purge_cache()
                _last_purge_at = now
            for u in store.list_active_users():
                await sync_user(u["id"])
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            print(f"[sync] loop error: {type(ex).__name__}: {ex}", flush=True)
        await asyncio.sleep(SYNC_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _last_purge_at
    store.init()
    store.purge_cache()
    _last_purge_at = time.time()
    sync_task = None
    if os.environ.get("DISABLE_BACKGROUND_SYNC", "0") != "1":
        sync_task = asyncio.create_task(_background_sync_loop())
    try:
        yield
    finally:
        if sync_task:
            sync_task.cancel()
            try:
                await sync_task
            except asyncio.CancelledError:
                pass
        for t in list(_bg_tasks):
            t.cancel()
        if _bg_tasks:
            await asyncio.gather(*_bg_tasks, return_exceptions=True)


store.init()
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=store.SECRET,
    https_only=os.environ.get("HTTPS_ONLY", "1") == "1",
    same_site="lax",
    max_age=30 * 86400,
)


# ---------- Helpers ----------

def esc(s) -> str:
    return html.escape(str(s), quote=True)


def base(request: Request) -> str:
    return (os.environ.get("PUBLIC_URL") or str(request.base_url)).rstrip("/")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_str() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def throttle(request: Request, limit: int = 10, window: int = 600):
    ip = request.client.host if request.client else "?"
    t = time.time()
    hits = [x for x in _attempts.get(ip, []) if t - x < window]
    if len(hits) >= limit:
        raise HTTPException(429, "Too many attempts, please try again later.")
    hits.append(t)
    _attempts[ip] = hits


def slugify(s: str) -> str:
    s = s.translate(str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss"}))
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:50] or "artikel"


def clean_cookie(raw: str) -> str:
    raw = (raw or "").strip().strip('"')
    raw = re.sub(r"^substack\.sid=", "", raw)
    raw = raw.split(";")[0].strip()
    return raw if 20 <= len(raw) <= 4096 and not re.search(r"\s", raw) else ""


async def check_cookie(cookie: str) -> str:
    try:
        async with substack.SubstackClient(cookie) as c:
            await c.feed(substack.CHECK_PATH, 1)
        return "ok"
    except httpx.HTTPStatusError as e:
        return "invalid" if e.response.status_code in (401, 403) else "unknown"
    except Exception:
        return "unknown"


def _schedule_feed_refresh(uid: int, f: dict):
    inflight_key = (uid, f["key"])
    if inflight_key in _inflight_feeds:
        return

    async def _refresh():
        _inflight_feeds.add(inflight_key)
        try:
            cookie = store.get_cookie(uid)
            if not cookie:
                return
            await get_posts(uid, cookie, f, force=True)
        except Exception as ex:
            print(f"[sync] refresh uid={uid} feed={f['key']} failed: {type(ex).__name__}", flush=True)
        finally:
            _inflight_feeds.discard(inflight_key)

    _track_task(asyncio.create_task(_refresh()))


async def get_posts(uid: int, cookie: str, f: dict, force: bool = False):
    ck = (uid, f["key"], f["path"], f["limit"])  # settings are part of the key: changes take effect immediately
    now = time.time()
    hit = None if force else _feed_cache.get(ck)
    if hit is None and not force:
        disk_hit = store.read_feed_cache(uid, f["key"], f["path"], f["limit"])
        if disk_hit is not None:
            hit = disk_hit
            _feed_cache[ck] = disk_hit
    if hit is not None:
        ts, posts = hit
        if now - ts < FEED_CACHE_TTL:
            return posts
        _schedule_feed_refresh(uid, f)
        return posts
    async with substack.SubstackClient(cookie, lambda c: store.set_cookie(uid, c)) as c:
        posts = await c.feed(f["path"], f["limit"])
    ts = store.write_feed_cache(uid, f["key"], f["path"], f["limit"], posts)
    _feed_cache[ck] = (ts, posts)
    return posts


async def get_post_data(uid: int, cookie: str, pid: int) -> dict:
    cached = store.read_post_json(uid, pid)
    if cached is not None:
        return cached
    async with substack.SubstackClient(cookie, lambda c: store.set_cookie(uid, c)) as c:
        post = await c.post(pid)
    store.write_post_json(uid, pid, post)
    return post


def digest_signature(post_ids: list[int], author_prefix: str) -> str:
    raw = f"{author_prefix}:" + ",".join(str(i) for i in post_ids)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


async def ensure_post_epub(uid: int, cookie: str, pid: int, author_prefix: str) -> str:
    path = os.path.join(store.cache_dir(uid), f"{pid}.epub")  # per user, never shared
    if not os.path.exists(path):
        post = await get_post_data(uid, cookie, pid)
        data = await build_epub(post, author_prefix)
        _write_bytes_atomic(path, data)
    return path


def _schedule_digest_rebuild(uid: int, feed: dict, posts: list[dict], date_str: str):
    inflight_key = (uid, feed["key"], date_str)
    if inflight_key in _inflight_digests:
        return

    async def _rebuild():
        _inflight_digests.add(inflight_key)
        try:
            u = store.get_user(uid)
            cookie = store.get_cookie(uid)
            if not u or not cookie:
                return
            await ensure_digest(u, feed, posts, date_str=date_str, cookie=cookie, interactive=False)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            print(f"[sync] digest rebuild uid={uid} feed={feed['key']} failed: {type(ex).__name__}: {ex}", flush=True)
        finally:
            _inflight_digests.discard(inflight_key)

    _track_task(asyncio.create_task(_rebuild()))


async def ensure_digest(
    u,
    feed: dict,
    posts: list[dict],
    date_str: str | None = None,
    cookie: str | None = None,
    interactive: bool = False,
) -> str:
    uid = u["id"]
    author_prefix = u["author_prefix"] or ""
    date_str = date_str or today_str()
    size = store.get_digest_size(u)
    subset = posts[:size]
    if not subset:
        raise HTTPException(404, "No articles available for digest")
    post_ids = [int(p["id"]) for p in subset]
    sig = digest_signature(post_ids, author_prefix)
    path = store.digest_cache_path(uid, feed["key"], date_str, sig)
    if os.path.exists(path):
        return path
    if interactive:
        existing = store.find_daily_digest(uid, feed["key"], date_str)
        if existing:
            _schedule_digest_rebuild(uid, feed, posts, date_str)
            return existing
    lock = _digest_lock(uid, feed["key"], date_str, sig)
    async with lock:
        if os.path.exists(path):
            return path
        if cookie is None:
            cookie = store.get_cookie(uid)
        if not cookie:
            raise HTTPException(409, "No Substack connection")
        if interactive:
            sem = asyncio.Semaphore(4)

            async def fetch_one(pid: int):
                async with sem:
                    try:
                        return await get_post_data(uid, cookie, pid)
                    except httpx.HTTPStatusError as ex:
                        if ex.response.status_code in (401, 403, 429):
                            raise
                        return None
                    except httpx.HTTPError:
                        return None

            fetched = await asyncio.gather(*(fetch_one(pid) for pid in post_ids))
            full_posts = [p for p in fetched if isinstance(p, dict)]
        else:
            full_posts = []
            for pid in post_ids:
                was_cached = store.read_post_json(uid, pid) is not None
                try:
                    post = await get_post_data(uid, cookie, pid)
                    full_posts.append(post)
                except httpx.HTTPStatusError as ex:
                    if ex.response.status_code in (401, 403, 429):
                        raise
                    continue
                except httpx.HTTPError:
                    continue
                else:
                    if not was_cached and SYNC_REQUEST_DELAY > 0:
                        await asyncio.sleep(SYNC_REQUEST_DELAY)
        if not full_posts:
            raise HTTPException(502, "Could not fetch articles for digest")
        data = await build_digest_epub(
            feed["name"],
            full_posts,
            author_prefix=author_prefix,
            date_label=date_str,
        )
        _write_bytes_atomic(path, data)
        store.cleanup_old_digests(uid, feed["key"], date_str, path)
    return path


async def sync_user(uid: int):
    lock = _user_lock(uid)
    if lock.locked():
        return
    async with lock:
        cookie = store.get_cookie(uid)
        u = store.get_user(uid)
        if not cookie or not u:
            return
        t0 = time.monotonic()
        st = _sync_status.setdefault(uid, {"last_sync_at": None, "posts_cached": 0, "digests_built": 0, "error": None, "running": False})
        st["running"] = True
        st["error"] = None
        feeds_ok = 0
        posts_cached = 0
        digests_built = 0
        author_prefix = u["author_prefix"] or ""
        digest_size = store.get_digest_size(u)
        prefetch_n = max(PREFETCH_POSTS_PER_FEED, digest_size)
        try:
            enabled_feeds = [f for f in store.get_feeds(uid) if f["enabled"]]
            stop_all = False
            for feed_idx, f in enumerate(enabled_feeds):
                if feed_idx > 0 and SYNC_FEED_DELAY > 0:
                    await asyncio.sleep(SYNC_FEED_DELAY)
                try:
                    posts = await get_posts(uid, cookie, f, force=True)
                    feeds_ok += 1
                except httpx.HTTPStatusError as ex:
                    if ex.response.status_code in (401, 403):
                        st["error"] = f"Substack session expired (HTTP {ex.response.status_code})"
                        break
                    if ex.response.status_code == 429:
                        st["error"] = "Rate limited (HTTP 429), will retry next cycle"
                        break
                    st["error"] = f"Feed '{f['name']}' HTTP {ex.response.status_code}"
                    continue
                except httpx.HTTPError:
                    st["error"] = f"Feed '{f['name']}' unreachable"
                    continue

                if not posts:
                    continue
                top_ids = [int(p["id"]) for p in posts[:prefetch_n]]

                for pid in top_ids:
                    was_cached = store.read_post_json(uid, pid) is not None
                    try:
                        await ensure_post_epub(uid, cookie, pid, author_prefix)
                        posts_cached += 1
                    except httpx.HTTPStatusError as ex:
                        if ex.response.status_code in (401, 403):
                            st["error"] = "Substack session expired (HTTP 401/403)"
                            stop_all = True
                            break
                        if ex.response.status_code == 429:
                            st["error"] = "Rate limited (HTTP 429), will retry next cycle"
                            stop_all = True
                            break
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
                    else:
                        if not was_cached and SYNC_REQUEST_DELAY > 0:
                            await asyncio.sleep(SYNC_REQUEST_DELAY)

                if stop_all:
                    break

                date_str = today_str()
                try:
                    await ensure_digest(u, f, posts, date_str=date_str, cookie=cookie, interactive=False)
                    digests_built += 1
                except asyncio.CancelledError:
                    raise
                except HTTPException as ex:
                    if ex.status_code in (401, 403):
                        st["error"] = "Substack session expired"
                        break
                    if ex.status_code == 429:
                        st["error"] = "Rate limited (HTTP 429), will retry next cycle"
                        break
                    print(f"[sync] digest uid={uid} feed={f['key']} HTTP {ex.status_code}", flush=True)
                except Exception as ex:
                    print(f"[sync] digest uid={uid} feed={f['key']} failed: {type(ex).__name__}: {ex}", flush=True)
            store.purge_expired_digests(uid)
            st["last_sync_at"] = time.time()
            st["posts_cached"] = posts_cached
            st["digests_built"] = digests_built
        finally:
            st["running"] = False
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            print(
                f"[sync] uid={uid} feeds={feeds_ok} posts={posts_cached} digests={digests_built} ms={elapsed_ms}"
                + (f" err={st['error']}" if st["error"] else ""),
                flush=True,
            )


def find_feed(uid: int, key: str, only_enabled: bool = True):
    for f in store.get_feeds(uid):
        if f["key"] == key and (f["enabled"] or not only_enabled):
            return f
    return None


def clamp_limit(raw) -> int:
    try:
        return max(1, min(substack.MAX_LIMIT, int(raw)))
    except (TypeError, ValueError):
        return substack.DEFAULT_LIMIT


def drop_cache(uid: int, clear_disk: bool = True):
    for k in [k for k in _feed_cache if k[0] == uid]:
        del _feed_cache[k]
    if clear_disk:
        store.clear_feed_caches(uid)


# ---------- Web interface ----------

CSS = """
:root{color-scheme:light dark;--bg:#fafaf7;--fg:#1d1d1b;--mut:#6b6b66;--card:#fff;--line:#e3e3dc;--acc:#ff6719}
@media(prefers-color-scheme:dark){:root{--bg:#161614;--fg:#ecece6;--mut:#9a9a92;--card:#1f1f1c;--line:#33332f}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif}
main{max-width:640px;margin:0 auto;padding:24px 16px 64px}h1{font-size:1.5rem;margin:.2em 0}h2{font-size:1.1rem;margin:0 0 .5em}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin:16px 0}
input,textarea{width:100%;padding:10px;margin:4px 0 10px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);font:inherit}
button{padding:10px 16px;border:0;border-radius:6px;background:var(--acc);color:#fff;font:inherit;cursor:pointer}
.btn{display:inline-block;padding:10px 16px;border-radius:6px;background:var(--acc);color:#fff;text-decoration:none;margin:0 6px 6px 0}
button.sec{background:transparent;color:var(--fg);border:1px solid var(--line)}button.danger{background:#b3261e}
code{background:var(--bg);padding:2px 6px;border-radius:4px;word-break:break-all}.mut{color:var(--mut);font-size:.9rem}
.flash{padding:10px 14px;border-radius:6px;background:var(--card);border-left:4px solid var(--acc);margin:12px 0}
.feedrow{border-top:1px solid var(--line);padding-top:10px;margin-top:6px}
.chk{display:inline-block;margin-right:16px}.chk input{width:auto;margin:0 6px 0 0}
"""


def page(title: str, body: str, flash: str = "") -> HTMLResponse:
    f = f'<div class="flash">{esc(flash)}</div>' if flash else ""
    return HTMLResponse(
        f"<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{esc(title)}</title><style>{CSS}</style></head><body><main>{f}{body}</main></body></html>"
    )


def current_user(request: Request):
    uid = request.session.get("uid")
    return store.get_user(uid) if uid else None


def flash(request: Request, msg: str):
    request.session["flash"] = msg


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    msg = request.session.pop("flash", "")
    u = current_user(request)
    if not u:
        reg = ""
        if REGISTRATION_OPEN:
            inv = "<label>Invite code<input name='invite' required></label>" if INVITE_CODE else ""
            reg = f"""<div class=card><h2>Sign up</h2>
<form method=post action=/register><label>Email<input name=email type=email required></label>
<label>Password (min. 10 characters)<input name=password type=password minlength=10 required></label>{inv}
<button>Create account</button></form></div>"""
        return page("Substack → E-reader", f"""<h1>Substack → E-reader</h1>
<p class=mut>Your Substack articles as an OPDS catalog for CrossPoint and other e-ink readers.</p>
<div class=card><h2>Log in</h2><form method=post action=/login>
<label>Email<input name=email type=email required></label>
<label>Password<input name=password type=password required></label><button>Log in</button></form></div>{reg}""", msg)

    b = base(request)
    connected = (
        f"connected (last updated {datetime.fromtimestamp(u['cookie_at']).strftime('%Y-%m-%d %H:%M')})"
        if u["cookie_enc"] else "not connected yet"
    )
    return page("Dashboard", f"""<h1>Your account</h1><p class=mut>{esc(u['email'])}</p>
<div class=card><h2>OPDS address for your reader</h2>
<p><code>{esc(b)}/o/{esc(u['opds_token'])}/</code></p>
<p class=mut>This address is secret and grants access to your account. Add it to your reader as an OPDS server.</p></div>
<div class=card><h2>Substack connection: {esc(connected)}</h2>
<p class=mut>The easiest way is the browser extension. It reads your <code>substack.sid</code> cookie and sends it to this server
whenever it changes and every 6 hours, so your reader keeps working without any manual steps. You have to stay logged in to Substack in that browser.
The cookie is only sent to this server.</p>
<p><a class=btn href=/extension/chrome.zip>Download for Chrome / Edge / Brave</a>
<a class=btn href=/extension/firefox.zip>Download for Firefox</a></p>
<p class=mut>The download is personalized: server address and sync token are already filled in.
Browsers do not allow one-click installs from outside their stores, so it takes a few steps:</p>
<ol class=mut>
<li><strong>Chrome / Edge / Brave:</strong> unzip the file, open <code>chrome://extensions</code>, enable developer mode, click “Load unpacked” and select the unzipped folder.</li>
<li><strong>Firefox:</strong> open <code>about:debugging#/runtime/this-firefox</code>, click “Load Temporary Add-on…” and select the zip file (or its <code>manifest.json</code>).
Temporary add-ons are removed when Firefox closes; for a permanent install use Firefox Developer Edition/Nightly with <code>xpinstall.signatures.required</code> set to false, or sign the add-on yourself via addons.mozilla.org (unlisted).</li>
<li>Click the extension icon, press “Save &amp; sync” and allow access to this server and substack.com when asked.</li>
</ol>
<p class=mut>Without the download: set up the extension manually with server <code>{esc(b)}</code> and sync token <code>{esc(u['sync_token'])}</code>.
Or paste the value of <code>substack.sid</code> here (DevTools → Application → Cookies → substack.com).</p>
<form method=post action=/cookie><textarea name=cookie rows=3 placeholder="substack.sid value" required></textarea>
<button>Save cookie</button></form></div>
{digest_card(u)}
{feeds_card(u)}
<div class=card><h2>Account</h2>
<form method=post action=/cookie/delete style=display:inline><button class=sec>Disconnect Substack</button></form>
<form method=post action=/token/rotate style=display:inline><button class=sec>Regenerate addresses</button></form>
<form method=post action=/logout style=display:inline><button class=sec>Log out</button></form>
<form method=post action=/account/delete onsubmit="return confirm('Permanently delete your account and stored data?')" style="margin-top:12px">
<button class=danger>Delete account</button></form></div>""", msg)


def digest_card(u) -> str:
    st = _sync_status.get(u["id"]) or {}
    if st.get("running"):
        status_text = "syncing in background…"
    elif st.get("last_sync_at"):
        ts = datetime.fromtimestamp(st["last_sync_at"]).strftime("%Y-%m-%d %H:%M")
        status_text = f"last synced {ts} ({st.get('posts_cached', 0)} posts, {st.get('digests_built', 0)} digests)"
    else:
        status_text = "not synced yet in this session"
    if st.get("error"):
        status_text += f" · error: {st['error']}"
    if SYNC_INTERVAL_SECONDS % 3600 == 0:
        hours = SYNC_INTERVAL_SECONDS // 3600
        interval_label = "every 1 hour" if hours == 1 else f"every {hours} hours"
    else:
        mins = max(1, SYNC_INTERVAL_SECONDS // 60)
        interval_label = f"every {mins} min"
    dsize = store.get_digest_size(u)
    return f"""<div class=card><h2>Digest &amp; Background Sync</h2>
<p class=mut>The server pre-fetches feeds, articles, and daily multi-chapter digests (kept for {store.DIGEST_RETENTION_DAYS} days) {interval_label} so your reader opens everything instantly.</p>
<p class=mut><strong>Status:</strong> {esc(status_text)}</p>
<form method=post action=/sync style=margin-bottom:14px><button class=sec>Sync now</button></form>
<form method=post action=/digest>
<label>Articles per digest (1–{store.MAX_DIGEST_SIZE})
<input name=digest_size type=number min=1 max={store.MAX_DIGEST_SIZE} value="{dsize}"></label>
<button>Save digest size</button></form></div>"""


def feeds_card(u) -> str:
    rows = ""
    for f in store.get_feeds(u["id"]):
        k = esc(f["key"])
        rows += (
            f'<div class=feedrow>'
            f'<label>Name<input name="name_{k}" value="{esc(f["name"])}" maxlength=40 required></label>'
            f'<label>Substack path or URL<input name="path_{k}" value="{esc(f["path"])}" required></label>'
            f'<label>Number of articles (1–{substack.MAX_LIMIT})'
            f'<input name="limit_{k}" type=number min=1 max={substack.MAX_LIMIT} value="{f["limit"]}"></label>'
            f'<label class=chk><input type=checkbox name=enabled value="{k}"{" checked" if f["enabled"] else ""}>enabled</label>'
            f'<label class=chk><input type=checkbox name=delete value="{k}">delete</label></div>'
        )
    return f"""<div class=card><h2>Catalogs in your reader</h2>
<p class=mut>Each catalog fetches one Substack path. To find new paths, open substack.com in Chrome:
DevTools → Network → filter for <code>api/v1</code>, then open the tab you want in Substack and copy the request.
Only <code>/api/…</code> paths or <code>https://substack.com/api/…</code> URLs are allowed. The response format is detected automatically.</p>
<p class=mut>Substack returns at most 20 articles per request. The server keeps paging until the number is reached
(at most {substack.MAX_PAGES} requests or {int(substack.TIME_BUDGET)} seconds). Mixed feeds like “For you” therefore take longer.</p>
<form method=post action=/feeds>{rows}
<div class=feedrow><strong>New catalog</strong>
<label>Name<input name=new_name maxlength=40></label>
<label>Substack path or URL<input name=new_path placeholder="/api/v1/…"></label>
<label>Number of articles<input name=new_limit type=number min=1 max={substack.MAX_LIMIT} value="{substack.DEFAULT_LIMIT}"></label></div>
<button>Save catalogs</button></form>
<form method=post action=/feeds/reset style=margin-top:10px><button class=sec>Reset to defaults</button></form>
<h3>Author prefix</h3>
<p class=mut>Optional text put in front of every author name in your reader, for example <code>Substack - </code>.
Inside the EPUB the author becomes “Prefix Lastname, Firstname” (e.g. “Substack - Hielscher, Matze”), so readers that sort their library by author list all articles together under that prefix.
It is written into the EPUB, so it applies to articles you download afterwards.</p>
<form method=post action=/prefix><label>Prefix<input name=prefix value="{esc(u['author_prefix'] or '')}" maxlength=30 placeholder="Substack-"></label>
<button>Save prefix</button></form></div>"""


@app.post("/feeds")
async def save_feeds(request: Request):
    u = current_user(request)
    if not u:
        return RedirectResponse("/", 303)
    form = await request.form()
    enabled, delete = set(form.getlist("enabled")), set(form.getlist("delete"))
    out: list[dict] = []
    errors: list[str] = []
    for f in store.get_feeds(u["id"]):
        k = f["key"]
        if k in delete:
            continue
        name = (form.get(f"name_{k}") or "").strip()[:40]
        path = substack.parse_feed_path(form.get(f"path_{k}") or "")
        if not name or not path:
            errors.append(f"“{name or f['name']}” unchanged (name missing or path invalid)")
            out.append({**f, "enabled": k in enabled})
            continue
        out.append({"key": k, "name": name, "path": path,
                    "limit": clamp_limit(form.get(f"limit_{k}")), "enabled": k in enabled})
    new_name = (form.get("new_name") or "").strip()[:40]
    new_raw = (form.get("new_path") or "").strip()
    if new_name or new_raw:
        new_path = substack.parse_feed_path(new_raw)
        if not new_name or not new_path:
            errors.append("New catalog not created (name missing or path invalid)")
        elif len(out) >= MAX_FEEDS:
            errors.append(f"New catalog not created (maximum {MAX_FEEDS} catalogs)")
        else:
            out.append({"key": "f" + secrets.token_hex(3), "name": new_name, "path": new_path,
                        "limit": clamp_limit(form.get("new_limit")), "enabled": True})
    store.set_feeds(u["id"], out)
    drop_cache(u["id"])
    flash(request, "Catalogs saved." if not errors else "Saved, but: " + "; ".join(errors) + ".")
    return RedirectResponse("/", 303)


@app.post("/feeds/reset")
async def reset_feeds(request: Request):
    u = current_user(request)
    if u:
        store.set_feeds(u["id"], None)
        drop_cache(u["id"])
        flash(request, "Catalogs reset to defaults.")
    return RedirectResponse("/", 303)


@app.post("/register")
async def register(request: Request, email: str = Form(), password: str = Form(), invite: str = Form("")):
    throttle(request)
    if not REGISTRATION_OPEN or (INVITE_CODE and invite != INVITE_CODE):
        flash(request, "Registration is not possible.")
        return RedirectResponse("/", 303)
    email = email.strip().lower()
    if len(password) < 10 or "@" not in email:
        flash(request, "Please enter a valid email address and a password with at least 10 characters.")
        return RedirectResponse("/", 303)
    uid = store.create_user(email, password)
    if not uid:
        flash(request, "This email address is already registered.")
        return RedirectResponse("/", 303)
    request.session["uid"] = uid
    return RedirectResponse("/", 303)


@app.post("/login")
async def login(request: Request, email: str = Form(), password: str = Form()):
    throttle(request)
    u = store.verify_user(email.strip().lower(), password)
    if not u:
        flash(request, "Wrong email or password.")
    else:
        request.session["uid"] = u["id"]
    return RedirectResponse("/", 303)


@app.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", 303)


@app.post("/cookie")
async def save_cookie(request: Request, cookie: str = Form()):
    u = current_user(request)
    if not u:
        return RedirectResponse("/", 303)
    c = clean_cookie(cookie)
    if not c:
        flash(request, "That does not look like a substack.sid cookie.")
        return RedirectResponse("/", 303)
    state = await check_cookie(c)
    if state == "invalid":
        flash(request, "Substack rejects this cookie. Are you logged in there?")
        return RedirectResponse("/", 303)
    store.set_cookie(u["id"], c)
    drop_cache(u["id"])
    flash(request, "Saved." if state == "ok" else "Saved, but Substack could not be checked right now.")
    return RedirectResponse("/", 303)


@app.post("/prefix")
async def save_prefix(request: Request, prefix: str = Form("")):
    u = current_user(request)
    if not u:
        return RedirectResponse("/", 303)
    prefix = re.sub(r"[\x00-\x1f<>&]", "", prefix).lstrip()[:30]
    if prefix != (u["author_prefix"] or ""):
        store.set_author_prefix(u["id"], prefix)
        drop_cache(u["id"], clear_disk=False)
        store.clear_user_epubs(u["id"])  # EPUBs carry the prefix, keep cached post JSON
    flash(request, "Author prefix saved." if prefix else "Author prefix removed.")
    return RedirectResponse("/", 303)


@app.post("/digest")
async def save_digest(request: Request, digest_size: int = Form()):
    u = current_user(request)
    if not u:
        return RedirectResponse("/", 303)
    clamped = max(1, min(store.MAX_DIGEST_SIZE, digest_size))
    store.set_digest_size(u["id"], clamped)
    store.clear_user_epubs(u["id"], only_digests=True)
    flash(request, f"Digest size set to {clamped} articles.")
    return RedirectResponse("/", 303)


@app.post("/sync")
async def trigger_sync(request: Request):
    u = current_user(request)
    if not u:
        return RedirectResponse("/", 303)
    if not store.get_cookie(u["id"]):
        flash(request, "Connect Substack first before syncing.")
    else:
        _track_task(asyncio.create_task(sync_user(u["id"])))
        flash(request, "Background sync started.")
    return RedirectResponse("/", 303)


@app.post("/cookie/delete")
async def delete_cookie(request: Request):
    u = current_user(request)
    if u:
        store.set_cookie(u["id"], None)
        drop_cache(u["id"])
        flash(request, "Substack disconnected.")
    return RedirectResponse("/", 303)


@app.post("/token/rotate")
async def rotate(request: Request):
    u = current_user(request)
    if u:
        store.rotate_tokens(u["id"])
        flash(request, "New addresses generated. Update your reader and the extension.")
    return RedirectResponse("/", 303)


@app.post("/account/delete")
async def delete_account(request: Request):
    u = current_user(request)
    if u:
        store.delete_user(u["id"])
        drop_cache(u["id"])
    request.session.clear()
    return RedirectResponse("/", 303)


# ---------- Extension API ----------

@app.post("/api/cookie")
async def api_cookie(request: Request, authorization: str = Header(default="")):
    throttle(request, limit=60)
    token = authorization.removeprefix("Bearer ").strip()
    u = store.user_by_token("sync_token", token) if token else None
    if not u:
        raise HTTPException(401, "Invalid token")
    try:
        c = clean_cookie((await request.json()).get("cookie", ""))
    except Exception:
        c = ""
    if not c:
        raise HTTPException(400, "Cookie missing or invalid")
    store.set_cookie(u["id"], c)
    drop_cache(u["id"])
    return JSONResponse({"ok": True})


EXT_DIR = Path(__file__).resolve().parent.parent / "extension"
EXT_FILES = ("background.js", "popup.html", "popup.js")


@app.get("/extension/{browser}.zip")
def extension_zip(request: Request, browser: str):
    """Personalized extension package: server URL and sync token are prefilled in config.json."""
    u = current_user(request)
    if not u:
        return RedirectResponse("/", 303)
    if browser not in ("chrome", "firefox"):
        raise HTTPException(404)
    manifest = "manifest.json" if browser == "chrome" else "manifest.firefox.json"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(EXT_DIR / manifest, "manifest.json")
        for name in EXT_FILES:
            z.write(EXT_DIR / name, name)
        z.writestr("config.json", json.dumps({"server": base(request), "token": u["sync_token"]}))
    return Response(
        buf.getvalue(), media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="substack-opds-{browser}.zip"',
                 "Cache-Control": "no-store"},
    )


@app.get("/healthz")
async def healthz():
    return {"ok": True}


# ---------- OPDS ----------

def atom(title: str, self_href: str, start: str, entries: list[str], nav: bool) -> Response:
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opds="http://opds-spec.org/2010/catalog">'
        f"<id>urn:substack-opds:{esc(self_href)}</id><title>{esc(title)}</title><updated>{now_iso()}</updated>"
        f'<link rel="self" href="{esc(self_href)}" type="{OPDS_NAV if nav else OPDS_ACQ}"/>'
        f'<link rel="start" href="{esc(start)}" type="{OPDS_NAV}"/>'
        + "".join(entries)
        + "</feed>"
    )
    return Response(xml, media_type=OPDS_NAV if nav else OPDS_ACQ)


def info_entry(title: str, text: str) -> str:
    return (f"<entry><title>{esc(title)}</title><id>urn:info:{esc(slugify(title))}</id>"
            f"<updated>{now_iso()}</updated><content type='text'>{esc(text)}</content></entry>")


def _opds_user(token: str):
    u = store.user_by_token("opds_token", token)
    if not u:
        raise HTTPException(404)
    return u


@app.get("/o/{token}/")
async def opds_root(token: str, request: Request):
    u = _opds_user(token)
    b = f"{base(request)}/o/{token}"
    entries = [
        f"<entry><title>{esc(f'Digests (Last {store.DIGEST_RETENTION_DAYS} Days)')}</title>"
        f"<id>urn:substack-digests</id><updated>{now_iso()}</updated>"
        f'<link rel="subsection" href="{esc(b)}/digests" type="{OPDS_ACQ}"/></entry>'
    ]
    feed_entries = [
        f"<entry><title>{esc(f['name'])}</title><id>urn:feed:{esc(f['key'])}</id><updated>{now_iso()}</updated>"
        f'<link rel="subsection" href="{esc(b)}/feed/{esc(f["key"])}" type="{OPDS_ACQ}"/></entry>'
        for f in store.get_feeds(u["id"]) if f["enabled"]
    ]
    if not feed_entries:
        entries.append(info_entry("No catalogs enabled", "Please enable at least one catalog in the web interface."))
    else:
        entries.extend(feed_entries)
    return atom("Substack", f"{b}/", f"{b}/", entries, nav=True)


@app.get("/o/{token}/digests")
async def opds_digests(token: str, request: Request):
    u = _opds_user(token)
    b = f"{base(request)}/o/{token}"
    store.purge_expired_digests(u["id"])
    feed_names = {store._safe_key(f["key"]): f["name"] for f in store.get_feeds(u["id"])}
    author_prefix = u["author_prefix"] or ""
    entries: list[str] = []
    for d in store.list_daily_digests(u["id"]):
        fname = feed_names.get(d["key"], d["key"])
        entry_title = f"{fname} Digest ({d['date']})"
        size_kb = max(1, d["size"] // 1024)
        updated = datetime.fromtimestamp(d["mtime"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        summary_text = f"{fname} · {d['date']} · {size_kb} KB"
        entries.append(
            f"<entry><title>{esc(entry_title)}</title>"
            f"<id>urn:substack-digest:{esc(d['key'])}:{d['date']}:{d['sig']}</id>"
            f"<updated>{updated}</updated>"
            f"<author><name>{esc(author_prefix + 'Substack Digest')}</name></author>"
            f"<summary>{esc(summary_text)}</summary>"
            f'<link rel="http://opds-spec.org/acquisition" '
            f'href="{esc(b)}/digest/{esc(d["key"])}/{d["date"]}.epub" '
            f'type="application/epub+zip"/></entry>'
        )
    if not entries:
        entries.append(info_entry("No daily digests yet", "Open any catalog or wait for background sync to generate daily digests."))
    return atom(f"Digests (Last {store.DIGEST_RETENTION_DAYS} Days)", f"{b}/digests", f"{b}/", entries, nav=False)


@app.get("/o/{token}/feed/{key}")
async def opds_feed(token: str, key: str, request: Request):
    u = _opds_user(token)
    feed = find_feed(u["id"], key)
    if not feed:
        raise HTTPException(404)
    b = f"{base(request)}/o/{token}"
    cookie = store.get_cookie(u["id"])
    entries: list[str] = []
    if not cookie:
        entries.append(info_entry("No Substack connection", "Please connect Substack in the web interface."))
    else:
        try:
            posts = await get_posts(u["id"], cookie, feed)
            if posts:
                author_prefix = u["author_prefix"] or ""
                dsize = store.get_digest_size(u)
                subset = posts[:dsize]
                count = len(subset)
                today = today_str()
                preview = " · ".join(p["title"] for p in subset[:4])
                if count > 4:
                    preview += f" · +{count - 4} more"
                sig = digest_signature([int(p["id"]) for p in subset], author_prefix)
                entry_title = f"Digest: {feed['name']} ({count} posts, {today})"
                entries.append(
                    f"<entry><title>{esc(entry_title)}</title>"
                    f"<id>urn:substack-digest:{esc(key)}:{today}:{sig}</id>"
                    f"<updated>{now_iso()}</updated>"
                    f"<author><name>{esc(author_prefix + 'Substack Digest')}</name></author>"
                    f"<summary>{esc(preview)}</summary>"
                    f'<link rel="http://opds-spec.org/acquisition" '
                    f'href="{esc(b)}/digest/{esc(key)}/{today}.epub" '
                    f'type="application/epub+zip"/></entry>'
                )
            for p in posts:
                name = f"{p['id']}-{slugify(p['title'])}"
                paid = " 🔒" if p["audience"] == "only_paid" else ""
                summary = " · ".join(x for x in (p["pub"], p["subtitle"]) if x)
                entries.append(
                    f"<entry><title>{esc(p['title'] + paid)}</title><id>urn:substack:{p['id']}</id>"
                    f"<updated>{esc(p['date'] or now_iso())}</updated>"
                    f"<author><name>{esc((u['author_prefix'] or '') + p['author'])}</name></author>"
                    f"<summary>{esc(summary)}</summary>"
                    f'<link rel="http://opds-spec.org/acquisition" href="{esc(b)}/post/{name}.epub" '
                    f'type="application/epub+zip"/></entry>'
                )
            if not entries:
                entries.append(info_entry("No articles", "This catalog is empty."))
        except httpx.HTTPStatusError as ex:
            expired = ex.response.status_code in (401, 403)
            entries.append(info_entry(
                "Substack session expired" if expired else f"Substack error {ex.response.status_code}",
                "Please log in to Substack again (the extension then syncs automatically)." if expired
                else "Please try again later."))
        except httpx.HTTPError:
            entries.append(info_entry("Substack unreachable", "Please try again later."))
    return atom(feed["name"], f"{b}/feed/{key}", f"{b}/", entries, nav=False)


@app.get("/o/{token}/digest/{key}/{date_str}.epub")
async def opds_digest_dated(token: str, key: str, date_str: str):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        raise HTTPException(404)
    u = _opds_user(token)
    safe_key = slugify(key)
    filename = f"substack-{safe_key}-{date_str}.epub"

    if date_str == today_str():
        feed = find_feed(u["id"], key)
        if not feed:
            raise HTTPException(404)
        cookie = store.get_cookie(u["id"])
        if not cookie:
            raise HTTPException(409, "No Substack connection")
        try:
            posts = await get_posts(u["id"], cookie, feed)
            path = await ensure_digest(u, feed, posts, date_str=date_str, cookie=cookie, interactive=True)
        except HTTPException:
            raise
        except httpx.HTTPStatusError as ex:
            raise HTTPException(502, f"Substack responded with {ex.response.status_code}")
        except httpx.HTTPError:
            raise HTTPException(502, "Substack unreachable")
    else:
        store.purge_expired_digests(u["id"])
        path = store.find_daily_digest(u["id"], key, date_str)
        if not path:
            raise HTTPException(404, "Daily digest not found or expired")

    return FileResponse(
        path,
        media_type="application/epub+zip",
        filename=filename,
        headers={"Cache-Control": "no-store, no-transform"},
    )


@app.get("/o/{token}/digest/{key}.epub")
async def opds_digest(token: str, key: str):
    return await opds_digest_dated(token, key, today_str())


@app.get("/o/{token}/post/{name}.epub")
async def opds_post(token: str, name: str):
    u = _opds_user(token)
    m = re.match(r"^(\d+)(?:-.*)?$", name)
    if not m:
        raise HTTPException(404)
    pid = int(m.group(1))
    path = os.path.join(store.cache_dir(u["id"]), f"{pid}.epub")  # per user, never shared
    if not os.path.exists(path):
        cookie = store.get_cookie(u["id"])
        if not cookie:
            raise HTTPException(409, "No Substack connection")
        try:
            path = await ensure_post_epub(u["id"], cookie, pid, u["author_prefix"] or "")
        except httpx.HTTPStatusError as ex:
            raise HTTPException(502, f"Substack responded with {ex.response.status_code}")
        except httpx.HTTPError:
            raise HTTPException(502, "Substack unreachable")
    return FileResponse(
        path,
        media_type="application/epub+zip",
        filename=f"{name}.epub",
        headers={"Cache-Control": "no-transform"},
    )


@app.get("/o/{token}/debug/{key}")
async def opds_debug(token: str, key: str):
    """Diagnostics: shows only the structure of Substack's response (keys, types, titles), no content."""
    u = _opds_user(token)
    feed = find_feed(u["id"], key, only_enabled=False)
    if not feed:
        raise HTTPException(404)
    cookie = store.get_cookie(u["id"])
    if not cookie:
        raise HTTPException(409, "No Substack connection")
    async with substack.SubstackClient(cookie, lambda c: store.set_cookie(u["id"], c)) as c:
        r = await c.http.get(substack.BASE + feed["path"])
    out: dict = {"status": r.status_code, "final_url": str(r.url)}
    try:
        data = r.json()
    except Exception:
        out["body_start"] = r.text[:300]
        return JSONResponse(out)
    items = data if isinstance(data, list) else (data.get("items") or data.get("posts") or [])
    if isinstance(data, dict):
        out["top_keys"] = sorted(data)
    out["count"] = len(items)
    out["items"] = [
        {
            "keys": sorted(i)[:20],
            "type": i.get("type"),
            "post_keys": sorted(i["post"])[:12] if isinstance(i.get("post"), dict) else None,
            "id": (i.get("post") or i).get("id"),
            "title": (i.get("post") or i).get("title"),
        }
        for i in items[:40]
        if isinstance(i, dict)
    ]
    return JSONResponse(out)
