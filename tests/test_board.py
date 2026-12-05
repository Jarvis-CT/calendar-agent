"""`outlook-calendar board`: JSON for the owner's Board (Checker Mode in ram-agent).

A write is the owner's click on the Board: the same draft Jarvis makes through the MCP tools,
confirmed with the same word in one step. Fake clients only; nothing reaches Google."""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from outlook_calendar_agent import agent_api, board
from outlook_calendar_agent.cli import app

from .conftest import GOOGLE_EVENT_ID, FakeGoogleClient, google_event, make_runtime

NOW = datetime(2026, 10, 3, 9, 0, tzinfo=ZoneInfo("Asia/Singapore"))


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_api, "_now", lambda rt: NOW)


def test_events_are_grouped_by_day_from_today(grt, google: FakeGoogleClient) -> None:
    google.events = [
        google_event(),
        google_event("ALLDAY1", "Holiday", is_organizer=True),
        google_event("REC1", "Stand-up", recurringEventId="series1"),
        google_event("THEIRS", "Their meeting", is_organizer=False),
    ]
    google.events[1]["start"] = {"date": "2026-10-05"}
    google.events[1]["end"] = {"date": "2026-10-07"}
    data = board.events(grt, days=8)
    assert data["ok"] is True and data["can_write"] is True
    assert data["today"] == "2026-10-03"
    assert [d["date"] for d in data["days"]][:2] == ["2026-10-03", "2026-10-04"]
    assert len(data["days"]) == 8
    by_day = {d["date"]: d["events"] for d in data["days"]}
    assert [e["subject"] for e in by_day["2026-10-05"]] == ["Holiday"]
    assert [e["subject"] for e in by_day["2026-10-06"]] == ["Holiday"]
    seventh = {e["subject"]: e for e in by_day["2026-10-07"]}
    review = seventh["Project review"]
    assert review == {
        "id": GOOGLE_EVENT_ID,
        "subject": "Project review",
        "start": "14:00",
        "end": "15:00",
        "all_day": False,
        "location": "Room 4",
        "can_delete": True,
    }
    assert seventh["Stand-up"]["can_delete"] is False
    assert seventh["Their meeting"]["can_delete"] is False
    assert by_day["2026-10-05"][0]["all_day"] is True
    assert google.write_calls == []


def test_read_only_configuration_says_so(tmp_path, google: FakeGoogleClient) -> None:
    rt = make_runtime(tmp_path, google, write=False)
    data = board.events(rt, days=1)
    assert data["can_write"] is False
    assert "read-only" in data["write_note"]
    result = board.create(rt, "Lunch", day="2026-10-04", time="12:00", duration=60)
    assert result["ok"] is False and "read-only" in result["text"]
    assert google.write_calls == []


def test_create_drafts_and_confirms_in_one_step(grt, google: FakeGoogleClient) -> None:
    result = board.create(grt, "Lunch with Alice", day="2026-10-04", time="12:30", duration=45)
    assert result["ok"] is True, result
    assert result["text"].startswith("Created: Lunch with Alice")
    assert "Conflicts" in result["draft"]
    [post] = google.write_calls
    assert post.json["start"]["dateTime"].startswith("2026-10-04T12:30")
    assert post.json["end"]["dateTime"].startswith("2026-10-04T13:15")
    assert grt.drafts.list() == []


def test_create_all_day(grt, google: FakeGoogleClient) -> None:
    result = board.create(grt, "Offsite", day="2026-10-05", all_day=True)
    assert result["ok"] is True, result
    assert google.write_calls[0].json["start"] == {"date": "2026-10-05"}


@pytest.mark.parametrize(
    ("day", "time", "duration"),
    [
        ("tomorrow", "12:00", 30),
        ("2026-10-04", "noon", 30),
        ("2026-10-04", "12:00", 0),
        ("2026-10-04", "12:00", 2000),
        ("2026-10-04", "", 30),
    ],
)
def test_bad_input_writes_nothing(grt, google: FakeGoogleClient, day, time, duration) -> None:
    result = board.create(grt, "Lunch", day=day, time=time, duration=duration)
    assert result["ok"] is False
    assert google.write_calls == []
    assert grt.drafts.list() == []


def test_empty_title_writes_nothing(grt, google: FakeGoogleClient) -> None:
    result = board.create(grt, "  ", day="2026-10-04", time="12:00", duration=30)
    assert result["ok"] is False
    assert google.write_calls == []


def test_delete_in_one_step(grt, google: FakeGoogleClient) -> None:
    result = board.delete(grt, GOOGLE_EVENT_ID)
    assert result["ok"] is True, result
    assert result["text"].startswith("Deleted: Project review")
    assert [c.method for c in google.write_calls] == ["DELETE"]


def test_delete_refuses_a_recurring_event(grt, google: FakeGoogleClient) -> None:
    google.events_by_id["REC1"] = google_event("REC1", "Stand-up", recurringEventId="s1")
    result = board.delete(grt, "REC1")
    assert result["ok"] is False and "recurring" in result["text"]
    assert google.write_calls == []


def test_delete_refuses_a_draft_id(grt, google: FakeGoogleClient) -> None:
    assert board.delete(grt, "d-123abc")["ok"] is False
    assert google.write_calls == []


# -- the command line ---------------------------------------------------------------- #


def _run(*args: str) -> tuple[int, dict]:
    result = CliRunner().invoke(app, ["board", *args])
    return result.exit_code, json.loads(result.stdout)


def test_cli_events(grt, google: FakeGoogleClient) -> None:
    code, data = _run("events", "--days", "8")
    assert code == 0, data
    assert any(d["events"] for d in data["days"])
    assert google.write_calls == []


def test_cli_create_keeps_dash_text(grt, google: FakeGoogleClient) -> None:
    code, data = _run(
        "create", "--subject=--help", "--day=2026-10-04", "--time=09:00", "--duration=30"
    )
    assert code == 0, data
    # read as the title, not as --help (the agent's own title clean-up then tidies it)
    assert google.write_calls[0].json["summary"] == "Help"


def test_cli_refusal_is_json_with_exit_1(grt, google: FakeGoogleClient) -> None:
    code, data = _run("delete", "--event-id=d-123abc")
    assert code == 1 and data["ok"] is False
    assert google.write_calls == []
