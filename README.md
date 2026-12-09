# Nextcloud MCP Server — Kalender, Aufgaben, Obsidian

MCP-Server (Model Context Protocol), über den Claude (claude.ai) auf den
Nextcloud-Kalender, Nextcloud Tasks und den in Nextcloud synchronisierten
Obsidian-Vault zugreift.

```
claude.ai ──HTTPS──> VPS (Caddy, obscal.utevo.de) ──WireGuard──> mcps 10.0.0.213:9001
                                                                             │
                                          ┌──────────────────────────────────┴──────────┐
                                CalDAV (Haupt-User, App-Passwort)       WebDAV (obsidian_user)
                                Kalender + Aufgaben                     nur Vault-Ordner
```

**Stack:** Python 3 · `mcp` SDK 1.x (FastMCP) · `caldav` · `httpx` · OAuth 2.0 (eigener
Authorization Server, `auth.py`) · Caddy auf dem VPS.

## Tools

| Bereich | Tool | Beschreibung |
|---|---|---|
| Kalender | `list_calendars` | Alle Kalender und Aufgabenlisten |
| | `list_events(start, end, calendar?)` | Termine im Zeitraum, Serien aufgelöst, alle Kalender |
| | `create_event`, `create_family_event` | Termin anlegen (auch wiederkehrend) |
| | `update_event`, `delete_event` | Nur für von Claude angelegte Termine |
| Aufgaben | `list_todos(include_completed?, calendar?)` | Offene (oder alle) Aufgaben; `calendar="*"` = alle Listen |
| | `create_todo` | Aufgabe anlegen |
| | `complete_todo(uid)` | Aufgabe abhaken — auch eigene, nicht von Claude angelegte |
| | `update_todo`, `delete_todo` | Nur für von Claude angelegte Aufgaben |
| Obsidian | `list_notes`, `read_note`, `recent_notes` | Ordner, Notiz lesen, zuletzt geändert |
| | `search_notes(query, folder?)` | Volltextsuche (alle Wörter müssen vorkommen) |
| | `create_note`, `append_note`, `edit_note` | Anlegen, anhängen, Textstelle ersetzen |
| | `delete_note` | **Zweistufig:** Vorschau + Code, löschen erst nach Bestätigung |

**Schutzmechanismen**

- Von Claude angelegte Kalendereinträge tragen `X-CLAUDE-CREATED:TRUE`;
  `update_*`/`delete_*` verweigern alles andere.
- Der Obsidian-Teil nutzt einen eigenen Nextcloud-User, der nur den Vault sieht.
  Versteckte Ordner (`.obsidian`, `.trash`, …) sind gesperrt, Pfade mit `..` werden
  abgelehnt, geschrieben werden nur `.md`-Dateien.
- Schreibzugriffe sind ETag-geschützt: wurde eine Notiz zwischendurch geändert
  (z. B. am Handy), schlägt das Schreiben fehl statt die Änderung zu überschreiben.
- Gelöschte Notizen landen im Nextcloud-Papierkorb des `obsidian_user`; überschriebene
  Notizen sind über die Nextcloud-Versionen wiederherstellbar.
- `.instructions.md` enthält die Verhaltensregeln für Claude (z. B. Rückfrage vor
  dem Löschen). Den Inhalt in claude.ai als Projekt-Anweisung hinterlegen.

---

## Installation auf `mcps` (10.0.0.213)

**Kurzfassung:** `.env` ausfüllen, dann `sudo bash deploy/install.sh`. Das Skript
erledigt die Schritte 1–3 (User, Code nach `/opt/nextcloud_mcp`, venv, systemd) und
prüft den Dienst lokal und öffentlich. Für Updates einfach erneut ausführen.
Die Einzelschritte zum Nachvollziehen:

### 1 — Code und venv

```bash
sudo useradd --system --home /opt/nextcloud_mcp --shell /usr/sbin/nologin nextcloud-mcp
sudo git clone <repo> /opt/nextcloud_mcp      # oder Dateien kopieren
sudo python3 -m venv /opt/nextcloud_mcp/.venv
sudo /opt/nextcloud_mcp/.venv/bin/pip install -r /opt/nextcloud_mcp/requirements.txt
```

### 2 — Konfiguration: eine `.env`

Alle Einstellungen stehen in **einer Datei**: `.env` neben `server.py`. Vorlage mit
Erklärungen zu jedem Wert ist `.env.example`; auszufüllen ist alles mit
`HIER_EINTRAGEN`. Fehlt etwas, startet der Server nicht und nennt die fehlenden
Werte im Log.

```bash
sudo cp /opt/nextcloud_mcp/.env.example /opt/nextcloud_mcp/.env   # falls noch keine da ist
sudo chown root:nextcloud-mcp /opt/nextcloud_mcp/.env
sudo chmod 640 /opt/nextcloud_mcp/.env
sudoedit /opt/nextcloud_mcp/.env
```

### 3 — Dienst

```bash
sudo cp /opt/nextcloud_mcp/deploy/nextcloud-mcp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now nextcloud-mcp
journalctl -u nextcloud-mcp -f
```

Refresh-Tokens und Logdatei liegen in `/var/lib/nextcloud_mcp`.

### 4 — Caddy auf dem VPS

1. DNS: `obscal.utevo.de` als A/AAAA-Record auf den VPS.
2. Den Block aus [`deploy/Caddyfile`](deploy/Caddyfile) in `/etc/caddy/Caddyfile`
   eintragen, `caddy validate …` und `systemctl reload caddy`.
3. Optional auf `mcps` Port 9001 per Firewall auf die WireGuard-Adresse des VPS
   beschränken.

### 5 — Smoke-Test

```bash
curl -s https://obscal.utevo.de/.well-known/oauth-authorization-server | python3 -m json.tool
# MCP-Endpoint ohne Token → 401
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://obscal.utevo.de/mcp
```

### 6 — In claude.ai verbinden

Einstellungen → Connectors → *Custom connector hinzufügen*:

- URL: `https://obscal.utevo.de/mcp`
- Erweitert: OAuth Client ID und Client Secret aus der `.env`

Danach z. B.:
> *„Was steht nächste Woche an?“*
> *„Leg mir eine Notiz zum Heizungsangebot in Projekte an.“*
> *„Häng an meine Einkaufsliste noch Milch an.“*

---

## Entwicklung

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
```

Die Tests starten einen lokalen Radicale (CalDAV) und wsgidav (WebDAV im Nextcloud-
Pfadlayout); echte Accounts werden nicht berührt.

## Betrieb und Fehlersuche

| Problem | Prüfen |
|---|---|
| claude.ai meldet 502 | Läuft `nextcloud-mcp` auf `mcps`? Erreicht der VPS `10.0.0.213:9001` über WireGuard? |
| `401` bei `/mcp` | OAuth-Flow in claude.ai erneut starten (Connector trennen/verbinden) |
| `Calendar 'X' not found` | Anzeigenamen in der `.env` mit `list_calendars` abgleichen |
| `[Auth]` bei Notizen | Passwort des `obsidian_user`, `OBSIDIAN_VAULT_PATH` korrekt? |
| `Nicht gefunden` bei Notizen | Pfad ist relativ zum Vault, nicht zum Nextcloud-Root |
| Host-Fehler `421`/`400` | `RESOURCE_SERVER_URL` muss exakt der Domain in Caddy entsprechen |
