"""The two email patterns that read what people type (permitnav.feedback, permitnav.auth):
each takes time in proportion to the text, and accepts exactly what it did before it was
rewritten to do so."""

from __future__ import annotations

import itertools
import random
import re
import subprocess
import sys

import pytest
from pydantic import ValidationError

from permitnav.auth import routes
from permitnav.auth.routes import StartIn
from permitnav.feedback import EMAIL as FEEDBACK_EMAIL
from permitnav.feedback import identifiers_in

# As they were: slow on long texts, and the definition of what must still be accepted.
FEEDBACK_BEFORE = re.compile(r"[\w.+-]+@[\w-]+\.[\w-]+")
SIGN_IN_BEFORE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

# Far past what the API lets in, so that the two kinds of growth cannot be confused on any
# machine: in proportion, a fraction of a second; with the square of the length, well over
# ten minutes. The limit only ends a run that will not finish; it does not measure speed.
LONG = 1_000_000
GIVE_UP_S = 60

FEEDBACK_CHECK = "from permitnav.feedback import identifiers_in as check"
SIGN_IN_CHECK = "from permitnav.auth.routes import EMAIL; check = EMAIL.fullmatch"


def finishes(check: str, text: str) -> None:
    """Runs the check on the text in a process of its own, which can be stopped: a match
    under way cannot be interrupted from within."""
    code = f"import sys\n{check}\nassert not check(sys.stdin.buffer.read().decode())"
    try:
        subprocess.run(
            [sys.executable, "-c", code], input=text.encode(), check=True, timeout=GIVE_UP_S
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"still running after {GIVE_UP_S} s on {len(text)} characters")


@pytest.mark.parametrize(
    "text",
    ["a" * LONG, "+" * LONG, "漢" * LONG, "a" * (LONG // 2) + "@" + "a" * (LONG // 2)],
    ids=["letters", "plus", "wide", "around-an-at"],
)
def test_looking_for_an_address_in_feedback_does_not_slow_down_with_length(text: str) -> None:
    finishes(FEEDBACK_CHECK, text)


@pytest.mark.parametrize(
    "text",
    ["!" * LONG, "a@" + "." * LONG + "@", "a@" + "a." * (LONG // 2) + "@"],
    ids=["no-at", "dots", "labels"],
)
def test_checking_a_sign_in_address_does_not_slow_down_with_length(text: str) -> None:
    finishes(SIGN_IN_CHECK, text)


def texts() -> list[str]:
    """Every text of up to six characters that matter to the patterns, and longer random
    ones with other scripts, combining marks and every kind of white space."""
    short = ["".join(t) for n in range(7) for t in itertools.product("a.@ +-", repeat=n)]
    rng = random.Random(20261218)
    kinds = (
        "aZ9_åİß漢\u0301"
        + "..@@"
        + "+-!'\"<"
        + " \t\n\r\x0b\x1c\x85\u00a0\u2028\u3000"
        + "\u200b\x00"
    )
    longer = ["".join(rng.choices(kinds, k=rng.randint(1, 40))) for _ in range(50_000)]
    # Mostly letters and dots around one @: random texts are seldom near an address.
    near = [
        "".join(rng.choices("ab.å-", k=rng.randint(0, 8)))
        + "@"
        + "".join(rng.choices("ab.å-_ ", weights=[4, 4, 4, 2, 1, 1, 1], k=rng.randint(0, 12)))
        for _ in range(50_000)
    ]
    return short + longer + near


def test_the_patterns_accept_what_they_did_before() -> None:
    found = accepted = 0
    for text in texts():
        was = FEEDBACK_BEFORE.search(text) is not None
        assert (FEEDBACK_EMAIL.search(text) is not None) == was, repr(text)
        ok = SIGN_IN_BEFORE.fullmatch(text) is not None
        assert (routes.EMAIL.fullmatch(text) is not None) == ok, repr(text)
        found, accepted = found + was, accepted + ok
    assert found > 1000 and accepted > 1000  # the texts try both answers


@pytest.mark.parametrize(
    ("address", "accepted"),
    [
        ("anna@example.org", True),
        ("a.b+c@mail.x-y.se", True),
        ("andré@exempel.se", True),
        ("a@漢.jp", True),
        ("a@b.c", True),
        ("a@b.se.", True),  # a dot at the end: let through, as long as there is one before it
        ("a@.b.se", True),
        ("a@b..se", True),
        ("a@...", True),
        ("a@b.", False),  # ... and not when it is the only one
        ("a@.b", False),
        ("a@..", False),
        ("a@b", False),
        ("@b.se", False),
        ("a@b@c.se", False),
        ("a b@c.se", False),
        ("a@b .se", False),
        ("a@b.se\n", False),  # the model takes white space off the ends before this
        ("a\u00a0b@c.se", False),
        ("", False),
    ],
)
def test_which_sign_in_addresses_are_let_through(address: str, accepted: bool) -> None:
    assert (SIGN_IN_BEFORE.fullmatch(address) is not None) == accepted
    assert (routes.EMAIL.fullmatch(address) is not None) == accepted


def test_the_length_of_a_sign_in_address_is_still_limited() -> None:
    longest = "a" * 246 + "@site.se"
    assert len(longest) == 254 and StartIn(email=f" {longest}\n").email == longest
    for refused in ("a" + longest, "a@"):
        with pytest.raises(ValidationError):
            StartIn(email=refused)


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("mejla andré@exempel.se i dag", True),
        ("(a.b+c@x-y.se)", True),
        ("Skriv till a@b.se.", True),
        ("a@b@c.se", True),
        ("x" * 7990 + " a@b.se", True),  # at the very end of the longest answer
        ("a@b", False),
        ("@x.se", False),
        ("a@.se", False),
        ("a@b.", False),
        ("a @b.se", False),
        ("a@b .se", False),
    ],
)
def test_which_texts_are_said_to_carry_an_address(text: str, found: bool) -> None:
    assert (FEEDBACK_BEFORE.search(text) is not None) == found
    assert identifiers_in("fråga", text) == (["an email address"] if found else [])
