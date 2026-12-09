import re

from conftest import _radicale_client, call


def _uid(text: str) -> str:
    m = re.search(r"UID: ([0-9a-f-]{36})", text)
    assert m, text
    return m.group(1)


async def test_list_calendars():
    out = await call("list_calendars")
    assert "Personal" in out and "Tasks" in out and "create_todo" in out


async def test_umlauts_and_special_chars_roundtrip():
    title = "Zahnärztin – Kontrolle (Öffnung) / „wichtig“ ß"
    out = await call("create_event", title=title, dtstart="2027-01-04T10:00:00",
                     dtend="2027-01-04T10:45:00")
    assert "created successfully" in out, out
    listed = await call("list_events", start="2027-01-04", end="2027-01-05")
    assert title in listed
    assert "von Claude" in listed


async def test_list_events_expands_recurrence_and_spans_calendars():
    await call("create_event", title="Laufen", dtstart="2027-02-01T07:00:00",
               dtend="2027-02-01T08:00:00", recurrence="weekly", recurrence_byday="MO,TH")
    await call("create_family_event", title="Familienessen", dtstart="2027-02-03",
               dtend="2027-02-04")
    out = await call("list_events", start="2027-02-01", end="2027-02-08")
    assert out.count("Laufen") == 2, out          # Mon 1st + Thu 4th
    assert "Familienessen" in out and "Familie" in out
    lines = out.splitlines()[1:]
    assert lines == sorted(lines, key=lambda l: l[:16]), "not sorted by start"


async def test_list_events_rejects_bad_range():
    out = await call("list_events", start="2027-02-08", end="2027-02-01")
    assert out.startswith("ERROR") and "nach" in out
    out = await call("list_events", start="2027-01-01", end="2029-01-01")
    assert "zu groß" in out


async def test_todo_list_and_complete():
    out = await call("create_todo", title="Steuererklärung abgeben", due="2027-05-31")
    uid = _uid(out.replace("(UID: ", "UID: ").rstrip(")"))
    open_list = await call("list_todos")
    assert "Steuererklärung abgeben" in open_list and "[ ]" in open_list

    done = await call("complete_todo", uid=uid)
    assert "erledigt" in done, done
    assert "Steuererklärung" not in await call("list_todos")
    assert "[x]" in await call("list_todos", include_completed=True)


async def test_complete_todo_on_foreign_task_keeps_vtimezone():
    """A task created by the user (no Claude tag, TZID due) can be completed;
    the VTIMEZONE block must survive the save."""
    ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n"
        "BEGIN:VTIMEZONE\r\nTZID:Europe/Berlin\r\n"
        "BEGIN:STANDARD\r\nDTSTART:19701025T030000\r\nTZOFFSETFROM:+0200\r\n"
        "TZOFFSETTO:+0100\r\nRRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU\r\nEND:STANDARD\r\n"
        "END:VTIMEZONE\r\n"
        "BEGIN:VTODO\r\nUID:user-task-1\r\nDTSTAMP:20261201T100000Z\r\n"
        "SUMMARY:Eigene Aufgabe\r\nDUE;TZID=Europe/Berlin:20270110T090000\r\n"
        "STATUS:NEEDS-ACTION\r\nEND:VTODO\r\nEND:VCALENDAR\r\n"
    )
    cal = next(c for c in _radicale_client().principal().calendars()
               if c.get_display_name() == "Tasks")
    cal.save_todo(ics)

    # update/delete stay locked for non-Claude entries
    assert "nicht von Claude" in await call("delete_todo", uid="user-task-1")

    assert "erledigt" in await call("complete_todo", uid="user-task-1")
    obj = cal.search(uid="user-task-1", todo=True, include_completed=True)[0]
    assert "BEGIN:VTIMEZONE" in obj.data
    assert "STATUS:COMPLETED" in obj.data


async def test_update_event_keeps_tag_and_changes_title():
    out = await call("create_event", title="Alt", dtstart="2027-03-01T09:00:00",
                     dtend="2027-03-01T10:00:00")
    uid = out.split("UID: ")[1].rstrip(")")
    assert "updated" in await call("update_event", uid=uid, title="Neu – geändert")
    listed = await call("list_events", start="2027-03-01", end="2027-03-02")
    assert "Neu – geändert" in listed and "von Claude" in listed
    assert "deleted" in await call("delete_event", uid=uid)
    assert "Neu" not in await call("list_events", start="2027-03-01", end="2027-03-02")


async def test_excluded_calendar_is_invisible(monkeypatch):
    import server
    principal = _radicale_client().principal()
    if "Fremd (Simone)" not in {c.get_display_name() for c in principal.calendars()}:
        cal = principal.make_calendar(name="Fremd (Simone)",
                                      supported_calendar_component_set=["VEVENT"])
        cal.save_event(
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//EN\r\nBEGIN:VEVENT\r\n"
            "UID:simone-1\r\nDTSTAMP:20261201T100000Z\r\nDTSTART:20270601T100000Z\r\n"
            "DTEND:20270601T110000Z\r\nSUMMARY:Privat Simone\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
    assert "Privat Simone" in await call("list_events", start="2027-06-01", end="2027-06-02")

    monkeypatch.setattr(server, "EXCLUDED_CALENDARS", {"Fremd (Simone)"})
    assert "Privat Simone" not in await call("list_events", start="2027-06-01", end="2027-06-02")
    assert "Simone" not in await call("list_calendars")
    direct = await call("list_events", start="2027-06-01", end="2027-06-02",
                        calendar="Fremd (Simone)")
    assert direct.startswith("ERROR") and "not found" in direct
