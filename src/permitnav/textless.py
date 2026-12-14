"""Failures are logged by their kind and place, never by their text.

An exception's message, its traceback, or a library's message built from it can repeat what
the code was working on: a question, an answer, a database row. The logs of the API and the
CLI are kept for up to about a month (deploy/compose.prod.yml), so none of that may reach them.
`install` makes every log record say only the kind of failure and where it happened, whoever
logs it, and routes the failures that would otherwise print straight to stderr (an uncaught
error in the main thread or another thread, an "unraisable" one) through logging, so that they
are said the same way. docs/DESIGN.md, "Bounded container logs".
"""

from __future__ import annotations

import logging
import re
import sys
import threading
import traceback
from typing import Any

TRACEBACK = "Traceback (most recent call last)"
_FRAME = re.compile(r'File "([^"]+)", line (\d+)')
_HEADER = re.compile(r"^([A-Za-z_][\w.]*)(?::\s?(.*)|$)")  # "psycopg.errors.UniqueViolation: …"
_PLAIN: set[str] = set()  # names of the exception types whose message is fixed wording


def plain[E: type[BaseException]](kind: E) -> E:
    """Mark an exception type whose message is only fixed wording (a reason, a status, a
    setting's name), never data: its message is kept wherever it is logged, because it is
    what an operator needs (account deletion's "unconfirmed", the spend cap, a setting
    that is wrong)."""
    kind.plain = True  # type: ignore[attr-defined]
    _PLAIN.add(f"{kind.__module__}.{kind.__qualname__}")
    return kind


@plain
class Misconfigured(RuntimeError, ValueError):
    """A setting that is missing or wrong, said in fixed wording: the service will not start.
    Both a RuntimeError and a ValueError, so that callers catching either are unchanged."""


@plain
class Public(RuntimeError):
    """A failure whose message holds only public facts: a public source's URL, an HTTP
    status, a document's number (the nightly refresh's fetchers)."""


def place(error: BaseException) -> str:
    """Where an exception was raised, as file and line numbers only: the frames in this
    package (the path through our own code), then the innermost frame when it is a
    library's. No source line, no local value, no message."""
    frames = traceback.extract_tb(error.__traceback__) if error.__traceback__ else []
    if not frames:
        return "unknown"

    def name(frame: traceback.FrameSummary) -> str:
        parts = frame.filename.replace("\\", "/").split("/")
        return f"{'/'.join(parts[-2:])}:{frame.lineno}"

    def own(frame: traceback.FrameSummary) -> bool:  # this package, wherever it is installed
        path = frame.filename.replace("\\", "/")
        return "/src/permitnav/" in path or "/site-packages/permitnav/" in path

    ours = [name(f) for f in frames if own(f)]
    path = " > ".join(ours[-6:])
    last = name(frames[-1])
    if not ours:
        return last
    return path if ours[-1] == last else f"{path} > {last}"


def said(error: BaseException) -> str:
    """The exception's type, the types it was raised from, outermost first, and its place."""
    chain: list[str] = []
    cause = error.__cause__ or error.__context__
    while cause is not None and len(chain) < 4:
        chain.append(type(cause).__name__)
        cause = cause.__cause__ or cause.__context__
    wording = ""
    if getattr(error, "plain", False):  # str() only for our own types: another's may raise
        first = (str(error).splitlines() or [""])[0]
        wording = f": {first}" if first else ""
    causes = "".join(f" from {c}" for c in chain)
    return f"{type(error).__name__}{wording}{causes} at {place(error)}"


def traceback_said(text: str) -> str:
    """A traceback that reached a log as text (uvicorn logs a failed startup or shutdown that
    way), read only as far as its header: the indented block after the last "Traceback"
    line gives the frames, the first unindented line after it is the header, and nothing
    after the header (the exception's message) is read. A header that is not `Type` or
    `Type: …` gives "unknown". The header's wording is kept only for a `plain` type."""
    block = text.rsplit(TRACEBACK, 1)[-1].splitlines()[1:]
    frames: list[str] = []
    header = ""
    for line in block:
        if not line.strip():
            continue
        if line != line.lstrip():  # a frame, its source line, or a caret line
            found = _FRAME.match(line.strip())
            if found:
                path, number = found.groups()
                frames.append(f"{'/'.join(path.replace(chr(92), '/').split('/')[-2:])}:{number}")
            continue
        header = line
        break
    found = _HEADER.match(header) if frames else None  # no frame before it: not a header
    kind = found.group(1).split(".")[-1] if found else "unknown"
    ours = found is not None and found.group(1) in _PLAIN  # the full name, as Python prints it
    wording = f": {found.group(2)}" if ours and found and found.group(2) else ""
    return f"{kind}{wording} at {' > '.join(frames[-6:]) or 'unknown'}"


def _plain(value: Any, depth: int = 0) -> Any:
    """An argument as it may be logged: an exception by what it was and where, a traceback's
    text by its type and frames, the same inside a list, tuple, set or dict (two levels
    down), anything else as it is."""
    if isinstance(value, BaseException):
        return said(value)
    if isinstance(value, str) and TRACEBACK in value:
        return traceback_said(value)
    if depth < 2:  # only these exact types are rebuilt: a namedtuple is left as it is
        if type(value) is list:
            return [_plain(v, depth + 1) for v in value]
        if type(value) is tuple:
            return tuple(_plain(v, depth + 1) for v in value)
        if type(value) in (set, frozenset):
            return type(value)(_plain(v, depth + 1) for v in value)
        if type(value) is dict:
            return {k: _plain(v, depth + 1) for k, v in value.items()}
    return value


def install() -> None:
    """Once per process; again is harmless. A record that carries an exception keeps the
    first line of its logger's own wording (the template, never its arguments: a library's
    "failed for %s" is filled from data) and adds `said`. A record whose template is a
    traceback keeps its type and frames. An argument that is an exception or a traceback is
    replaced by `said`/`traceback_said`. Nothing is formatted here, so a record that cannot
    be formatted fails where it always did, in the handler, not in the caller.

    Not covered: a library that builds a message from an exception itself (an f-string)
    before logging it, and an exception nested more than two containers deep or inside a
    container of another kind (a namedtuple, a deque). The notice says so ("a third-party
    component could, rarely, still write part of one")."""
    previous = logging.getLogRecordFactory()
    if getattr(previous, "textless", False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        try:
            return _textless(record)
        except Exception:  # noqa: BLE001  logging must never raise in the caller
            record.msg, record.args = "a log line could not be made textless", None
            record.exc_info, record.exc_text = None, None
            return record

    def _textless(record: logging.LogRecord) -> logging.LogRecord:
        error = record.exc_info[1] if record.exc_info else None
        text = record.msg if isinstance(record.msg, str) else ""
        if error is not None:
            wording = (text.strip().splitlines() or [type(error).__name__])[0]
            record.msg, record.args = f"{wording} [{said(error)}]", None
            record.exc_info, record.exc_text = None, None
        elif TRACEBACK in text:
            wording = text.split(TRACEBACK, 1)[0].strip().splitlines()
            record.msg = f"{wording[0] if wording else 'failed'} [{traceback_said(text)}]"
            record.args = None
        elif isinstance(record.msg, BaseException):  # logger.warning(error)
            record.msg, record.args = said(record.msg), None
        elif record.args:  # a tuple, or the one mapping of "%(name)s" formatting
            record.args = _plain(record.args)
        return record

    factory.textless = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)
    crashed = logging.getLogger("permitnav.crash")

    def uncaught(kind: type[BaseException], error: BaseException, tb: Any) -> None:
        if issubclass(kind, KeyboardInterrupt):
            sys.__excepthook__(kind, error, tb)
            return
        crashed.error("an uncaught error ended the program", exc_info=(kind, error, tb))

    def thread_crashed(crash: threading.ExceptHookArgs) -> None:
        if crash.exc_value is not None:
            crashed.error(
                "a background thread crashed",
                exc_info=(crash.exc_type, crash.exc_value, crash.exc_traceback),
            )

    def unraisable(hook: Any) -> None:
        if hook.exc_value is not None:
            crashed.error(
                "an error could not be raised",
                exc_info=(hook.exc_type, hook.exc_value, hook.exc_traceback),
            )

    sys.excepthook = uncaught
    threading.excepthook = thread_crashed
    sys.unraisablehook = unraisable
