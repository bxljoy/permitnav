"""Reading a stored conversation as the operator (permitnav.review): never without a
purpose from the notice's list, a reason and a name; on record before anything is shown;
and the limits each purpose has."""

from __future__ import annotations

import argparse
import json
import uuid
from datetime import date

import psycopg
import pytest

from permitnav import cli
from permitnav.account import Account
from permitnav.conversations import Conversations
from permitnav.evals.judge import Verdict
from permitnav.review import NEEDS_AGREEMENT, PURPOSES, Refused, Review
from tests.test_auth import ANNA
from tests.test_conversations import BERIT, FOLLOW_ON, QUESTION, answered, count, person, rows

pytestmark = pytest.mark.db

DAY = date(2026, 6, 1)
FLAGGED, FINE, OTHER = "a" * 32, "b" * 32, "c" * 32
WHY = "the check listed a claim about two years"


def stored(url: str) -> dict[str, uuid.UUID]:
    """Anna: one conversation of two questions, the second answer flagged; Berit: one
    conversation, its answer found faithful."""
    store, anna, berit = Conversations(url), person(url), person(url, "uid-berit", BERIT)
    thread = store.thread(anna, None)
    first = store.save(thread, QUESTION, answered(url), DAY, FINE)
    second = store.save(store.thread(anna, thread.id), FOLLOW_ON, answered(url), DAY, FLAGGED)
    store.judged(FINE, "judge-v1", "completed", Verdict(None, True, (), "all supported"))
    store.judged(
        FLAGGED, "judge-v1", "completed", Verdict(None, False, ("two years",), "no source")
    )
    theirs = store.thread(berit, None)
    third = store.save(theirs, "Berits fråga?", answered(url), DAY, OTHER)
    store.judged(OTHER, "judge-v1", "completed", Verdict(None, True, (), "fine"))
    assert first and second and third
    return {"fine": first, "flagged": second, "anna": thread.id, "berit": theirs.id, "hers": third}


def review(url: str) -> Review:
    return Review(lambda: psycopg.connect(url))


def test_what_the_check_flagged_is_listed_without_text_and_is_not_a_reading(corpus: str) -> None:
    ids = stored(corpus)
    (one,) = review(corpus).flagged()
    assert (one.message_id, one.conversation_id) == (ids["flagged"], ids["anna"])
    assert (one.unsupported, one.read) == (1, 0)
    assert not any(isinstance(value, str) for value in vars(one).values())  # ids, times, counts
    assert count(corpus, "content_access") == 0


def test_a_reading_is_on_record_before_anything_is_shown(corpus: str) -> None:
    ids = stored(corpus)
    seen: list[int] = []
    real = psycopg.connect

    def connect() -> psycopg.Connection:
        # Each time the database is opened, what is already committed there is noted.
        seen.append(count(corpus, "content_access"))
        return real(corpus)

    reading = Review(connect).read("the-operator", "flagged", WHY, message_id=ids["flagged"])
    assert seen == [0, 1]  # the record was committed before the connection that reads
    assert rows(
        corpus,
        "SELECT id, actor, command, purpose, reason, conversation_id, message_id, user_id"
        " FROM content_access",
    ) == [
        (
            reading.record,
            "the-operator",
            "show answer",
            "flagged",
            WHY,
            ids["anna"],
            ids["flagged"],
            person_id(corpus, ANNA),
        )
    ]
    # One answer is read with the questions that led to it, not with the earlier answers.
    assert [(t.role, t.text) for t in reading.turns[:2]] == [
        ("question", QUESTION),
        ("question", FOLLOW_ON),
    ]
    assert [t.role for t in reading.turns] == ["question", "question", "answer"]
    answer = reading.turns[-1]
    assert answer.check == {
        "status": "completed",
        "faithful": False,
        "unsupported": ["two years"],
        "reason": "no source",
    }
    assert answer.quoted and answer.shown and answer.kind == "answered"
    assert reading.account is None  # whose it is was not asked for
    assert review(corpus).flagged()[0].read == 1
    # A reading of the whole conversation showed that answer too: counted with it.
    cut_short = "an answer was cut short on 1 June"
    review(corpus).read("the-operator", "incident", cut_short, conversation_id=ids["anna"])
    assert review(corpus).flagged()[0].read == 2


def test_nothing_is_shown_or_recorded_without_a_purpose_a_reason_and_a_name(corpus: str) -> None:
    ids = stored(corpus)
    r = review(corpus)
    refusals = [
        ({"operator": "", "purpose": "flagged", "reason": WHY}, "who is reading"),
        ({"operator": "  ", "purpose": "flagged", "reason": WHY}, "who is reading"),
        ({"operator": "x", "purpose": "", "reason": WHY}, "a purpose here is one of"),
        ({"operator": "x", "purpose": "curious", "reason": WHY}, "a purpose here is one of"),
        ({"operator": "x", "purpose": "request", "reason": WHY}, "a purpose here is one of"),
        ({"operator": "x", "purpose": "flagged", "reason": ""}, "the reason in words"),
        ({"operator": "x", "purpose": "flagged", "reason": "  ok   ok  "}, "the reason in words"),
        ({"operator": "x", "purpose": "flagged", "reason": "y" * 501}, "the reason in words"),
        ({"operator": "x" * 81, "purpose": "flagged", "reason": WHY}, "who is reading"),
    ]
    for given, said in refusals:
        with pytest.raises(Refused, match=said):
            r.read(given["operator"], given["purpose"], given["reason"], message_id=ids["flagged"])
    with pytest.raises(Refused, match="one answer .* or one conversation"):
        r.read("x", "incident", WHY)
    with pytest.raises(Refused, match="one answer .* or one conversation"):
        r.read("x", "incident", WHY, message_id=ids["flagged"], conversation_id=ids["anna"])
    with pytest.raises(Refused, match="no such answer"):
        r.read("x", "incident", WHY, message_id=uuid.uuid4())
    with pytest.raises(Refused, match="no such conversation"):
        r.read("x", "incident", WHY, conversation_id=uuid.uuid4())
    assert count(corpus, "content_access") == 0  # a refusal reads nothing: nothing to record


def test_a_purpose_shows_only_what_it_covers(corpus: str) -> None:
    ids = stored(corpus)
    r = review(corpus)
    # "The check flagged it" opens only an answer the check did flag, and never a whole
    # conversation: it is not a way to read anything one likes.
    with pytest.raises(Refused, match="did not flag this answer"):
        r.read("x", "flagged", WHY, message_id=ids["fine"])
    with pytest.raises(Refused, match="did not flag this answer"):
        r.read("x", "flagged", WHY, message_id=ids["hers"])
    with pytest.raises(Refused, match="read by its own id"):
        r.read("x", "flagged", WHY, conversation_id=ids["anna"])
    # Sampling for quality needs the person's agreement, which cannot be given yet.
    assert "quality" in NEEDS_AGREEMENT and "quality" not in PURPOSES
    with pytest.raises(Refused, match="needs the person's agreement"):
        r.read("x", "quality", WHY, conversation_id=ids["anna"])
    # Whose a conversation is: only to answer a report or to look into misuse.
    for purpose in ("flagged", "incident"):
        with pytest.raises(Refused, match="only for a report or for misuse"):
            r.read("x", purpose, WHY, message_id=ids["flagged"], who=True)
    assert count(corpus, "content_access") == 0
    whole = r.read(
        "x",
        "security",
        "many accounts asking the same thing",
        conversation_id=ids["berit"],
        who=True,
    )
    assert whole.account == BERIT and [t.role for t in whole.turns] == ["question", "answer"]
    assert rows(corpus, "SELECT command, message_id FROM content_access") == [
        ("show conversation --who", None)
    ]


def test_the_log_lists_every_reading_and_outlives_what_was_read(corpus: str) -> None:
    ids = stored(corpus)
    r = review(corpus)
    r.read("the-operator", "flagged", WHY, message_id=ids["flagged"])
    r.read(
        "the-operator",
        "incident",
        "the answer was cut short on 1 June",
        conversation_id=ids["anna"],
    )
    newest, older = r.log()
    assert (newest.purpose, newest.message_id, newest.conversation_id) == (
        "incident",
        None,
        ids["anna"],
    )
    assert (older.operator, older.purpose, older.reason) == ("the-operator", "flagged", WHY)
    # The person deletes the conversation: the record of who read it stays.
    Conversations(corpus).delete(person_id(corpus, ANNA), ids["anna"])
    assert [e.conversation_id for e in r.log()] == [ids["anna"], ids["anna"]]
    assert r.flagged() == []


def person_id(url: str, email: str) -> uuid.UUID:
    return rows(url, "SELECT id FROM app_user WHERE email = %s", email)[0][0]


WROTE_IN = "she wrote in about an answer"


def test_what_to_read_is_found_without_reading_it(corpus: str) -> None:
    ids = stored(corpus)
    r = review(corpus)
    # From a technical record to the answer: ids only, nobody named, not a reading.
    by_trace = r.by_trace(f" {FLAGGED} ")
    assert by_trace is not None
    assert (by_trace.message_id, by_trace.conversation_id) == (ids["flagged"], ids["anna"])
    assert r.by_trace("f" * 32) is None and count(corpus, "content_access") == 0
    # By address: it names a person, so it needs a purpose that can need one, and is recorded.
    for purpose in ("flagged", "incident", "quality", ""):
        with pytest.raises(Refused):
            r.by_address("x", purpose, WHY, ANNA)
    with pytest.raises(Refused, match="no account has that address"):
        r.by_address("x", "reported", WROTE_IN, "nobody@example.org")
    assert count(corpus, "content_access") == 0
    (found,) = r.by_address("the-operator", "reported", WROTE_IN, " Anna@Example.org ")
    assert (found.conversation_id, found.questions) == (ids["anna"], 2)
    assert not any(isinstance(value, str) for value in vars(found).values())  # no text
    assert rows(
        corpus, "SELECT command, purpose, user_id, conversation_id FROM content_access"
    ) == [("find by address", "reported", person_id(corpus, ANNA), None)]


def test_a_record_is_kept_a_year(corpus: str) -> None:
    ids = stored(corpus)
    r = review(corpus)
    r.read("the-operator", "flagged", WHY, message_id=ids["flagged"])
    with psycopg.connect(corpus) as conn:
        conn.execute(
            "INSERT INTO content_access (at, actor, command, purpose, reason, conversation_id)"
            " VALUES (now() - interval '364 days', 'x', 'show conversation', 'incident', 'r', %s),"
            " (now() - interval '366 days', 'x', 'show conversation', 'incident', 'r', %s)",
            (ids["anna"], ids["anna"]),
        )
    assert r.sweep() == 1 and count(corpus, "content_access") == 2
    assert r.sweep() == 0


def test_a_persons_own_copy_lists_the_readings_of_their_conversations(corpus: str) -> None:
    ids = stored(corpus)
    r = review(corpus)
    r.read("the-operator", "flagged", WHY, message_id=ids["flagged"])
    r.read(
        "the-operator", "security", "looking into repeated questions", conversation_id=ids["berit"]
    )
    account = Account(lambda: psycopg.connect(corpus))
    hers = json.loads("".join(account.export(person_id(corpus, ANNA))))
    (reading,) = hers["read_by_the_operator"]
    assert reading["purpose"] == "flagged" and reading["conversation"] == str(ids["anna"])
    assert reading["answer"] == str(ids["flagged"]) and reading["at"]
    assert WHY not in json.dumps(hers) and "the-operator" not in json.dumps(
        hers
    )  # the operator's own note
    theirs = json.loads("".join(account.export(person_id(corpus, BERIT))))
    assert [one["purpose"] for one in theirs["read_by_the_operator"]] == ["security"]
    # She deletes the conversation that was read: the reading is still in her copy.
    Conversations(corpus).delete(person_id(corpus, ANNA), ids["anna"])
    r.by_address("the-operator", "reported", WROTE_IN, ANNA)
    later = json.loads("".join(account.export(person_id(corpus, ANNA))))
    assert [(one["purpose"], one["conversation"]) for one in later["read_by_the_operator"]] == [
        ("flagged", str(ids["anna"])),
        ("reported", None),  # a look-up of her conversations, not a reading of one
    ]


def test_the_command_refuses_in_words_and_shows_only_with_everything_given(
    corpus: str, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    ids = stored(corpus)
    monkeypatch.setenv("DATABASE_URL", corpus)
    monkeypatch.delenv("PERMITNAV_OPERATOR", raising=False)

    def run(action: str, **given) -> int:
        blank = dict.fromkeys(
            ("message", "conversation", "purpose", "reason", "operator", "trace", "address")
        )
        return cli.cmd_review(
            argparse.Namespace(action=action, who=False, days=30, **{**blank, **given})
        )

    assert run("flagged") == 0
    listed = capsys.readouterr().out
    assert str(ids["flagged"]) in listed and "1 flagged" in listed and QUESTION not in listed
    assert run("show", message=str(ids["flagged"])) == 1
    said = capsys.readouterr().out
    assert "not shown" in said and "flagged: an answer the automatic check flagged" in said
    assert FOLLOW_ON not in said
    assert run("show", message=str(ids["flagged"]), purpose="flagged", reason=WHY) == 1  # no name
    assert run("show", message="not-an-id", purpose="flagged", reason=WHY, operator="x") == 2
    assert (
        run("show", conversation=str(ids["anna"]), purpose="quality", reason=WHY, operator="x") == 1
    )
    assert "needs the person's agreement" in capsys.readouterr().out
    assert count(corpus, "content_access") == 0

    monkeypatch.setenv("PERMITNAV_OPERATOR", "the-operator")
    assert run("show", message=str(ids["flagged"]), purpose="flagged", reason=WHY) == 0
    shown = capsys.readouterr().out
    assert "recorded for the-operator: an answer the automatic check flagged" in shown
    assert FOLLOW_ON in shown and "unsupported: two years" in shown and ANNA not in shown
    assert run("find", trace=FLAGGED) == 0
    assert f"answer {ids['flagged']}  conversation {ids['anna']}" in capsys.readouterr().out
    assert run("find", address=ANNA) == 1  # names a person: not without a purpose
    assert "not looked up" in capsys.readouterr().out
    assert run("find", address=ANNA, purpose="reported", reason=WROTE_IN) == 0
    found = capsys.readouterr().out
    assert f"conversation {ids['anna']}  2 questions" in found and QUESTION not in found
    assert run("log") == 0
    logged = capsys.readouterr().out
    assert f"the-operator  flagged  show answer  answer {ids['flagged']}  reason: {WHY}" in logged
    assert "find by address" in logged and "2 readings" in logged
