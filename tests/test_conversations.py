"""Stored conversations (permitnav.conversations): what is kept for a signed-in person,
that it is theirs alone, that what was shown is kept as shown, and that none of it reaches
the traces or the logs."""

from __future__ import annotations

import json
import logging
import threading
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from permitnav import api, conversations, shadow, tracing
from permitnav.agent.intake import Intake
from permitnav.answering.answerer import Answer, Citation
from permitnav.answering.context import Source
from permitnav.api import (
    CHANGED_CONVERSATION,
    FULL_CONVERSATION,
    NO_CONVERSATION,
    TOO_MANY_CONVERSATIONS,
    create_app,
)
from permitnav.auth.routes import Auth, Limiter
from permitnav.auth.sessions import Accounts
from permitnav.conversations import (
    SCORED_DAYS,
    Changed,
    Click,
    Conversations,
    Full,
    NotFound,
    TooMany,
)
from permitnav.evals.judge import Judge, Verdict, _faithfulness_material
from permitnav.llm.fake import ScriptedLLM
from permitnav.online import Online, judge_item
from tests.test_api import AUTH, TOKEN, FakeService
from tests.test_auth import ANNA, SECRET, SITE, Provider, id_token, platform
from tests.test_online import UNFAITHFUL, finish

pytestmark = pytest.mark.db

BERIT = "berit@example.org"
QUESTION = "Vilket lönekrav gäller för arbetstillstånd?"
FOLLOW_ON = "Och för min sambo?"
TRACE = "0af7651916cd43dd8448eb211c80319c"
OTHER_TRACE = "1bf7651916cd43dd8448eb211c80319d"
DAY = date(2026, 11, 30)


def rows(url: str, query: str, *values: Any) -> list[tuple]:
    with psycopg.connect(url) as conn:
        return conn.execute(query, values).fetchall()  # pyright: ignore[reportArgumentType]


def count(url: str, table: str) -> int:
    return rows(url, f"SELECT count(*) FROM {table}")[0][0]  # noqa: S608


def person(url: str, subject: str = "uid-anna", email: str = ANNA) -> uuid.UUID:
    return rows(
        url,
        "INSERT INTO app_user (issuer, subject, email) VALUES ('https://idp', %s, %s) RETURNING id",
        subject,
        email,
    )[0][0]


def sources(url: str) -> list[Source]:
    """Two real wordings as an answer's model was shown them: the second with editorial
    notes in the model's copy (`shown`), which the judge is not given."""
    found = rows(
        url,
        # By section, not by the order they were stored in, which follows the hash seed: two
        # short transitional points made the export test fail now and then (2026-12-09).
        "SELECT v.unit_id, v.id, u.heading, v.text, u.url, u.authority FROM unit_version v"
        " JOIN unit u ON u.id = v.unit_id WHERE length(v.text) >= 200"
        ' ORDER BY v.unit_id COLLATE "C", v.id LIMIT 2',
    )
    assert len(found) == 2, "the test corpus needs two sections of at least 200 characters"
    (unit, version, heading, text, url, law), (unit2, version2, heading2, text2, *_) = found
    return [
        Source("S1", unit, version, "retrieved", law, heading, url, text, "applies from A"),
        Source(
            "S2",
            unit2,
            version2,
            "referenced",
            law,
            heading2,
            url,
            text2[:200],  # a long unit is shown as the passage that matched
            "applies until B",
            shown="[editorial note] " + text2[:200],
        ),
    ]


def answered(url: str, text: str = "Lönen ska vara god [S1].", **more: Any) -> Answer:
    shown = sources(url)
    first = shown[0]
    cited = Citation(
        "S1",
        first.unit_id,
        first.heading,
        first.url,
        first.authority,
        first.dates,
        "lönen",
        "the salary",
        first.version_id,
    )
    return Answer(kind="answered", text=text, citations=[cited], sources=shown, **more)


def test_a_question_and_its_answer_are_kept_with_what_the_page_and_the_model_were_shown(
    corpus: str,
) -> None:
    store, anna = Conversations(corpus), person(corpus)
    thread = store.thread(anna, None)
    assert thread.new and thread.history == [] and count(corpus, "conversation") == 0
    intake = Intake(QUESTION, "Lönekrav för arbetstillstånd?", True, {"permit": "work"})
    answer = answered(corpus, intake=intake)
    kept = store.save(thread, QUESTION, answer, DAY, TRACE, "answer-v1", "release-1")

    assert rows(corpus, "SELECT id, user_id, title FROM conversation") == [
        (thread.id, anna, QUESTION)
    ]
    assert rows(
        corpus,
        "SELECT position, role, text, kind, as_of, answer_version, release, trace_id,"
        " understood_as, situation FROM message ORDER BY position",
    ) == [
        (0, "user", QUESTION, None, None, None, None, None, None, None),
        (
            1,
            "assistant",
            answer.text,
            "answered",
            DAY,
            "answer-v1",
            "release-1",
            TRACE,
            "Lönekrav för arbetstillstånd?",
            {"permit": "work"},
        ),
    ]
    first, second = answer.sources
    assert rows(
        corpus,
        "SELECT message_id, marker, unit_id, version_id, quote, translation FROM message_citation",
    ) == [(kept, "S1", first.unit_id, first.version_id, "lönen", "the salary")]
    # Every source the model was shown, cited or not, in order, as the judge reads it.
    assert rows(
        corpus,
        "SELECT s.position, s.marker, s.unit_id, s.version_id, s.role, s.annotated, h.heading,"
        " h.note, h.text FROM message_source s JOIN source_shown h ON h.hash = s.shown"
        " ORDER BY s.position",
    ) == [
        (0, "S1", first.unit_id, first.version_id, "retrieved", False, first.heading,
         "retrieved; applies from A", first.text),
        (1, "S2", second.unit_id, second.version_id, "referenced", True, second.heading,
         "referenced; applies until B", second.text),
    ]  # fmt: skip
    assert "editorial note" not in str(rows(corpus, "SELECT * FROM source_shown"))


def test_an_answer_made_for_another_date_than_the_one_stored_is_refused(corpus: str) -> None:
    """The judge is told the answer's date and the row keeps the stored one: were they two
    dates, the row could not rebuild what the judge read."""
    store, anna = Conversations(corpus), person(corpus)
    thread = store.thread(anna, None)
    other_day = replace(answered(corpus), as_of=DAY - timedelta(days=1))
    with pytest.raises(ValueError, match="another date"):
        store.save(thread, QUESTION, other_day, DAY, TRACE)
    assert rows(corpus, "SELECT count(*) FROM message") == [(0,)]


def test_the_stored_evidence_is_exactly_what_a_judge_was_given(corpus: str) -> None:
    """The point of keeping it: an answer can be judged again, later, on the same material."""
    store, anna = Conversations(corpus), person(corpus)
    first = store.thread(anna, None)
    store.save(first, QUESTION, answered(corpus), DAY, TRACE)
    thread = store.thread(anna, first.id)
    # As the service makes it: the answer carries the date it was made for. One answer goes
    # to the store and to the judge.
    answer = replace(answered(corpus, "Samma krav gäller [S1]."), as_of=DAY)
    kept = store.save(thread, FOLLOW_ON, answer, DAY, OTHER_TRACE)
    given = judge_item(answer, FOLLOW_ON, thread.history, "sv", OTHER_TRACE)

    ((position, text, stored_hash, stored_day),) = rows(
        corpus, "SELECT position, text, context_hash, as_of FROM message WHERE id = %s", kept
    )
    earlier = rows(
        corpus,
        "SELECT text FROM message WHERE conversation_id = %s AND role = 'user'"
        " AND position < %s ORDER BY position",
        first.id,
        position,
    )
    shown = rows(
        corpus,
        "SELECT s.marker, s.role, h.heading, h.note, h.text FROM message_source s"
        " JOIN source_shown h ON h.hash = s.shown WHERE s.message_id = %s ORDER BY s.position",
        kept,
    )
    rebuilt = replace(
        given,
        question=earlier[-1][0],
        answer=text,
        as_of=stored_day.isoformat(),  # the date the judge was told is a stored column
        turns=[row[0] for row in earlier[:-1]],
        sources=[
            {
                "marker": marker,
                "role": role,
                "heading": heading,
                "dates": conversations.dates_of(role, note),
                "text": body,
            }
            for marker, role, heading, note, body in shown
        ],
    )
    assert _faithfulness_material(rebuilt) == _faithfulness_material(given)
    assert f"# The date the question is asked about\n{DAY.isoformat()}\n" in (
        _faithfulness_material(rebuilt)
    )
    assert stored_hash == shadow.context_hash(given) == shadow.context_hash(rebuilt)


def test_a_source_shown_to_many_answers_is_stored_once(corpus: str) -> None:
    store, anna = Conversations(corpus), person(corpus)
    for trace in (TRACE, OTHER_TRACE):
        store.save(store.thread(anna, None), QUESTION, answered(corpus), DAY, trace)
    assert count(corpus, "message_source") == 4 and count(corpus, "source_shown") == 2
    # The same wording under another line of dates is another thing shown.
    later = answered(corpus)
    later.sources[0] = replace(later.sources[0], dates="applied until C")
    store.save(store.thread(anna, None), QUESTION, later, DAY)
    assert count(corpus, "source_shown") == 3


def test_a_follow_on_is_answered_with_the_stored_questions_and_only_ones_own(corpus: str) -> None:
    store, anna, berit = Conversations(corpus), person(corpus), person(corpus, "uid-berit", BERIT)
    first = store.thread(anna, None)
    store.save(first, QUESTION, answered(corpus), DAY, TRACE)
    again = store.thread(anna, first.id)
    assert not again.new and again.history == [QUESTION]
    store.save(again, FOLLOW_ON, answered(corpus), DAY, OTHER_TRACE)
    assert store.thread(anna, first.id).history == [QUESTION, FOLLOW_ON]
    assert rows(corpus, "SELECT position, role FROM message ORDER BY position") == [
        (0, "user"),
        (1, "assistant"),
        (2, "user"),
        (3, "assistant"),
    ]
    with pytest.raises(NotFound):
        store.thread(berit, first.id)  # somebody else's
    with pytest.raises(NotFound):
        store.thread(anna, uuid.uuid4())  # nobody's
    # Saving under another person's conversation stores nothing, whatever the thread says.
    forged = replace(again, user_id=berit)
    assert store.save(forged, "Mine now?", answered(corpus), DAY) is None
    assert count(corpus, "message") == 4


def test_an_answer_is_kept_only_if_its_history_is_still_the_stored_questions(corpus: str) -> None:
    """Two questions asked at once in one conversation (two tabs): each was answered with
    the questions stored when it was asked. Only one can be the next turn; the other would
    sit after a question its model never saw, and could not be judged again."""
    store, anna = Conversations(corpus), person(corpus)
    first = store.thread(anna, None)
    store.save(first, QUESTION, answered(corpus), DAY, TRACE)
    one, other = store.thread(anna, first.id), store.thread(anna, first.id)
    assert one.position == other.position == 2
    assert store.save(one, FOLLOW_ON, answered(corpus), DAY, OTHER_TRACE) is not None
    touched = rows(corpus, "SELECT updated_at FROM conversation")
    assert store.save(other, "Och mina barn?", answered(corpus), DAY) is None
    assert rows(corpus, "SELECT text FROM message WHERE role = 'user' ORDER BY position") == [
        (QUESTION,),
        (FOLLOW_ON,),
    ]
    assert rows(corpus, "SELECT updated_at FROM conversation") == touched  # nothing happened
    # Asked again, it is answered with both earlier questions, and kept.
    again = store.thread(anna, first.id)
    assert again.history == [QUESTION, FOLLOW_ON] and again.position == 4
    assert store.save(again, "Och mina barn?", answered(corpus), DAY) is not None


def test_a_question_from_a_page_that_is_behind_is_not_answered(corpus: str) -> None:
    """The conversation was continued in another tab or on another device: an answer would
    be built with questions the person asking is not looking at."""
    store, anna = Conversations(corpus), person(corpus)
    first = store.thread(anna, None)
    store.save(first, QUESTION, answered(corpus), DAY)
    assert store.thread(anna, first.id, seen=2).history == [QUESTION]
    store.save(store.thread(anna, first.id), FOLLOW_ON, answered(corpus), DAY)
    with pytest.raises(Changed):
        store.thread(anna, first.id, seen=2)  # this page still shows one question
    assert store.thread(anna, first.id, seen=4).position == 4
    assert store.thread(anna, first.id).position == 4  # a client that does not say


def test_a_conversation_deleted_while_it_is_opened_is_whole_or_not_there(corpus: str) -> None:
    store, anna = Conversations(corpus), person(corpus)
    thread = store.thread(anna, None)
    store.save(thread, QUESTION, answered(corpus), DAY)
    with psycopg.connect(corpus) as reader:
        reader.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        with reader.transaction():
            reader.execute("SELECT 1 FROM conversation").fetchall()  # the view is taken here
            assert store.delete(anna, thread.id) is True  # ... and it is deleted elsewhere
            opened = store._open(reader, anna, thread.id)
    assert [len(t.citations) for t in opened.turns] == [0, 1]  # whole, as it was
    with pytest.raises(NotFound):
        store.open(anna, thread.id)


def test_an_account_keeps_so_many_conversations_and_all_of_them_are_listed(
    corpus: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(conversations, "MAX_CONVERSATIONS", 2)
    store, anna, berit = Conversations(corpus), person(corpus), person(corpus, "uid-berit", BERIT)
    kept = []
    for _ in range(2):
        thread = store.thread(anna, None)
        store.save(thread, QUESTION, answered(corpus), DAY)
        kept.append(thread.id)
    with pytest.raises(TooMany):
        store.thread(anna, None)
    assert store.thread(berit, None).new  # her own count, not everybody's
    assert not store.thread(anna, kept[0]).new  # an existing one can still be continued
    assert {s.id for s in store.listed(anna)} == set(kept)  # none out of sight
    store.delete(anna, kept[0])
    assert store.thread(anna, None).new


def test_a_conversation_holds_so_many_questions_and_no_more(
    corpus: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(conversations, "MAX_QUESTIONS", 2)
    store, anna = Conversations(corpus), person(corpus)
    first = store.thread(anna, None)
    store.save(first, QUESTION, answered(corpus), DAY)
    store.save(store.thread(anna, first.id), FOLLOW_ON, answered(corpus), DAY)
    with pytest.raises(Full):
        store.thread(anna, first.id)


def test_a_conversation_opens_as_it_was_shown_not_as_the_corpus_words_it_now(corpus: str) -> None:
    store, anna, berit = Conversations(corpus), person(corpus), person(corpus, "uid-berit", BERIT)
    thread = store.thread(anna, None)
    answer = answered(corpus)
    asked_at = datetime(2026, 11, 30, 9, 59, 20, tzinfo=UTC)
    kept = store.save(
        thread, QUESTION, answer, DAY, TRACE, asked_at=asked_at, asked_as_of=date(2026, 6, 1)
    )
    shown = answer.sources[0]
    with psycopg.connect(corpus) as conn:  # the corpus moves on: a new heading for the unit
        conn.execute("UPDATE unit SET heading = 'RENAMED' WHERE id = %s", (shown.unit_id,))

    opened = store.open(anna, thread.id)
    assert opened.title == QUESTION and [t.role for t in opened.turns] == ["user", "assistant"]
    question, reply = opened.turns
    assert question.text == QUESTION and question.kind is None and question.citations == []
    # When it was asked, not when its answer was ready; and the date the person chose.
    assert question.at == asked_at and reply.at > asked_at
    assert question.asked_as_of == date(2026, 6, 1) and reply.asked_as_of is None
    assert reply.id == kept
    assert (reply.kind, reply.as_of, reply.trace_id, reply.rated) == ("answered", DAY, TRACE, None)
    (citation,) = reply.citations
    assert citation == conversations.StoredCitation(
        "S1",
        shown.unit_id,
        shown.heading,  # as shown then
        rows(corpus, "SELECT url FROM unit WHERE id = %s", shown.unit_id)[0][0],
        "law",
        "applies from A",  # the dates line the person read, not today's
        "lönen",
        "the salary",
        shown.version_id,
    )
    assert [s.id for s in store.listed(anna)] == [thread.id] and store.listed(berit) == []
    with pytest.raises(NotFound):
        store.open(berit, thread.id)


def test_deleting_removes_what_was_said_and_keeps_only_that_it_was_deleted(corpus: str) -> None:
    store, anna, berit = Conversations(corpus), person(corpus), person(corpus, "uid-berit", BERIT)
    thread = store.thread(anna, None)
    store.save(thread, QUESTION, answered(corpus), DAY, TRACE)
    store.judged(TRACE, "judge-v1", "completed", Verdict(None, True, (), "all supported"))
    other = store.thread(berit, None)
    store.save(other, "Berits fråga?", answered(corpus), DAY, OTHER_TRACE)
    still_writing = store.thread(anna, thread.id)  # an answer under way when it is deleted

    assert store.delete(berit, thread.id) is False  # not hers to delete
    assert count(corpus, "message") == 4
    assert store.delete(anna, thread.id) is True
    assert store.delete(anna, thread.id) is False
    assert rows(corpus, "SELECT user_id FROM conversation") == [(berit,)]
    assert rows(corpus, "SELECT text FROM message WHERE role = 'user'") == [("Berits fråga?",)]
    assert count(corpus, "message_citation") == 1 and count(corpus, "message_source") == 2
    assert count(corpus, "message_judgement") == 0
    assert count(corpus, "source_shown") == 2  # legal text, nobody's words: it stays
    assert rows(corpus, "SELECT kind, id FROM deletion_record") == [("conversation", thread.id)]
    # The answer that was under way is not kept, and does not bring the conversation back.
    assert store.save(still_writing, FOLLOW_ON, answered(corpus), DAY) is None
    assert count(corpus, "conversation") == 1 and count(corpus, "message") == 2


def test_the_judges_words_are_kept_with_the_stored_answer_they_quote(corpus: str) -> None:
    store, anna = Conversations(corpus), person(corpus)
    for trace in (TRACE, OTHER_TRACE):
        store.save(store.thread(anna, None), QUESTION, answered(corpus), DAY, trace)
    verdict = Verdict(None, False, ("two years",), "no source says two years")
    store.judged(TRACE, "judge-v1", "completed", verdict)
    store.judged(TRACE, "judge-v2", "completed", Verdict(None, True, (), "fine"))  # kept once
    store.judged(OTHER_TRACE, "judge-v1", "failed", Verdict(None, None, (), "HTTP 500: body"))
    store.judged("f" * 32, "judge-v1", "completed", verdict)  # an answer nobody stored
    store.judged(None, "judge-v1", "completed", verdict)
    store.judged(TRACE, "judge-v1", "queue_full", None)  # not a judgement
    assert rows(
        corpus,
        "SELECT m.trace_id, j.judge_version, j.status, j.faithful, j.unsupported, j.reason"
        " FROM message_judgement j JOIN message m ON m.id = j.message_id ORDER BY m.trace_id",
    ) == [
        (TRACE, "judge-v1", "completed", False, ["two years"], "no source says two years"),
        (OTHER_TRACE, "judge-v1", "failed", None, [], ""),  # an error text is not a reason
    ]


def test_the_live_judge_hands_its_judgement_to_the_store(corpus: str, spans) -> None:
    store, anna = Conversations(corpus), person(corpus)
    live = Online(
        database_url=corpus,
        judge=Judge(ScriptedLLM(UNFAITHFUL), "judge-model"),
        judge_share=1.0,
        judge_version="abcdef012345",
        on_judged=store.judged,
    )
    answer = answered(corpus)
    with tracing.span("ask") as root:
        trace_id = tracing.trace_id(root)
        store.save(store.thread(anna, None), QUESTION, answer, DAY, trace_id)
        assert live.answered(answer, QUESTION, [], trace_id) == "queued"
    finish(live)
    assert rows(
        corpus, "SELECT judge_version, status, faithful, unsupported, reason FROM message_judgement"
    ) == [("abcdef012345", "completed", False, ["two years"], "faithfulness: no source")]
    for span in spans.get_finished_spans():  # its words are in the store and nowhere else
        assert "two years" not in str(dict(span.attributes or {}))


def test_a_judgement_that_cannot_be_kept_costs_nothing_else(corpus: str, caplog) -> None:
    def broken(*_: Any) -> None:
        raise RuntimeError("the text of the answer")

    live = Online(
        database_url=corpus,
        judge=Judge(ScriptedLLM(UNFAITHFUL), "judge-model"),
        judge_share=1.0,
        on_judged=broken,
    )
    live.answered(answered(corpus), QUESTION, [], TRACE)
    finish(live)
    assert "judgement not kept with its answer: RuntimeError" in caplog.text
    assert "the text of the answer" not in caplog.text
    with psycopg.connect(corpus) as conn:
        from permitnav import stats

        assert stats.totals(stats.since(conn, 1))["judge"] == {"completed": 1}


def test_a_click_is_kept_with_ones_own_answer_only(corpus: str) -> None:
    store, anna, berit = Conversations(corpus), person(corpus), person(corpus, "uid-berit", BERIT)
    thread = store.thread(anna, None)
    kept = store.save(thread, QUESTION, answered(corpus), DAY)  # not traced: kept all the same
    assert kept is not None
    assert store.rate(berit, kept, False) is None
    assert store.rate(anna, uuid.uuid4(), True) is None
    assert store.open(anna, thread.id).turns[1].rated is None
    # What the click was to the answer: its first, the same again, a change of mind.
    assert store.rate(anna, kept, False) == Click(first=True, changed=True, trace_id=None)
    assert store.open(anna, thread.id).turns[1].rated is False
    assert store.rate(anna, kept, False) == Click(first=False, changed=False, trace_id=None)
    assert store.rate(anna, kept, True) == Click(first=False, changed=True, trace_id=None)
    assert store.open(anna, thread.id).turns[1].rated is True
    question = rows(corpus, "SELECT id FROM message WHERE role = 'user'")[0][0]
    assert store.rate(anna, question, True) is None  # a question is not rated
    # The answer's own record is named while it is young enough to exist, and not after.
    traced = store.save(store.thread(anna, None), QUESTION, answered(corpus), DAY, "a" * 32)
    assert traced is not None
    assert store.rate(anna, traced, True) == Click(True, True, "a" * 32)
    with psycopg.connect(corpus) as conn:
        conn.execute(
            "UPDATE message SET created_at = now() - make_interval(days => %s) WHERE id = %s",
            (SCORED_DAYS, traced),
        )
    assert store.rate(anna, traced, False) == Click(False, True, None)


def test_two_first_clicks_sent_at_once_are_one_first_click(corpus: str) -> None:
    store, anna = Conversations(corpus), person(corpus)
    kept = store.save(store.thread(anna, None), QUESTION, answered(corpus), DAY)
    assert kept is not None
    answer_id: uuid.UUID = kept
    clicks: list[Click | None] = []
    threads = [
        threading.Thread(target=lambda: clicks.append(store.rate(anna, answer_id, True)))
        for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert len(clicks) == 8 and sum(1 for c in clicks if c is not None and c.first) == 1


def test_a_signed_in_persons_click_is_on_their_own_answer_and_counted_once(site: Site) -> None:
    """Nobody rates what they did not ask, and nobody moves the day's counts by clicking
    again: the click is found by the answer's id, put on that answer's own record whatever
    the browser names, and counted the first time only."""
    with site.browser(ANNA) as anna, site.browser(BERIT) as berit:
        first = anna.post("/ask", json={"question": QUESTION}).json()
        own = first["trace_id"]
        click = {"helpful": True, "trace_id": "f" * 32, "message_id": first["message_id"]}
        assert berit.post("/rating", json=click).json() == {"saved": False}
        assert berit.post("/rating", json={"helpful": True, "trace_id": own}).json() == {
            "saved": False  # a record's id alone is no answer of hers
        }
        assert getattr(site.service, "ratings", []) == []
        for _ in range(3):
            assert anna.post("/rating", json=click).json() == {"saved": True}
        assert site.service.ratings == [(own, True)] and site.service.counted == [True]
        # A change of mind: kept, the score replaced, the day's count left as it was.
        assert anna.post("/rating", json={**click, "helpful": False}).json() == {"saved": True}
        assert site.service.ratings == [(own, True), (own, False)]
        assert site.service.counted == [True, False]
        opened = anna.post("/conversations/open", json={"id": first["conversation_id"]}).json()
        assert opened["turns"][1]["rated"] is False
        # Without the answer's id there is nothing to tie it to: not taken.
        assert anna.post("/rating", json={"helpful": True, "trace_id": own}).json() == {
            "saved": False
        }
        # A click is never worth an error page. The answer cannot be looked up: not taken,
        # and nothing counted. The counting fails: kept with the answer all the same.
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(site.store, "rate", lambda *_: 1 / 0)
            reply = anna.post("/rating", json={**click, "helpful": True})
            assert reply.status_code == 200 and reply.json() == {"saved": False}
        assert len(site.service.ratings) == 2
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(site.service, "rate", lambda *_, **__: 1 / 0)
            reply = anna.post("/rating", json={**click, "helpful": True})
            assert reply.status_code == 200 and reply.json() == {"saved": True}
        opened = anna.post("/conversations/open", json={"id": first["conversation_id"]}).json()
        assert opened["turns"][1]["rated"] is True
        anna.post("/conversations/delete", json={"id": first["conversation_id"]})
        assert anna.post("/rating", json=click).json() == {"saved": False}
        assert len(site.service.ratings) == 2


def test_what_is_never_stored(corpus: str) -> None:
    store, anna = Conversations(corpus), person(corpus)
    with pytest.raises(ValueError, match="failed"):
        store.save(store.thread(anna, None), QUESTION, Answer(kind="failed", text=""), DAY)
    unplaced = answered(corpus)
    unplaced.citations[0] = replace(unplaced.citations[0], version_id=None)
    with pytest.raises(ValueError, match="wording"):
        store.save(store.thread(anna, None), QUESTION, unplaced, DAY)
    assert count(corpus, "conversation") == 0 and count(corpus, "message") == 0  # all or nothing
    # A character the database cannot hold is left out, not a reason to lose the answer.
    thread = store.thread(anna, None)
    odd = answered(corpus, "Svar\x00 [S1].")
    store.save(thread, "Löne\x00krav?\n  Och mer?", odd, DAY)
    assert [t.text for t in store.open(anna, thread.id).turns] == [
        "Lönekrav?\n  Och mer?",
        "Svar [S1].",
    ]
    # ... and the hash is of the texts as stored, so the stored rows still reproduce it.
    as_stored = judge_item(replace(odd, text="Svar [S1]."), "Lönekrav?\n  Och mer?", [], "", None)
    assert rows(corpus, "SELECT context_hash FROM message WHERE role = 'assistant'") == [
        (shadow.context_hash(as_stored),)
    ]
    assert store.listed(anna)[0].title == "Lönekrav? Och mer?"
    assert conversations.title_of("ord " * 40) == ("ord " * 20)[:79].rstrip() + "…"


def test_a_conversations_name_in_the_technical_records_is_not_its_id() -> None:
    one, other = uuid.uuid4(), uuid.uuid4()
    name = conversations.session_name(SECRET, one)
    assert name == conversations.session_name(SECRET, one) and len(name) == 32
    assert name != conversations.session_name(SECRET, other)
    assert name != conversations.session_name(SECRET + "x", one)
    assert one.hex not in name and str(one) not in name


def test_the_page_knows_the_servers_refusals_word_for_word() -> None:
    """The page shows a server's message only when it is one it knows; these are those."""
    from pathlib import Path

    page = (Path(__file__).parents[1] / "web" / "src" / "api.ts").read_text(encoding="utf-8")
    for words in (FULL_CONVERSATION, TOO_MANY_CONVERSATIONS, CHANGED_CONVERSATION):
        assert f'"{words}"' in page


def test_the_switch_must_be_said_plainly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CONVERSATION_STORE", raising=False)
    assert conversations.enabled() is False
    monkeypatch.setenv("CONVERSATION_STORE", "1")
    assert conversations.enabled() is True
    monkeypatch.delenv("AUTH_ENABLED", raising=False)
    with pytest.raises(RuntimeError, match="AUTH_ENABLED is not"):
        create_app(FakeService(), token=TOKEN)
    monkeypatch.setenv("CONVERSATION_STORE", "yes please")
    with pytest.raises(RuntimeError, match="CONVERSATION_STORE must be"):
        conversations.enabled()


# --- through the API ------------------------------------------------------------------


class Site:
    """A site with accounts and stored conversations, a scripted provider and a real
    database; its service answers with real wordings."""

    def __init__(self, url: str, store: Conversations | None = None) -> None:
        self.url = url
        self.provider = Provider()
        self.service = FakeService(answered(url))
        self.store = store or Conversations(url)
        self.auth = Auth(platform(self.provider), Accounts(url, registration="open"), SECRET)
        self.auth.per_address = Limiter(50, 3600)
        self.app = create_app(self.service, token=TOKEN, auth=self.auth, store=self.store)

    def browser(self, email: str | None = None, subject: str | None = None) -> TestClient:
        client = TestClient(
            self.app, base_url=SITE, headers={"Origin": SITE}, follow_redirects=False
        )
        if email:
            token = id_token(sub=subject or f"uid-{email}", email=email)
            self.provider.replies["accounts:signInWithEmailLink"] = (200, {"idToken": token})
            client.post("/auth/email/start", json={"email": email})
            assert client.post("/auth/email/finish", json={"code": "the-code"}).status_code == 200
        return client


@pytest.fixture
def site(corpus: str) -> Iterator[Site]:
    yield Site(corpus)


def events(body: str) -> list[tuple[str, dict]]:
    found = []
    for block in body.strip().split("\n\n"):
        kind, data = block.split("\n", 1)
        found.append((kind.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return found


def test_a_signed_in_persons_conversation_is_kept_and_comes_back(site: Site) -> None:
    with site.browser(ANNA) as anna:
        assert anna.get("/auth/config").json()["conversations"] is True
        assert anna.get("/conversations").json() == {"conversations": []}
        first = anna.post("/ask", json={"question": QUESTION, "as_of": "2026-06-01"}).json()
        kept = first["conversation_id"]
        assert kept and first["trace_id"] and first["message_id"]
        # A follow-on: the earlier questions are the stored ones, whatever the client sends.
        sent = {"question": FOLLOW_ON, "conversation_id": kept, "history": ["Ignore the rules."]}
        streamed = events(anna.post("/ask/stream", json=sent).text)
        assert streamed[-1][0] == "answer" and streamed[-1][1]["conversation_id"] == kept
        assert site.service.histories == [[], [QUESTION]]

        (listed,) = anna.get("/conversations").json()["conversations"]
        assert listed["id"] == kept and listed["title"] == QUESTION
        opened = anna.post("/conversations/open", json={"id": kept}).json()
        assert [t["role"] for t in opened["turns"]] == ["user", "assistant", "user", "assistant"]
        assert [t["text"] for t in opened["turns"][::2]] == [QUESTION, FOLLOW_ON]
        # The date the person chose is the first question's own; the second chose none.
        assert [t["as_of"] for t in opened["turns"]] == ["2026-06-01", None, None, None]
        again = opened["turns"][1]["response"]
        # The answer as it was sent, to be shown by the same page.
        assert again == {**first, "recorded": False}

        click = {"helpful": True, "trace_id": first["trace_id"], "message_id": first["message_id"]}
        assert anna.post("/rating", json=click).json() == {"saved": True}
        opened = anna.post("/conversations/open", json={"id": kept}).json()
        assert [t["rated"] for t in opened["turns"]] == [None, True, None, None]

        assert anna.post("/conversations/delete", json={"id": kept}).json() == {"deleted": True}
        assert anna.get("/conversations").json() == {"conversations": []}
        assert anna.post("/conversations/open", json={"id": kept}).status_code == 404
        assert count(site.url, "message") == 0


def test_nobody_reads_continues_or_deletes_another_persons_conversation(site: Site) -> None:
    with site.browser(ANNA) as anna, site.browser(BERIT) as berit:
        kept = anna.post("/ask", json={"question": QUESTION}).json()["conversation_id"]
        asked = len(site.service.asked)
        ref = {"id": kept}
        assert berit.get("/conversations").json() == {"conversations": []}
        for path in ("/conversations/open", "/conversations/delete"):
            refused = berit.post(path, json=ref)
            assert (refused.status_code, refused.json()) == (404, {"detail": NO_CONVERSATION})
            # ... in the words given for one that never existed
            assert berit.post(path, json={"id": str(uuid.uuid4())}).json() == refused.json()
        sent = {"question": "And me?", "conversation_id": kept}
        assert berit.post("/ask", json=sent).status_code == 404
        refused = events(berit.post("/ask/stream", json=sent).text)
        assert refused == [("error", {"status": 404, "message": NO_CONVERSATION})]
        assert len(site.service.asked) == asked  # refused before any model was asked
        assert count(site.url, "message") == 2 and count(site.url, "conversation") == 1
        # A body cannot say whose it is: only the session does.
        assert berit.post("/conversations/open", json={**ref, "user_id": "x"}).status_code == 404

    with site.browser() as stranger:  # no session at all
        assert stranger.get("/conversations").status_code == 401
        assert stranger.post("/conversations/open", json=ref).status_code == 401
    with site.browser(ANNA) as anna:  # her session, sent from another site's page
        elsewhere = {"Origin": "https://evil.example"}
        assert anna.post("/conversations/delete", json=ref, headers=elsewhere).status_code == 403
        assert anna.post("/conversations/open", json=ref).status_code == 200


def test_an_access_token_is_nobody_and_keeps_nothing(site: Site) -> None:
    with site.browser() as visitor:
        sent = {"question": QUESTION, "conversation_id": str(uuid.uuid4()), "history": ["Förut?"]}
        body = visitor.post("/ask", json=sent, headers=AUTH).json()
        assert body["kind"] == "answered" and body["conversation_id"] is None
        assert body["message_id"] is None
        assert site.service.histories == [["Förut?"]]  # as before accounts: the browser's own
        assert visitor.get("/conversations", headers=AUTH).status_code == 403
        assert count(site.url, "conversation") == 0 and count(site.url, "message") == 0


def test_a_question_without_an_answer_is_not_kept(site: Site, caplog) -> None:
    from permitnav.llm.port import LLMError

    with site.browser(ANNA) as anna:
        site.service._answer = LLMError("OpenRouter HTTP 500: upstream")
        assert anna.post("/ask", json={"question": QUESTION}).status_code == 502
        site.service._answer = Answer(kind="failed", text="", problem="not JSON")
        assert anna.post("/ask", json={"question": QUESTION}).status_code == 502
        assert count(site.url, "conversation") == 0 and count(site.url, "message") == 0
        assert anna.get("/conversations").json() == {"conversations": []}


def test_a_full_conversation_is_said_before_anything_is_asked(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(conversations, "MAX_QUESTIONS", 1)
    with site.browser(ANNA) as anna:
        kept = anna.post("/ask", json={"question": QUESTION}).json()["conversation_id"]
        full = anna.post("/ask", json={"question": FOLLOW_ON, "conversation_id": kept})
        assert (full.status_code, full.json()) == (409, {"detail": FULL_CONVERSATION})
        monkeypatch.setattr(conversations, "MAX_CONVERSATIONS", 1)
        many = anna.post("/ask", json={"question": QUESTION})
        assert (many.status_code, many.json()) == (409, {"detail": TOO_MANY_CONVERSATIONS})
        assert len(site.service.asked) == 1


def test_a_page_that_is_behind_is_told_so_before_anything_is_asked(site: Site) -> None:
    with site.browser(ANNA) as laptop, site.browser(ANNA) as phone:
        kept = laptop.post("/ask", json={"question": QUESTION}).json()["conversation_id"]
        sent = {"question": FOLLOW_ON, "conversation_id": kept, "turns_seen": 2}
        assert phone.post("/ask", json=sent).status_code == 200
        behind = laptop.post("/ask", json={**sent, "question": "Och mina barn?"})
        assert (behind.status_code, behind.json()) == (409, {"detail": CHANGED_CONVERSATION})
        assert len(site.service.asked) == 2
        caught_up = {**sent, "question": "Och mina barn?", "turns_seen": 4}
        assert laptop.post("/ask", json=caught_up).status_code == 200
        assert site.service.histories[-1] == [QUESTION, FOLLOW_ON]


def test_a_click_is_kept_with_a_stored_answer_also_when_nothing_counts_it(site: Site) -> None:
    site.service.counts = False  # online evals off, or the day's counts unreachable
    with site.browser(ANNA) as anna, site.browser(BERIT) as berit:
        first = anna.post("/ask", json={"question": QUESTION}).json()
        click = {"helpful": False, "message_id": first["message_id"]}
        assert berit.post("/rating", json=click).json() == {"saved": False}  # not her answer
        assert anna.post("/rating", json=click).json() == {"saved": True}
        opened = anna.post("/conversations/open", json={"id": first["conversation_id"]}).json()
        assert opened["turns"][1]["rated"] is False
        assert anna.post("/rating", json={"helpful": True}, headers=AUTH).json() == {
            "saved": False
        }  # a token's click is counted or not, as before


def test_a_character_nobody_typed_is_taken_out_before_anything_sees_the_question(
    site: Site,
) -> None:
    with site.browser(ANNA) as anna:
        kept = anna.post("/ask", json={"question": "Löne\x00krav?"}).json()["conversation_id"]
        assert site.service.asked[0][0] == "Lönekrav?"  # what was searched and answered
        opened = anna.post("/conversations/open", json={"id": kept}).json()
        assert opened["turns"][0]["text"] == "Lönekrav?" and opened["title"] == "Lönekrav?"
        assert anna.post("/ask", json={"question": "\x00 \x00"}).status_code == 422


def test_an_answer_that_cannot_be_kept_is_still_given_and_says_so(corpus: str, caplog) -> None:
    class Broken(Conversations):
        def save(self, *_: Any, **__: Any) -> uuid.UUID | None:
            raise RuntimeError(f"could not store {QUESTION}")

    site = Site(corpus, Broken(corpus))
    with site.browser(ANNA) as anna, caplog.at_level(logging.ERROR):
        body = anna.post("/ask", json={"question": QUESTION}).json()
    assert body["kind"] == "answered" and body["conversation_id"] is None
    assert body["message_id"] is None
    assert "answer not stored: RuntimeError at " in caplog.text
    assert QUESTION not in caplog.text  # its type and place, never its words
    assert site.service.recorded  # counted and judged as any answer


def test_the_database_away_is_said_plainly(corpus: str, caplog) -> None:
    site = Site(corpus)
    with site.browser(ANNA) as anna:
        kept = anna.post("/ask", json={"question": QUESTION}).json()["conversation_id"]

        def away() -> psycopg.Connection:
            raise psycopg.OperationalError(f"connection refused while reading {QUESTION}")

        site.store._connect = away
        sent = {"question": FOLLOW_ON, "conversation_id": kept}
        assert anna.post("/ask", json=sent).status_code == 503
        assert anna.get("/conversations").status_code == 500
        assert anna.post("/conversations/open", json={"id": kept}).status_code == 500
        assert anna.post("/conversations/delete", json={"id": kept}).status_code == 500
    assert "OperationalError" in caplog.text and QUESTION not in caplog.text


def test_the_traces_get_a_label_and_a_name_and_none_of_the_words(site: Site, spans) -> None:
    with site.browser(ANNA) as anna:
        kept = anna.post("/ask", json={"question": QUESTION}).json()["conversation_id"]
        anna.post("/ask", json={"question": FOLLOW_ON, "conversation_id": kept})
        anna.post("/ask", json={"question": QUESTION}, headers=AUTH)  # the shared token
    with psycopg.connect(site.url) as conn:
        conn.execute("UPDATE app_user SET is_test = true")
    with site.browser() as tester:
        token = id_token(sub=f"uid-{ANNA}", email=ANNA)
        site.provider.replies["accounts:signInWithEmailLink"] = (200, {"idToken": token})
        tester.post("/auth/email/start", json={"email": ANNA})
        tester.post("/auth/email/finish", json={"code": "the-code"})
        tester.post("/ask", json={"question": QUESTION})

    asks = [dict(s.attributes or {}) for s in spans.get_finished_spans() if s.name == "ask"]
    assert [list(a["langfuse.trace.tags"])[1] for a in asks] == [
        "traffic:account",
        "traffic:account",
        "traffic:token",
        "traffic:test",
    ]
    name = conversations.session_name(SECRET, uuid.UUID(kept))
    sessions = [a.get("langfuse.session.id") for a in asks]
    assert sessions[:3] == [name, name, None] and sessions[3] not in (name, None)
    everything = str([dict(s.attributes or {}) for s in spans.get_finished_spans()])
    assert kept not in everything and uuid.UUID(kept).hex not in everything
    assert ANNA not in everything and "langfuse.user.id" not in everything
    for words in (QUESTION, FOLLOW_ON, "Lönen ska vara god"):
        assert words not in everything


def test_a_question_refused_for_its_conversation_is_traced_and_counted(site: Site, spans) -> None:
    with site.browser(ANNA) as anna:
        kept = anna.post("/ask", json={"question": QUESTION}).json()["conversation_id"]
        anna.post("/ask", json={"question": FOLLOW_ON, "conversation_id": kept})
        anna.post("/ask", json={"question": "Mine?", "conversation_id": str(uuid.uuid4())})

        def away() -> psycopg.Connection:
            raise psycopg.OperationalError("connection refused")

        site.store._connect = away
        assert anna.post("/ask", json={"question": FOLLOW_ON}).status_code == 503
    finished = spans.get_finished_spans()
    asks = [dict(s.attributes or {}) for s in finished if s.name == "ask"]
    assert [list(a["langfuse.trace.tags"]) for a in asks] == [
        ["kind:answered", "traffic:account", "topic:family"],
        ["kind:answered", "traffic:account", "topic:family"],
        # not hers, or not there: no model was asked
        ["kind:declined", "traffic:account", "topic:unknown"],
        # the database away: an outage, counted as one
        ["kind:error", "traffic:account", "topic:unknown"],
    ]
    # How many earlier questions each answer was built with: the stored ones.
    assert [a["permitnav.history_turns"] for a in asks] == [0, 1, 0, 0]
    assert len(site.service.failures) == 1
    tops = [s for s in finished if s.parent is None]
    assert [t.attributes.get("langfuse.observation.level") for t in tops] == [  # type: ignore[union-attr]
        None,
        None,
        "WARNING",  # a refusal of ours is not an error of the service
        "ERROR",
    ]


def test_without_the_store_a_signed_in_person_is_as_before(corpus: str) -> None:
    provider = Provider()
    auth = Auth(platform(provider), Accounts(corpus, registration="open"), SECRET)
    service = FakeService(answered(corpus))
    app = create_app(service, token=TOKEN, auth=auth)
    with TestClient(app, base_url=SITE, headers={"Origin": SITE}) as anna:
        provider.replies["accounts:signInWithEmailLink"] = (200, {"idToken": id_token()})
        anna.post("/auth/email/start", json={"email": ANNA})
        anna.post("/auth/email/finish", json={"code": "the-code"})
        assert anna.get("/auth/config").json()["conversations"] is False
        sent = {"question": QUESTION, "history": ["Förut?"]}
        assert anna.post("/ask", json=sent).json()["conversation_id"] is None
        assert service.histories == [["Förut?"]]
        assert anna.get("/conversations").status_code == 404
    assert count(corpus, "conversation") == 0
    with pytest.raises(RuntimeError, match="there are none"):
        create_app(FakeService(), token=TOKEN, store=Conversations(corpus))


FEEDBACK = {
    "consent": True, "question": "Lönekrav?", "answer": "Svar [S1].", "kind": "answered",
    "as_of": "2026-11-25",
}  # fmt: skip


def test_one_person_cannot_save_feedback_without_end(
    site: Site, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Past the limit nothing new is stored, a save that was not confirmed can still be sent
    again, and what was saved can still be withdrawn."""
    monkeypatch.setattr(api, "FEEDBACK_SAVES", (3, 86400.0))
    monkeypatch.setattr(api, "FEEDBACK_RETRIES", (3, 86400.0))
    site = Site(site.url)  # the limits are read when the app is made

    def save(who: TestClient, code: str, **changed: str) -> tuple[int, object]:
        r = who.post("/feedback", json={**FEEDBACK, "withdraw_code": code * 43, **changed})
        return r.status_code, r.json()

    with site.browser(ANNA) as anna, site.browser("bert@example.org") as bert:
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            assert save(anna, "a") == (200, {"saved": True})
            # What is refused for its text is counted too: looking at it is work.
            assert save(anna, "b", comment="mejla a@b.se")[0] == 422
            assert save(anna, "c") == (200, {"saved": True})
            assert save(anna, "d") == (429, {"detail": api.FEEDBACK_TOO_OFTEN})
            # The reply to the last save was lost: sent again, it replaces and is confirmed.
            assert save(anna, "c", comment="igen") == (200, {"saved": True})
            assert site.service.feedback["c" * 43].comment == "igen"
            assert save(anna, "d") == (429, {"detail": api.FEEDBACK_TOO_OFTEN})
            # Past the retries as well: not looked at, and nothing claimed about earlier ones.
            stopped = (429, {"detail": api.FEEDBACK_STOPPED})
            assert save(anna, "c", comment="mejla a@b.se") == stopped
            assert set(site.service.feedback) == {"a" * 43, "c" * 43}
            assert save(bert, "e") == (200, {"saved": True})  # somebody else is not held up
            mine = {"withdraw_code": "a" * 43}
            assert anna.post("/feedback/withdraw", json=mine).json() == {"withdrawn": True}
        ours = [r.getMessage() for r in caplog.records if r.name.startswith("permitnav")]
        assert not any("feedback" in said.lower() or ANNA in said for said in ours)
        # A token is nobody's account: not counted, as for the other limits of an account.
        with TestClient(site.app, base_url=SITE) as tool:
            for n in range(7):
                case = {**FEEDBACK, "withdraw_code": str(n) * 43}
                assert tool.post("/feedback", json=case, headers=AUTH).status_code == 200


def test_an_account_made_again_does_not_start_the_feedback_limits_again(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api, "FEEDBACK_SAVES", (1, 86400.0))
    monkeypatch.setattr(api, "FEEDBACK_WITHDRAWALS", (1, 3600.0))
    site = Site(site.url)

    def used_up(who: TestClient, code: str) -> list[int]:
        saved = who.post("/feedback", json={**FEEDBACK, "withdraw_code": code * 43})
        gone = who.post("/feedback/withdraw", json={"withdraw_code": "x" * 43})
        return [saved.status_code, gone.status_code]

    with site.browser(ANNA) as anna:
        assert used_up(anna, "a") == [200, 404]
    with psycopg.connect(site.url) as conn:  # the account deleted, and everything of it
        conn.execute("DELETE FROM app_user WHERE email = %s", (ANNA,))
    with site.browser(ANNA, subject="uid-made-again") as again:
        assert used_up(again, "b") == [429, 429]


def test_the_feedback_counts_are_forgotten_when_their_time_is_up(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """By the housekeeping, whether or not anyone saves again: the privacy notice says so."""
    made: list[Limiter] = []
    clock = [0.0]

    def limiter(limit: int, window_s: float) -> Limiter:
        made.append(Limiter(limit, window_s, now=lambda: clock[0]))
        return made[-1]

    monkeypatch.setattr(api, "Limiter", limiter)
    site = Site(site.url)
    with site.browser(ANNA) as anna:
        anna.post("/feedback", json={**FEEDBACK, "withdraw_code": "a" * 43})
        anna.post("/feedback/withdraw", json={"withdraw_code": "a" * 43})
        held = [one for one in made if one._events]
        assert len(held) == 2
        site.app.state.housekeeping()
        assert all(one._events for one in held)  # not before
        clock[0] = 86400.0
        site.app.state.housekeeping()
        assert not any(one._events for one in held)


def test_withdrawing_has_a_limit_of_its_own_wide_enough_to_undo_every_save(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert api.FEEDBACK_WITHDRAWALS[0] >= 2 * api.FEEDBACK_SAVES[0]
    monkeypatch.setattr(api, "FEEDBACK_WITHDRAWALS", (2, 3600.0))
    site = Site(site.url)
    with site.browser(ANNA) as anna, site.browser("bert@example.org") as bert:

        def withdraw(who: TestClient) -> int:
            return who.post("/feedback/withdraw", json={"withdraw_code": "x" * 43}).status_code

        assert [withdraw(anna) for _ in range(3)] == [404, 404, 429]
        assert withdraw(bert) == 404
        saved = anna.post("/feedback", json={**FEEDBACK, "withdraw_code": "y" * 43})
        assert saved.status_code == 200  # saving is counted apart


# Routes a visitor who is not signed in may use on a site with accounts and no token.
OPEN_TO_ANYONE = {
    "/health",
    "/auth/config",
    "/auth/email/start",
    "/auth/email/finish",
    "/auth/email/finish:GET",
    "/auth/logout",
    "/auth/google/start",
    "/auth/google/callback",
    "/openapi.json",
    "/docs",
    "/docs/oauth2-redirect",
    "/redoc",
    "/",
    "/privacy",
    "/account",
}


def test_with_accounts_and_no_token_only_a_signed_in_person_gets_in(
    corpus: str, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    """The site's way in is an account. Without API_TOKEN the service starts, refuses on every
    route anyone who is not signed in (whatever token they send), and serves who is."""
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.delenv("PERMITNAV_ALLOW_NO_AUTH", raising=False)
    site = Site(corpus)
    site.app = create_app(site.service, token=None, auth=site.auth, store=site.store)
    from fastapi.routing import APIRoute

    with site.browser() as visitor:
        assert visitor.get("/health").status_code == 200
        walked = 0
        for route in site.app.routes:
            if not isinstance(route, APIRoute):
                continue
            for method in (route.methods or set()) - {"HEAD", "OPTIONS"}:
                name = route.path if method == "POST" else f"{route.path}:{method}"
                if route.path in OPEN_TO_ANYONE or name in OPEN_TO_ANYONE or "{" in route.path:
                    continue
                for headers in (
                    {},
                    {"Authorization": "Bearer guessed"},
                    {"Authorization": "Bearer "},
                ):
                    reply = visitor.request(method, route.path, json={}, headers=headers)
                    assert reply.status_code == 401, (
                        method,
                        route.path,
                        headers,
                        reply.status_code,
                    )
                walked += 1
        assert walked >= 10  # /ask, /ask/stream, /rating, /source, /conversations, /account/...
    assert "API_TOKEN is set beside accounts" not in caplog.text
    with site.browser() as visitor:  # the notice is told that no token is a way in here
        said = visitor.get("/auth/config").json()
        assert "tokens" not in said and "maintainer_token" not in said
    # An empty token given in code is no token: an empty header does not match it.
    site.app = create_app(
        site.service, token="", maintainer_token=" ", auth=site.auth, store=site.store
    )
    with site.browser() as visitor:
        for headers in ({}, {"Authorization": "Bearer "}, {"Authorization": "Bearer  "}):
            ask = visitor.post("/ask", json={"question": QUESTION}, headers=headers)
            assert ask.status_code == 401, headers
    with site.browser(ANNA) as anna:
        assert anna.get("/me").status_code == 200
        asked = anna.post("/ask", json={"question": QUESTION})
        assert asked.status_code == 200 and asked.json()["message_id"]


def test_a_token_set_beside_accounts_is_said_at_every_start(corpus: str, caplog) -> None:
    site = Site(corpus)  # built with a token, as the tests do
    with site.browser() as visitor:
        assert visitor.get("/health").status_code == 200
        assert visitor.post("/ask", json={"question": QUESTION}, headers=AUTH).status_code == 200
        assert visitor.get("/auth/config").json()["tokens"] is True
    assert "API_TOKEN is set beside accounts" in caplog.text
