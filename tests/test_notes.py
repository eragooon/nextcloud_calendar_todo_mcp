import re

import pytest

from conftest import call
from notes import VaultError, normalize_path, note_path


@pytest.mark.parametrize("bad", ["../etc/passwd", "a/../../b", ".obsidian/app.json",
                                 "Inbox/.hidden.md", ".trash/x.md", ""])
def test_normalize_rejects(bad):
    with pytest.raises(VaultError):
        normalize_path(bad)


def test_note_path():
    assert note_path("/Inbox/Idee") == "Inbox/Idee.md"
    assert note_path("Inbox\\Sub\\X.md") == "Inbox/Sub/X.md"
    with pytest.raises(VaultError):
        note_path("bild.png")


async def test_create_read_append_edit(vault_dir):
    out = await call("create_note", path="Inbox/Gedanken über Häuser",
                     content="# Häuser\n\n- [ ] Dach prüfen\n")
    assert "angelegt" in out, out
    assert (vault_dir / "Inbox" / "Gedanken über Häuser.md").read_text() \
        == "# Häuser\n\n- [ ] Dach prüfen\n"

    # create again without overwrite must fail and not clobber
    again = await call("create_note", path="Inbox/Gedanken über Häuser", content="weg")
    assert "existiert bereits" in again
    assert "Dach" in (vault_dir / "Inbox" / "Gedanken über Häuser.md").read_text()

    assert "angehängt" in await call("append_note", path="Inbox/Gedanken über Häuser",
                                     content="- [ ] Fenster")
    assert "geändert" in await call("edit_note", path="Inbox/Gedanken über Häuser",
                                    old_text="- [ ] Dach prüfen", new_text="- [x] Dach prüfen")
    text = await call("read_note", path="Inbox/Gedanken über Häuser.md")
    assert "- [x] Dach prüfen\n- [ ] Fenster" in text


async def test_append_creates_missing_note_in_new_folder(vault_dir):
    out = await call("append_note", path="Journal/2026/2026-12-09", content="Notiz")
    assert "angelegt" in out, out
    assert (vault_dir / "Journal" / "2026" / "2026-12-09.md").read_text() == "Notiz"


async def test_edit_requires_unique_match(vault_dir):
    (vault_dir / "dup.md").write_text("a\na\n")
    out = await call("edit_note", path="dup", old_text="a", new_text="b")
    assert "2x" in out


async def test_list_hides_dotfolders(vault_dir):
    (vault_dir / ".obsidian").mkdir(exist_ok=True)
    (vault_dir / ".obsidian" / "app.json").write_text("{}")
    out = await call("list_notes")
    assert ".obsidian" not in out and "Inbox/" in out
    assert "verboten" in (await call("read_note", path=".obsidian/app.json")).lower() \
        or "gesperrt" in await call("read_note", path=".obsidian/app.json")


async def test_search_and_cache_refresh(vault_dir):
    (vault_dir / "Projekte").mkdir(exist_ok=True)
    (vault_dir / "Projekte" / "Heizung.md").write_text(
        "Angebot Wärmepumpe von Firma Müller\nPreis: 14.000 EUR\n")
    (vault_dir / ".obsidian" / "secret.md").write_text("Wärmepumpe intern")

    out = await call("search_notes", query="wärmepumpe angebot")
    assert "Projekte/Heizung.md" in out and "L1:" in out
    assert "secret" not in out

    assert "Keine Notizen" in await call("search_notes", query="wärmepumpe",
                                         folder="Inbox")
    # a note written through the tools must be found immediately
    await call("create_note", path="Projekte/Solar", content="Solar Angebot Wärmepumpe Kombi")
    assert "Projekte/Solar.md" in await call("search_notes", query="kombi")


async def test_recent_notes():
    out = await call("recent_notes", limit=3)
    assert len(out.splitlines()) == 3


async def test_delete_needs_confirmation(vault_dir):
    await call("create_note", path="Inbox/Wegwerf", content="kann weg")
    step1 = await call("delete_note", path="Inbox/Wegwerf")
    assert "NOCH NICHT AUSGEFÜHRT" in step1 and "kann weg" in step1
    assert (vault_dir / "Inbox" / "Wegwerf.md").exists()
    code = re.search(r"Bestätigungscode \(10 min gültig\): (\w+)", step1).group(1)

    assert "ungültig" in await call("delete_note", path="Inbox/Wegwerf", confirm_code="nope")
    # code is bound to the note
    await call("create_note", path="Inbox/Andere", content="x")
    assert "anderen Notiz" in await call("delete_note", path="Inbox/Andere", confirm_code=code)
    # binding failed -> the code was consumed; get a fresh one
    step1 = await call("delete_note", path="Inbox/Wegwerf")
    code = re.search(r"Bestätigungscode \(10 min gültig\): (\w+)", step1).group(1)
    assert "gelöscht" in await call("delete_note", path="Inbox/Wegwerf", confirm_code=code)
    assert not (vault_dir / "Inbox" / "Wegwerf.md").exists()


async def test_delete_refused_if_changed_after_preview(vault_dir):
    await call("create_note", path="Inbox/Lebendig", content="v1")
    step1 = await call("delete_note", path="Inbox/Lebendig")
    code = re.search(r"Bestätigungscode \(10 min gültig\): (\w+)", step1).group(1)
    await call("append_note", path="Inbox/Lebendig", content="v2 wichtig")
    out = await call("delete_note", path="Inbox/Lebendig", confirm_code=code)
    assert "geändert" in out and "Nicht gelöscht" in out
    assert (vault_dir / "Inbox" / "Lebendig.md").exists()


async def test_wrong_password_is_reported():
    import server
    from notes import Vault
    bad = Vault(server.NEXTCLOUD_URL, "obsidian_user", "falsch", "Obsidian/Vault")
    with pytest.raises(VaultError, match="Auth"):
        await bad.list_dir("")
