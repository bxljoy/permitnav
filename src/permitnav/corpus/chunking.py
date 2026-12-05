"""Splitting a version's text into chunks (phase 1 builds both strategies phase 2 compares).

- `structure`: one chunk per version, the heading prepended ("6 kap. Arbetstillstånd, 2 §").
  A version longer than `max_tokens` is split at paragraph breaks, each piece with the heading.
- `fixed500`: the baseline. Windows of ~500 tokens with 15% overlap over the version's text,
  no heading. Chunks never cross units, because citations and metrics count units (D2).

Token counts are estimated as characters / 4. That is close enough to split by; exact counts
come from the embedding model's tokenizer if phase 2 needs them.
"""

from __future__ import annotations

import re

STRATEGIES = ("structure", "fixed500")


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def chunk_text(strategy: str, heading: str, text: str, max_tokens: int = 800) -> list[str]:
    if strategy == "structure":
        return _structure(heading, text, max_tokens)
    if strategy == "fixed500":
        return _fixed(text, size=500, overlap=75)
    raise ValueError(f"unknown chunking strategy: {strategy!r}")


def _structure(heading: str, text: str, max_tokens: int) -> list[str]:
    def with_heading(body: str) -> str:
        return f"{heading}\n\n{body}"

    def fits(body: str) -> bool:
        return estimate_tokens(with_heading(body)) <= max_tokens

    if fits(text):
        return [with_heading(text)]
    # Room left for the body once the heading is in; the -1 absorbs rounding in the estimate.
    budget = max_tokens - estimate_tokens(with_heading("")) - 1
    if budget < 8:
        raise ValueError(f"heading too long to chunk within {max_tokens} tokens: {heading[:60]!r}")
    pieces: list[str] = []
    current: list[str] = []
    for paragraph in text.split("\n\n"):
        if current and not fits("\n\n".join([*current, paragraph])):
            pieces.append("\n\n".join(current))
            current = [paragraph]
        else:
            current.append(paragraph)
    if current:
        pieces.append("\n\n".join(current))
    chunks: list[str] = []
    for piece in pieces:  # a single paragraph longer than the budget falls back to windows
        if fits(piece):
            chunks.append(with_heading(piece))
        else:
            chunks += [with_heading(w) for w in _fixed(piece, size=budget, overlap=budget // 7)]
    return chunks


_NUMBERED = re.compile(r"\d+\.\s")  # "2. utlänningen har beviljats …"
_LETTERED = re.compile(r"[a-zåäö]\)\s")  # "a) i Sverige eller …"
_DASHED = re.compile(r"[-–—]\s")  # "– adoptionsbeslutet har meddelats …"
MIN_POINT_CHARS = 40  # shorter ("1. är under 18 år,") says too little alone to be found by


def points(heading: str, text: str, max_tokens: int = 800) -> list[str]:
    """The numbered points of a law section, each as a chunk of its own under the section's
    heading, for sections that have at least two (docs/DESIGN.md, "Points of a law section").

    A section that lists unrelated cases in one sentence matches a question about one of
    them weakly as a whole; the point alone matches it well. A point's sub-points (lettered,
    or set off with a dash) stay with it; letters that stand straight under a paragraph are
    points themselves. The
    sentence that leads into the points is left out: it says what all the points share,
    which is what made the whole section a weak match (measured: with it, the point for a
    job that ended ranked 6th to 56th among law sections for four wordings of the question;
    without it, 1st or 2nd). Paragraphs that are no points make no chunk here; the chunk of
    the whole section has them."""
    found: list[str] = []
    numbered = False  # the open point is a numbered one: letters under it are its own
    open_point = False  # the last paragraph belongs to a point: a dash under it is its own
    for paragraph in (p.strip() for p in text.split("\n\n")):
        lettered = bool(_LETTERED.match(paragraph))
        if _NUMBERED.match(paragraph) or (lettered and not numbered):
            found.append(paragraph)
            numbered, open_point = not lettered, True
        elif (lettered and numbered) or (_DASHED.match(paragraph) and open_point):
            found[-1] += "\n\n" + paragraph
        else:
            numbered = open_point = False
    if len(found) < 2:
        return []
    chunks = [f"{heading}\n\n{body}" for body in found if len(body) >= MIN_POINT_CHARS]
    return [chunk for chunk in chunks if estimate_tokens(chunk) <= max_tokens]


def _fixed(text: str, size: int, overlap: int) -> list[str]:
    """Windows of `size` tokens (by the estimate) stepping by size - overlap, cut at spaces."""
    if size < 1 or not 0 <= overlap < size:
        raise ValueError(f"bad window: size={size}, overlap={overlap}")
    width, step = size * 4, (size - overlap) * 4
    if len(text) <= width:
        return [text]
    chunks, start = [], 0
    while start < len(text):
        end = min(len(text), start + width)
        if end < len(text):
            space = text.rfind(" ", start + step, end)
            end = space if space > start else end
        chunks.append(text[start:end].strip())
        if end >= len(text):
            break
        next_start = max(start + step, end - overlap * 4)
        space = text.find(" ", next_start)
        start = space + 1 if 0 <= space < end else next_start
    return [c for c in chunks if c]
