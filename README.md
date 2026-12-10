# obscal — Nextcloud-Kalender, Aufgaben und Obsidian für Claude

MCP-Server (Model Context Protocol), über den Claude (claude.ai) auf den
Nextcloud-Kalender, Nextcloud Tasks und den in Nextcloud synchronisierten
Obsidian-Vault zugreift.

```
claude.ai ──HTTPS──> VPS (Caddy, obscal.example.com) ──WireGuard──> VM 192.168.1.50:9001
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
- Anmeldung von claude.ai: Access-Tokens gelten 1 h, Refresh-Tokens
  `REFRESH_TOKEN_DAYS` (Standard 30) und werden bei jeder Nutzung erneuert. Wer den
  Connector länger nicht nutzt, muss sich neu verbinden. Tokens lassen sich über
  `/revoke` (RFC 7009) widerrufen; alles zurücksetzen:
  `sudo rm /var/lib/obscal/tokens.json && sudo systemctl restart obscal`.
- Die Verhaltensregeln für Claude (erst lesen, dann schreiben; Rückfrage vor dem
  Löschen) liefert der Server selbst mit: als MCP-`instructions` beim Verbinden
  (`SERVER_INSTRUCTIONS` in `server.py`) und in den Tool-Beschreibungen. Sie gelten
  damit in jedem Chat, auch ohne Projekt.

---

## Installation auf der VM (Beispiel: 192.168.1.50)

**Kurzfassung:** `.env` ausfüllen, dann `sudo bash deploy/install.sh`. Das Skript
erledigt die Schritte 1–3 (User, Code nach `/opt/obscal`, venv, systemd) und
prüft den Dienst lokal und öffentlich. Für Updates einfach erneut ausführen.
Die Einzelschritte zum Nachvollziehen:

### 1 — Code und venv

```bash
sudo useradd --system --home /opt/obscal --shell /usr/sbin/nologin obscal
sudo git clone <repo> /opt/obscal      # oder Dateien kopieren
sudo python3 -m venv /opt/obscal/.venv
sudo /opt/obscal/.venv/bin/pip install -r /opt/obscal/requirements.txt
```

### 2 — Konfiguration: eine `.env`

Alle Einstellungen stehen in **einer Datei**: `.env` neben `server.py`. Vorlage mit
Erklärungen zu jedem Wert ist `.env.example`; auszufüllen ist alles mit
`HIER_EINTRAGEN`. Fehlt etwas, startet der Server nicht und nennt die fehlenden
Werte im Log.

```bash
sudo cp /opt/obscal/.env.example /opt/obscal/.env   # falls noch keine da ist
sudo chown root:obscal /opt/obscal/.env
sudo chmod 640 /opt/obscal/.env
sudoedit /opt/obscal/.env
```

### 3 — Dienst

```bash
sudo cp /opt/obscal/deploy/obscal.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now obscal
journalctl -u obscal -f
```

Refresh-Tokens und Logdatei liegen in `/var/lib/obscal`.

### 4 — Caddy auf dem VPS

1. DNS: `obscal.example.com` als A/AAAA-Record auf den VPS.
2. Den Block aus [`deploy/Caddyfile`](deploy/Caddyfile) in `/etc/caddy/Caddyfile`
   eintragen, `caddy validate …` und `systemctl reload caddy`.
3. Optional auf der VM Port 9001 per Firewall auf die WireGuard-Adresse des VPS
   beschränken.

### 5 — Smoke-Test

```bash
curl -s https://obscal.example.com/.well-known/oauth-authorization-server | python3 -m json.tool
# MCP-Endpoint ohne Token → 401
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://obscal.example.com/mcp
```

### 6 — In claude.ai verbinden

Einstellungen → Connectors → *Custom connector hinzufügen*:

- URL: `https://obscal.example.com/mcp`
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
| claude.ai meldet 502 | Läuft `obscal` auf der VM? Erreicht der VPS `192.168.1.50:9001` über WireGuard? |
| `401` bei `/mcp` | OAuth-Flow in claude.ai erneut starten (Connector trennen/verbinden) |
| `Calendar 'X' not found` | Anzeigenamen in der `.env` mit `list_calendars` abgleichen |
| `[Auth]` bei Notizen | Passwort des `obsidian_user`, `OBSIDIAN_VAULT_PATH` korrekt? |
| `Nicht gefunden` bei Notizen | Pfad ist relativ zum Vault, nicht zum Nextcloud-Root |
| Host-Fehler `421`/`400` | `RESOURCE_SERVER_URL` muss exakt der Domain in Caddy entsprechen |
