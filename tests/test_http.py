"""The real ASGI app: OAuth metadata is served, /mcp without token is refused."""

import server

def test_oauth_metadata_and_auth_required(app_client):
    meta = app_client.get("/.well-known/oauth-authorization-server")
    assert meta.status_code == 200
    assert meta.json()["issuer"].startswith("https://obscal.example.org")

    resp = app_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                           headers={"accept": "application/json, text/event-stream"})
    assert resp.status_code == 401


def test_all_tools_registered():
    names = {t.name for t in server.mcp._tool_manager.list_tools()}
    assert {"list_events", "list_todos", "complete_todo", "search_notes", "create_note",
            "append_note", "edit_note", "delete_note", "read_note", "list_notes",
            "recent_notes"} <= names
    delete = server.mcp._tool_manager.get_tool("delete_note")
    assert delete.annotations.destructive_hint is True


def test_rules_reach_the_client():
    """The rules travel with the server: instructions on connect + tool descriptions."""
    assert "delete_note works in two steps" in server.mcp.instructions
    tools = {t.name: t.description for t in server.mcp._tool_manager.list_tools()}
    assert "explicitly confirmed" in tools["delete_event"]
    assert "explicitly confirmed" in tools["delete_todo"]
    assert "list_events" in tools["create_event"]
    assert "search_notes" in tools["create_note"]
    assert "Never pass the code in the same turn" in tools["delete_note"]
