"""News items let in one by one (2026-12-17): Migrationsverket's of 5 June 2026 says the new
citizenship rules apply to applications pending on 6 June; no other news page comes in."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from permitnav.answering.context import _dates
from permitnav.sources.http import FixtureHttp
from permitnav.sources.migrationsverket import (
    NEWS_ITEMS,
    SITE,
    Robots,
    excluded,
    fetch_page,
    finish_crawl,
    in_scope,
    is_news,
    saved_pages,
)

SV, EN = next(iter(NEWS_ITEMS.items()))
OTHER_NEWS = "/nyheter/2026-11-12-mojligt-att-aterkalla-svenskt-medborgarskap-i-vissa-fall.html"
OTHER_EN = "/en/news/2026-11-12-swedish-citizenship-may-be-revoked-in-certain-cases.html"
PAGE = b"<html><body><h1>Nyhet</h1></body></html>"


def test_only_the_named_news_items_are_in_scope() -> None:
    assert in_scope(SITE + SV) and not excluded(SITE + SV) and not excluded(SITE + EN)
    assert not in_scope(SITE + OTHER_NEWS) and excluded(SITE + OTHER_NEWS)
    assert excluded(SITE + OTHER_EN)  # another news item's English page stays out too
    assert not in_scope(SITE + "/nyhetsarkiv/nyareglerforsvensktmedborgarskapgallerfran6juni.html")
    assert is_news(SITE + SV) and is_news(SITE + EN) and not is_news(SITE + OTHER_NEWS)


def test_saved_news_pages_are_ingested_only_when_named(tmp_path: Path) -> None:
    urls = [SITE + p for p in (SV, EN, OTHER_NEWS, OTHER_EN)]
    http = FixtureHttp(dict.fromkeys(urls, PAGE))
    for url in urls:
        fetch_page(http, Robots(""), url, tmp_path)
    finish_crawl(tmp_path, fetched=urls, failed=[])
    assert [p.url for p in saved_pages(tmp_path)] == sorted([SITE + EN, SITE + SV])


def test_a_news_item_is_dated_as_an_announcement_for_the_model() -> None:
    seen = date(2026, 12, 17)
    assert _dates("web_page", None, None, seen, SITE + EN) == (
        "Migrationsverket's news item published 2026-06-05, as seen on 2026-12-17"
    )
    guidance = SITE + "/du-vill-ansoka/svenskt-medborgarskap.html"
    assert _dates("web_page", None, None, seen, guidance) == (
        "Migrationsverket's web page as seen on 2026-12-17"
    )
