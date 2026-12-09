#!/usr/bin/env bash
# Install or update the obscal MCP server (Nextcloud calendar, tasks, Obsidian).
#
#   sudo bash deploy/install.sh
#
# Idempotent: run it again after code or .env changes to update and restart.
# Copies code + .env from this checkout to /opt/nextcloud_mcp, (re)creates the venv
# dependencies, installs the systemd unit and restarts the service.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST=/opt/nextcloud_mcp
SVC_USER=nextcloud-mcp
UNIT=nextcloud-mcp

if [[ $EUID -ne 0 ]]; then
    echo "Bitte mit sudo ausführen: sudo bash $0" >&2
    exit 1
fi
if [[ ! -f "$SRC/.env" ]]; then
    echo "Keine .env in $SRC gefunden (Vorlage: .env.example)." >&2
    exit 1
fi
if grep -q '=HIER_EINTRAGEN$' "$SRC/.env"; then
    echo "In der .env fehlen noch Werte:" >&2
    grep '=HIER_EINTRAGEN$' "$SRC/.env" | cut -d= -f1 >&2
    exit 1
fi

echo "==> System-User $SVC_USER"
id "$SVC_USER" &>/dev/null || \
    useradd --system --home-dir "$DEST" --no-create-home --shell /usr/sbin/nologin "$SVC_USER"

echo "==> Code nach $DEST"
install -d -m 755 "$DEST"
for f in server.py auth.py notes.py requirements.txt; do
    install -m 644 "$SRC/$f" "$DEST/$f"
done
install -m 640 -o root -g "$SVC_USER" "$SRC/.env" "$DEST/.env"

echo "==> Python-Umgebung"
[[ -x "$DEST/.venv/bin/python3" ]] || python3 -m venv "$DEST/.venv"
"$DEST/.venv/bin/pip" install -q --upgrade pip
"$DEST/.venv/bin/pip" install -q -r "$DEST/requirements.txt"

echo "==> systemd-Unit"
install -m 644 "$SRC/deploy/nextcloud-mcp.service" "/etc/systemd/system/$UNIT.service"
systemctl daemon-reload
systemctl enable "$UNIT" >/dev/null
systemctl restart "$UNIT"

echo "==> Prüfung"
sleep 4
if ! systemctl is-active --quiet "$UNIT"; then
    echo "Dienst läuft nicht. Letzte Logzeilen:" >&2
    journalctl -u "$UNIT" -n 30 --no-pager >&2
    exit 1
fi
HOST=$(grep -E '^HOST=' "$DEST/.env" | cut -d= -f2)
PORT=$(grep -E '^PORT=' "$DEST/.env" | cut -d= -f2)
PUBLIC=$(grep -E '^RESOURCE_SERVER_URL=' "$DEST/.env" | cut -d= -f2)
code=$(curl -s -o /dev/null -w '%{http_code}' -H "Host: ${PUBLIC#https://}" \
    "http://$HOST:$PORT/.well-known/oauth-protected-resource" || true)
echo "Lokal $HOST:$PORT -> HTTP $code (erwartet 200)"
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 \
    "$PUBLIC/.well-known/oauth-protected-resource" || true)
echo "Öffentlich $PUBLIC -> HTTP $code (erwartet 200)"
echo
echo "Fertig. Logs: journalctl -u $UNIT -f"
