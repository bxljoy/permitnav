"""What search engines and link previews are given (docs/DESIGN.md, "Found by search
engines"): the page's address-dependent tags, the words of the front page in the HTML
itself, robots.txt and a sitemap.

Only a site with accounts is offered to search engines: it is the public one. A site
without accounts (a deployment of one's own, a local run) asks not to be indexed, on every
page and in robots.txt.

The page is the built index.html; what depends on the path or on the site's address is
put into it as it is served. The words put into the front page are the page's own
(web/src/App.tsx, the way in), so that what a search engine reads is what a visitor sees
before the script has run; the script then draws the page over them.
"""

from __future__ import annotations

import html
import re

# The front page's words, as the way in says them (web/src/App.tsx: WELCOME_HEADLINE,
# WELCOME_ABOUT, WELCOME_MORE, the three points and the notice). Kept in step by a test.
HEADLINE = "Swedish immigration answers, backed by sources."
ABOUT = (
    "Ask about Swedish work and residence permits and Swedish citizenship in English or"
    " Swedish. See the laws, court rulings and Migrationsverket guidance behind the"
    " answers, including the rules that applied on a date you choose."
)
POINTS = (
    (
        "Cited legal sources",
        "Open the laws, court decisions and Migrationsverket guidance behind the answers.",
    ),
    (
        "Rules for the date you choose",
        "Check the rules that apply today, or those that applied on a specific date.",
    ),
    (
        "Clear when the answer is uncertain",
        "When PermitNav cannot confirm a definite answer from its sources, it tells you.",
    ),
)
NOTICE = "PermitNav is an AI. It is not legal advice; check with Migrationsverket before you act."
# The front page's way to the FAQ (permitnav.faq), as the way in says it.
FAQ_LINK = "Common questions about work permits and citizenship, answered with their sources"

PRIVACY_TITLE = "Privacy and terms · PermitNav"
PRIVACY_DESCRIPTION = (
    "What PermitNav does with what you type, who receives it, how long it is kept, and how"
    " to delete it."
)
# Paths offered to search engines, in the sitemap.
LISTED = ("/", "/privacy", "/faq")
# Pages that are a person's own or a step in signing in: never listed.
UNLISTED = ("/account", "/auth/email/finish")
NOINDEX = '<meta name="robots" content="noindex" />'


def _front() -> str:
    points = "".join(
        f"<li><strong>{html.escape(title)}.</strong> {html.escape(said)}</li>"
        for title, said in POINTS
    )
    return (
        '<main class="welcome"><div class="welcome-grid"><header class="welcome-head">'
        '<p class="wordmark">PermitNav</p>'
        f'<h1>{html.escape(HEADLINE)}</h1><p class="lede">{html.escape(ABOUT)}</p></header>'
        f'<section class="welcome-more"><ul class="points">{points}</ul>'
        f'<p class="faq-link"><a href="/faq">{html.escape(FAQ_LINK)}</a></p>'
        f'<p class="ai-notice">{html.escape(NOTICE)}</p></section></div></main>'
    )


def page(index: str, path: str, origin: str | None, body: str | None = None) -> str:
    """The page as served at `path`. `origin`: the site's public address (https://…), on a
    site with accounts; None on one without, which asks not to be indexed. `body`: for the
    FAQ, its content (permitnav.faq.body): the whole page, served without the app's script,
    so that what a search engine reads is all there is."""
    head: list[str] = []
    if origin is None or path in UNLISTED:
        head.append(NOINDEX)
    if origin is not None and path in LISTED:
        url = origin + path
        head += [
            f'<link rel="canonical" href="{html.escape(url)}" />',
            f'<meta property="og:url" content="{html.escape(url)}" />',
            f'<meta property="og:image" content="{html.escape(origin)}/og.png" />',
            '<meta property="og:image:width" content="1200" />',
            '<meta property="og:image:height" content="630" />',
            f'<meta property="og:image:alt" content="{html.escape(HEADLINE)}" />',
        ]
    if path == "/privacy":
        index = _retitle(index, PRIVACY_TITLE, PRIVACY_DESCRIPTION)
    if path == "/faq":
        from permitnav import faq

        index = _retitle(index, faq.TITLE, faq.DESCRIPTION)
        # The app's script would draw the chat over the page: the FAQ is plain HTML, with the
        # app's stylesheet and nothing else.
        index = re.sub(r"\s*<script\b[^>]*>.*?</script>", "", index, flags=re.S)
        index = re.sub(r'\s*<link rel="modulepreload"[^>]*>', "", index)
        index = index.replace('<div id="root"></div>', f'<div id="root">{body or ""}</div>', 1)
    out = index.replace("</head>", "".join(f"    {tag}\n" for tag in head) + "  </head>", 1)
    if path == "/":
        out = out.replace('<div id="root"></div>', f'<div id="root">{_front()}</div>', 1)
    return out


def _retitle(index: str, title: str, description: str) -> str:
    index = re.sub(r"<title>[^<]*</title>", f"<title>{html.escape(title)}</title>", index, count=1)
    for name in ('name="description"', 'property="og:description"'):
        index = re.sub(
            rf'(<meta\s+{name}\s+content=")[^"]*(")',
            lambda m: m.group(1) + html.escape(description) + m.group(2),
            index,
            count=1,
        )
    return re.sub(
        r'(<meta property="og:title" content=")[^"]*(")',
        lambda m: m.group(1) + html.escape(title) + m.group(2),
        index,
        count=1,
    )


def robots(origin: str | None) -> str:
    if origin is None:
        return "User-agent: *\nDisallow: /\n"
    lines = ["User-agent: *", "Allow: /"]
    lines += [
        # Not the account page nor the API's documentation: they say noindex themselves (a
        # meta tag, an X-Robots-Tag header), which a crawler kept out by robots.txt would
        # never read (and could then list their bare addresses).
        f"Disallow: {path}"
        for path in ("/auth/",)
    ]
    lines += ["", f"Sitemap: {origin}/sitemap.xml", ""]
    return "\n".join(lines)


def sitemap(origin: str) -> str:
    urls = "".join(f"  <url><loc>{html.escape(origin + path)}</loc></url>\n" for path in LISTED)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{urls}</urlset>\n"
    )
