"""Counts per day (permitnav.stats): a fixed vocabulary, sums only."""

from __future__ import annotations

import psycopg
import pytest

from permitnav import stats


@pytest.mark.db
def test_facts_add_up_per_day_measure_and_value(conn: psycopg.Connection) -> None:
    stats.add(conn, {"kind": "answered", "second_call": "no"})
    stats.add(conn, {"kind": "answered", "second_call": "yes"})
    stats.add(conn, {"kind": "follow_up", "second_call": "no"})
    stats.add(conn, {"rating": "helpful"})
    counts = stats.since(conn, 1)
    assert len({c.day for c in counts}) == 1  # all today
    assert stats.totals(counts) == {
        "kind": {"answered": 2, "follow_up": 1},
        "second_call": {"no": 2, "yes": 1},
        "rating": {"helpful": 1},
    }


@pytest.mark.db
def test_only_the_last_days_are_read(conn: psycopg.Connection) -> None:
    conn.execute(
        "INSERT INTO daily_count (day, measure, value, n) VALUES"
        " ((now() AT TIME ZONE 'Europe/Stockholm')::date - 40, 'kind', 'answered', 7),"
        " ((now() AT TIME ZONE 'Europe/Stockholm')::date - 3, 'kind', 'answered', 2)"
    )
    stats.add(conn, {"kind": "answered"})
    assert stats.totals(stats.since(conn, 30)) == {"kind": {"answered": 3}}
    assert stats.totals(stats.since(conn, 1)) == {"kind": {"answered": 1}}
    assert stats.totals(stats.since(conn, 365)) == {"kind": {"answered": 10}}


@pytest.mark.db
@pytest.mark.parametrize(
    "facts",
    [{"kind": "Can I change employer?"}, {"question": "yes"}, {"kind": "answered", "rating": "x"}],
)
def test_nothing_outside_the_vocabulary_is_stored(
    conn: psycopg.Connection, facts: dict[str, str]
) -> None:
    """The table must not be a place where a person's text can end up."""
    with pytest.raises(ValueError, match="not a known count"):
        stats.add(conn, facts)
    assert stats.since(conn, 30) == []  # not even the valid part of a refused call


def test_the_report_gives_each_values_count_and_share() -> None:
    from datetime import date

    from permitnav.cli import stats_report

    day, next_day = date(2026, 11, 27), date(2026, 11, 28)
    counts = [
        stats.Count(day, "kind", "answered", 6),
        stats.Count(next_day, "kind", "answered", 1),
        stats.Count(day, "kind", "follow_up", 1),
        stats.Count(day, "second_call", "no", 7),
        stats.Count(day, "second_call", "yes", 1),
        stats.Count(next_day, "faithful", "no", 1),
        stats.Count(day, "judge", "completed", 1),
        stats.Count(day, "judge", "not_sampled", 6),
        stats.Count(day, "release", "0ab9798c1d2e", 5),
        stats.Count(next_day, "release", "f4b40371aaaa", 3),
    ]
    assert stats_report(counts, 30) == [
        "last 30 days (2026-11-27 to 2026-11-28, 2 with questions)",
        "  kind                   8  answered 7 (88%), follow_up 1 (12%)",
        "  second_call            8  yes 1 (12%), no 7 (88%)",
        "  judge                  7  completed 1 (14%), not_sampled 6 (86%)",
        "  faithful               1  no 1 (100%)",
        "  release                8  0ab9798c1d2e 5, f4b40371aaaa 3",
        "  (faithful: of the verdicts the judge reached, see `judge`; every claim is in a"
        " source shown, which is not the same as the answer being right)",
    ]
    assert stats_report([], 7) == ["no questions counted in the last 7 days"]
    # A judge that failed (written as "unread" before 2026-11-28) is beside the verdicts.
    old = [
        stats.Count(day, "faithful", "yes", 8),
        stats.Count(day, "faithful", "no", 1),
        stats.Count(day, "faithful", "unread", 3),
    ]
    assert stats_report(old, 30)[1] == (
        "  faithful               9  yes 8 (89%), no 1 (11%), and 3 without a verdict"
    )


def test_the_report_says_how_many_were_asked_without_an_account() -> None:
    from datetime import date

    from permitnav.cli import stats_report

    day, next_day = date(2026, 12, 4), date(2026, 12, 5)
    counts = [stats.Count(day, "kind", "answered", 6), stats.Count(next_day, "kind", "answered", 2)]
    header = "last 30 days (2026-12-04 to 2026-12-05, 2 with questions)"
    kind = "  kind                   8  answered 8 (100%)"
    assert stats_report(counts, 30, [(day, 2), (next_day, 1)]) == [
        header,
        kind,
        "  without an account     3  about 38% of the 8 above, on 2 days",
    ]
    assert stats_report(counts, 30, [(day, 1)])[2] == (
        "  without an account     1  about 12% of the 8 above, on 1 day"
    )
    # Counted when let through, the others when answered: visitors who left while the
    # answer was written can outnumber what was answered, and that is no share of it.
    assert stats_report(counts[1:], 1, [(next_day, 3)])[2] == (
        "  without an account     3  on 1 day; more than the 2 above, which are counted"
        " once answered"
    )
    # Looked up and none found is said; not looked up is not.
    assert stats_report(counts, 30, []) == [header, kind, "  without an account     0"]
    assert stats_report(counts, 30) == [header, kind]
    # Further back than a day's number is kept: no share of numbers from different days.
    assert stats_report(counts, 90, [(day, 2)])[2] == (
        "  without an account     2  (a day's number is kept 35 days: earlier days are not in it)"
    )
    assert "of the" in stats_report(counts, 36, [(day, 2)])[2]  # today and 35 before it
    # Counted for the limit when nothing was counted of an answer: shown, not hidden.
    assert stats_report([], 7, [(day, 2)]) == [
        "no questions counted in the last 7 days",
        "  without an account     2  on 1 day",
    ]
    assert stats_report([], 7, []) == ["no questions counted in the last 7 days"]
    # The same beside counts of something else (a click, a verdict that came after midnight).
    assert stats_report([stats.Count(day, "rating", "helpful", 1)], 1, [(day, 2)]) == [
        "last 1 days (2026-12-04 to 2026-12-04, 1 with questions)",
        "  without an account     2  on 1 day",
        "  rating                 1  helpful 1 (100%)",
    ]


def test_the_report_needs_no_web_framework() -> None:
    """`permitnav stats` reads counts: it ran without the `api` extra and still must."""
    import subprocess
    import sys

    script = (
        "import sys; import permitnav.quota; from permitnav.cli import stats_report;"
        " stats_report([], 1, []); sys.exit('fastapi' in sys.modules)"
    )
    assert subprocess.run([sys.executable, "-c", script], check=False).returncode == 0


@pytest.mark.db
def test_the_command_prints_the_days_number_of_questions_without_an_account(
    fresh_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from permitnav import cli
    from permitnav.quota import GUEST_PREFIX, GUESTS

    monkeypatch.setenv("DATABASE_URL", fresh_database_url)
    # Where nobody is let in without an account, a 0 is not printed as if measured.
    with psycopg.connect(fresh_database_url) as conn:
        stats.add(conn, {"kind": "answered"})
        stats.add(conn, {"kind": "answered"})
    assert cli.main(["stats"]) == 0
    assert "without an account" not in capsys.readouterr().out
    monkeypatch.setenv("GUEST_DAILY_QUESTIONS", "5")
    assert cli.main(["stats"]) == 0
    assert "  without an account     0" in capsys.readouterr().out.splitlines()
    monkeypatch.delenv("GUEST_DAILY_QUESTIONS")
    # What was counted is shown whatever the setting is now; an address's own row and an
    # account's are not in it.
    with psycopg.connect(fresh_database_url) as conn:
        conn.execute(
            "INSERT INTO usage_day (subject_key, questions) VALUES (%s, 1), (%s, 1), ('k', 1)",
            (GUESTS, GUEST_PREFIX + "0" * 64),
        )
        conn.execute(
            "INSERT INTO usage_day (subject_key, questions, day) SELECT %s, 4, day - 2"
            " FROM usage_day WHERE subject_key = %s",
            (GUESTS, GUESTS),
        )
        conn.execute(
            "INSERT INTO daily_count (day, measure, value, n) SELECT day, 'kind', 'answered', 4"
            " FROM usage_day WHERE questions = 4"
        )
    assert cli.main(["stats", "--by-day"]) == 0
    printed = capsys.readouterr().out.splitlines()
    assert "  without an account     5  about 83% of the 6 above, on 2 days" in printed
    # By day: each day's number among that day's counts, in the counts' own shape.
    by_day = [line.split("  ")[2:] for line in printed if line.startswith("  20")]
    assert by_day == [
        ["kind=answered", "4"],
        ["asked=without_account", "4"],
        ["kind=answered", "2"],
        ["asked=without_account", "1"],
    ]
    with pytest.raises(SystemExit):  # further back than any date: said, not a traceback
        cli.main(["stats", "--days", "3000000"])


@pytest.mark.db
def test_a_version_is_a_short_hex_name_and_nothing_else(conn: psycopg.Connection) -> None:
    stats.add(conn, {"release": "0ab9798c1d2e", "judge_version": "abcdef012345"})
    stats.add(conn, {"release": "unknown"})
    assert stats.totals(stats.since(conn, 1))["release"] == {"0ab9798c1d2e": 1, "unknown": 1}
    for text in ("Can I change employer?", "0ab9798; DROP TABLE", "0AB9798C1D2E", "abc", ""):
        with pytest.raises(ValueError, match="not a known count"):
            stats.add(conn, {"release": text})


def test_the_report_says_how_many_addresses_met_a_limit_on_lines_of_their_own() -> None:
    from datetime import date

    from permitnav.cli import stats_report

    day, next_day = date(2026, 12, 6), date(2026, 12, 7)
    counts = [
        stats.Count(day, "kind", "answered", 8),
        stats.Count(day, "at_limit", "asked_last", 3),
        stats.Count(day, "at_limit", "turned_away", 1),
        stats.Count(next_day, "at_limit", "asked_last", 9),
        stats.Count(next_day, "at_limit", "day_full", 40),
        stats.Count(day, "language", "en", 8),
    ]
    whose = "addresses without an account"
    assert stats_report(counts, 30, [(day, 5)]) == [
        # The second day has only addresses at a limit: not a day with questions.
        "last 30 days (2026-12-06 to 2026-12-07, 1 with questions)",
        "  kind                   8  answered 8 (100%)",
        "  without an account     5  about 62% of the 8 above, on 1 day",
        f"  at their limit        12  {whose} that asked the last question they may in a day;"
        " 1 asked again and were turned away",
        f"  day total used up     40  {whose} turned away because the visitors' questions for"
        " the day were used up",
        "  language               8  en 8 (100%)",
    ]
    # Nothing counted of one kind: a plain 0 beside the others, and no share of anything.
    assert stats_report(counts[:2], 30)[2:] == [
        f"  at their limit         3  {whose} that asked the last question they may in a day;"
        " 0 asked again and were turned away",
        f"  day total used up      0  {whose} turned away because the visitors' questions for"
        " the day were used up",
    ]
    # A day on which as many were counted as the service remembers: counting stopped there.
    flood = [*counts, stats.Count(day, "at_limit", "day_full", 50_000)]
    assert stats_report(flood, 30)[4] == (
        "  (day_full: at least; no more than 50000 addresses are counted in a day)"
    )
    assert all(stats.known("at_limit", v) for v in ("asked_last", "turned_away", "day_full"))
    assert not stats.known("at_limit", "203.0.113.7")


def test_the_report_says_how_many_accounts_met_their_limit_on_a_line_of_its_own() -> None:
    from datetime import date

    from permitnav.cli import stats_report

    day, next_day = date(2026, 12, 6), date(2026, 12, 7)
    counts = [
        stats.Count(day, "kind", "answered", 40),
        stats.Count(day, "at_limit", "asked_last", 3),
        stats.Count(day, "account_at_limit", "asked_last", 1),
        stats.Count(next_day, "account_at_limit", "asked_last", 2),
        stats.Count(next_day, "account_at_limit", "turned_away", 1),
    ]
    report = stats_report(counts, 30)
    # The second day has only accounts at their limit: not a day with questions.
    assert report[0] == "last 30 days (2026-12-06 to 2026-12-07, 1 with questions)"
    assert report[2].startswith("  at their limit         3  addresses without an account")
    assert report[4:] == [  # after the addresses' two lines, and with the accounts' own number
        # One account on three days is three: days of accounts, and the line says "times".
        "  accounts at limit      3  times an account asked the last question it may in a day;"
        " 1 times one asked again and was turned away",
    ]
    # Only accounts at their limit, and none turned away: one line, a plain 0.
    assert stats_report([counts[0], counts[2]], 30)[2:] == [
        "  accounts at limit      1  times an account asked the last question it may in a day;"
        " 0 times one asked again and was turned away",
    ]
    flood = [*counts, stats.Count(day, "account_at_limit", "turned_away", 50_000)]
    assert stats_report(flood, 30)[5] == (
        "  (turned_away: at least; no more than 50000 accounts are counted in a day)"
    )
    assert all(stats.known("account_at_limit", v) for v in ("asked_last", "turned_away"))
    # An account is refused for its own limit only: the day's total is the visitors'.
    assert not stats.known("account_at_limit", "day_full")
