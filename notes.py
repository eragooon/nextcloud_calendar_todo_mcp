"""
Obsidian vault access via Nextcloud WebDAV.

The vault is a folder in Nextcloud that a dedicated, restricted Nextcloud user
(OBSIDIAN_NC_USER) can reach. All paths given to the tools are relative to the
vault root; hidden folders (.obsidian, .trash, .git, ...) are never listed,
read or written.

Deleting is a two-step operation: the first call returns a preview and a
confirmation token, only a second call with that token deletes. Deleted files
land in the Nextcloud trash bin of OBSIDIAN_NC_USER.
"""

import asyncio
import posixpath
import secrets
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import quote, unquote, urlparse

import httpx
from loguru import logger
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

_DAV = "{DAV:}"
_PROPFIND_BODY = (
    '<?xml version="1.0"?>'
    '<d:propfind xmlns:d="DAV:"><d:prop>'
    "<d:resourcetype/><d:getetag/><d:getcontentlength/><d:getlastmodified/>"
    "</d:prop></d:propfind>"
)
_MAX_FILE_BYTES = 2 * 1024 * 1024
_TEXT_SUFFIXES = (".md", ".txt", ".canvas", ".csv", ".json")
_DELETE_TOKEN_TTL = 600


class VaultError(Exception):
    pass


@dataclass
class Entry:
    path: str          # relative to vault root, no leading slash
    is_dir: bool
    etag: str
    size: int
    modified: str      # ISO date-time or ""


def normalize_path(path: str, *, allow_root: bool = False) -> str:
    """Turn user input into a safe vault-relative path, or raise VaultError."""
    p = (path or "").strip().replace("\\", "/").strip("/")
    if not p:
        if allow_root:
            return ""
        raise VaultError("Pfad darf nicht leer sein.")
    norm = posixpath.normpath(p)
    if norm in (".", "") and allow_root:
        return ""
    parts = norm.split("/")
    if norm.startswith("..") or any(part in ("", ".", "..") for part in parts):
        raise VaultError(f"Ungültiger Pfad: {path!r}")
    if any(part.startswith(".") for part in parts):
        raise VaultError(f"Versteckte Ordner/Dateien sind gesperrt: {path!r}")
    return norm


def note_path(path: str) -> str:
    """Normalize a path for a note; append .md when no extension is given."""
    p = normalize_path(path)
    if not posixpath.splitext(p)[1]:
        p += ".md"
    if not p.lower().endswith(".md"):
        raise VaultError(f"Nur Markdown-Notizen (.md) können geschrieben werden: {path!r}")
    return p


class Vault:
    def __init__(self, nextcloud_url: str, user: str, password: str, root: str,
                 cache_ttl: float = 60.0, timeout: float = 30.0) -> None:
        root = root.strip("/")
        self._base = (
            f"{nextcloud_url.rstrip('/')}/remote.php/dav/files/{quote(user)}/"
            + (quote(root) + "/" if root else "")
        )
        self._base_path = unquote(urlparse(self._base).path)
        self._auth = (user, password)
        self._timeout = timeout
        self._cache_ttl = cache_ttl
        self._cache: dict[str, tuple[str, str]] = {}   # path -> (etag, text)
        self._listing: dict[str, Entry] = {}
        self._listed_at = 0.0
        self._refresh_lock = asyncio.Lock()
        self._delete_tokens: dict[str, tuple[str, str, float]] = {}

    # ── HTTP ───────────────────────────────────────────────────────────────────
    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(auth=self._auth, timeout=self._timeout)

    def _url(self, rel: str, *, is_dir: bool = False) -> str:
        url = self._base + quote(rel)
        if is_dir and rel and not url.endswith("/"):
            url += "/"
        return url

    @staticmethod
    def _check(resp: httpx.Response, rel: str) -> None:
        if resp.status_code == 401:
            raise VaultError("[Auth] Nextcloud lehnt die Obsidian-Zugangsdaten ab (401).")
        if resp.status_code == 403:
            raise VaultError(f"[Auth] Kein Zugriff auf {rel!r} (403).")
        if resp.status_code == 404:
            raise VaultError(f"Nicht gefunden: {rel!r}")
        if resp.status_code == 507:
            raise VaultError("Nextcloud-Speicher voll (507).")
        if resp.status_code >= 400:
            raise VaultError(f"WebDAV-Fehler {resp.status_code} bei {rel!r}: {resp.text[:300]}")

    # ── Listing ────────────────────────────────────────────────────────────────
    async def _propfind(self, client: httpx.AsyncClient, rel: str) -> list[Entry]:
        resp = await client.request(
            "PROPFIND", self._url(rel, is_dir=True),
            headers={"Depth": "1", "Content-Type": "application/xml"},
            content=_PROPFIND_BODY,
        )
        self._check(resp, rel or "/")
        entries: list[Entry] = []
        for r in ET.fromstring(resp.content).iter(f"{_DAV}response"):
            href = unquote(r.findtext(f"{_DAV}href", ""))
            href_path = unquote(urlparse(href).path) if "://" in href else href
            if not href_path.startswith(self._base_path):
                continue
            path = href_path[len(self._base_path):].strip("/")
            if path == rel:
                continue
            prop = r.find(f"{_DAV}propstat/{_DAV}prop")
            if prop is None:
                continue
            is_dir = prop.find(f"{_DAV}resourcetype/{_DAV}collection") is not None
            modified = ""
            lm = prop.findtext(f"{_DAV}getlastmodified")
            if lm:
                try:
                    modified = parsedate_to_datetime(lm).isoformat(timespec="minutes")
                except (TypeError, ValueError):
                    pass
            entries.append(Entry(
                path=path,
                is_dir=is_dir,
                etag=(prop.findtext(f"{_DAV}getetag") or "").strip('"'),
                size=int(prop.findtext(f"{_DAV}getcontentlength") or 0),
                modified=modified,
            ))
        return entries

    async def list_dir(self, rel: str) -> list[Entry]:
        async with self._client() as client:
            entries = await self._propfind(client, rel)
        return sorted(
            (e for e in entries if not posixpath.basename(e.path).startswith(".")),
            key=lambda e: (not e.is_dir, e.path.lower()),
        )

    async def walk(self) -> dict[str, Entry]:
        """Recursive listing of all non-hidden files (Depth 1 per folder)."""
        files: dict[str, Entry] = {}
        sem = asyncio.Semaphore(6)
        async with self._client() as client:
            async def visit(rel: str) -> None:
                async with sem:
                    entries = await self._propfind(client, rel)
                subdirs = []
                for e in entries:
                    if posixpath.basename(e.path).startswith("."):
                        continue
                    if e.is_dir:
                        subdirs.append(e.path)
                    else:
                        files[e.path] = e
                await asyncio.gather(*(visit(d) for d in subdirs))
            await visit("")
        return files

    # ── Read / write ───────────────────────────────────────────────────────────
    async def _get(self, client: httpx.AsyncClient, rel: str) -> tuple[str, str]:
        resp = await client.get(self._url(rel))
        self._check(resp, rel)
        if len(resp.content) > _MAX_FILE_BYTES:
            raise VaultError(f"Datei zu groß ({len(resp.content)} Bytes): {rel!r}")
        try:
            text = resp.content.decode("utf-8")
        except UnicodeDecodeError:
            raise VaultError(f"Keine Textdatei (UTF-8): {rel!r}")
        return resp.headers.get("etag", "").strip('"'), text

    async def read(self, rel: str) -> tuple[str, str]:
        if not rel.lower().endswith(_TEXT_SUFFIXES):
            raise VaultError(f"Nur Textdateien lesbar ({', '.join(_TEXT_SUFFIXES)}): {rel!r}")
        async with self._client() as client:
            etag, text = await self._get(client, rel)
        self._cache[rel] = (etag, text)
        return etag, text

    async def _mkdirs(self, client: httpx.AsyncClient, rel_dir: str) -> None:
        if not rel_dir:
            return
        parts = rel_dir.split("/")
        for i in range(1, len(parts) + 1):
            sub = "/".join(parts[:i])
            resp = await client.request("MKCOL", self._url(sub, is_dir=True))
            if resp.status_code not in (201, 405):   # 405 = exists
                self._check(resp, sub)

    async def put(self, rel: str, text: str, *, if_match: str | None = None,
                  create_only: bool = False) -> None:
        headers = {"Content-Type": "text/markdown; charset=utf-8"}
        if create_only:
            headers["If-None-Match"] = "*"
        elif if_match:
            headers["If-Match"] = f'"{if_match}"'
        async with self._client() as client:
            await self._mkdirs(client, posixpath.dirname(rel))
            resp = await client.put(self._url(rel), content=text.encode("utf-8"),
                                    headers=headers)
            if resp.status_code == 412:
                if create_only:
                    raise VaultError(
                        f"Notiz existiert bereits: {rel!r}. "
                        "append_note/edit_note nutzen oder overwrite=True setzen."
                    )
                raise VaultError(
                    f"Notiz {rel!r} wurde zwischenzeitlich geändert. Bitte erneut versuchen."
                )
            self._check(resp, rel)
        self._cache.pop(rel, None)
        self._listed_at = 0.0

    async def delete(self, rel: str, if_match: str) -> None:
        async with self._client() as client:
            resp = await client.delete(self._url(rel), headers={"If-Match": f'"{if_match}"'})
            if resp.status_code == 412:
                raise VaultError(f"Notiz {rel!r} wurde seit der Vorschau geändert. Nicht gelöscht.")
            self._check(resp, rel)
        self._cache.pop(rel, None)
        self._listed_at = 0.0

    # ── Search ─────────────────────────────────────────────────────────────────
    async def _refresh(self) -> None:
        async with self._refresh_lock:
            if time.monotonic() - self._listed_at < self._cache_ttl:
                return
            listing = await self.walk()
            todo = [
                e for e in listing.values()
                if e.path.lower().endswith(".md") and e.size <= _MAX_FILE_BYTES
                and (e.path not in self._cache or self._cache[e.path][0] != e.etag)
            ]
            sem = asyncio.Semaphore(8)
            async with self._client() as client:
                async def fetch(e: Entry) -> None:
                    async with sem:
                        try:
                            _, text = await self._get(client, e.path)
                            self._cache[e.path] = (e.etag, text)
                        except VaultError as err:
                            logger.warning(f"vault cache: skip {e.path!r}: {err}")
                await asyncio.gather(*(fetch(e) for e in todo))
            for stale in set(self._cache) - set(listing):
                del self._cache[stale]
            self._listing = listing
            self._listed_at = time.monotonic()
            logger.debug(f"vault cache refreshed: {len(listing)} files, {len(todo)} fetched")

    async def search(self, query: str, folder: str = "", limit: int = 20) -> list[tuple[str, list[str]]]:
        await self._refresh()
        terms = [t.lower() for t in query.split() if t.strip()]
        if not terms:
            raise VaultError("Suchbegriff darf nicht leer sein.")
        prefix = folder + "/" if folder else ""
        hits: list[tuple[int, str, list[str]]] = []
        for path, (_, text) in self._cache.items():
            if prefix and not path.startswith(prefix):
                continue
            hay = path.lower() + "\n" + text.lower()
            if not all(t in hay for t in terms):
                continue
            lines = text.splitlines()
            snippets = [
                f"L{i + 1}: {line.strip()[:200]}"
                for i, line in enumerate(lines)
                if any(t in line.lower() for t in terms)
            ][:3]
            score = sum(path.lower().count(t) * 5 + text.lower().count(t) for t in terms)
            hits.append((score, path, snippets))
        hits.sort(key=lambda h: (-h[0], h[1]))
        return [(p, s) for _, p, s in hits[:limit]]

    async def recent(self, limit: int) -> list[Entry]:
        await self._refresh()
        md = [e for e in self._listing.values() if e.path.lower().endswith(".md")]
        md.sort(key=lambda e: e.modified, reverse=True)
        return md[:limit]

    # ── Delete confirmation ────────────────────────────────────────────────────
    def issue_delete_token(self, rel: str, etag: str) -> str:
        now = time.time()
        self._delete_tokens = {
            t: v for t, v in self._delete_tokens.items() if v[2] > now
        }
        token = secrets.token_hex(4)
        self._delete_tokens[token] = (rel, etag, now + _DELETE_TOKEN_TTL)
        return token

    def redeem_delete_token(self, rel: str, token: str) -> str:
        entry = self._delete_tokens.pop(token.strip(), None)
        if entry is None or entry[2] < time.time():
            raise VaultError("Bestätigungscode ungültig oder abgelaufen. Erst ohne Code aufrufen.")
        if entry[0] != rel:
            raise VaultError("Bestätigungscode gehört zu einer anderen Notiz.")
        return entry[1]


# ── Tools ──────────────────────────────────────────────────────────────────────
def register_note_tools(mcp: FastMCP, vault: Vault, error_response) -> None:
    """Register the Obsidian tools on the given FastMCP server."""

    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)
    writes = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)

    @mcp.tool(annotations=read_only)
    async def list_notes(folder: str = "") -> str:
        """List folders and files of a folder in the Obsidian vault.

        Args:
            folder: Folder relative to the vault root, e.g. "Projekte/Haus".
                    Empty = vault root.
        """
        try:
            rel = normalize_path(folder, allow_root=True)
            entries = await vault.list_dir(rel)
            if not entries:
                return f"Ordner '{rel or '/'}' ist leer."
            lines = [f"Inhalt von '{rel or '/'}':"]
            for e in entries:
                if e.is_dir:
                    lines.append(f"  [Ordner] {e.path}/")
                else:
                    lines.append(f"  {e.path}  ({e.size} B, {e.modified})")
            return "\n".join(lines)
        except Exception as e:
            return error_response("list_notes", e)

    @mcp.tool(annotations=read_only)
    async def read_note(path: str) -> str:
        """Read a note from the Obsidian vault.

        Args:
            path: Path relative to the vault root, e.g. "Inbox/Idee.md".
                  ".md" is added if no extension is given.
        """
        try:
            rel = normalize_path(path)
            if not posixpath.splitext(rel)[1]:
                rel += ".md"
            _, text = await vault.read(rel)
            return f"--- {rel} ---\n{text}"
        except Exception as e:
            return error_response("read_note", e)

    @mcp.tool(annotations=read_only)
    async def search_notes(query: str, folder: str = "", limit: int = 20) -> str:
        """Full-text search over all Markdown notes (file name and content).

        All words of the query must occur in a note (case-insensitive).
        Results are ranked by number of matches and show up to 3 matching lines.

        Args:
            query:  Search words, e.g. "heizung angebot".
            folder: Optional folder to restrict the search to.
            limit:  Maximum number of notes to return (default 20).
        """
        try:
            rel = normalize_path(folder, allow_root=True)
            hits = await vault.search(query, rel, max(1, min(limit, 100)))
            if not hits:
                return f"Keine Notizen gefunden für: {query!r}"
            out = [f"{len(hits)} Treffer für {query!r}:"]
            for path, snippets in hits:
                out.append(f"\n{path}")
                out.extend(f"    {s}" for s in snippets)
            return "\n".join(out)
        except Exception as e:
            return error_response("search_notes", e)

    @mcp.tool(annotations=read_only)
    async def recent_notes(limit: int = 15) -> str:
        """List the most recently modified notes in the vault.

        Args:
            limit: Number of notes (default 15).
        """
        try:
            entries = await vault.recent(max(1, min(limit, 100)))
            return "\n".join(f"{e.modified}  {e.path}" for e in entries) or "Keine Notizen."
        except Exception as e:
            return error_response("recent_notes", e)

    @mcp.tool(annotations=writes)
    async def create_note(path: str, content: str, overwrite: bool = False) -> str:
        """Create a new Markdown note in the Obsidian vault. Missing folders are created.

        Run search_notes on the topic first; if a matching note exists, prefer
        append_note over creating a near-duplicate.

        Args:
            path:      Path relative to the vault root, e.g. "Inbox/Einkauf.md".
                       ".md" is added if no extension is given.
            content:   Markdown content. May start with YAML frontmatter.
            overwrite: Replace an existing note completely. Only set this when the
                       user asked to replace the note; Nextcloud keeps old versions.
        """
        try:
            rel = note_path(path)
            if overwrite:
                await vault.put(rel, content)
            else:
                await vault.put(rel, content, create_only=True)
            logger.info(f"create_note OK path={rel!r} overwrite={overwrite}")
            return f"Notiz '{rel}' {'überschrieben' if overwrite else 'angelegt'}."
        except Exception as e:
            return error_response("create_note", e)

    @mcp.tool(annotations=writes)
    async def append_note(path: str, content: str, create_if_missing: bool = True) -> str:
        """Append text to the end of a note (separated by a newline).

        Args:
            path:              Path relative to the vault root.
            content:           Markdown text to append.
            create_if_missing: Create the note if it does not exist (default True).
        """
        try:
            rel = note_path(path)
            try:
                etag, text = await vault.read(rel)
            except VaultError as err:
                if "Nicht gefunden" not in str(err) or not create_if_missing:
                    raise
                await vault.put(rel, content, create_only=True)
                logger.info(f"append_note OK (created) path={rel!r}")
                return f"Notiz '{rel}' existierte nicht und wurde angelegt."
            sep = "" if not text or text.endswith("\n") else "\n"
            await vault.put(rel, text + sep + content, if_match=etag or None)
            logger.info(f"append_note OK path={rel!r}")
            return f"Text an '{rel}' angehängt."
        except Exception as e:
            return error_response("append_note", e)

    @mcp.tool(annotations=writes)
    async def edit_note(path: str, old_text: str, new_text: str) -> str:
        """Replace one exact text passage in a note (e.g. tick a checkbox, fix a line).

        old_text must occur exactly once in the note; read the note first.

        Args:
            path:     Path relative to the vault root.
            old_text: Exact text to replace (must be unique in the note).
            new_text: Replacement text (may be empty to remove the passage).
        """
        try:
            rel = note_path(path)
            etag, text = await vault.read(rel)
            count = text.count(old_text) if old_text else 0
            if count != 1:
                raise VaultError(
                    f"old_text kommt {count}x in '{rel}' vor, muss genau 1x vorkommen."
                )
            await vault.put(rel, text.replace(old_text, new_text, 1), if_match=etag or None)
            logger.info(f"edit_note OK path={rel!r}")
            return f"Notiz '{rel}' geändert."
        except Exception as e:
            return error_response("edit_note", e)

    @mcp.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, open_world_hint=False))
    async def delete_note(path: str, confirm_code: str = "") -> str:
        """Delete a note - TWO STEPS, the user must confirm.

        Step 1: call WITHOUT confirm_code. Returns a preview and a confirmation code.
                Show the preview to the user and ask whether to delete.
        Step 2: ONLY if the user explicitly said yes in their reply, call again with
                the confirm_code. Never pass the code in the same turn as step 1.

        The file is moved to the Nextcloud trash bin and can be restored there.

        Args:
            path:         Path relative to the vault root.
            confirm_code: Code from step 1, only after explicit user confirmation.
        """
        try:
            rel = note_path(path)
            if not confirm_code:
                etag, text = await vault.read(rel)
                token = vault.issue_delete_token(rel, etag)
                preview = text[:400] + ("\n[...]" if len(text) > 400 else "")
                return (
                    f"LÖSCHEN NOCH NICHT AUSGEFÜHRT. Bitte den Nutzer fragen, ob "
                    f"'{rel}' ({len(text)} Zeichen) gelöscht werden soll.\n"
                    f"Bestätigungscode (10 min gültig): {token}\n\n"
                    f"Vorschau:\n{preview}"
                )
            etag = vault.redeem_delete_token(rel, confirm_code)
            await vault.delete(rel, etag)
            logger.info(f"delete_note OK path={rel!r}")
            return f"Notiz '{rel}' gelöscht (im Nextcloud-Papierkorb wiederherstellbar)."
        except Exception as e:
            return error_response("delete_note", e)
