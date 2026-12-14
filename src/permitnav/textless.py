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
_HEADER = re.compile(r"^([A-Za-z_][\w.]*)(?::|$)")  # "psycopg.errors.UniqueViolation: …"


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
    return f"{type(error).__name__}{''.join(f' from {c}' for c in chain)} at {place(error)}"


def traceback_said(text: str) -> str:
    """A traceback that reached a log as text (uvicorn logs a failed startup or shutdown that
    way): the type from its last header line and the frames' files and lines. A message that
    runs over several lines is never taken for the type: only an unindented `Type: …` or
    `Type` line counts, and none found is "unknown"."""
    frames = []
    for path, line in _FRAME.findall(text):
        frames.append(f"{'/'.join(path.replace(chr(92), '/').split('/')[-2:])}:{line}")
    kind = "unknown"
    after = text.rsplit(TRACEBACK, 1)[-1]
    for line in after.splitlines():
        found = _HEADER.match(line)  # unindented: frames and source lines are indented
        if found and line == line.lstrip():
            kind = found.group(1).split(".")[-1]
    return f"{kind} at {' > '.join(frames[-6:]) or 'unknown'}"


def _plain(value: Any) -> Any:
    """An argument as it may be logged: an exception by what it was and where, a traceback's
    text by its type and frames, anything else as it is."""
    if isinstance(value, BaseException):
        return said(value)
    if isinstance(value, str) and TRACEBACK in value:
        return traceback_said(value)
    return value


def install() -> None:
    """Once per process; again is harmless. A record that carries an exception keeps the
    first line of its logger's own wording (the template, never its arguments: a library's
    "failed for %s" is filled from data) and adds `said`. A record whose template is a
    traceback keeps its type and frames. An argument that is an exception or a traceback is
    replaced by `said`/`traceback_said`. Nothing is formatted here, so a record that cannot
    be formatted fails where it always did, in the handler, not in the caller.

    Not covered: a library that builds a message from an exception itself (an f-string)
    before logging it. The notice says so ("a third-party component could, rarely, still
    write part of one")."""
    previous = logging.getLogRecordFactory()
    if getattr(previous, "textless", False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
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
        elif isinstance(record.args, tuple) and record.args:
            record.args = tuple(_plain(a) for a in record.args)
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
