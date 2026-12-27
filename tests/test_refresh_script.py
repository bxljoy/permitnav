"""deploy/refresh.sh, the nightly refresh wrapper, run with stand-ins for Docker, gcloud and
flock so its Cloud Logging payloads and journald output are tested directly."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/refresh.sh"

DOCKER_STUB = """#!/bin/bash
case "$*" in
  *"permitnav spend --unreported"*) exit 0 ;;
  *"permitnav deletions check"*) echo "DELETION LIST OK: applied"; exit 0 ;;
  *"permitnav traces prune"*) echo "TRACES PRUNED: 0 deleted"; exit 0 ;;
  *"permitnav refresh"*)
    cat "$T/refresh.out"
    exit "$(cat "$T/refresh.rc")" ;;
  *"permitnav eval"*) echo "gate passed: R@5 0.6181, MRR 0.4129"; exit 0 ;;
  *"permitnav golden-drift"*) echo "golden drift: 0 items need review"; exit 0 ;;
  *) echo "unexpected docker call: $*" >&2; exit 9 ;;
esac
"""

GCLOUD_STUB = """#!/bin/bash
# gcloud logging write permitnav-refresh "<message>" --severity=<LEVEL> --quiet
msg="$4"
sev="${5#--severity=}"
printf '%s\\t%s\\n' "$sev" "$msg" >> "$T/reports"
"""

FLOCK_STUB = """#!/bin/bash
exit 0
"""


def _run_refresh(
    tmp_path: Path, refresh_output: str, refresh_rc: int
) -> tuple[int, str, list[tuple[str, str]]]:
    app = tmp_path / "app"
    bin_dir = tmp_path / "bin"
    app.mkdir()
    bin_dir.mkdir()
    (app / ".env").write_text("DELETION_LEDGER=gs://bucket/deletions\n", encoding="utf-8")
    (tmp_path / "refresh.out").write_text(refresh_output, encoding="utf-8")
    (tmp_path / "refresh.rc").write_text(str(refresh_rc), encoding="utf-8")

    for name, content in (("docker", DOCKER_STUB), ("gcloud", GCLOUD_STUB), ("flock", FLOCK_STUB)):
        path = bin_dir / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    script_text = SCRIPT.read_text(encoding="utf-8")
    assert "APP=/opt/permitnav\n" in script_text
    assert "exec 9>/run/permitnav-deploy.lock\n" in script_text
    script_text = script_text.replace("APP=/opt/permitnav\n", f"APP={app}\n")
    script_text = script_text.replace(
        "exec 9>/run/permitnav-deploy.lock\n", f"exec 9>{tmp_path}/deploy.lock\n"
    )
    runner = tmp_path / "refresh.sh"
    runner.write_text(script_text, encoding="utf-8")

    env = {
        **os.environ,
        "T": str(tmp_path),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
    }
    proc = subprocess.run(
        ["/bin/bash", str(runner)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    reports = []
    reports_file = tmp_path / "reports"
    if reports_file.exists():
        for line in reports_file.read_text(encoding="utf-8").splitlines():
            sev, msg = line.split("\t", 1)
            reports.append((sev, msg))
    return proc.returncode, proc.stdout, reports


def test_early_fetch_failures_survive_forty_lines_of_ingest_and_reach_cloud_logging(
    tmp_path: Path,
) -> None:
    ingest_tail = "\n".join(f"ingest line {i}: 0 new, 100 unchanged" for i in range(45))
    output = (
        "== fetch migrationsverket\n"
        "  1/2 pages (with English versions)\r  2/2 pages (with English versions)\n"
        "migrationsverket: 2 fetched, 0 gone, 0 failed\n"
        "== fetch sfsr\n"
        "sfsr 2005:716: failed: <urlopen error timed out>\n"
        "sfsr 2006:97: failed: <urlopen error timed out>\n"
        "sfsr: trying 2005:716, 2006:97 again in 300s\n"
        "sfsr 2005:716: failed: <urlopen error timed out>\n"
        "sfsr 2006:97: failed: <urlopen error timed out>\n"
        "== fetch lifos\n"
        "NEW POSITION PAPER (not in the review file):"
        " Rättsligt ställningstagande. Kontroller - RS/015/2026 (version 1.0)\n"
        "== ingest\n"
        f"{ingest_tail}\n"
        "REFRESH SUMMARY: no changes; failed: fetch sfsr\n"
    )
    rc, stdout, reports = _run_refresh(tmp_path, output, refresh_rc=1)
    assert rc == 0
    errors = [msg for sev, msg in reports if sev == "ERROR"]
    assert len(errors) == 1
    assert "failed: fetch sfsr" in errors[0]
    assert "sfsr 2005:716: failed: <urlopen error timed out>" in errors[0]
    # Early fetch failure lines stay in journald even after >40 lines of ingest/index output,
    # and `\r` progress lines are cleaned rather than emitted as raw carriage returns.
    assert "sfsr 2005:716: failed: <urlopen error timed out>" in stdout
    assert "\r" not in stdout
    # Unreviewed Lifos papers are also surfaced in Cloud Logging as INFO.
    infos = [msg for sev, msg in reports if sev == "INFO"]
    assert any("refresh lifos: new position papers" in m and "RS/015/2026" in m for m in infos)


def test_green_refresh_reports_new_lifos_papers_without_raising_an_error(tmp_path: Path) -> None:
    output = (
        "== fetch lifos\n"
        "NEW POSITION PAPER (not in the review file):"
        " Rättsligt ställningstagande. Återvändande - RS/014/2026 (version 1.0)\n"
        "REFRESH SUMMARY: no changes\n"
    )
    rc, _, reports = _run_refresh(tmp_path, output, refresh_rc=0)
    assert rc == 0
    assert not [msg for sev, msg in reports if sev == "ERROR"]
    infos = [msg for sev, msg in reports if sev == "INFO"]
    assert any(m == "refresh: no changes" for m in infos)
    assert any("RS/014/2026" in m and "import-lifos-feed" in m for m in infos)


def test_large_batch_of_migrationsverket_failures_never_triggers_sigpipe_and_runs_checks(
    tmp_path: Path,
) -> None:
    """Thousands of individual `  failed: ...` lines exceed pipe buffers; `refresh.sh` must
    not abort with SIGPIPE (141) under `set -euo pipefail`, must capture the `  failed:` lines,
    and must still run the retrieval and golden-drift checks afterward."""
    many_failures = "\n".join(
        f"  failed: https://www.migrationsverket.se/page-{i}.html: HTTP 503" for i in range(4000)
    )
    ingest_tail = "\n".join(f"ingest line {i}: 0 new, 100 unchanged" for i in range(45))
    output = (
        "== fetch migrationsverket\n"
        f"{many_failures}\n"
        "migrationsverket: 0 fetched, 0 gone, 4000 failed\n"
        "== ingest\n"
        f"{ingest_tail}\n"
        "REFRESH SUMMARY: no changes; failed: fetch migrationsverket\n"
    )
    rc, stdout, reports = _run_refresh(tmp_path, output, refresh_rc=1)
    assert rc == 0
    errors = [msg for sev, msg in reports if sev == "ERROR"]
    assert len(errors) == 1
    assert "failed: https://www.migrationsverket.se/page-0.html: HTTP 503" in errors[0]
    assert "  failed: https://www.migrationsverket.se/page-0.html: HTTP 503" in stdout
    # Retrieval eval and both golden-drift checks still ran and logged INFO.
    infos = [msg for sev, msg in reports if sev == "INFO"]
    assert any(m.startswith("refresh eval: gate passed") for m in infos)
    assert sum(m.startswith("refresh drift:") for m in infos) == 2


def test_empty_or_progress_only_failed_refresh_still_runs_eval_and_drift_checks(
    tmp_path: Path,
) -> None:
    for case, log_output in (
        ("empty", ""),
        (
            "progress_only",
            "  1/2 pages (with English versions)\r  2/2 pages (with English versions)\n",
        ),
    ):
        sub = tmp_path / case
        sub.mkdir()
        rc, _, reports = _run_refresh(sub, log_output, refresh_rc=1)
        assert rc == 0
        errors = [msg for sev, msg in reports if sev == "ERROR"]
        assert len(errors) == 1 and "refresh: a step failed (no summary)" in errors[0]
        infos = [msg for sev, msg in reports if sev == "INFO"]
        assert any(m.startswith("refresh eval: gate passed") for m in infos)
        assert sum(m.startswith("refresh drift:") for m in infos) == 2


def test_noisy_failures_in_one_step_never_hide_a_later_steps_failure_cause(
    tmp_path: Path,
) -> None:
    """50 Migrationsverket 503s followed by an SFSR timeout and 45 ingest lines: both Cloud
    Logging (`reasons`) and `journald` must preserve a cause for each failed step."""
    mv_failures = "\n".join(
        f"  failed: https://www.migrationsverket.se/page-{i}.html: HTTP 503" for i in range(50)
    )
    ingest_tail = "\n".join(f"ingest line {i}: 0 new, 100 unchanged" for i in range(45))
    output = (
        "== fetch migrationsverket\n"
        f"{mv_failures}\n"
        "migrationsverket: 0 fetched, 0 gone, 50 failed\n"
        "== fetch sfsr\n"
        "sfsr 2005:716: failed: <urlopen error timed out>\n"
        "== ingest\n"
        f"{ingest_tail}\n"
        "REFRESH SUMMARY: no changes; failed: fetch migrationsverket, fetch sfsr\n"
    )
    rc, stdout, reports = _run_refresh(tmp_path, output, refresh_rc=1)
    assert rc == 0
    (error,) = [msg for sev, msg in reports if sev == "ERROR"]
    assert "failed: https://www.migrationsverket.se/page-0.html: HTTP 503" in error
    assert "sfsr 2005:716: failed: <urlopen error timed out>" in error
    assert "  failed: https://www.migrationsverket.se/page-0.html: HTTP 503" in stdout
    assert "sfsr 2005:716: failed: <urlopen error timed out>" in stdout


def test_recovered_retry_is_ignored_and_index_failure_and_startup_context_are_kept(
    tmp_path: Path,
) -> None:
    """An attempt-1 SFSR timeout that recovered on retry must not be reported when `index` is
    the step that failed, and 50 `\r  embedded N/M` progress batches must not push `index`
    startup lines out of the 40-line journal tail."""
    embed_batches = "".join(f"\r  embedded {i * 32:,}/1,600" for i in range(1, 51))
    output = (
        "== fetch sfsr\n"
        "sfsr 2005:716: failed: <urlopen error timed out>\n"
        "sfsr: trying 2005:716 again in 300s\n"
        "sfsr 2005:716: 159,295 bytes -> /app/data/raw/sfsr/sfs-2005-716/ok.html\n"
        "== ingest\n"
        "2005:716 Utlänningslag (2005:716): 723 units, 0 new, 0 updated, 780 unchanged\n"
        "== index\n"
        "chunks (structure): 1,600 new\n"
        "loaded BAAI/bge-m3 on cpu in 13.8s\n"
        f"{embed_batches}\n"
        "embedded 1,600 chunks in 40.0s, 40.0 chunks/s; peak memory 895 MB\n"
        "rebuilding chunks under changed headings failed: RuntimeError at indexing.py:120\n"
        "REFRESH SUMMARY: no changes; failed: index\n"
    )
    rc, stdout, reports = _run_refresh(tmp_path, output, refresh_rc=1)
    assert rc == 0
    (error,) = [msg for sev, msg in reports if sev == "ERROR"]
    assert "rebuilding chunks under changed headings failed:" in error
    assert "sfsr 2005:716: failed:" not in error
    # Embedding progress counters did not flood the 40-line tail or push out startup lines.
    assert "loaded BAAI/bge-m3 on cpu in 13.8s" in stdout
    assert "chunks (structure): 1,600 new" in stdout
    assert "  embedded " not in stdout


def test_recovered_sfsr_statutes_do_not_crowd_out_a_persistent_404_in_the_same_step(
    tmp_path: Path,
) -> None:
    """Three statutes time out on attempt 1 and recover on attempt 2, while a fourth returns
    HTTP 404: the alert and journal excerpt must report the 404 rather than the three
    recovered timeouts."""
    ingest_tail = "\n".join(f"ingest line {i}: 0 new, 100 unchanged" for i in range(45))
    output = (
        "== fetch sfsr\n"
        "sfsr 2005:716: failed: <urlopen error timed out>\n"
        "sfsr 2006:97: failed: <urlopen error timed out>\n"
        "sfsr 2001:82: failed: <urlopen error timed out>\n"
        "sfsr 2001:218: failed: https://rkrattsbaser.gov.se/sfsr?bet=2001:218:"
        " HTTP 404, not a register page\n"
        "sfsr: trying 2005:716, 2006:97, 2001:82 again in 300s\n"
        "sfsr 2005:716: 159,295 bytes -> /app/data/raw/sfsr/sfs-2005-716/ok.html\n"
        "sfsr 2006:97: 131,391 bytes -> /app/data/raw/sfsr/sfs-2006-97/ok.html\n"
        "sfsr 2001:82: 30,623 bytes -> /app/data/raw/sfsr/sfs-2001-82/ok.html\n"
        "== ingest\n"
        f"{ingest_tail}\n"
        "REFRESH SUMMARY: no changes; failed: fetch sfsr\n"
    )
    rc, stdout, reports = _run_refresh(tmp_path, output, refresh_rc=1)
    assert rc == 0
    (error,) = [msg for sev, msg in reports if sev == "ERROR"]
    assert "sfsr 2001:218: failed:" in error and "HTTP 404" in error
    assert "sfsr 2005:716: failed:" not in error
    assert "sfsr 2006:97: failed:" not in error
    assert "sfsr 2001:82: failed:" not in error
    assert "sfsr 2001:218: failed:" in stdout
