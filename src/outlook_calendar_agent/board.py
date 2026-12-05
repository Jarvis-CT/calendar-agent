"""JSON front end for the owner's Board (Checker Mode in ram-agent, owner's choice of 5 Dec 2026).

The Board shows the primary calendar for today and the next days and lets the owner add or
delete an event with one click. The click is the owner's approval: a write here makes exactly
the draft Jarvis makes through the MCP tools (``agent_api``) and confirms it with the same word
in one step. Every rule (read-only scopes, conflicts, recurring events, past times, the audit
log) stays in ``agent_api`` and ``write_flow``; this module only chains them and returns JSON.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from . import agent_api
from .calendars import resolve_calendar
from .errors import AgentError
from .models import CalendarEvent
from .runtime import Runtime
from .timeutil import start_of_day

MAX_DAYS = 31
MIN_MINUTES = 5
MAX_MINUTES = 12 * 60
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME_RE = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
_DRAFT_SAVED_RE = re.compile(r"Draft saved as (d-[0-9a-f]{6})\.")


def _deletable(event: CalendarEvent, can_write: bool) -> bool:
    return (
        can_write
        and event.is_organizer is not False
        and event.event_type in (None, "singleInstance")
    )


def _event(event: CalendarEvent, rt: Runtime, can_write: bool) -> dict[str, Any]:
    return {
        "id": event.id,
        "subject": event.subject,
        "start": "" if event.is_all_day else f"{event.start.astimezone(rt.tz):%H:%M}",
        "end": "" if event.is_all_day else f"{event.end.astimezone(rt.tz):%H:%M}",
        "all_day": event.is_all_day,
        "location": event.location or "",
        "can_delete": _deletable(event, can_write),
    }


def events(rt: Runtime, days: int = 8) -> dict[str, Any]:
    """Read-only: the primary calendar from today for ``days`` days, one entry per day."""
    days = max(1, min(days, MAX_DAYS))
    can_write = rt.settings.can_write
    try:
        start = start_of_day(agent_api._now(rt), rt.tz)
        end = start + timedelta(days=days)
        target = resolve_calendar(rt.calendar, "")
        found = [
            e
            for e in rt.calendar.list_events(start, end, calendar_id=target.id)
            if not e.is_cancelled
        ]
    except AgentError as exc:
        return {"ok": False, "text": exc.message + (f" ({exc.hint})" if exc.hint else "")}
    out = []
    for n in range(days):
        day_start = start + timedelta(days=n)
        day_end = day_start + timedelta(days=1)
        on_day = [e for e in found if e.start < day_end and e.end > day_start]
        on_day.sort(key=lambda e: (not e.is_all_day, e.start))
        out.append(
            {
                "date": day_start.date().isoformat(),
                "events": [_event(e, rt, can_write) for e in on_day],
            }
        )
    payload: dict[str, Any] = {
        "ok": True,
        "today": start.date().isoformat(),
        "timezone": rt.settings.timezone_name,
        "can_write": can_write,
        "days": out,
    }
    if not can_write:
        payload["write_note"] = (
            "The calendar agent is set up read-only, so events cannot be added or deleted "
            "from here."
        )
    return payload


def _apply(rt: Runtime, drafted: str, done: str) -> dict[str, Any]:
    if drafted.startswith(agent_api.QUESTION):
        return {"ok": False, "question": True, "text": drafted.removeprefix(agent_api.QUESTION)}
    if drafted.startswith(agent_api.ERROR):
        return {"ok": False, "text": drafted.removeprefix(agent_api.ERROR)}
    found = _DRAFT_SAVED_RE.search(drafted)
    if found is None:
        return {"ok": False, "text": "The calendar tool gave no draft, so nothing was changed."}
    preview = drafted[: found.start()].strip()
    result = agent_api.confirm_draft_text(rt, found.group(1), "yes")
    return {"ok": result.startswith(done), "text": result, "draft": preview}


def create(
    rt: Runtime,
    subject: str,
    *,
    day: str,
    time: str = "",
    duration: int = 60,
    all_day: bool = False,
) -> dict[str, Any]:
    """Add an event on ``day`` (YYYY-MM-DD) at ``time`` (HH:MM) for ``duration`` minutes, or a
    whole day. Strict input: the Board's form gives exact values, so nothing is guessed."""
    if not subject.strip():
        return {"ok": False, "text": "An event needs a title."}
    if not _DAY_RE.fullmatch(day.strip()):
        return {"ok": False, "text": "The date must be YYYY-MM-DD."}
    try:
        datetime.strptime(day.strip(), "%Y-%m-%d")
    except ValueError:
        return {"ok": False, "text": "That date does not exist."}
    if all_day:
        drafted = agent_api.draft_create_event_text(rt, subject, day.strip(), all_day=True)
        return _apply(rt, drafted, "Created:")
    if not _TIME_RE.fullmatch(time.strip()):
        return {"ok": False, "text": "The time must be HH:MM (24-hour)."}
    if not MIN_MINUTES <= duration <= MAX_MINUTES:
        return {
            "ok": False,
            "text": f"The length must be {MIN_MINUTES} to {MAX_MINUTES} minutes.",
        }
    drafted = agent_api.draft_create_event_text(
        rt, subject, f"{day.strip()}T{time.strip()}", duration_minutes=duration
    )
    return _apply(rt, drafted, "Created:")


def delete(rt: Runtime, event_id: str) -> dict[str, Any]:
    """Delete one event the owner organises (never a recurring one: the agent refuses)."""
    if not event_id.strip():
        return {"ok": False, "text": "Which event? No id was given."}
    drafted = agent_api.draft_delete_event_text(rt, event_id=event_id.strip())
    return _apply(rt, drafted, "Deleted:")
