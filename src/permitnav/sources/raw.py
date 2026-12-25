"""Saving and reading raw downloads, kept as evidence (docs/DESIGN.md: the download table)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path


@dataclass(frozen=True)
class RawFetch:
    """One downloaded document."""

    source: str
    url: str
    fetched_at: datetime
    content: bytes
    content_hash: str  # sha256 of content
    http_status: int
    storage_path: Path | None = None


def save_raw(
    folder: Path,
    source: str,
    url: str,
    content: bytes,
    status: int,
    suffix: str,
    now: datetime | None,
    same: Callable[[bytes, bytes], bool] | None = None,
) -> RawFetch:
    """Write content and a metadata file to folder/<UTC timestamp>.<suffix> (+ .json).

    A download identical to the newest one saved for the same URL is not written again: that
    one is returned, with this fetch's time. Daily re-crawls (phase 4) would otherwise store
    every unchanged page each day.

    `same(saved, new)`: for a source whose bytes differ on every visit, whether the two say the
    same. Such a download is not written either. Its visit is noted in the saved one's metadata
    (`seen_at`), so that whoever reads the folder later dates what it holds by the last visit,
    as if each had been saved."""
    fetched_at = (now or datetime.now(UTC)).astimezone(UTC)
    content_hash = hashlib.sha256(content).hexdigest()
    latest = latest_raw(folder) if folder.is_dir() else None
    unchanged = (
        latest is not None
        and (latest.url, latest.http_status) == (url, status)
        and (latest.content_hash == content_hash or (same and same(latest.content, content)))
    )
    if latest and unchanged:
        if same:
            _note_visit(latest, fetched_at)
        # The same bytes, seen again now: no new file, but this fetch's time, so that ingest
        # dates what it sees by today (a page that comes back is observed from today).
        return dataclasses.replace(latest, fetched_at=fetched_at)
    folder.mkdir(parents=True, exist_ok=True)
    stem = fetched_at.strftime("%Y%m%dT%H%M%S.%fZ")  # UTC, unique per download
    path = folder / f"{stem}.{suffix}"
    path.write_bytes(content)
    meta = {
        "source": source,
        "url": url,
        "fetched_at": fetched_at.isoformat(),
        "content_hash": content_hash,
        "http_status": status,
    }
    (folder / f"{stem}.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return RawFetch(source, url, fetched_at, content, content_hash, status, path)


def _note_visit(saved: RawFetch, at: datetime) -> None:
    assert saved.storage_path is not None
    path = saved.storage_path.with_suffix(".json")
    meta = json.loads(path.read_text(encoding="utf-8")) | {"seen_at": at.isoformat()}
    # Written whole or not at all: a half-written file would lose the download it describes.
    partial = path.with_name("_seen.partial")
    partial.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    partial.replace(path)


def _seen(meta: dict[str, str]) -> datetime:
    """When what a download says was last seen: at the download, or on a later visit."""
    return datetime.fromisoformat(meta.get("seen_at") or meta["fetched_at"])


def latest_raw(folder: Path) -> RawFetch | None:
    """The most recent download saved in a folder, by recorded time (not file name)."""
    metas = [(json.loads(m.read_text(encoding="utf-8")), m) for m in folder.glob("*.json")]
    if not metas:
        return None
    meta, meta_path = max(metas, key=lambda item: _seen(item[0]))
    content_path = next(
        p for p in meta_path.parent.glob(meta_path.stem + ".*") if p.suffix != ".json"
    )
    return RawFetch(
        source=meta["source"],
        url=meta["url"],
        fetched_at=_seen(meta),
        content=content_path.read_bytes(),
        content_hash=meta["content_hash"],
        http_status=meta["http_status"],
        storage_path=content_path,
    )
