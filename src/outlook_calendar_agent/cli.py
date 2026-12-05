"""Typer CLI: sign-in and read-only commands. Write commands live in ``write_commands``."""

from __future__ import annotations

import functools
import sys
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Annotated, Any

import typer

from . import __version__, runtime
from .calendars import resolve_calendar
from .errors import AgentError
from .formatting import (
    format_calendars,
    format_draft_line,
    format_event_list,
    format_signed_in,
    format_tasks,
)
from .timeutil import DATETIME_HELP, parse_user_datetime, start_of_day

# pretty_exceptions_show_locals=False matters: a rich traceback could otherwise dump
# local variables, which may include an access token.
app = typer.Typer(
    help="Safe CLI for managing your Google Calendar (or Outlook via Microsoft Graph).",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,
    pretty_exceptions_enable=False,
)


def echo(message: str = "") -> None:
    typer.echo(message)


def echo_err(message: str) -> None:
    typer.echo(message, err=True)


def handle_errors(func: Callable[..., Any]) -> Callable[..., Any]:
    """Convert AgentError into a clean message plus the error's exit code."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except AgentError as exc:
            echo_err(exc.render())
            raise typer.Exit(code=exc.exit_code) from None
        except KeyboardInterrupt:
            echo_err("\nInterrupted.")
            raise typer.Exit(code=130) from None

    return wrapper


@app.callback()
def _root(
    version: Annotated[bool, typer.Option("--version", help="Show the version and exit.")] = False,
) -> None:
    if version:
        echo(f"outlook-calendar-agent {__version__}")
        raise typer.Exit()


@app.command()
@handle_errors
def login(
    manual: Annotated[
        bool,
        typer.Option(
            "--manual",
            help="Google only: do not open a local browser; paste the redirected URL instead "
            "(use over SSH / headless).",
        ),
    ] = False,
    no_wait: Annotated[
        bool,
        typer.Option(
            "--no-wait",
            help="With --manual: print the sign-in URL and exit; finish later with "
            "'login-complete <redirected URL>'.",
        ),
    ] = False,
) -> None:
    """Sign in to the configured provider and cache tokens locally (mode 600)."""
    rt = runtime.get_runtime()
    settings = rt.settings
    echo(f"Provider: {settings.provider}    Scopes: {' '.join(settings.scopes)}")
    if not settings.can_write:
        echo("Mode: read-only (write scope not requested)")
    if settings.provider == "google":
        if no_wait and not manual:
            raise AgentError("--no-wait requires --manual.")
        claims = rt.auth.login(echo, manual=manual, wait=not no_wait)
        if no_wait:
            return
        who = claims.get("email") or "(unknown account)"
    else:
        if manual or no_wait:
            raise AgentError("--manual/--no-wait apply to the Google provider only.")
        claims = rt.auth.login(echo)
        who = claims.get("name") or claims.get("preferred_username") or "(unknown)"
    echo(f"Signed in as {who}. Token file: {settings.token_cache_path}")


@app.command(name="login-complete")
@handle_errors
def login_complete(
    redirected_url: Annotated[
        str, typer.Argument(help="The full http://127.0.0.1:... URL from the browser address bar.")
    ],
) -> None:
    """Finish a Google sign-in started with 'login --manual --no-wait'."""
    rt = runtime.get_runtime()
    if rt.settings.provider != "google":
        raise AgentError("login-complete applies to the Google provider only.")
    claims = rt.auth.complete_login(redirected_url)  # type: ignore[attr-defined]
    who = claims.get("email") or "(unknown account)"
    echo(f"Signed in as {who}. Token file: {rt.settings.token_cache_path}")


@app.command()
@handle_errors
def logout() -> None:
    """Revoke/remove cached credentials and delete the local token file."""
    rt = runtime.get_runtime()
    removed = rt.auth.logout()
    echo(f"Removed {removed} cached account(s). Token file deleted.")


@app.command()
@handle_errors
def whoami() -> None:
    """Authenticated smoke test: show the signed-in account."""
    rt = runtime.get_runtime()
    echo(format_signed_in(rt.calendar.get_me()))


@app.command()
@handle_errors
def events(
    days: Annotated[
        int, typer.Option("--days", min=1, max=90, help="Show today plus the next N-1 days.")
    ] = 7,
    from_: Annotated[
        str | None, typer.Option("--from", help=f"Range start. {DATETIME_HELP}")
    ] = None,
    to: Annotated[
        str | None, typer.Option("--to", help="Range end (exclusive). Defaults to --from + --days.")
    ] = None,
    calendar: Annotated[
        str | None,
        typer.Option("--calendar", help="Calendar name or ID (default: primary). See 'calendars'."),
    ] = None,
) -> None:
    """List events in a bounded time window of one calendar (default: primary)."""
    rt = runtime.get_runtime()
    tz = rt.tz
    try:
        if from_:
            start = parse_user_datetime(from_, tz=tz)
            end = parse_user_datetime(to, tz=tz) if to else start + timedelta(days=days)
        else:
            if to:
                raise AgentError("--to requires --from.")
            start = start_of_day(datetime.now(tz), tz)
            end = start + timedelta(days=days)
    except ValueError as exc:
        raise AgentError(str(exc)) from exc
    if end <= start:
        raise AgentError("--to must be after --from.")
    if end - start > timedelta(days=90):
        raise AgentError("The window may not exceed 90 days; narrow the range.")
    target = resolve_calendar(rt.calendar, calendar)  # network: after local validation
    events_found = rt.calendar.list_events(start, end, calendar_id=target.id)
    echo(
        format_event_list(
            events_found, start, end, tz, calendar_id=target.id, calendar_name=target.name
        )
    )


@app.command()
@handle_errors
def tasks(
    days: Annotated[int, typer.Option("--days", min=1, max=365, help="Today plus N-1 days.")] = 7,
    from_: Annotated[
        str | None, typer.Option("--from", help=f"Range start. {DATETIME_HELP}")
    ] = None,
    to: Annotated[str | None, typer.Option("--to", help="Range end (exclusive).")] = None,
    include_completed: Annotated[
        bool, typer.Option("--include-completed", help="Also show completed tasks.")
    ] = False,
) -> None:
    """List Google Tasks due in a window (read-only). Tasks are not calendar events."""
    rt = runtime.get_runtime()
    if rt.tasks is None:
        raise AgentError(
            "Google Tasks support is not enabled for this configuration.",
            hint="Use the Google provider and include tasks.readonly in GOOGLE_SCOPES, then "
            "run 'login' again.",
        )
    tz = rt.tz
    try:
        if from_:
            start = parse_user_datetime(from_, tz=tz)
            end = parse_user_datetime(to, tz=tz) if to else start + timedelta(days=days)
        else:
            if to:
                raise AgentError("--to requires --from.")
            start = start_of_day(datetime.now(tz), tz)
            end = start + timedelta(days=days)
    except ValueError as exc:
        raise AgentError(str(exc)) from exc
    if end <= start:
        raise AgentError("--to must be after --from.")
    found = rt.tasks.list_all_tasks(start, end, include_completed=include_completed)
    echo(format_tasks(found, start, end, tz))


@app.command()
@handle_errors
def calendars() -> None:
    """List the calendars this account can see, with the IDs usable in --calendar."""
    rt = runtime.get_runtime()
    echo(format_calendars(rt.calendar.list_calendars()))


@app.command()
@handle_errors
def drafts() -> None:
    """List saved drafts (proposals that have not been executed)."""
    rt = runtime.get_runtime()
    saved = rt.drafts.list()
    if not saved:
        echo("No saved drafts.")
        return
    for draft in saved:
        echo(format_draft_line(draft.id, draft.payload, rt.tz))


@app.command()
@handle_errors
def mcp() -> None:
    """Run the MCP (Model Context Protocol) server over stdio for a supervisor agent."""
    from .mcp_server import main as mcp_main

    mcp_main()


board_app = typer.Typer(
    help=(
        "JSON for the owner's Board. A write is the owner's click on the Board: the same draft "
        "as Jarvis's MCP tools, confirmed in one step."
    ),
    no_args_is_help=True,
)
app.add_typer(board_app, name="board")


def _board_out(run: Callable[[], dict[str, Any]]) -> None:
    """Print one JSON object; exit 1 unless it says ok. Never a traceback."""
    import json

    try:
        payload = run()
    except AgentError as exc:
        payload = {"ok": False, "text": exc.message + (f" ({exc.hint})" if exc.hint else "")}
    echo(json.dumps(payload, ensure_ascii=False))
    if not payload.get("ok"):
        raise typer.Exit(code=1)


@board_app.command("events")
def board_events(
    days: Annotated[int, typer.Option("--days", min=1, max=31, help="Today plus N-1 days.")] = 8,
) -> None:
    """Read-only: the primary calendar by day."""
    from . import board

    _board_out(lambda: board.events(runtime.get_runtime(), days))


@board_app.command("create")
def board_create(
    subject: Annotated[str, typer.Option("--subject")] = "",
    day: Annotated[str, typer.Option("--day", help="YYYY-MM-DD")] = "",
    time: Annotated[str, typer.Option("--time", help="HH:MM, 24-hour")] = "",
    duration: Annotated[int, typer.Option("--duration", help="Minutes.")] = 60,
    all_day: Annotated[bool, typer.Option("--all-day")] = False,
) -> None:
    """Add an event (the owner clicked Add on the Board)."""
    from . import board

    _board_out(
        lambda: board.create(
            runtime.get_runtime(), subject, day=day, time=time, duration=duration, all_day=all_day
        )
    )


@board_app.command("delete")
def board_delete(event_id: Annotated[str, typer.Option("--event-id")] = "") -> None:
    """Delete one event (the owner clicked Delete on the Board)."""
    from . import board

    _board_out(lambda: board.delete(runtime.get_runtime(), event_id))


def main() -> None:
    try:
        app()
    except AgentError as exc:  # safety net for errors outside a command body
        echo_err(exc.render())
        sys.exit(exc.exit_code)


from . import write_commands  # noqa: E402  (registers write commands on `app`)

write_commands.register(app)
