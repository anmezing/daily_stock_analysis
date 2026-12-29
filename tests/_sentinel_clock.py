# -*- coding: utf-8 -*-
"""Test helper: give fixture snapshots a realistic last-bar time and session date.

The sentinel refuses new entries when a regular-session snapshot has no bar
time or no session date (freshness cannot be verified). Many legacy fixtures
were written before those checks and omit ``regular_last_time_et`` /
``session_date``; they model a normal live quote, so this helper stamps them
with "5 minutes before the evaluation time" and the evaluation day.
Snapshots that already carry the key (including ``None`` set explicitly) are
left untouched, so freshness tests still see exactly what they set.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

_NY = ZoneInfo("America/New_York")


class _ClockedFetcher:
    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.now_et: Optional[datetime] = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def get_us_extended_session(self, *args: Any, **kwargs: Any) -> Any:
        snap = self._inner.get_us_extended_session(*args, **kwargs)
        if isinstance(snap, dict) and snap.get("has_regular"):
            now = self.now_et or datetime.now(_NY)
            if "regular_last_time_et" not in snap:
                snap = dict(snap)
                snap["regular_last_time_et"] = (now - timedelta(minutes=5)).strftime("%H:%M")
            if "session_date" not in snap:
                snap = dict(snap)
                snap["session_date"] = now.date().isoformat()
        return snap


def attach_fresh_quote_clock(sentinel: Any) -> Any:
    """Wrap ``sentinel``'s fetcher and ``check_once`` so fixtures look like live quotes."""
    clocked = _ClockedFetcher(sentinel._fetcher)
    sentinel._fetcher = clocked
    original_check_once = sentinel.check_once

    def check_once(*args: Any, now_et: Optional[datetime] = None, **kwargs: Any) -> Any:
        if now_et is not None:
            clocked.now_et = now_et if now_et.tzinfo else now_et.replace(tzinfo=_NY)
            clocked.now_et = clocked.now_et.astimezone(_NY)
        else:
            clocked.now_et = None
        return original_check_once(*args, now_et=now_et, **kwargs)

    sentinel.check_once = check_once
    return sentinel
