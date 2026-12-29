"""Substack article (body_html) -> lean EPUB for e-ink readers."""
import asyncio
import hashlib
import html
import io
import re
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup
from ebooklib import epub
from PIL import Image

# Only these hosts are fetched server-side for images (SSRF protection).
ALLOWED_HOSTS = ("substackcdn.com", "substack.com", "substack-post-media.s3.amazonaws.com")
MAX_IMAGES = 25
DIGEST_MAX_IMAGES_PER_POST = 12
MAX_IMG_BYTES = 8 * 1024 * 1024
IMG_WIDTH = 700

JUNK = ["script", "style", "button", "svg", "iframe", "form", "input", "source",
        "noscript", "video", "audio", "canvas", "object", "embed"]
JUNK_CLASS = re.compile(r"subscri|button-wrapper|captioned-button|share-|comment-|paywall-cta")
ALLOWED_TAGS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "a", "img", "strong", "b",
                "em", "i", "u", "blockquote", "ul", "ol", "li", "br", "hr", "figure",
                "figcaption", "pre", "code", "sub", "sup", "table", "thead", "tbody",
                "tr", "td", "th"}


def _ok(url: str) -> bool:
    u = urlparse(url or "")
    h = (u.hostname or "").lower()
    return u.scheme == "https" and any(h == a or h.endswith("." + a) for a in ALLOWED_HOSTS)


async def _fetch_img(http: httpx.AsyncClient, url: str) -> bytes | None:
    for _ in range(4):  # follow redirects manually and check every hop
        if not _ok(url):
            return None
        r = await http.get(url)
        if r.is_redirect and r.headers.get("location"):
            url = str(httpx.URL(url).join(r.headers["location"]))
            continue
        if r.status_code != 200 or len(r.content) > MAX_IMG_BYTES:
            return None
        return r.content
    return None


def _gray(data: bytes, width: int) -> bytes:
    im = Image.open(io.BytesIO(data))
    im.seek(0)
    im = im.convert("L")
    im.thumbnail((width, 1400))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=70, optimize=True)
    return out.getvalue()


def _clean(soup: BeautifulSoup):
    for t in soup.find_all(JUNK):
        t.decompose()
    for t in soup.find_all(class_=JUNK_CLASS):
        t.decompose()
    for pic in soup.find_all("picture"):
        pic.unwrap()
    for a in soup.find_all("a"):
        if a.find("img"):
            a.unwrap()  # drop image links (enlarge), keep the image


def _whitelist(soup: BeautifulSoup):
    for t in soup.find_all(True):
        if t.name not in ALLOWED_TAGS:
            t.unwrap()
            continue
        keep = {}
        if t.name == "a" and re.match(r"https?://", t.get("href", "")):
            keep["href"] = t["href"]
        if t.name == "img":
            keep["src"] = t.get("src", "")
            keep["alt"] = t.get("alt", "")
        t.attrs = keep


def sort_name(name: str) -> str:
    """'Matze Hielscher' -> 'Hielscher, Matze'. Single words and names that already contain a comma stay as they are."""
    name = name.strip()
    if "," in name or " " not in name:
        return name
    first, last = name.rsplit(" ", 1)
    return f"{last}, {first}"


async def _fetch_gray(http: httpx.AsyncClient, sem: asyncio.Semaphore, url: str, width: int) -> bytes | None:
    async with sem:
        raw = await _fetch_img(http, url)
    return await asyncio.to_thread(_gray, raw, width) if raw else None


async def _render_article_chapter(
    post: dict,
    book: epub.EpubBook,
    http: httpx.AsyncClient | None,
    img_prefix: str = "",
    include_images: bool = True,
    max_images: int = MAX_IMAGES,
) -> tuple[str, str, str, str, str]:
    p = post.get("post") or post
    title = p.get("title") or "Substack"
    lang = p.get("language") or "en"
    author = ((p.get("publishedBylines") or [{}])[0]).get("name") or "Substack"
    pub_name = ""
    if isinstance(post.get("publication"), dict):
        pub_name = post["publication"].get("name") or ""
    elif isinstance(p.get("publication"), dict):
        pub_name = p["publication"].get("name") or ""

    soup = BeautifulSoup(p.get("body_html") or "", "html.parser")
    _clean(soup)

    imgs = soup.find_all("img")
    if not include_images or http is None:
        for img in imgs:
            img.decompose()
    else:
        for extra in imgs[max_images:]:
            extra.decompose()
        imgs = imgs[:max_images]
        if imgs:
            sem = asyncio.Semaphore(5)
            results = await asyncio.gather(
                *(_fetch_gray(http, sem, i.get("src") or i.get("data-src") or "", IMG_WIDTH) for i in imgs),
                return_exceptions=True,
            )
            n = 0
            for img, res in zip(imgs, results):
                if isinstance(res, bytes):
                    n += 1
                    uid = f"{img_prefix}img{n}"
                    name = f"images/{uid}.jpg"
                    book.add_item(epub.EpubItem(uid=uid, file_name=name,
                                                media_type="image/jpeg", content=res))
                    img["src"] = name
                else:
                    img.decompose()

    _whitelist(soup)

    date = (p.get("post_date") or "")[:10]
    meta_parts = [author]
    if pub_name and pub_name != author:
        meta_parts.append(pub_name)
    if date:
        meta_parts.append(date)

    head = f"<h1>{html.escape(title)}</h1>"
    if p.get("subtitle"):
        head += f"<p><em>{html.escape(p['subtitle'])}</em></p>"
    head += f"<p>{html.escape(' · '.join(meta_parts))}</p><hr/>"
    foot = ""
    if re.match(r"https?://", p.get("canonical_url") or ""):
        foot = f'<hr/><p><a href="{html.escape(p["canonical_url"])}">Original article</a></p>'
    return title, author, date, lang, head + str(soup) + foot


async def build_epub(post: dict, author_prefix: str = "", include_images: bool = True) -> bytes:
    p = post.get("post") or post
    title = p.get("title") or "Substack"
    lang = p.get("language") or "en"

    book = epub.EpubBook()
    book.set_identifier(f"substack-{p.get('id')}")
    book.set_title(title)
    book.set_language(lang)
    author = ((p.get("publishedBylines") or [{}])[0]).get("name") or "Substack"
    if author_prefix:
        # "Prefix" + "Last, First": readers that sort by author name then group everything under the prefix.
        shown = author_prefix + sort_name(author)
        book.add_author(shown, file_as=shown)
    else:
        book.add_author(author)

    if include_images:
        async with httpx.AsyncClient(
            follow_redirects=False, timeout=20, headers={"User-Agent": "Mozilla/5.0"}
        ) as http:  # deliberately without the Substack cookie
            _, _, _, lang, content = await _render_article_chapter(
                post, book, http, img_prefix="", include_images=True, max_images=MAX_IMAGES
            )
            cover = p.get("cover_image")
            if cover:
                try:
                    sem = asyncio.Semaphore(1)
                    cdata = await _fetch_gray(http, sem, cover, 400)
                    if cdata:
                        book.set_cover("cover.jpg", cdata, create_page=False)
                except Exception:
                    pass
    else:
        _, _, _, lang, content = await _render_article_chapter(
            post, book, None, img_prefix="", include_images=False, max_images=0
        )

    ch = epub.EpubHtml(title=title, file_name="article.xhtml", lang=lang)
    ch.content = content
    book.add_item(ch)
    book.toc = (ch,)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = [ch]

    buf = io.BytesIO()
    epub.write_epub(buf, book)
    return buf.getvalue()


async def build_digest_epub(
    feed_name: str,
    posts: list[dict],
    author_prefix: str = "",
    include_images: bool = True,
    date_label: str = "",
) -> bytes:
    if not posts:
        raise ValueError("No posts to build digest")

    mode = "full" if include_images else "text"
    ids = ",".join(str((post.get("post") or post).get("id") or "") for post in posts)
    digest_id = hashlib.sha256(f"{feed_name}:{mode}:{ids}".encode("utf-8")).hexdigest()[:16]

    label_parts = [p for p in (date_label,) if p]
    suffix = " [Text]" if not include_images else ""
    book_title = f"Substack {feed_name} Digest"
    if label_parts:
        book_title += f" ({' · '.join(label_parts)})"
    book_title += suffix

    book = epub.EpubBook()
    book.set_identifier(f"substack-digest-{digest_id}")
    book.set_title(book_title)
    book.set_language("en")
    shown_author = (author_prefix or "") + "Substack Digest"
    book.add_author(shown_author, file_as=shown_author)

    chapter_items: list[epub.EpubHtml] = []
    toc_rows: list[str] = []

    async def render_all(http: httpx.AsyncClient | None):
        for idx, post in enumerate(posts, start=1):
            p = post.get("post") or post
            pid = p.get("id") or idx
            title, author, date, lang, content = await _render_article_chapter(
                post,
                book,
                http,
                img_prefix=f"ch{idx:02d}_",
                include_images=include_images,
                max_images=DIGEST_MAX_IMAGES_PER_POST,
            )
            file_name = f"ch_{idx:02d}_{pid}.xhtml"
            ch_title = f"{idx}. {title} — {author}"
            ch = epub.EpubHtml(title=ch_title, file_name=file_name, lang=lang)
            ch.content = content
            book.add_item(ch)
            chapter_items.append(ch)

            pub_name = ""
            if isinstance(post.get("publication"), dict):
                pub_name = post["publication"].get("name") or ""
            elif isinstance(p.get("publication"), dict):
                pub_name = p["publication"].get("name") or ""
            meta = " · ".join(x for x in (author, pub_name if pub_name != author else "", date) if x)
            sub = p.get("subtitle") or ""
            sub_html = f"<br/><em>{html.escape(sub)}</em>" if sub else ""
            meta_html = f"<br/>{html.escape(meta)}" if meta else ""
            toc_rows.append(
                f'<li><a href="{html.escape(file_name)}">{html.escape(title)}</a>{meta_html}{sub_html}</li>'
            )

    if include_images:
        async with httpx.AsyncClient(
            follow_redirects=False, timeout=20, headers={"User-Agent": "Mozilla/5.0"}
        ) as http:  # deliberately without the Substack cookie
            await render_all(http)
    else:
        await render_all(None)

    mode_label = "With images" if include_images else "Text-only (fast)"
    intro_ch = epub.EpubHtml(title="Contents", file_name="intro.xhtml", lang="en")
    intro_ch.content = (
        f"<h1>{html.escape(book_title)}</h1>"
        f"<p>{len(chapter_items)} articles · {html.escape(mode_label)}</p>"
        f"<hr/><ol>{''.join(toc_rows)}</ol>"
    )
    book.add_item(intro_ch)

    book.toc = tuple([intro_ch, *chapter_items])
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = [intro_ch, *chapter_items]

    buf = io.BytesIO()
    epub.write_epub(buf, book)
    return buf.getvalue()
