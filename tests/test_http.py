"""The real ASGI app: OAuth metadata is served, /mcp without token is refused."""

from starlette.testclient import TestClient

import server

HOST = {"host": "nextcloud-mcp.example.org"}


def test_oauth_metadata_and_auth_required():
    with TestClient(server.mcp.streamable_http_app(),
                    base_url="https://nextcloud-mcp.example.org") as client:
        meta = client.get("/.well-known/oauth-authorization-server")
        assert meta.status_code == 200
        assert meta.json()["issuer"].startswith("https://nextcloud-mcp.example.org")

        resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                           headers={"accept": "application/json, text/event-stream"})
        assert resp.status_code == 401


def test_all_tools_registered():
    names = {t.name for t in server.mcp._tool_manager.list_tools()}
    assert {"list_events", "list_todos", "complete_todo", "search_notes", "create_note",
            "append_note", "edit_note", "delete_note", "read_note", "list_notes",
            "recent_notes"} <= names
    delete = server.mcp._tool_manager.get_tool("delete_note")
    assert delete.annotations.destructive_hint is True
