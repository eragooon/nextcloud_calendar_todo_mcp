#!/usr/bin/env python3
"""
MCP Server — Nextcloud Calendar, Tasks (CalDAV) and Obsidian vault (WebDAV).

Exposes tools over HTTPS (Streamable-HTTP transport):
  • list_calendars      → names of all calendars / task lists
  • list_events         → events in a date range (recurrences expanded)
  • list_todos          → open (or all) tasks
  • complete_todo(uid)  → marks a task as completed
  • create_event        → writes a VEVENT into the personal calendar
  • create_family_event → writes a VEVENT into the family calendar
  • create_todo         → writes a VTODO  into the tasks calendar
  • delete_event(uid)   → removes a Claude-created event
  • delete_todo(uid)    → removes a Claude-created todo
  • update_event(uid)   → patches a Claude-created event
  • update_todo(uid)    → patches a Claude-created todo
  • Obsidian notes      → see notes.py (enabled when OBSIDIAN_* is configured)

Recurring events are supported via RRULE (daily/weekly/monthly/yearly) with
optional interval, byday, until, and count parameters.

All Claude-created entries are tagged with X-CLAUDE-CREATED:TRUE.
delete/update refuse to touch entries without that tag (complete_todo works on
every task, since completing is what the user does with their own tasks).

Authentication: OAuth 2.0 Authorization Code + PKCE  (see auth.py).
Transport:      HTTP Streamable-HTTP, published via Caddy on a VPS (WireGuard).
"""

import os
import sys
import traceback
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import caldav
from dotenv import load_dotenv
from icalendar import Alarm, Calendar, Event, Todo, vText
from loguru import logger
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl

from auth import SimpleOAuthProvider
from notes import Vault, VaultError, register_note_tools

# All settings come from the .env next to this file (already-set env vars win).
_ENV_FILE = Path(__file__).parent / ".env"
load_dotenv(_ENV_FILE)

STATE_DIR = Path(os.environ.get("STATE_DIR", Path(__file__).parent))

# ── Logging ────────────────────────────────────────────────────────────────────
_LOG_FMT = "{time:YYYY-MM-DD HH:mm:ss} | {level:<8} | {message}"

logger.remove()
logger.add(sys.stderr, level="INFO", format=_LOG_FMT)

_log_file = STATE_DIR / "obscal.log"
try:
    logger.add(
        _log_file,
        level="DEBUG",
        format=_LOG_FMT,
        rotation="10 MB",
        retention="14 days",
        compression="gz",
    )
    logger.debug(f"File logging active: {_log_file}")
except (PermissionError, OSError):
    logger.warning(f"{_log_file} not writable – logging to stderr/journal only")

# ── Config ─────────────────────────────────────────────────────────────────────
_PLACEHOLDER = "HIER_EINTRAGEN"
_REQUIRED = [
    "NEXTCLOUD_URL", "NEXTCLOUD_USER", "NEXTCLOUD_APP_PASSWORD",
    "CALENDAR_NAME", "TASKS_CALENDAR_NAME", "OAUTH_CLIENT_ID", "OAUTH_CLIENT_SECRET",
    "RESOURCE_SERVER_URL",
]
_missing = [k for k in _REQUIRED if os.environ.get(k, "").strip() in ("", _PLACEHOLDER)]
_missing += [
    k for k in ("OBSIDIAN_NC_USER", "OBSIDIAN_NC_PASSWORD", "OBSIDIAN_VAULT_PATH")
    if os.environ.get(k, "").strip() == _PLACEHOLDER
]
if _missing:
    logger.error(f"Fehlende Einstellungen in {_ENV_FILE}: {', '.join(_missing)}")
    sys.exit(1)

NEXTCLOUD_URL: str = os.environ["NEXTCLOUD_URL"].rstrip("/")
NEXTCLOUD_USER: str = os.environ["NEXTCLOUD_USER"]
NEXTCLOUD_APP_PASSWORD: str = os.environ["NEXTCLOUD_APP_PASSWORD"]
CALENDAR_NAME: str = os.environ["CALENDAR_NAME"]
FAMILY_CALENDAR_NAME: str = os.environ.get("FAMILY_CALENDAR_NAME", "Familie")
TASKS_CALENDAR_NAME: str = os.environ["TASKS_CALENDAR_NAME"]
OAUTH_CLIENT_ID: str = os.environ["OAUTH_CLIENT_ID"]
OAUTH_CLIENT_SECRET: str = os.environ["OAUTH_CLIENT_SECRET"]
OAUTH_REDIRECT_URI: str = os.environ.get(
    "OAUTH_REDIRECT_URI", "https://claude.ai/api/mcp/auth_callback"
)
HOST: str = os.environ.get("HOST", "127.0.0.1")
PORT: int = int(os.environ.get("PORT", "8000"))
RESOURCE_SERVER_URL: str = os.environ.get(
    "RESOURCE_SERVER_URL", f"http://{HOST}:{PORT}"
).rstrip("/")
# How long claude.ai stays logged in without using the connector
REFRESH_TOKEN_DAYS: int = int(os.environ.get("REFRESH_TOKEN_DAYS", "30"))
TIMEZONE = ZoneInfo(os.environ.get("TIMEZONE", "Europe/Berlin"))
# Calendars Claude must never see (e.g. calendars shared by other people)
EXCLUDED_CALENDARS: set[str] = {
    n.strip() for n in os.environ.get("EXCLUDED_CALENDARS", "").split(",") if n.strip()
}

# Obsidian vault (optional): restricted Nextcloud user that only sees the vault
OBSIDIAN_NC_USER: str = os.environ.get("OBSIDIAN_NC_USER", "")
OBSIDIAN_NC_PASSWORD: str = os.environ.get("OBSIDIAN_NC_PASSWORD", "")
OBSIDIAN_VAULT_PATH: str = os.environ.get("OBSIDIAN_VAULT_PATH", "")

# ── FastMCP instance ───────────────────────────────────────────────────────────
_oauth_provider = SimpleOAuthProvider(
    OAUTH_CLIENT_ID, OAUTH_CLIENT_SECRET, OAUTH_REDIRECT_URI, RESOURCE_SERVER_URL,
    tokens_file=STATE_DIR / "tokens.json",
    refresh_ttl=REFRESH_TOKEN_DAYS * 86400,
)

_external_host = urlparse(RESOURCE_SERVER_URL).netloc
_transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", _external_host],
    allowed_origins=["http://127.0.0.1:*", "http://localhost:*", f"https://{_external_host}"],
)

# Sent to the client on connect; applies in every chat, not only in a project.
SERVER_INSTRUCTIONS = """\
obscal gives access to the user's Nextcloud calendars, Nextcloud Tasks and their
Obsidian vault (Markdown notes). The user writes German; answer in German.

Read before you write:
- Before creating an event, call list_events for that day to spot overlaps and
  duplicates; mention conflicts to the user.
- Before creating a todo, check list_todos for an existing one.
- Before writing a note on a topic, search_notes first and prefer append_note to an
  existing note over creating a near-duplicate. Read a note before edit_note.

Deleting and overwriting only after the user confirms:
- delete_note works in two steps; show the preview and pass the confirm_code only
  after the user explicitly said yes in a later message.
- Call delete_event / delete_todo only after the user confirmed which entry.
- create_note(overwrite=True) only when the user asked to replace the note.

Text: umlauts, dashes, quotes and brackets are fine. Keep titles short and put
details into the description or the note body.

UIDs: keep the UID returned by create_* in the conversation; update_* and delete_*
need it. list_events and list_todos show UIDs of existing entries.

Errors: pass the full "ERROR in ..." text to the user. [Verbindung] = Nextcloud
unreachable, [Auth] = credentials rejected. Retry at most once.
"""

mcp = FastMCP(
    "obscal",
    instructions=SERVER_INSTRUCTIONS,
    host=HOST,
    port=PORT,
    stateless_http=True,
    json_response=True,
    auth_server_provider=_oauth_provider,
    transport_security=_transport_security,
    auth=AuthSettings(
        issuer_url=AnyHttpUrl(RESOURCE_SERVER_URL),
        resource_server_url=AnyHttpUrl(RESOURCE_SERVER_URL),
        required_scopes=["mcp"],
        # Our own authorization server only issues tokens for this one resource.
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(enabled=False),
        revocation_options=RevocationOptions(enabled=True),
    ),
)

# ── CalDAV helpers ─────────────────────────────────────────────────────────────
def _caldav_client() -> caldav.DAVClient:
    return caldav.DAVClient(
        url=f"{NEXTCLOUD_URL}/remote.php/dav",
        username=NEXTCLOUD_USER,
        password=NEXTCLOUD_APP_PASSWORD,
    )


def _visible_calendars(client: caldav.DAVClient) -> list[caldav.Calendar]:
    """All calendars except those listed in EXCLUDED_CALENDARS."""
    return [
        cal for cal in client.principal().calendars()
        if (cal.get_display_name() or "") not in EXCLUDED_CALENDARS
    ]


def _get_calendar(client: caldav.DAVClient, name: str) -> caldav.Calendar:
    """Find a visible calendar by display name; raise ValueError if missing."""
    calendars = _visible_calendars(client)
    for cal in calendars:
        if cal.get_display_name() == name:
            return cal
    names = ", ".join(repr(c.get_display_name()) for c in calendars if c.get_display_name())
    raise ValueError(f"Calendar '{name}' not found. Available: [{names}]")


def _base_calendar() -> Calendar:
    cal = Calendar()
    cal.add("prodid", "-//obscal//obscal//EN")
    cal.add("version", "2.0")
    return cal


def _parse_dt(value: str) -> date | datetime:
    if "T" in value:
        return datetime.fromisoformat(value)
    return date.fromisoformat(value)


def _parse_range_bound(value: str) -> datetime:
    """Parse a search bound; naive values are taken in TIMEZONE."""
    parsed = _parse_dt(value)
    if not isinstance(parsed, datetime):
        parsed = datetime(parsed.year, parsed.month, parsed.day)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TIMEZONE)
    return parsed


def _fmt_when(value) -> str:
    """Human-readable date/datetime in TIMEZONE."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(TIMEZONE)
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _prop_dt(component, key: str):
    prop = component.get(key)
    return prop.dt if prop is not None and hasattr(prop, "dt") else None


_CLAUDE_PROP = "x-claude-created"
_CLAUDE_VALUE = "TRUE"


def _add_alarms(component: Event, title: str, dtstart: date | datetime) -> None:
    """Attach VALARM reminders: timed events get 1d+1h, all-day events get 1d."""
    triggers = [timedelta(days=-1)]
    if isinstance(dtstart, datetime):
        triggers.append(timedelta(hours=-1))
    for delta in triggers:
        alarm = Alarm()
        alarm.add("action", "DISPLAY")
        alarm.add("description", title)
        alarm.add("trigger", delta)
        component.add_component(alarm)


def _set_or_add(component, key: str, value) -> None:
    """Update a property: delete first so component.add() applies correct icalendar type encoding."""
    if key in component:
        del component[key]
    component.add(key, value)


# ── Recurrence helper ──────────────────────────────────────────────────────────
_FREQ_MAP: dict[str, str] = {
    "daily": "DAILY",
    "weekly": "WEEKLY",
    "monthly": "MONTHLY",
    "yearly": "YEARLY",
    "annual": "YEARLY",
}

_BYDAY_MAP: dict[str, str] = {
    "mo": "MO", "mon": "MO", "monday": "MO",
    "tu": "TU", "tue": "TU", "tuesday": "TU",
    "we": "WE", "wed": "WE", "wednesday": "WE",
    "th": "TH", "thu": "TH", "thursday": "TH",
    "fr": "FR", "fri": "FR", "friday": "FR",
    "sa": "SA", "sat": "SA", "saturday": "SA",
    "su": "SU", "sun": "SU", "sunday": "SU",
}


def _build_rrule(
    freq: str,
    interval: int = 1,
    byday: str | None = None,
    until: str | None = None,
    count: int | None = None,
) -> dict:
    """Build an icalendar RRULE dict from friendly parameters."""
    freq_upper = _FREQ_MAP.get(freq.strip().lower())
    if not freq_upper:
        raise ValueError(
            f"Unbekannte Wiederholungsfrequenz: {freq!r}. "
            f"Erlaubt: daily, weekly, monthly, yearly"
        )

    rule: dict = {"FREQ": freq_upper}

    if interval > 1:
        rule["INTERVAL"] = interval

    if byday:
        days = []
        for raw in byday.replace(" ", "").split(","):
            mapped = _BYDAY_MAP.get(raw.strip().lower())
            if not mapped:
                raise ValueError(
                    f"Unbekannter Wochentag: {raw!r}. "
                    f"Erlaubt: MO, TU, WE, TH, FR, SA, SU"
                )
            days.append(mapped)
        rule["BYDAY"] = days

    if until and count:
        raise ValueError(
            "'recurrence_until' und 'recurrence_count' koennen nicht gleichzeitig gesetzt werden."
        )

    if until:
        rule["UNTIL"] = _parse_dt(until)
    if count is not None:
        rule["COUNT"] = count

    return rule


def _calendars_by_kind(client: caldav.DAVClient, kind: str) -> list[caldav.Calendar]:
    """All calendars that support the given component kind (VEVENT / VTODO)."""
    result = []
    for cal in _visible_calendars(client):
        try:
            supported = cal.get_supported_components()
        except Exception:
            supported = ["VEVENT", "VTODO"]
        if kind in supported:
            result.append(cal)
    return result


def _assert_claude_created(component) -> None:
    """Raise ValueError if X-CLAUDE-CREATED is not TRUE."""
    val = component.get(_CLAUDE_PROP)
    if val is None or str(val).upper() != _CLAUDE_VALUE:
        raise ValueError(
            "Dieser Eintrag wurde nicht von Claude erstellt und kann nicht bearbeitet werden."
        )


# ── CalDAV lookup ──────────────────────────────────────────────────────────────
def _find_event_by_uid(uid: str) -> tuple[caldav.CalendarObjectResource, Calendar, object]:
    """Search for a VEVENT by UID across personal and family calendars."""
    client = _caldav_client()
    for cal_name in [CALENDAR_NAME, FAMILY_CALENDAR_NAME]:
        try:
            cal = _get_calendar(client, cal_name)
        except ValueError:
            continue
        for obj in cal.search(uid=uid, event=True):
            ical = Calendar.from_ical(obj.data)
            for component in ical.walk():
                if component.name == "VEVENT" and str(component.get("uid", "")) == uid:
                    return obj, ical, component
    raise ValueError(
        f"Kein Event mit UID '{uid}' in '{CALENDAR_NAME}' oder '{FAMILY_CALENDAR_NAME}' gefunden."
    )


def _find_todo_by_uid(
    uid: str, all_lists: bool = False
) -> tuple[caldav.CalendarObjectResource, Calendar, object]:
    """Search for a VTODO by UID in the tasks calendar (or in every task list)."""
    client = _caldav_client()
    if all_lists:
        cals = _calendars_by_kind(client, "VTODO")
    else:
        try:
            cals = [_get_calendar(client, TASKS_CALENDAR_NAME)]
        except ValueError:
            raise ValueError(f"Aufgaben-Kalender '{TASKS_CALENDAR_NAME}' nicht gefunden.")
    for cal in cals:
        for obj in cal.search(uid=uid, todo=True, include_completed=True):
            ical = Calendar.from_ical(obj.data)
            for component in ical.walk():
                if component.name == "VTODO" and str(component.get("uid", "")) == uid:
                    return obj, ical, component
    where = "einer Aufgabenliste" if all_lists else f"'{TASKS_CALENDAR_NAME}'"
    raise ValueError(f"Kein Todo mit UID '{uid}' in {where} gefunden.")


def _save_calendar(obj: caldav.CalendarObjectResource, ical: Calendar) -> None:
    """Save the full (patched) VCALENDAR, keeping VTIMEZONEs and recurrence overrides."""
    obj.data = ical.to_ical().decode()
    obj.save()


# ── Error helpers ──────────────────────────────────────────────────────────────
def _classify_error(err_text: str) -> str:
    t = err_text.lower()
    if any(k in t for k in ("encoding", "codec", "unicode", "charmap", "ascii")):
        return (
            "[Sonderzeichen] Der Titel enthält nicht-ASCII-Zeichen. "
            "Bitte nur einfache ASCII-Zeichen verwenden (kein –, —, Umlaute etc.)."
        )
    if any(k in t for k in ("timeout", "timed out", "connectionerror", "connection refused",
                             "httperror", "remotedisconnected", "socket")):
        return (
            "[Verbindung] Nextcloud ist nicht erreichbar. "
            "Bitte prüfen ob der Server läuft und die URL korrekt ist."
        )
    if any(k in t for k in ("memoryerror", "out of memory", "ram")):
        return (
            "[Speicher] Server hat zu wenig RAM. "
            "Bitte den MCP-Server neu starten."
        )
    if any(k in t for k in ("permission", "auth", "unauthorized", "403", "401",
                             "forbidden", "invalid credentials")):
        return (
            "[Auth] Authentifizierung fehlgeschlagen. "
            "Bitte das CalDAV App-Passwort prüfen oder erneuern."
        )
    return "[Unbekannt] Nicht klassifizierbarer Fehler – siehe Traceback unten."


def _error_response(context: str, e: Exception) -> str:
    tb = traceback.format_exc()
    if isinstance(e, (VaultError, ValueError)):
        # Expected, user-facing errors: no traceback noise
        logger.warning(f"{context}: {e}")
        return f"ERROR in {context}: {e}"
    logger.exception(f"{context} failed: {e}")
    hint = _classify_error(str(e) + tb)
    return (
        f"ERROR in {context}: {hint}\n\n"
        f"Fehlertyp: {type(e).__name__}: {e}\n\n"
        f"Traceback:\n{tb}"
    )


# ── Internal event factory ─────────────────────────────────────────────────────
def _create_event_in_calendar(
    cal_name: str,
    title: str,
    dtstart: str,
    dtend: str,
    description: str,
    recurrence: str | None = None,
    recurrence_interval: int = 1,
    recurrence_byday: str | None = None,
    recurrence_until: str | None = None,
    recurrence_count: int | None = None,
) -> str:
    """Shared implementation for create_event and create_family_event."""
    uid = str(uuid.uuid4())
    cal = _base_calendar()
    event = Event()
    event.add("uid", uid)
    event.add("dtstamp", datetime.now(timezone.utc))
    event.add("summary", title)
    dt_start = _parse_dt(dtstart)
    event.add("dtstart", dt_start)
    event.add("dtend", _parse_dt(dtend))
    if description:
        event.add("description", description)
    if recurrence:
        event.add("rrule", _build_rrule(
            recurrence, recurrence_interval, recurrence_byday,
            recurrence_until, recurrence_count,
        ))
    event.add(_CLAUDE_PROP, vText(_CLAUDE_VALUE))
    _add_alarms(event, title, dt_start)
    cal.add_component(event)

    client = _caldav_client()
    _get_calendar(client, cal_name).save_event(cal.to_ical().decode())
    logger.info(
        f"create_event OK cal={cal_name!r} uid={uid!r} "
        f"title={title!r} recurrence={recurrence!r}"
    )
    return f"Event '{title}' created successfully (UID: {uid})"


# ── Tools: read ────────────────────────────────────────────────────────────────
_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)


@mcp.tool(annotations=_READ_ONLY)
def list_calendars() -> str:
    """List all calendars and task lists of the Nextcloud account."""
    try:
        client = _caldav_client()
        lines = []
        for cal in _visible_calendars(client):
            try:
                kinds = ",".join(cal.get_supported_components())
            except Exception:
                kinds = "?"
            name = cal.get_display_name() or str(cal.url)
            marks = []
            if name == CALENDAR_NAME:
                marks.append("create_event")
            if name == FAMILY_CALENDAR_NAME:
                marks.append("create_family_event")
            if name == TASKS_CALENDAR_NAME:
                marks.append("create_todo")
            suffix = f"  <- {', '.join(marks)}" if marks else ""
            lines.append(f"- {name} [{kinds}]{suffix}")
        return "\n".join(lines) or "Keine Kalender gefunden."
    except Exception as e:
        return _error_response("list_calendars", e)


@mcp.tool(annotations=_READ_ONLY)
def list_events(start: str, end: str, calendar: str | None = None) -> str:
    """List calendar events in a time range. Recurring events are expanded.

    Args:
        start:    Range start, ISO 8601: "2026-12-09" or "2026-12-09T08:00".
                  Times without offset are interpreted in the server's time zone.
        end:      Range end (exclusive), same format. Max. 400 days after start.
        calendar: Display name of one calendar; omit to search all calendars.

    Returns:
        One line per occurrence: start - end | title | calendar | location | UID.
    """
    try:
        dt_start = _parse_range_bound(start)
        dt_end = _parse_range_bound(end)
        if dt_end <= dt_start:
            raise ValueError("'end' muss nach 'start' liegen.")
        if dt_end - dt_start > timedelta(days=400):
            raise ValueError("Zeitraum zu groß (max. 400 Tage).")
        client = _caldav_client()
        cals = [_get_calendar(client, calendar)] if calendar else _calendars_by_kind(client, "VEVENT")

        rows = []
        for cal in cals:
            cal_name = cal.get_display_name()
            for obj in cal.search(start=dt_start, end=dt_end, event=True, expand=True):
                for comp in Calendar.from_ical(obj.data).walk("VEVENT"):
                    ev_start = _prop_dt(comp, "dtstart")
                    ev_end = _prop_dt(comp, "dtend")
                    sort_key = _parse_range_bound(ev_start.isoformat()) if ev_start else dt_start
                    parts = [
                        f"{_fmt_when(ev_start)} - {_fmt_when(ev_end)}",
                        str(comp.get("summary", "(ohne Titel)")),
                        cal_name,
                    ]
                    if comp.get("location"):
                        parts.append(f"Ort: {comp.get('location')}")
                    if comp.get("rrule") or comp.get("recurrence-id"):
                        parts.append("wiederkehrend")
                    if str(comp.get(_CLAUDE_PROP, "")).upper() == _CLAUDE_VALUE:
                        parts.append("von Claude")
                    parts.append(f"UID: {comp.get('uid', '')}")
                    rows.append((sort_key, " | ".join(parts)))
        rows.sort(key=lambda r: r[0])
        if not rows:
            return f"Keine Termine zwischen {start} und {end}."
        return f"{len(rows)} Termine:\n" + "\n".join(r[1] for r in rows)
    except Exception as e:
        return _error_response("list_events", e)


@mcp.tool(annotations=_READ_ONLY)
def list_todos(include_completed: bool = False, calendar: str | None = None) -> str:
    """List tasks from Nextcloud Tasks.

    Args:
        include_completed: Also list completed tasks (default: only open ones).
        calendar:          Task list display name; omit for the default task list.
                           Use "*" for all task lists.

    Returns:
        One line per task: status | due | priority | title | list | UID.
    """
    try:
        client = _caldav_client()
        if calendar == "*":
            cals = _calendars_by_kind(client, "VTODO")
        else:
            cals = [_get_calendar(client, calendar or TASKS_CALENDAR_NAME)]
        rows = []
        for cal in cals:
            cal_name = cal.get_display_name()
            for obj in cal.search(todo=True, include_completed=include_completed):
                for comp in Calendar.from_ical(obj.data).walk("VTODO"):
                    status = str(comp.get("status", "NEEDS-ACTION"))
                    done = status == "COMPLETED"
                    due = _prop_dt(comp, "due")
                    parts = [
                        "[x]" if done else "[ ]",
                        f"fällig {_fmt_when(due)}" if due else "ohne Datum",
                    ]
                    prio = int(comp.get("priority", 0) or 0)
                    if prio:
                        parts.append(f"Prio {prio}")
                    parts.append(str(comp.get("summary", "(ohne Titel)")))
                    parts.append(cal_name)
                    parts.append(f"UID: {comp.get('uid', '')}")
                    due_key = _fmt_when(due) or "9999"
                    rows.append(((done, due_key), " | ".join(parts)))
        rows.sort(key=lambda r: r[0])
        if not rows:
            return "Keine Aufgaben gefunden."
        return f"{len(rows)} Aufgaben:\n" + "\n".join(r[1] for r in rows)
    except Exception as e:
        return _error_response("list_todos", e)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                      idempotent_hint=True, open_world_hint=False))
def complete_todo(uid: str) -> str:
    """Mark a task as completed (works for every task, not only Claude-created ones).

    Args:
        uid: UID of the task (from list_todos or create_todo).
    """
    try:
        obj, ical, component = _find_todo_by_uid(uid, all_lists=True)
        _set_or_add(component, "status", "COMPLETED")
        _set_or_add(component, "percent-complete", 100)
        _set_or_add(component, "completed", datetime.now(timezone.utc))
        _set_or_add(component, "last-modified", datetime.now(timezone.utc))
        _save_calendar(obj, ical)
        logger.info(f"complete_todo OK uid={uid!r}")
        return f"Todo '{component.get('summary', uid)}' als erledigt markiert."
    except Exception as e:
        return _error_response("complete_todo", e)


# ── Tools: write ───────────────────────────────────────────────────────────────
@mcp.tool()
def create_event(
    title: str,
    dtstart: str,
    dtend: str,
    description: str = "",
    recurrence: str | None = None,
    recurrence_interval: int = 1,
    recurrence_byday: str | None = None,
    recurrence_until: str | None = None,
    recurrence_count: int | None = None,
) -> str:
    """Create a calendar event in the personal Nextcloud Calendar.

    Call list_events for the same day first and tell the user about overlaps
    or an existing identical event.

    Args:
        title:               Event title (SUMMARY field).
        dtstart:             Start datetime in ISO 8601.
                             Timed:   "2026-03-26T14:00:00" or "2026-03-26T14:00:00+01:00"
                             All-day: "2026-03-26"
        dtend:               End datetime in ISO 8601 (same format as dtstart).
                             For all-day events use the exclusive next day:
                             dtstart="2026-03-26" -> dtend="2026-03-27"
        description:         Optional free-text description.
        recurrence:          Recurrence frequency: "daily", "weekly", "monthly", "yearly".
                             Omit for a one-time event.
        recurrence_interval: Repeat every N periods, e.g. 2 = every 2 weeks (default: 1).
        recurrence_byday:    Weekdays for weekly recurrence, comma-separated.
                             E.g. "MO,WE,FR" or "MO,TU,WE,TH,FR" for workdays.
                             Allowed values: MO, TU, WE, TH, FR, SA, SU.
        recurrence_until:    End date for recurrence in ISO 8601, e.g. "2026-12-31".
                             Cannot be combined with recurrence_count.
        recurrence_count:    Maximum number of occurrences.
                             Cannot be combined with recurrence_until.

    Returns:
        Confirmation message with the generated event UID.
    """
    try:
        return _create_event_in_calendar(
            CALENDAR_NAME, title, dtstart, dtend, description,
            recurrence, recurrence_interval, recurrence_byday,
            recurrence_until, recurrence_count,
        )
    except Exception as e:
        return _error_response("create_event", e)


@mcp.tool()
def create_family_event(
    title: str,
    dtstart: str,
    dtend: str,
    description: str = "",
    recurrence: str | None = None,
    recurrence_interval: int = 1,
    recurrence_byday: str | None = None,
    recurrence_until: str | None = None,
    recurrence_count: int | None = None,
) -> str:
    """Create a calendar event in the family Nextcloud Calendar.

    Call list_events for the same day first and tell the user about overlaps
    or an existing identical event.

    Args:
        title:               Event title (SUMMARY field).
        dtstart:             Start datetime in ISO 8601.
        dtend:               End datetime in ISO 8601.
        description:         Optional free-text description.
        recurrence:          Recurrence frequency: "daily", "weekly", "monthly", "yearly".
                             Omit for a one-time event.
        recurrence_interval: Repeat every N periods, e.g. 2 = every 2 weeks (default: 1).
        recurrence_byday:    Weekdays for weekly recurrence, comma-separated.
                             E.g. "MO,WE,FR". Allowed: MO, TU, WE, TH, FR, SA, SU.
        recurrence_until:    End date for recurrence in ISO 8601, e.g. "2026-12-31".
                             Cannot be combined with recurrence_count.
        recurrence_count:    Maximum number of occurrences.
                             Cannot be combined with recurrence_until.

    Returns:
        Confirmation message with the generated event UID.
    """
    try:
        return _create_event_in_calendar(
            FAMILY_CALENDAR_NAME, title, dtstart, dtend, description,
            recurrence, recurrence_interval, recurrence_byday,
            recurrence_until, recurrence_count,
        )
    except Exception as e:
        return _error_response("create_family_event", e)


@mcp.tool()
def create_todo(
    title: str,
    due: str | None = None,
    description: str = "",
) -> str:
    """Create a task/todo in Nextcloud Tasks.

    Check list_todos first so the same task is not created twice.

    Args:
        title:       Task title (SUMMARY field).
        due:         Optional due date or datetime in ISO 8601.
        description: Optional free-text description.

    Returns:
        Confirmation message with the generated task UID.
    """
    try:
        uid = str(uuid.uuid4())
        cal = _base_calendar()
        todo = Todo()
        todo.add("uid", uid)
        todo.add("dtstamp", datetime.now(timezone.utc))
        todo.add("summary", title)
        todo.add("status", "NEEDS-ACTION")
        if due is not None:
            todo.add("due", _parse_dt(due))
        if description:
            todo.add("description", description)
        todo.add(_CLAUDE_PROP, vText(_CLAUDE_VALUE))
        cal.add_component(todo)

        client = _caldav_client()
        _get_calendar(client, TASKS_CALENDAR_NAME).save_todo(cal.to_ical().decode())
        logger.info(f"create_todo OK uid={uid!r} title={title!r}")
        return f"Todo '{title}' created successfully (UID: {uid})"
    except Exception as e:
        return _error_response("create_todo", e)


@mcp.tool(annotations=_DESTRUCTIVE)
def delete_event(uid: str) -> str:
    """Delete a Claude-created calendar event by UID.

    Only call this after the user explicitly confirmed deleting this event
    (name it with date and title before asking).

    Only events created by Claude (tagged X-CLAUDE-CREATED) can be deleted.

    Args:
        uid: The UID of the event to delete (returned by create_event / create_family_event).

    Returns:
        Confirmation message.
    """
    try:
        obj, ical, component = _find_event_by_uid(uid)
        _assert_claude_created(component)
        obj.delete()
        logger.info(f"delete_event OK uid={uid!r}")
        return f"Event with UID '{uid}' deleted successfully."
    except Exception as e:
        return _error_response("delete_event", e)


@mcp.tool(annotations=_DESTRUCTIVE)
def delete_todo(uid: str) -> str:
    """Delete a Claude-created todo by UID.

    Only call this after the user explicitly confirmed deleting this task.

    Only todos created by Claude (tagged X-CLAUDE-CREATED) can be deleted.

    Args:
        uid: The UID of the todo to delete (returned by create_todo).

    Returns:
        Confirmation message.
    """
    try:
        obj, ical, component = _find_todo_by_uid(uid)
        _assert_claude_created(component)
        obj.delete()
        logger.info(f"delete_todo OK uid={uid!r}")
        return f"Todo with UID '{uid}' deleted successfully."
    except Exception as e:
        return _error_response("delete_todo", e)


@mcp.tool()
def update_event(
    uid: str,
    title: str | None = None,
    dtstart: str | None = None,
    dtend: str | None = None,
    description: str | None = None,
    recurrence: str | None = None,
    recurrence_interval: int = 1,
    recurrence_byday: str | None = None,
    recurrence_until: str | None = None,
    recurrence_count: int | None = None,
    remove_recurrence: bool = False,
) -> str:
    """Update a Claude-created calendar event. Only provided fields are changed.

    Only events created by Claude (tagged X-CLAUDE-CREATED) can be updated.

    Args:
        uid:               UID of the event to update.
        title:             New event title, or None to leave unchanged.
        dtstart:           New start datetime in ISO 8601, or None to leave unchanged.
        dtend:             New end datetime in ISO 8601, or None to leave unchanged.
        description:       New description, or None to leave unchanged.
        recurrence:        New recurrence frequency ("daily", "weekly", "monthly", "yearly").
                           Replaces the existing RRULE. Use remove_recurrence=True to delete it.
        recurrence_interval: Interval for the new recurrence rule (default: 1).
        recurrence_byday:  Weekdays for weekly recurrence, e.g. "MO,WE,FR".
        recurrence_until:  New end date for recurrence in ISO 8601.
        recurrence_count:  New max number of occurrences.
        remove_recurrence: Set True to remove the recurrence rule entirely (make event one-time).

    Returns:
        Confirmation message.
    """
    try:
        obj, ical, component = _find_event_by_uid(uid)
        _assert_claude_created(component)

        if title is not None:
            _set_or_add(component, "summary", vText(title))
        if dtstart is not None:
            _set_or_add(component, "dtstart", _parse_dt(dtstart))
        if dtend is not None:
            _set_or_add(component, "dtend", _parse_dt(dtend))
        if description is not None:
            _set_or_add(component, "description", vText(description))

        if remove_recurrence:
            if "rrule" in component:
                del component["rrule"]
        elif recurrence is not None:
            _set_or_add(component, "rrule", _build_rrule(
                recurrence, recurrence_interval, recurrence_byday,
                recurrence_until, recurrence_count,
            ))

        _save_calendar(obj, ical)
        logger.info(f"update_event OK uid={uid!r}")
        return f"Event with UID '{uid}' updated successfully."
    except Exception as e:
        return _error_response("update_event", e)


@mcp.tool()
def update_todo(
    uid: str,
    title: str | None = None,
    due: str | None = None,
    description: str | None = None,
) -> str:
    """Update a Claude-created todo. Only provided fields are changed.

    Only todos created by Claude (tagged X-CLAUDE-CREATED) can be updated.

    Args:
        uid:         UID of the todo to update.
        title:       New todo title, or None to leave unchanged.
        due:         New due date/datetime in ISO 8601, or None to leave unchanged.
        description: New description, or None to leave unchanged.

    Returns:
        Confirmation message.
    """
    try:
        obj, ical, component = _find_todo_by_uid(uid)
        _assert_claude_created(component)

        if title is not None:
            _set_or_add(component, "summary", vText(title))
        if due is not None:
            _set_or_add(component, "due", _parse_dt(due))
        if description is not None:
            _set_or_add(component, "description", vText(description))

        _save_calendar(obj, ical)
        logger.info(f"update_todo OK uid={uid!r}")
        return f"Todo with UID '{uid}' updated successfully."
    except Exception as e:
        return _error_response("update_todo", e)


# ── Obsidian ───────────────────────────────────────────────────────────────────
if OBSIDIAN_NC_USER and OBSIDIAN_NC_PASSWORD:
    register_note_tools(
        mcp,
        Vault(NEXTCLOUD_URL, OBSIDIAN_NC_USER, OBSIDIAN_NC_PASSWORD, OBSIDIAN_VAULT_PATH),
        _error_response,
    )
    logger.info(f"Obsidian tools enabled (user={OBSIDIAN_NC_USER!r}, vault={OBSIDIAN_VAULT_PATH!r})")
else:
    logger.info("Obsidian tools disabled (OBSIDIAN_NC_USER / OBSIDIAN_NC_PASSWORD not set)")


# ── Entry point ────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    mcp.run(transport="streamable-http")