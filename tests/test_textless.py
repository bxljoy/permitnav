"""Failures are logged by kind and place, never by their text (permitnav.textless)."""

from __future__ import annotations

import contextlib
import logging
import sys
import traceback
from types import SimpleNamespace

from permitnav import textless

SECRET = "Failing row contains (Anna, Volvo)"


def _traceback_of(error: BaseException) -> str:
    try:
        raise error
    except BaseException:  # noqa: BLE001 - the text of any traceback
        return traceback.format_exc()


def test_a_message_over_several_lines_is_never_taken_for_the_type() -> None:
    text = _traceback_of(ValueError(f"bad input\n{SECRET}"))
    said = textless.traceback_said(text)
    assert said.startswith("ValueError at ") and SECRET not in said and "Anna" not in said


def test_a_dotted_type_in_a_traceback_is_said_by_its_last_name() -> None:
    text = (
        "Traceback (most recent call last):\n"
        '  File "/x/a.py", line 3, in f\n'
        "    g()\n"
        "psycopg.errors.UniqueViolation: Key (email)=(anna@x.se)\n"
    )
    assert textless.traceback_said(text) == "UniqueViolation at x/a.py:3"


def test_an_exception_or_a_traceback_passed_as_an_argument_is_said_by_its_kind(caplog) -> None:
    textless.install()
    try:
        raise RuntimeError(SECRET)
    except RuntimeError as error:
        logging.getLogger("lib").error("received exception from stream: %s", error)
        logging.getLogger("lib").error("%s", _traceback_of(KeyError(SECRET)))
    stream, text = [r.getMessage() for r in caplog.records[-2:]]
    assert stream.startswith(
        "received exception from stream: RuntimeError at tests/test_textless.py:"
    )
    assert text.startswith("KeyError at tests/test_textless.py:")
    assert SECRET not in caplog.text and "Anna" not in caplog.text


def test_uncaught_and_unraisable_errors_go_through_logging(caplog) -> None:
    textless.install()
    try:
        raise LookupError(SECRET)
    except LookupError as error:
        sys.excepthook(
            type(error), error, error.__traceback__
        )  # what a migration's failure reaches
        hook = SimpleNamespace(
            exc_type=type(error), exc_value=error, exc_traceback=error.__traceback__
        )
        sys.unraisablehook(hook)  # type: ignore[arg-type]
    ended, unraisable = [r.getMessage() for r in caplog.records[-2:]]
    assert ended.startswith(
        "an uncaught error ended the program [LookupError at tests/test_textless.py:"
    )
    assert unraisable.startswith("an error could not be raised [LookupError at ")
    assert SECRET not in caplog.text


def test_the_cli_installs_it_before_anything_runs(monkeypatch) -> None:
    from permitnav import cli

    seen: list[bool] = []
    monkeypatch.setattr(textless, "install", lambda: seen.append(True))
    with contextlib.suppress(SystemExit):
        cli.main(["--help"])
    assert seen == [True]


def test_a_message_line_shaped_like_a_type_is_never_taken_for_one() -> None:
    for message in ("bad input\nAnna_Svensson", "duplicate key\nDETAIL:  Key (email)=(a@b.se)"):
        said = textless.traceback_said(_traceback_of(ValueError(message)))
        assert said.startswith("ValueError at "), said
        assert "Anna" not in said and "DETAIL" not in said and "a@b.se" not in said


def test_an_exception_as_the_message_or_inside_a_container_is_said_by_its_kind(caplog) -> None:
    textless.install()
    try:
        raise RuntimeError(SECRET)
    except RuntimeError as error:
        log = logging.getLogger("lib")
        log.warning(error)
        log.error("%(a)s", {"a": error})
        log.error("fail: %s", [error])
    as_msg, as_mapping, in_list = [r.getMessage() for r in caplog.records[-3:]]
    assert as_msg.startswith("RuntimeError at tests/test_textless.py:")
    assert as_mapping.startswith("RuntimeError at tests/test_textless.py:")
    assert in_list.startswith("fail: ['RuntimeError at tests/test_textless.py:")
    assert SECRET not in caplog.text and "Anna" not in caplog.text


def test_frames_and_a_header_written_inside_a_message_are_never_read() -> None:
    message = f'outer\n  File "/x/Anna_Svensson", line 7\nAnna_Svensson\n{SECRET}'
    said = textless.traceback_said(_traceback_of(ValueError(message)))
    assert said.startswith("ValueError at tests/test_textless.py:"), said
    assert "Anna" not in said and "x/Anna" not in said


def test_a_namedtuple_argument_is_left_alone(caplog) -> None:
    from collections import namedtuple

    textless.install()
    point = namedtuple("Point", "x y")(1, 2)
    logging.getLogger("lib").warning("at %s", point)  # used to raise in the caller
    assert caplog.records[-1].getMessage() == "at Point(x=1, y=2)"


def test_fixed_wording_is_kept_for_plain_types_only(caplog) -> None:
    from permitnav.account import Unfinished

    textless.install()
    try:
        raise textless.Misconfigured("DATABASE_URL is not set; copy .env.example to .env")
    except textless.Misconfigured as error:
        logging.getLogger("x").error("start failed", exc_info=error)
        text = _traceback_of(error)
    logging.getLogger("uvicorn.error").error(text)  # a failed startup, as uvicorn logs it
    logging.getLogger("x").error("not finished: %s", Unfinished("unconfirmed"))
    hooked, as_text, reason = [r.getMessage() for r in caplog.records[-3:]]
    assert "Misconfigured: DATABASE_URL is not set; copy .env.example to .env at " in hooked
    assert as_text.startswith("failed [Misconfigured: DATABASE_URL is not set")
    assert reason.startswith("not finished: Unfinished: unconfirmed at ")
    # anything not marked keeps only its kind, whatever its text
    said = textless.traceback_said(_traceback_of(RuntimeError(SECRET)))
    assert said.startswith("RuntimeError at ") and SECRET not in said


def test_a_wrong_setting_anywhere_keeps_its_wording(caplog, monkeypatch) -> None:
    from permitnav import quota

    textless.install()
    monkeypatch.setenv("USER_DAILY_QUESTIONS", "abc")
    try:
        quota.daily_from_environment()
    except RuntimeError as error:  # Misconfigured is a RuntimeError: callers are unchanged
        sys.excepthook(type(error), error, error.__traceback__)
    assert "Misconfigured: USER_DAILY_QUESTIONS must be a whole number" in caplog.text


def test_a_type_of_another_module_with_a_plain_name_keeps_no_wording() -> None:
    text = _traceback_of(ValueError("x")).replace(
        "ValueError: x", f"somelib.errors.Public: {SECRET}"
    )
    said = textless.traceback_said(text)
    assert said.startswith("Public at ") and SECRET not in said


def test_text_that_only_mentions_a_traceback_gives_no_type() -> None:
    said = textless.traceback_said("see Traceback (most recent call last) below\nAnna: refused")
    assert said == "unknown at unknown"


def test_an_exception_whose_str_raises_never_breaks_the_logging_call(caplog) -> None:
    class Broken(Exception):
        def __str__(self) -> str:
            raise AttributeError("no")

    textless.install()
    textless.plain(Broken)
    try:
        raise Broken()
    except Broken as error:
        logging.getLogger("x").error("failed", exc_info=error)  # must not raise
    assert caplog.records[-1].getMessage() == "a log line could not be made textless"


def test_a_setting_check_that_raised_valueerror_still_does_and_keeps_its_wording(
    caplog, monkeypatch
) -> None:
    from permitnav import spend

    textless.install()
    monkeypatch.setenv("DAILY_SPEND_CAP_USD", "abc")
    try:
        spend.cap_usd()
    except ValueError as error:
        sys.excepthook(type(error), error, error.__traceback__)
    assert "Misconfigured: DAILY_SPEND_CAP_USD must be a positive number" in caplog.text
