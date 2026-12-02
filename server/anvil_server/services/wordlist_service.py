"""Shared wordlist helpers.

Keeps a wordlist's cached `line_count` / `file_size_bytes` honest without any
background scheduler: we treat wordlists as (mostly) immutable, and lazily
recount a file only when its on-disk byte size no longer matches what we
stored. The cheap `stat` runs on every form/page render; the expensive
line recount only runs for a file that actually changed.
"""
from __future__ import annotations

import asyncio
import os
from typing import Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from ..models.wordlist import Wordlist


def _count_lines(path: str) -> int:
    """Count newlines by reading raw bytes — no encoding issues, fast."""
    count = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(131_072), b""):
            count += chunk.count(b"\n")
    return count


def _stat_and_maybe_count(path: str, known_size: int) -> tuple[int, int] | None:
    """Return (size, line_count) if the file changed size, else None.

    Runs in a worker thread (blocking I/O). `line_count` is only recomputed
    when the byte size differs from what we last stored.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    if size == known_size:
        return None
    return size, _count_lines(path)


async def refresh_wordlist_sizes(
    db: AsyncSession, wordlists: Iterable[Wordlist]
) -> None:
    """Lazily refresh `file_size_bytes` / `line_count` for changed files.

    Mutates the ORM objects in place; the surrounding request's commit
    persists any change. Missing/unreadable files are left untouched.
    """
    for wl in wordlists:
        if not wl.file_path:
            continue
        result = await asyncio.to_thread(
            _stat_and_maybe_count, wl.file_path, wl.file_size_bytes or 0
        )
        if result is None:
            continue
        wl.file_size_bytes, wl.line_count = result
