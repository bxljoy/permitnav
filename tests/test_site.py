"""What search engines and link previews are given (permitnav.site): a site with accounts is
offered to them, with the front page's words in the HTML itself; the pages that are a
person's own are not; a site without accounts asks not to be indexed at all."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from permitnav import site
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
        for hidden in ("/auth/", "/docs"):
            assert f"Disallow: {hidden}\n" in robots.text
        assert "/account" not in robots.text  # its own noindex must be readable
        sitemap = visitor.get("/sitemap.xml")
        assert sitemap.headers["content-type"].startswith("application/xml")
        assert re.findall(r"<loc>([^<]+)</loc>", sitemap.text) == [f"{SITE}/", f"{SITE}/privacy"]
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
        for path in ("/", "/privacy", "/robots.txt", "/sitemap.xml", "/og.png", "/favicon.svg"):
            asked = visitor.head(path)
            assert asked.status_code == 200 and asked.content == b"", path


def test_a_site_without_accounts_asks_not_to_be_indexed(built: Path) -> None:
    app = create_app(FakeService(), token=TOKEN, web_dir=str(built))
    with TestClient(app) as visitor:
        for path in ("/", "/privacy", "/account"):
            page = visitor.get(path).text
            assert site.NOINDEX in head(page) and "canonical" not in page and "og:image" not in page
        assert visitor.get("/robots.txt").text == "User-agent: *\nDisallow: /\n"
        assert visitor.get("/sitemap.xml").status_code == 404


def test_the_words_given_to_search_engines_are_the_pages_own() -> None:
    """The front page's words are put into the HTML from permitnav.site; the page draws its
    own from web/src/App.tsx. A change to one without the other fails here."""
    page = (ROOT / "web" / "src" / "App.tsx").read_text()
    said = " ".join(page.split())
    for words in (site.HEADLINE, site.NOTICE, *(t for pair in site.POINTS for t in pair)):
        assert words in said, words
    assert site.ABOUT.split(". ")[0] + "." in said  # the first sentence, and the second:
    assert site.ABOUT.split(". ", 1)[1] in said
