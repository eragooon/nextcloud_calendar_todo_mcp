"""
Test fixtures: a local Radicale (CalDAV) and a local wsgidav (WebDAV laid out
like Nextcloud's /remote.php/dav/files/<user>/) stand in for Nextcloud.
No real account is touched.
"""

import inspect
import os
import socket
import sys
import tempfile
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="nc-mcp-test-"))
VAULT_DIR = _TMP / "files" / "Obsidian" / "Vault"
VAULT_DIR.mkdir(parents=True)
(_TMP / "radicale").mkdir()
(_TMP / "state").mkdir()

OBS_USER, OBS_PW = "obsidian_user", "obsidian-pw"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_SERVERS: list = []


def pytest_sessionfinish(session, exitstatus):
    for httpd in _SERVERS:
        httpd.stop()


def _serve(app) -> str:
    from cheroot import wsgi

    port = _free_port()
    httpd = wsgi.Server(("127.0.0.1", port), app, numthreads=8)
    httpd.prepare()
    _SERVERS.append(httpd)
    threading.Thread(target=httpd.serve, daemon=True).start()
    return f"http://127.0.0.1:{port}"


def _start_radicale() -> str:
    import radicale
    from radicale import config

    configuration = config.load()
    configuration.update({
        "storage": {"filesystem_folder": str(_TMP / "radicale")},
        "auth": {"type": "none"},
        "rights": {"type": "owner_only"},
    }, "test", privileged=True)
    return _serve(radicale.Application(configuration))


def _start_webdav() -> str:
    from wsgidav.wsgidav_app import WsgiDAVApp

    app = WsgiDAVApp({
        "provider_mapping": {f"/remote.php/dav/files/{OBS_USER}": str(_TMP / "files")},
        "simple_dc": {"user_mapping": {"*": {OBS_USER: {"password": OBS_PW}}}},
        "http_authenticator": {"accept_basic": True, "accept_digest": False,
                               "default_to_digest": False},
        "verbose": 0,
        "logging": {"enable": False},
        "lock_storage": True,
    })
    return _serve(app)


RADICALE_URL = _start_radicale()
WEBDAV_URL = _start_webdav()

os.environ.update({
    "NEXTCLOUD_URL": WEBDAV_URL,
    "NEXTCLOUD_USER": "tester",
    "NEXTCLOUD_APP_PASSWORD": "x",
    "CALENDAR_NAME": "Personal",
    "FAMILY_CALENDAR_NAME": "Familie",
    "TASKS_CALENDAR_NAME": "Tasks",
    "OAUTH_CLIENT_ID": "test-client",
    "OAUTH_CLIENT_SECRET": "test-secret",
    "RESOURCE_SERVER_URL": "https://obscal.example.org",
    "OBSIDIAN_NC_USER": OBS_USER,
    "OBSIDIAN_NC_PASSWORD": OBS_PW,
    "OBSIDIAN_VAULT_PATH": "Obsidian/Vault",
    "STATE_DIR": str(_TMP / "state"),
    "TIMEZONE": "Europe/Berlin",
})

import caldav  # noqa: E402
import server  # noqa: E402


def _radicale_client() -> caldav.DAVClient:
    return caldav.DAVClient(url=f"{RADICALE_URL}/", username="tester", password="x",
                            require_tls=False)


server._caldav_client = _radicale_client


@pytest.fixture(scope="session", autouse=True)
def calendars():
    principal = _radicale_client().principal()
    existing = {c.get_display_name() for c in principal.calendars()}
    for name, kinds in [("Personal", ["VEVENT"]), ("Familie", ["VEVENT"]), ("Tasks", ["VTODO"])]:
        if name not in existing:
            principal.make_calendar(name=name, supported_calendar_component_set=kinds)
    yield


@pytest.fixture
def vault_dir() -> Path:
    return VAULT_DIR


async def call(name: str, **kwargs) -> str:
    """Call a registered MCP tool function directly."""
    fn = server.mcp._tool_manager.get_tool(name).fn
    result = fn(**kwargs)
    if inspect.isawaitable(result):
        result = await result
    return result


@pytest.fixture(scope="session")
def app_client():
    """One TestClient for the whole session: the MCP app can be started only once."""
    from starlette.testclient import TestClient

    with TestClient(server.mcp.streamable_http_app(),
                    base_url="https://obscal.example.org") as c:
        yield c
