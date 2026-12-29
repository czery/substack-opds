"""Tests for persistent caches, text-only & digest EPUB generation, OPDS XML, and sync/digest routes."""
import asyncio
import importlib
import io
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image


def _make_png_bytes(color=(120, 180, 220)) -> bytes:
    im = Image.new("RGB", (60, 40), color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


SAMPLE_IMG_URL = "https://substackcdn.com/image/fetch/test.png"
SAMPLE_PNG = _make_png_bytes()

SAMPLE_FULL_POSTS = {
    101: {
        "post": {
            "id": 101,
            "title": "Bài viết tiếng Việt số 1",
            "subtitle": "Phụ đề có dấu & ký tự <đặc biệt>",
            "language": "vi",
            "post_date": "2026-12-28T10:00:00Z",
            "canonical_url": "https://example.substack.com/p/post-1",
            "publishedBylines": [{"name": "Nguyễn Văn A"}],
            "cover_image": SAMPLE_IMG_URL,
            "body_html": f'<p>Nội dung đầu tiên.</p><img src="{SAMPLE_IMG_URL}" alt="pic1"/><p>Cuối bài.</p>',
        },
        "publication": {"name": "Tech VN"},
    },
    102: {
        "post": {
            "id": 102,
            "title": "Second Article With Same Image",
            "subtitle": "Testing unique chapter image paths",
            "language": "en",
            "post_date": "2026-12-27T10:00:00Z",
            "canonical_url": "https://example.substack.com/p/post-2",
            "publishedBylines": [{"name": "Jane Doe"}],
            "body_html": f'<p>Paragraph 2.</p><img src="{SAMPLE_IMG_URL}" alt="pic2"/>',
        },
        "publication": {"name": "Engineering Weekly"},
    },
    103: {
        "post": {
            "id": 103,
            "title": "Empty Body Edge Case",
            "subtitle": "",
            "language": "en",
            "post_date": "2026-12-26T10:00:00Z",
            "publishedBylines": [{"name": "Solo"}],
            "body_html": "",
        },
        "publication": {"name": "Solo"},
    },
}

SAMPLE_FEED_POSTS = [
    {
        "id": 101,
        "title": "Bài viết tiếng Việt số 1",
        "subtitle": "Phụ đề có dấu & ký tự <đặc biệt>",
        "date": "2026-12-28T10:00:00Z",
        "url": "https://example.substack.com/p/post-1",
        "audience": "everyone",
        "pub": "Tech VN",
        "author": "Nguyễn Văn A",
    },
    {
        "id": 102,
        "title": "Second Article With Same Image",
        "subtitle": "Testing unique chapter image paths",
        "date": "2026-12-27T10:00:00Z",
        "url": "https://example.substack.com/p/post-2",
        "audience": "only_paid",
        "pub": "Engineering Weekly",
        "author": "Jane Doe",
    },
    {
        "id": 103,
        "title": "Empty Body Edge Case",
        "subtitle": "",
        "date": "2026-12-26T10:00:00Z",
        "url": "",
        "audience": "everyone",
        "pub": "Solo",
        "author": "Solo",
    },
]


class FakeSubstackClient:
    feed_calls = 0
    post_calls = 0

    def __init__(self, cookie: str, on_cookie_update=None):
        self.cookie = cookie
        self.on_cookie_update = on_cookie_update

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def feed(self, path: str, limit: int = 30):
        FakeSubstackClient.feed_calls += 1
        return SAMPLE_FEED_POSTS[:limit]

    async def post(self, post_id):
        FakeSubstackClient.post_calls += 1
        return SAMPLE_FULL_POSTS[int(post_id)]


async def _fake_fetch_img(_http, _url):
    return SAMPLE_PNG


class DigestAndCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {
            "DATA_DIR": self.tmp.name,
            "HTTPS_ONLY": "0",
            "DISABLE_BACKGROUND_SYNC": "1",
            "SYNC_REQUEST_DELAY": "0",
            "SYNC_FEED_DELAY": "0",
            "FEED_PAGE_DELAY": "0",
        })
        self.env.start()
        from app import epub as epub_mod
        from app import main as main_mod
        from app import store as store_mod
        self.store = importlib.reload(store_mod)
        self.epub = importlib.reload(epub_mod)
        self.main = importlib.reload(main_mod)
        self.store.init()
        FakeSubstackClient.feed_calls = 0
        FakeSubstackClient.post_calls = 0
        self.uid = self.store.create_user("reader@example.com", "strong-password-123")
        self.store.set_cookie(self.uid, "x" * 32)
        self.user = self.store.get_user(self.uid)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_single_epub_full_and_text_only(self):
        with patch.object(self.epub, "_fetch_img", _fake_fetch_img):
            full = asyncio.run(self.epub.build_epub(SAMPLE_FULL_POSTS[101], author_prefix="Sub - ", include_images=True))
            text = asyncio.run(self.epub.build_epub(SAMPLE_FULL_POSTS[101], author_prefix="Sub - ", include_images=False))

        with zipfile.ZipFile(io.BytesIO(full)) as zf:
            names = zf.namelist()
            self.assertTrue(any(n.endswith("article.xhtml") for n in names))
            self.assertTrue(any("images/img1.jpg" in n for n in names))
            self.assertTrue(any("cover.jpg" in n for n in names))

        with zipfile.ZipFile(io.BytesIO(text)) as zf:
            names = zf.namelist()
            self.assertTrue(any(n.endswith("article.xhtml") for n in names))
            self.assertFalse(any(n.endswith(".jpg") for n in names))
        self.assertLess(len(text), len(full))

    def test_digest_epub_unique_images_and_toc(self):
        posts = [SAMPLE_FULL_POSTS[101], SAMPLE_FULL_POSTS[102], SAMPLE_FULL_POSTS[103]]
        with patch.object(self.epub, "_fetch_img", _fake_fetch_img):
            full_digest = asyncio.run(self.epub.build_digest_epub(
                "Latest", posts, author_prefix="Sub - ", include_images=True, date_label="2026-12-29"
            ))
            text_digest = asyncio.run(self.epub.build_digest_epub(
                "Latest", posts, author_prefix="Sub - ", include_images=False, date_label="2026-12-29"
            ))

        with zipfile.ZipFile(io.BytesIO(full_digest)) as zf:
            names = zf.namelist()
            self.assertTrue(any(n.endswith("intro.xhtml") for n in names))
            self.assertTrue(any(n.endswith("ch_01_101.xhtml") for n in names))
            self.assertTrue(any(n.endswith("ch_02_102.xhtml") for n in names))
            self.assertTrue(any(n.endswith("ch_03_103.xhtml") for n in names))
            self.assertTrue(any(n.endswith("images/ch01_img1.jpg") for n in names))
            self.assertTrue(any(n.endswith("images/ch02_img1.jpg") for n in names))
            self.assertTrue(any(n.endswith("toc.ncx") for n in names))
            self.assertTrue(any(n.endswith("nav.xhtml") for n in names))
            intro_name = next(n for n in names if n.endswith("intro.xhtml"))
            intro_html = zf.read(intro_name).decode("utf-8")
            self.assertIn("ch_01_101.xhtml", intro_html)
            self.assertIn("Bài viết tiếng Việt số 1", intro_html)
            self.assertIn("&lt;đặc biệt&gt;", intro_html)

        with zipfile.ZipFile(io.BytesIO(text_digest)) as zf:
            names = zf.namelist()
            self.assertFalse(any(n.endswith(".jpg") for n in names))
            self.assertTrue(any(n.endswith("ch_01_101.xhtml") for n in names))
            self.assertTrue(any(n.endswith("ch_02_102.xhtml") for n in names))
            self.assertTrue(any(n.endswith("ch_03_103.xhtml") for n in names))

    def test_opds_routes_disk_cache_and_invalidation(self):
        ns = {"a": "http://www.w3.org/2005/Atom"}
        tok = self.user["opds_token"]
        with patch.object(self.main.substack, "SubstackClient", FakeSubstackClient), \
             patch.object(self.epub, "_fetch_img", _fake_fetch_img):
            with TestClient(self.main.app) as client:
                self.assertEqual(self.main.SYNC_INTERVAL_SECONDS, 21600)
                self.assertEqual(self.main.FEED_CACHE_TTL, 21600)
                self.assertEqual(client.get("/healthz").json(), {"ok": True})

                root = client.get(f"/o/{tok}/")
                self.assertEqual(root.status_code, 200)
                root_tree = ET.fromstring(root.text)
                root_titles = [e.find("a:title", ns).text for e in root_tree.findall("a:entry", ns)]
                self.assertEqual(root_titles[0], "Digests (Last 7 Days)")

                feed_resp = client.get(f"/o/{tok}/feed/latest")
                self.assertEqual(feed_resp.status_code, 200)
                self.assertEqual(FakeSubstackClient.feed_calls, 1)

                today = self.main.today_str()
                tree = ET.fromstring(feed_resp.text)
                entries = tree.findall("a:entry", ns)
                self.assertEqual(len(entries), 5)  # 2 digests + 3 posts
                titles = [e.find("a:title", ns).text for e in entries]
                self.assertTrue(titles[0].startswith("[Digest · Images]"))
                self.assertTrue(titles[1].startswith("[Digest · Text]"))
                self.assertIn(f"/digest/latest/full/{today}.epub", entries[0].find("a:link", ns).attrib["href"])
                self.assertIn(f"/digest/latest/text/{today}.epub", entries[1].find("a:link", ns).attrib["href"])
                for e in entries:
                    link = e.find("a:link", ns)
                    self.assertEqual(link.attrib["type"], "application/epub+zip")

                # Clear memory cache and verify disk cache serves without hitting Substack
                self.main._feed_cache.clear()
                feed_resp2 = client.get(f"/o/{tok}/feed/latest")
                self.assertEqual(feed_resp2.status_code, 200)
                self.assertEqual(FakeSubstackClient.feed_calls, 1)

                # Download full (images) digest and text digest using dated URLs
                d_full = client.get(f"/o/{tok}/digest/latest/full/{today}.epub")
                self.assertEqual(d_full.status_code, 200)
                self.assertEqual(d_full.headers["content-type"], "application/epub+zip")
                self.assertIn(f"substack-latest-{today}.epub", d_full.headers.get("content-disposition", ""))
                self.assertEqual(FakeSubstackClient.post_calls, 3)

                # Second digest (text) reuses cached post JSON (zero extra Substack post calls)
                d_text = client.get(f"/o/{tok}/digest/latest/text/{today}.epub")
                self.assertEqual(d_text.status_code, 200)
                self.assertIn(f"substack-latest-{today}-text.epub", d_text.headers.get("content-disposition", ""))
                self.assertEqual(FakeSubstackClient.post_calls, 3)
                self.assertLess(len(d_text.content), len(d_full.content))

                # Legacy non-dated route delegates to today
                d_legacy = client.get(f"/o/{tok}/digest/latest/full.epub")
                self.assertEqual(d_legacy.status_code, 200)
                self.assertIn(f"substack-latest-{today}.epub", d_legacy.headers.get("content-disposition", ""))

                # Simulate yesterday, 3 days ago, and 8 days ago digests
                now_date = datetime.now().astimezone().date()
                yesterday = (now_date - timedelta(days=1)).isoformat()
                three_days = (now_date - timedelta(days=3)).isoformat()
                eight_days = (now_date - timedelta(days=8)).isoformat()
                p_yest = self.store.digest_cache_path(self.uid, "latest", "full", yesterday, "aaa111")
                p_3d = self.store.digest_cache_path(self.uid, "latest", "full", three_days, "bbb222")
                p_8d = self.store.digest_cache_path(self.uid, "latest", "full", eight_days, "ccc333")
                for p in (p_yest, p_3d, p_8d):
                    with open(p, "wb") as fh:
                        fh.write(d_full.content)

                # /o/{token}/digests purges 8-day-old digest and keeps recent ones
                digests_feed = client.get(f"/o/{tok}/digests")
                self.assertEqual(digests_feed.status_code, 200)
                d_tree = ET.fromstring(digests_feed.text)
                d_titles = [e.find("a:title", ns).text for e in d_tree.findall("a:entry", ns)]
                self.assertTrue(any(today in t for t in d_titles))
                self.assertTrue(any(yesterday in t for t in d_titles))
                self.assertTrue(any(three_days in t for t in d_titles))
                self.assertFalse(any(eight_days in t for t in d_titles))
                self.assertFalse(os.path.exists(p_8d))
                self.assertTrue(os.path.exists(p_3d))

                # Serving yesterday's digest returns cached file; 8-day-old returns 404
                y_resp = client.get(f"/o/{tok}/digest/latest/full/{yesterday}.epub")
                self.assertEqual(y_resp.status_code, 200)
                self.assertIn(f"substack-latest-{yesterday}.epub", y_resp.headers.get("content-disposition", ""))
                self.assertEqual(client.get(f"/o/{tok}/digest/latest/full/{eight_days}.epub").status_code, 404)

                # Digest cache invalidates when digest_size changes
                self.assertEqual(client.post("/login", data={"email": "reader@example.com", "password": "strong-password-123"}).status_code, 200)
                self.assertEqual(client.post("/digest", data={"digest_size": "2"}).status_code, 200)
                self.assertEqual(self.store.get_digest_size(self.store.get_user(self.uid)), 2)

                feed_resp3 = client.get(f"/o/{tok}/feed/latest")
                t3 = [e.find("a:title", ns).text for e in ET.fromstring(feed_resp3.text).findall("a:entry", ns)]
                self.assertIn("(2 posts", t3[0])

                # Direct sync_user builds both full and text daily digests cleanly
                asyncio.run(self.main.sync_user(self.uid))
                digests = self.store.list_daily_digests(self.uid)
                self.assertTrue(any(d["key"] == "latest" and d["mode"] == "full" and d["date"] == today for d in digests))
                self.assertTrue(any(d["key"] == "latest" and d["mode"] == "text" and d["date"] == today for d in digests))

                # Background sync endpoint responds cleanly
                sync_resp = client.post("/sync")
                self.assertEqual(sync_resp.status_code, 200)

                # Invalid digest mode or date returns 404
                self.assertEqual(client.get(f"/o/{tok}/digest/latest/pdf.epub").status_code, 404)
                self.assertEqual(client.get(f"/o/{tok}/digest/latest/full/bad-date.epub").status_code, 404)


if __name__ == "__main__":
    unittest.main()
