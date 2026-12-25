"""What search engines and link previews are given (permitnav.site): a site with accounts is
offered to them, with the front page's words in the HTML itself; the pages that are a
person's own are not; a site without accounts asks not to be indexed at all."""

from __future__ import annotations

import html
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from permitnav import faq, site
from permitnav.api import create_app
from tests.test_api import TOKEN, FakeService
from tests.test_auth import SITE
from tests.test_conversations import Site

pytestmark = pytest.mark.db

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def built(tmp_path: Path) -> Path:
    """The page as the build makes it: the real index.html, an icon and the preview image."""
    (tmp_path / "index.html").write_text((ROOT / "web" / "index.html").read_text())
    (tmp_path / "favicon.svg").write_text("<svg/>")
    (tmp_path / "og.png").write_bytes((ROOT / "web" / "public" / "og.png").read_bytes())
    return tmp_path


def head(page: str) -> str:
    return page.split("</head>", 1)[0]


def test_a_site_with_accounts_is_offered_to_search_engines(corpus: str, built: Path) -> None:
    accounts = Site(corpus)
    app = create_app(accounts.service, token=None, auth=accounts.auth, web_dir=str(built))
    with TestClient(app, base_url=SITE) as visitor:
        front = visitor.get("/").text
        assert "noindex" not in head(front)
        assert f'<link rel="canonical" href="{SITE}/" />' in front
        assert f'<meta property="og:image" content="{SITE}/og.png" />' in front
        assert "<title>PermitNav · Swedish immigration answers, backed by sources</title>" in front
        assert 'name="description"' in front and "Not legal advice." in front
        # The front page's words are in the HTML itself, before any script has run.
        body = front.split('<div id="root">', 1)[1]
        assert body.index(site.HEADLINE) < body.index("</div>")
        assert site.NOTICE in body and "Cited legal sources." in body

        privacy = visitor.get("/privacy").text
        assert "noindex" not in head(privacy)
        assert f'<link rel="canonical" href="{SITE}/privacy" />' in privacy
        assert "<title>Privacy and terms · PermitNav</title>" in privacy
        assert head(privacy).count(site.PRIVACY_DESCRIPTION) == 2  # description and preview
        assert site.HEADLINE not in privacy.split("</head>", 1)[1]  # not the front page's words

        for own in ("/account", "/auth/email/finish"):
            page = visitor.get(own).text
            assert site.NOINDEX in head(page) and "canonical" not in page, own

        robots = visitor.get("/robots.txt")
        assert robots.headers["content-type"].startswith("text/plain")
        assert "Allow: /\n" in robots.text and f"Sitemap: {SITE}/sitemap.xml" in robots.text
        assert "Disallow: /auth/\n" in robots.text
        for own in ("/account", "/docs", "/redoc", "/openapi.json"):
            assert own not in robots.text, own  # their own noindex must be readable
        sitemap = visitor.get("/sitemap.xml")
        assert sitemap.headers["content-type"].startswith("application/xml")
        assert re.findall(r"<loc>([^<]+)</loc>", sitemap.text) == [
            f"{SITE}/",
            f"{SITE}/privacy",
            f"{SITE}/faq",
        ]
        image = visitor.get("/og.png")
        assert image.status_code == 200 and image.content[:8] == b"\x89PNG\r\n\x1a\n"
        # Nothing in the request can make it serve another file.
        secret = built / "secret.txt"
        secret.write_text("not for anyone")
        for params in ({"path": str(secret)}, {"name": str(secret)}, {"file": str(secret)}):
            for route in ("/og.png", "/favicon.svg"):
                assert b"not for anyone" not in visitor.get(route, params=params).content
        assert visitor.get("/favicon.svg").status_code == 200
        # Asked with HEAD (link previews, monitoring): the same answer, without a body.
        for path in (
            "/",
            "/privacy",
            "/faq",
            "/robots.txt",
            "/sitemap.xml",
            "/og.png",
            "/favicon.svg",
        ):
            asked = visitor.head(path)
            assert asked.status_code == 200 and asked.content == b"", path


def test_a_site_without_accounts_asks_not_to_be_indexed(built: Path) -> None:
    app = create_app(FakeService(), token=TOKEN, web_dir=str(built))
    with TestClient(app) as visitor:
        for path in ("/", "/privacy", "/account", "/faq"):
            page = visitor.get(path).text
            assert site.NOINDEX in head(page) and "canonical" not in page and "og:image" not in page
        assert visitor.get("/robots.txt").text == "User-agent: *\nDisallow: /\n"
        assert visitor.get("/sitemap.xml").status_code == 404


def test_the_faq_is_a_page_of_its_own_that_needs_no_script(corpus: str, built: Path) -> None:
    """Its own title, description, canonical address and preview; the answers, their sources
    and review dates in the HTML as sent; and not the app's script, which would draw the
    chat over it. An entry due for review is marked as the review says."""
    built_page = (
        (built / "index.html")
        .read_text()
        .replace(
            "</head>",
            '<script type="module" crossorigin src="/assets/index-x.js"></script>'
            '<link rel="modulepreload" crossorigin href="/assets/v.js"></head>',
        )
    )
    (built / "index.html").write_text(built_page)
    accounts = Site(corpus)
    asked: list[int] = []

    def review(entries: list[faq.Entry]) -> dict:
        asked.append(len(entries))
        return {"family-members": ["changed"]}

    app = create_app(
        accounts.service, token=None, auth=accounts.auth, web_dir=str(built), faq_review=review
    )
    with TestClient(app, base_url=SITE) as visitor:
        page = visitor.get("/faq")
        assert page.status_code == 200 and page.headers["cache-control"] == "no-cache"
        text, top = page.text, head(page.text)
        assert "noindex" not in top and "x-robots-tag" not in page.headers
        assert f"<title>{html.escape(faq.TITLE)}</title>" in top
        assert top.count(html.escape(faq.DESCRIPTION)) == 2  # description and preview
        assert f'<link rel="canonical" href="{SITE}/faq" />' in top
        assert f'<meta property="og:url" content="{SITE}/faq" />' in top
        assert f'<meta property="og:image" content="{SITE}/og.png" />' in top
        assert "<script" not in text and "modulepreload" not in text
        assert '<link rel="stylesheet"' in top or "/src/" not in top
        for e in faq.load():
            assert html.escape(e.question) in text and html.escape(e.answer) in text
        assert (
            text.count("Last checked against official sources:") == len(faq.load())
            and text.count("faq-due") == 1
        )
        assert asked == [len(faq.load())]

        # A slash at the end: to the page in one step, by a relative address, whatever the
        # query says.
        for path in ("/faq/", "/privacy/", "/account/", "/privacy/?page_path=https://x.example"):
            moved = visitor.get(path, follow_redirects=False)
            assert moved.status_code == 308, path
            assert moved.headers["location"] == path.split("?")[0].rstrip("/"), path

        # Outside production the API's documentation opens, and asks not to be listed; pages do not.
        for path in ("/docs", "/redoc", "/openapi.json"):
            docs = visitor.get(path)
            assert docs.status_code == 200 and docs.headers["x-robots-tag"] == "noindex", path
        for path in ("/", "/privacy", "/health"):
            assert "x-robots-tag" not in visitor.get(path).headers, path


def test_the_words_given_to_search_engines_are_the_pages_own() -> None:
    """The front page's words are put into the HTML from permitnav.site; the page draws its
    own from web/src/App.tsx. A change to one without the other fails here."""
    page = (ROOT / "web" / "src" / "App.tsx").read_text()
    said = " ".join(page.split())
    for words in (
        site.HEADLINE,
        site.NOTICE,
        site.FAQ_LINK,
        *(t for pair in site.POINTS for t in pair),
    ):
        assert words in said, words
    assert site.ABOUT.split(". ")[0] + "." in said  # the first sentence, and the second:
    assert site.ABOUT.split(". ", 1)[1] in said
