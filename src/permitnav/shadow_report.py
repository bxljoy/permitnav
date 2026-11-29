"""The review of a shadow comparison (permitnav.shadow): `permitnav shadow report`.

Numbers come from the judge_shadow table. The words (the question, the answer, what each
judge quoted as unsupported and why) are in no table; for each case shown they are read
from the trace in Langfuse, where the maintainer's own questions are recorded in full. So
the report prints the maintainer's own questions and answers: it is for their eyes, and it
is written to the terminal or a file they name, nowhere else.

With each case come the sources as the two judges were given them, so a flagged claim can
be checked against them. They are taken from the trace, from the very text the judges read
(and checked against the hash recorded for the row); nothing is searched again and nothing
is filled in from the corpus as it is today. Where the trace does not hold them, the report
says so. The answer model was shown the same sources, with one difference since ruling
notes were switched on: its copy of a ruling's passage also carried editorial notes on which
part of the ruling it is, which the judges are not given and the report does not show.

Disagreements come first and all of them are shown; then the answers both judges called
not faithful (did they quote the same claim?); then a random sample of the answers both
called faithful, the place where a miss by both would hide. Each case ends with a line for
the maintainer's own verdict, because a judge's verdict is not the truth of the matter.

The sample is the maintainer's own questions, asked while the shadow was on: a controlled
evaluation on real answers, not a statistically representative picture of production.
"""

from __future__ import annotations

import base64
import hashlib
import html
import http.client
import json
import os
import random
import re
import statistics
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC

from permitnav.evals.faithfulness import SHARED, shared_run
from permitnav.shadow import NOT_ELIGIBLE, SKIPPED, Row
from permitnav.tracing import LANGFUSE_EU

CAVEAT = (
    "These are the maintainer's own questions, asked while the shadow judge was on: a"
    " controlled evaluation on real answers, not a statistically representative production"
    " benchmark. A judge's verdict is not the truth; the review below is what decides."
)


SKIP_WORDS = {
    "busy": "the shadow judge was still reading the answer before",
    "sample_full": "the sample limit was reached",
    "budget": "the budget would have been passed",
    "duplicate": "the trace was in the sample already",
    "spend_cap": "the day's spend cap was reached",
    "spend_unreadable": "the day's spend could not be read",
}


SOURCES_HEADING = "# Sources the assistant was shown\n"  # evals.judge._faithfulness_material
_SOURCE = re.compile(r"\[(S\d+)\] ?(.*)")
_CITED = re.compile(r"\[S(\d+)\]")
_MARKER = re.compile(r"\b(?:S|sources?\s+)(\d+)\b", re.IGNORECASE)
_RANGE = re.compile(r"\bS(\d+)\]?(?:-|–|—|\s+to\s+|\s+through\s+)\[?S(\d+)\b", re.IGNORECASE)
ANSWER_HEADING = "# The assistant's answer\n"


def cited_markers(answer: str) -> set[str]:
    """The sources an answer cites: only the form the answer model writes, "[S3]" (an "S1
    certificate" in its prose is not a citation)."""
    return {f"S{int(n)}" for n in _CITED.findall(answer)}


def named_markers(text: str) -> set[str]:
    """The sources a judge's words name, read loosely: "S3", "[S3]", "s3", "source 3", and
    every one of a range written without spaces around its dash ("S1–S3") or with "to"."""
    named = {f"S{int(n)}" for n in _MARKER.findall(text)}
    for first, last in _RANGE.findall(text):
        low, high = sorted((int(first), int(last)))
        if high - low <= 50:
            named.update(f"S{n}" for n in range(low, high + 1))
    return named


_EMPHASIS = re.compile(r"[*_`\\]")


def _escaped(match: re.Match[str]) -> str:
    return "\\" + match[0]


@dataclass(frozen=True)
class SourceText:
    """One source as the judges were given it (the answer model's copy of a ruling may also
    have carried editorial notes: answering.context)."""

    marker: str
    title: str
    note: str  # its role and dates, as given
    text: str


@dataclass(frozen=True)
class Texts:
    """What the trace holds in words for one case; empty where the trace has none."""

    question: str = ""
    answer: str = ""
    deployed_claims: tuple[str, ...] = ()
    deployed_reason: str = ""
    shadow_claims: tuple[str, ...] = ()
    shadow_reason: str = ""
    problem: str = ""  # why there are no words, if there are none
    sources: tuple[SourceText, ...] = ()
    context_hash: str = ""  # sha256 of the text the judges were given, as found in the trace
    source_headers: int = 0  # pieces of that text that begin as a source does


Reader = Callable[[str], Texts]


def langfuse_reader(timeout_s: float = 30.0) -> Reader | None:
    """Reads a trace's texts from Langfuse with the keys in the environment; None when
    there are none."""
    public = os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
    secret = os.environ.get("LANGFUSE_SECRET_KEY", "").strip()
    if not public or not secret:
        return None
    host = os.environ.get("LANGFUSE_HOST", "").strip() or LANGFUSE_EU
    auth = base64.b64encode(f"{public}:{secret}".encode()).decode()

    def read(trace_id: str) -> Texts:
        query = urllib.parse.urlencode(
            {"traceId": trace_id, "limit": 100, "fields": "core,basic,io"}
        )
        request = urllib.request.Request(
            f"{host}/api/public/v2/observations?{query}",
            headers={"Authorization": f"Basic {auth}"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:
                reply = json.load(response)
        except (OSError, http.client.HTTPException, ValueError) as error:
            # One trace that cannot be read is one case without words, not a lost report.
            return Texts(problem=f"the trace could not be read ({type(error).__name__})")
        observations = reply.get("data") if isinstance(reply, dict) else None
        if not isinstance(observations, list):
            return Texts(problem="the trace could not be read (an unexpected reply)")
        return texts([o for o in observations if isinstance(o, dict)])

    return read


def _value(raw: object) -> object:
    """An input or output as Langfuse returns it: JSON in a string, or the value itself."""
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


def _judgement(raw: object) -> tuple[tuple[str, ...], str]:
    value = _value(raw)
    if not isinstance(value, dict):
        return (), ""
    claims = value.get("unsupported") or []
    if not isinstance(claims, list):
        claims = [claims]
    reason = str(value.get("reason") or "").removeprefix("faithfulness: ")
    return tuple(str(c) for c in claims), reason


def sources_of(material: str) -> tuple[SourceText, ...]:
    """The sources in the text a faithfulness judge was given. The heading that counts is
    the first one after the answer's heading that a first source follows (an answer, or a
    source's own text, could quote the heading). Sources are numbered in order, so a piece
    is a new source only when it begins with the next number and its second line is the
    note in parentheses; anything else belongs to the source before it (a source's own text
    may hold a rule, or a line that looks like a marker). A source's text is kept as found."""
    start = _sources_start(material)
    if start < 0:
        return ()
    found: list[SourceText] = []
    for piece in material[start:].split("\n\n---\n\n"):
        first, _, rest = piece.partition("\n")
        match = _SOURCE.fullmatch(first)
        second = rest.partition("\n")[0]
        expected = match is not None and match[1] == f"S{len(found) + 1}"
        if not (expected and second.startswith("(") and second.endswith(")")):
            match = None
        if match is None:
            if found:
                last = found[-1]
                found[-1] = SourceText(
                    last.marker, last.title, last.note, f"{last.text}\n\n---\n\n{piece}"
                )
            continue
        note, _, text = rest.partition("\n")
        found.append(SourceText(match[1], match[2].strip(), note[1:-1], text))
    return tuple(found)


def _header(piece: str) -> str | None:
    """The marker of a piece that begins as a source does ("[S2] title", then its note)."""
    first, _, rest = piece.partition("\n")
    match = _SOURCE.fullmatch(first)
    second = rest.partition("\n")[0]
    return match[1] if match and second.startswith("(") and second.endswith(")") else None


def _sources_start(material: str) -> int:
    """Where the sources begin in a judge's material; -1 if nowhere."""
    at = material.rfind(ANSWER_HEADING)
    at = material.find(SOURCES_HEADING, max(at, 0))
    while at >= 0:
        start = at + len(SOURCES_HEADING)
        if _header(material[start:].split("\n\n---\n\n", 1)[0]) == "S1":
            return start
        at = material.find(SOURCES_HEADING, start)
    return -1


def headers_in(material: str) -> int:
    """How many pieces of the sources begin as a source does: more than `sources_of`
    returns means some were read as part of the source before them."""
    start = _sources_start(material)
    if start < 0:
        return 0
    return sum(_header(piece) is not None for piece in material[start:].split("\n\n---\n\n"))


def _judges_material(observations: list[dict]) -> str:
    """The text the judges were given, from a judge's model call in the trace; "" if the
    trace holds none."""
    for observation in observations:
        if observation.get("name") != "judge":
            continue
        value = _value(observation.get("input"))
        messages = value.get("messages") if isinstance(value, dict) else None
        if isinstance(messages, list) and messages and isinstance(messages[0], dict):
            content = messages[0].get("content")
            if isinstance(content, str) and content:
                return content
    return ""


def texts(observations: list[dict]) -> Texts:
    """The words of one case from its trace's steps (their names are tracing's)."""
    named: dict[str, dict] = {}
    for observation in observations:
        named.setdefault(str(observation.get("name")), observation)
    answer_step = named.get("answer", {})
    question, answer = _value(answer_step.get("input")), _value(answer_step.get("output"))
    deployed = _judgement(named.get("live_judge", {}).get("output"))
    shadow = _judgement(named.get("shadow_judge", {}).get("output"))
    material = _judges_material(observations)
    found = Texts(
        sources=sources_of(material),
        source_headers=headers_in(material),
        context_hash=hashlib.sha256(material.encode("utf-8")).hexdigest() if material else "",
        question=question if isinstance(question, str) else "",
        answer=answer if isinstance(answer, str) else "",
        deployed_claims=deployed[0],
        deployed_reason=deployed[1],
        shadow_claims=shadow[0],
        shadow_reason=shadow[1],
    )
    if not found.question and not found.answer:
        return Texts(problem="the trace holds no text (not found, or older than Langfuse shows)")
    return found


def same_claim(a: tuple[str, ...], b: tuple[str, ...]) -> bool | None:
    """Whether the two judges quoted a claim in common (the same words, or a run of SHARED
    characters in both); None when one of them quoted none. A short claim that merely
    occurs inside a longer one ("30 days") is not taken for the same claim."""
    if not a or not b:
        return None
    return any(shared_run(x, y) >= SHARED or shared_run(x, y, whole=True) for x in a for y in b)


@dataclass
class Summary:
    rows: list[Row]
    compared: list[Row] = field(init=False)  # both judges gave a verdict
    failed: list[Row] = field(init=False)
    unfinished: list[Row] = field(init=False)

    def __post_init__(self) -> None:
        self.compared = [r for r in self.rows if r.shadow_status == "completed"]
        self.failed = [r for r in self.rows if r.shadow_status == "failed"]
        self.unfinished = [r for r in self.rows if r.state == "reserved"]

    def cell(self, deployed_faithful: bool, shadow_faithful: bool) -> list[Row]:
        return [
            r
            for r in self.compared
            if r.deployed_faithful is deployed_faithful and r.shadow_faithful is shadow_faithful
        ]


def _usd(values: list[float | None]) -> str:
    known = [v for v in values if v is not None]
    note = f" ({len(values) - len(known)} unpriced)" if len(known) < len(values) else ""
    return f"${sum(known):.4f}{note}"


def _latency(values: list[int]) -> str:
    if not values:
        return "n/a"
    return (
        f"median {statistics.median(values) / 1000:.1f} s, mean"
        f" {statistics.fmean(values) / 1000:.1f} s, longest {max(values) / 1000:.1f} s"
    )


def _judge_lines(name: str, rows: list[Row], prefix: str) -> list[str]:
    get = lambda r, k: getattr(r, f"{prefix}_{k}")  # noqa: E731
    settings = sorted(
        {(get(r, "model"), get(r, "effort") or "default", get(r, "version") or "") for r in rows}
    )
    flagged = sum(get(r, "faithful") is False for r in rows)
    times = [get(r, "latency_ms") for r in rows if get(r, "latency_ms") is not None]
    lines = [
        f"- **{name}**: " + "; ".join(f"`{m}`, effort {e}, version `{v}`" for m, e, v in settings),
        f"  - called not faithful: {flagged} of {len(rows)}",
        f"  - tokens: {sum(get(r, 'input_tokens') or 0 for r in rows):,} in,"
        f" {sum(get(r, 'output_tokens') or 0 for r in rows):,} out;"
        f" model calls: {sum(get(r, 'calls') or 0 for r in rows)}",
        f"  - cost: {_usd([get(r, 'cost_usd') for r in rows])}",
        f"  - latency: {_latency(times)}",
    ]
    if len(settings) > 1:
        lines.append("  - **more than one setting in this sample: read the rows apart**")
    return lines


def _verdict(faithful: bool | None) -> str:
    return "?" if faithful is None else ("faithful" if faithful else "NOT faithful")


def _sources(row: Row, found: Texts) -> list[str]:
    """The sources of this answer as the judges were given them: those the answer cites or
    a judge names in full, the others folded away (still complete). Never reconstructed:
    without them, said so."""
    lines = ["**Sources, as the judges were given them**", ""]
    matches = found.context_hash == row.context_hash
    if not found.context_hash:
        return [
            *lines,
            "Unavailable: the trace does not hold the source context (not reconstructed).",
            "",
        ]
    if not found.sources:
        hashed = (
            "it matches the recorded hash" if matches else "it does not match the recorded hash"
        )
        return [
            *lines,
            f"Unavailable: the trace holds the text the judges were given ({hashed}), but no"
            " sources could be read out of it (not reconstructed). Open the trace to read it.",
            "",
        ]
    count = f"{len(found.sources)} source" + ("" if len(found.sources) == 1 else "s")
    if matches:
        lines.append(
            f"{count}, from the text both judges were given (it matches"
            f" the hash recorded for this answer, `{row.context_hash[:12]}`)."
        )
    else:
        lines.append(
            f"{count} from the trace. **Their hash does not match the one"
            " recorded for this answer**: treat them as possibly not what the judges saw."
        )
    if found.source_headers > len(found.sources):
        lines.append(
            f"**{found.source_headers} pieces of that text begin as a source does**: some"
            " sources may be printed inside the one before them."
        )
    lines += [
        "A ruling's passage is printed as the judges read it. With ruling notes on, the"
        " answer model's copy also carried editorial notes on which part of the ruling it"
        " is; they are not shown here.",
        "",
    ]
    said = " ".join(
        [found.deployed_reason, found.shadow_reason]
        + list(found.deployed_claims)
        + list(found.shadow_claims)
    )
    named = cited_markers(found.answer) | named_markers(said)
    for source in found.sources:
        head = f"[{source.marker}] {source.title}" + (f" ({source.note})" if source.note else "")
        quoted = "\n".join(f"> {line}" if line else ">" for line in source.text.splitlines())
        if source.marker in named:
            lines += [f"**{_EMPHASIS.sub(_escaped, head)}**", "", quoted, ""]
        else:
            lines += [
                "<details>",
                f"<summary>{html.escape(head)} (no marker for it in the answer or in the"
                " judges' words)</summary>",
                "",
                quoted,
                "",
                "</details>",
                "",
            ]
    return lines


def _case(number: int, row: Row, read: Reader | None, with_sources: bool = True) -> list[str]:
    lines = [
        f"### {number}. trace `{row.trace_id}` ({row.at.astimezone(UTC):%Y-%m-%d %H:%M} UTC)",
        "",
        f"- deployed: **{_verdict(row.deployed_faithful)}**, {row.deployed_unsupported} claims"
        f" listed, {row.deployed_latency_ms / 1000:.1f} s",
        f"- shadow: **{_verdict(row.shadow_faithful)}**, {row.shadow_unsupported or 0} claims"
        f" listed, {(row.shadow_latency_ms or 0) / 1000:.1f} s",
    ]
    if read is None:
        return [*lines, ""]
    found = read(row.trace_id)
    if found.problem:
        return [*lines, f"- {found.problem}", ""]
    lines += ["", "**Question**", "", found.question, "", "**Answer**", "", found.answer, ""]
    for name, claims, reason in (
        ("Deployed judge", found.deployed_claims, found.deployed_reason),
        ("Shadow judge", found.shadow_claims, found.shadow_reason),
    ):
        lines.append(f"**{name} quoted as unsupported**")
        lines.append("")
        lines += [f"- {claim}" for claim in claims] or ["- (nothing)"]
        if reason:
            lines += ["", f"Its reason: {reason}"]
        lines.append("")
    same = same_claim(found.deployed_claims, found.shadow_claims)
    if same is not None:
        lines += [f"Both quoted a claim in common: **{'yes' if same else 'no'}**", ""]
    if with_sources:
        lines += _sources(row, found)
    lines += [
        "Review: [ ] faithful  [ ] not faithful. The unsupported claim, if any, was named"
        " by: [ ] deployed  [ ] shadow  [ ] neither",
        "",
    ]
    return lines


def report(
    rows: list[Row],
    *,
    limit: int | None = None,
    budget_usd: float | None = None,
    agreements: int = 10,
    seed: int = 0,
    read: Reader | None = None,
    skips: dict[str, int] | None = None,
    sources: bool = True,
) -> list[str]:
    """The review as Markdown lines. `read` fetches a case's words; None: numbers only."""
    s = Summary(rows)
    charged = sum(float(r.charged_usd) for r in rows)
    of_limit = f" of {limit}" if limit else ""
    of_budget = f" of ${budget_usd:.2f}" if budget_usd else ""
    lines = ["# Shadow judge review", "", CAVEAT, ""]
    skips = skips or {}
    skipped = {reason: skips.get(reason, 0) for reason in SKIPPED if skips.get(reason)}
    not_eligible = sum(skips.get(reason, 0) for reason in NOT_ELIGIBLE)
    why = ", ".join(f"{SKIP_WORDS[r]}: {n}" for r, n in skipped.items())
    lines += [
        "## Totals",
        "",
        "Eligible: one of the maintainer's own answers that the deployed judge completed"
        " while the shadow was on.",
        "",
        f"- eligible answers: {len(rows) + sum(skipped.values())}",
        f"- sampled (a shadow call was made or begun): {len(rows)}",
        f"- skipped: {sum(skipped.values())}" + (f" ({why})" if why else ""),
        f"- judged answers that were not the maintainer's, never eligible: {not_eligible}",
        f"- answers both judges read: {len(s.compared)}{of_limit}",
        f"- shadow calls that failed: {len(s.failed)} (charged at the estimate, place given back)",
        f"- unfinished (cut off; they keep a place and an estimate): {len(s.unfinished)}",
        f"- held against the budget: ${charged:.4f}{of_budget}",
    ]
    hashes = {r.prompt_hash for r in rows}
    if len(hashes) > 1:
        lines.append(f"- **{len(hashes)} different prompt versions in this sample**")
    if not s.compared:
        return [*lines, "", "Nothing to review yet."]
    agree = len(s.cell(True, True)) + len(s.cell(False, False))
    lines += [
        f"- the judges agree on {agree} of {len(s.compared)} ({agree / len(s.compared):.0%})",
        "",
        "| | shadow: faithful | shadow: not faithful |",
        "|---|---|---|",
        f"| deployed: faithful | {len(s.cell(True, True))} | {len(s.cell(True, False))} |",
        f"| deployed: not faithful | {len(s.cell(False, True))} | {len(s.cell(False, False))} |",
        "",
        "## The two judges",
        "",
        *_judge_lines("Deployed", s.compared, "deployed"),
        *_judge_lines("Shadow", s.compared, "shadow"),
        "",
    ]
    newest = lambda found: sorted(found, key=lambda r: r.id, reverse=True)  # noqa: E731
    both_faithful = s.cell(True, True)
    picked = random.Random(seed).sample(both_faithful, min(agreements, len(both_faithful)))
    sections = [
        ("Only the shadow judge says not faithful", newest(s.cell(True, False)), "all"),
        ("Only the deployed judge says not faithful", newest(s.cell(False, True)), "all"),
        ("Both say not faithful", newest(s.cell(False, False)), "all"),
        (
            "Both say faithful",
            sorted(picked, key=lambda r: r.id),
            f"a random {len(picked)} of {len(both_faithful)}, seed {seed}",
        ),
    ]
    number = 0
    for title, found, which in sections:
        lines += [f"## {title} ({which}: {len(found)})", ""]
        if not found:
            lines += ["None.", ""]
        for row in found:
            number += 1
            lines += _case(number, row, read, sources)
    return lines
