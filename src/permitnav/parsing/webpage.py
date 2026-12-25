"""Parser for Migrationsverket's web pages (D2, D5, D6, D22).

Each page becomes one unit per `h2` section of the main content, with the heading id as the
anchor: `web:sv/du-vill-ansoka/arbeta/.../anstalld#kravforattfaarbetstillstand`. Text before
the first `h2` becomes an `#intro` unit. Sub-headings (h3, h4) stay inside their section's
text, written in the order of the page; a table row is one line, its cells divided by " | ".
Pages are dated by when the crawler saw them (`time_basis = "observed"`).

The page's `hreflang` links pair the Swedish and English versions (D6). Pure function, no I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Tag
from bs4.element import CData, NavigableString

from permitnav.parsing.types import ParsedUnit

SITE = "https://www.migrationsverket.se"
# Raise it with any change here that gives a stored page another text: the stored sections
# are then read again from their own downloads (corpus.reread) before any page is ingested.
# 2 (2026-11-29): text in the order of the page; a table row as one line.
READING = 2
MAIN = ".mv-main-content"
SKIP_SECTIONS = {"nyheter", "news"}  # news listings, not guidance
# Elements that hold text of their own. A string belongs to its nearest such ancestor, so text
# is collected once, including text in a plain <div> or before a nested list.
BLOCK_TAGS = frozenset(
    {
        "p",
        "li",
        "h3",
        "h4",
        "h5",
        "h6",
        "td",
        "th",
        "dt",
        "dd",
        "div",
        "blockquote",
        "section",
        "article",
        "figcaption",
        "caption",
        "pre",
        "ul",
        "ol",
        "dl",
        "table",
        "tr",
    }
)
HEADINGS = frozenset({"h3", "h4", "h5", "h6"})
CELLS = ("td", "th")
WHITESPACE = re.compile(r"\s+")
# What a page's guidance can depend on besides its words (`same_guidance`). Every other
# attribute is left out: the site writes new random values into them on each visit.
KEPT_ATTRIBUTES = ("alt", "colspan", "datetime", "href", "rowspan", "src", "title")
SESSION = re.compile(r";jsessionid=[^?#]*", re.IGNORECASE)


@dataclass
class Page:
    url: str
    language: str  # sv | en
    title: str
    translations: dict[str, str] = field(default_factory=dict)  # language -> url
    units: list[ParsedUnit] = field(default_factory=list)


def page_path(url: str) -> tuple[str, str]:
    """(language, path) for a page URL: /en/... is English, everything else Swedish."""
    path = urlsplit(url).path.removesuffix(".html").strip("/")
    if path.startswith("en/"):
        return "en", path.removeprefix("en/")
    return "sv", path


def parse_page(html: str, url: str) -> Page:
    soup = BeautifulSoup(html, "html.parser")
    language, path = page_path(url)
    title = _text(soup.title) if soup.title else path
    title = re.sub(r"\s+[–-]\s+(Migrationsverket|Swedish Migration Agency)$", "", title)
    page = Page(url=url, language=language, title=title, translations=_translations(soup))

    main = soup.select_one(MAIN)
    if main is None:
        raise ValueError(f"{url}: no main content ({MAIN})")
    for tag in main.select("script, style, noscript, nav, form, button"):
        tag.decompose()

    sections: list[tuple[str, str, str, list[str]]] = []  # (anchor, fragment, heading, text)
    current: tuple[str, str, str, list[str]] = ("intro", "", title, [])
    used: set[str] = set()
    blocks = {id(block) for block in main.find_all(BLOCK_TAGS)}
    owner: Tag | None = None  # the block whose text is being collected
    parts: list[str] = []
    written: set[int] = set()  # table rows already in the text
    rows: dict[int, list[str]] = {}  # a row's cells, worked out a table at a time

    def flush() -> None:
        """End the run of text collected for `owner`: one line of the section."""
        text = WHITESPACE.sub(" ", " ".join(parts)).strip()
        parts.clear()
        if not text or owner is None:
            return
        paragraphs = current[3]
        if owner.name == "tr":
            # A table row is one line, an empty cell included, so that a figure keeps its
            # column: a cell a line, two equal neighbours looked like one repeated line.
            # Written once, and never taken for a repeated line: two rows can be equal.
            if id(owner) in written:
                return
            written.add(id(owner))
            cells = _row(owner, rows)
            if any(cells):
                paragraphs.append(" | ".join(cells))
            return
        if owner.name in HEADINGS:
            text = f"## {text}"
        elif owner.name == "li" or owner.find_parent("li") is not None:
            text = f"- {text}"  # a list item, or a paragraph inside one
        if not paragraphs or paragraphs[-1] != text:  # tab copies sometimes repeat a line
            paragraphs.append(text)

    # In the order of the page: a block's text that comes after a block nested in it (a
    # heading and then its figure in one <div>) is written after that block, not before it.
    for node in main.descendants:
        if isinstance(node, Tag):
            if node.name == "h2":
                flush()
                owner = None
                sections.append(current)
                heading = _text(node)
                slug, fragment = _anchor(node, heading)
                anchor, n = slug, 1
                while anchor in used:  # repeated headings (tab copies): -2, -3, ... never reused
                    n += 1
                    anchor = f"{slug}-{n}"
                used.add(anchor)
                current = (anchor, fragment, heading, [])
            continue
        if type(node) is not NavigableString:
            continue  # comments, CDATA and the like
        holder = next((a for a in node.parents if a.name in BLOCK_TAGS or a.name == "h2"), None)
        if holder is None or id(holder) not in blocks:
            continue  # a section heading's own words, or text outside every block
        if holder.name != "caption":
            row = node.find_parent("tr")  # whatever the cell holds, it belongs to its row
            if row is not None and id(row) in blocks:
                holder = row
        if holder is not owner:
            flush()
            owner = holder
        parts.append(str(node))
    flush()
    sections.append(current)

    for anchor, fragment, heading, paragraphs in sections:
        if not paragraphs or heading.lower() in SKIP_SECTIONS:
            continue
        page.units.append(
            ParsedUnit(
                unit_id=f"web:{language}/{path}#{anchor}",
                source_type="web_page",
                authority="web_page",
                language=language,
                document=url,
                heading=title if anchor == "intro" else f"{title} › {heading}",
                # The page's own element id, so the link jumps to the section.
                url=f"{url}#{fragment}" if fragment else url,
                text="\n".join(paragraphs),
                time_basis="observed",
            )
        )
    return page


def same_guidance(old: bytes, new: bytes) -> bool:
    """Whether two downloads of a page hold the same guidance: the same title, language links
    and main content, down to its elements, words, links and pictures.

    Two visits never give the same bytes: scripts carry a new nonce each time, and page
    components new random ids. What is not compared (scripts, styles, menus, those ids) is
    never read by `parse_page`. In doubt, a page without a main content say, the answer is no."""
    was = _guidance(old)
    return was is not None and was == _guidance(new)


def _guidance(content: bytes) -> list[str] | None:
    try:
        soup = BeautifulSoup(content.decode("utf-8"), "html.parser")
    except UnicodeDecodeError:
        return None
    main = soup.select_one(MAIN)
    if main is None:
        return None
    for tag in main.select("script, style, noscript"):
        tag.decompose()
    found = [_text(soup.title), *(f"{k} {v}" for k, v in sorted(_translations(soup).items()))]

    # A list of what is still to come, not a call for each level: markup can nest without end.
    left: list[object] = [main]
    while left:
        node = left.pop()
        if isinstance(node, Tag):
            kept = [
                f"{a}={SESSION.sub('', str(node[a]))}" for a in KEPT_ATTRIBUTES if node.has_attr(a)
            ]
            name = str(node.get("id") or "")
            # A section's name, and where links to it land (`_anchor`). Not the headings of
            # cards: theirs were seen to change from one night to the next, with the same words.
            if name.startswith("h-") or (node.name == "h2" and not name.startswith("card-")):
                kept.append(f"id={name}")
            found.append(f"<{node.name} {' '.join(kept)}>")
            left.append(f"</{node.name}>")
            left += reversed(node.contents)
        elif type(node) in (NavigableString, CData, str):  # not comments; str: an end above
            words = WHITESPACE.sub(" ", str(node))
            found.append(f"<![CDATA[{words}" if type(node) is CData else words)
    return found


def _row(row: Tag, rows: dict[int, list[str]]) -> list[str]:
    """The cells of a table row, one for every column: a cell that spans columns or rows is
    repeated in each place it covers, so that the cells after it stay in their columns."""
    if id(row) not in rows:
        table = row.find_parent("table")
        own = (
            [row]
            if table is None
            else [r for r in table.find_all("tr") if r.find_parent("table") is table]
        )
        below: dict[int, tuple[int, str]] = {}  # column -> (rows still covered, text)
        for each in own:
            cells: list[str] = []

            for cell in each.find_all(CELLS, recursive=False):
                _carry(cells, below)
                text = _text(cell)
                for _ in range(_span(cell, "colspan")):
                    if _span(cell, "rowspan") > 1:
                        below[len(cells)] = (_span(cell, "rowspan") - 1, text)
                    cells.append(text)
            _carry(cells, below)
            rows[id(each)] = cells
    return rows.get(id(row), [])


def _carry(cells: list[str], below: dict[int, tuple[int, str]]) -> None:
    """Fill the next columns of a row from cells above that still cover them."""
    while len(cells) in below:
        left, text = below.pop(len(cells))
        if left > 1:
            below[len(cells)] = (left - 1, text)
        cells.append(text)


def _span(cell: Tag, name: str) -> int:
    value = str(cell.get(name) or "1")
    return min(int(value), 50) if value.isascii() and value.isdigit() and int(value) > 0 else 1


def _text(element: Tag | NavigableString | None) -> str:
    if element is None:
        return ""
    return WHITESPACE.sub(" ", element.get_text(" ", strip=True)).strip()


def _anchor(h2: Tag, heading: str) -> tuple[str, str]:
    """(slug for the unit id, the page's own element id for the link fragment).

    Only the site's heading anchors (`h-…`, made from the heading text) go into the unit id.
    Other ids come from page components (`card-header-4Y2vfY9CK1nvwnbX`) and can change on any
    publish, which would give the same section a new id; the heading text is used instead.
    """
    element_id = str(h2.get("id") or "")
    raw = (element_id.removeprefix("h-") if element_id.startswith("h-") else "") or heading
    slug = re.sub(r"[^a-z0-9]+", "-", _ascii(raw.lower())).strip("-")
    return slug or "section", element_id


def _ascii(text: str) -> str:
    return text.translate(str.maketrans("åäöéü", "aaoeu"))


def _translations(soup: BeautifulSoup) -> dict[str, str]:
    found: dict[str, str] = {}
    for link in soup.find_all("link", hreflang=True):
        if not isinstance(link, Tag):
            continue
        lang = str(link.get("hreflang", "")).lower()
        href = str(link.get("href", ""))
        if lang.startswith("sv"):
            found["sv"] = href
        elif lang.startswith("en"):
            found["en"] = href
    return found
