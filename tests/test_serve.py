"""The hub serves every server at /mcp/<name> with per-server auth."""

import asyncio
import json
import os
import subprocess
import sys

import pytest
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE
from starlette.testclient import TestClient

from src import serve

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
HEADERS = {"Accept": "application/json, text/event-stream"}


def hub_client(names=None):
    return TestClient(serve.build_app(names), base_url=serve.BASE_URL)


def test_container_bind_uses_public_oauth_origin():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
from starlette.testclient import TestClient
from src import serve

assert serve.MCP_HOST == "0.0.0.0"
assert serve.MCP_PORT == 8080
assert serve.server_url("plexamp") == "http://127.0.0.1:8181/mcp/plexamp"
with TestClient(serve.build_app(), base_url=serve.BASE_URL) as client:
    meta = client.get("/.well-known/oauth-authorization-server").json()
    assert meta["authorization_endpoint"] == "http://127.0.0.1:8181/authorize"
    assert serve.load_server("plexamp").auth.callback_url == "http://127.0.0.1:8181/plex/callback"
""",
        ],
        env=os.environ
        | {
            "MCP_HOST": "0.0.0.0",
            "MCP_PORT": "8080",
            "MCP_PUBLIC_URL": "http://127.0.0.1:8181",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert serve.public_origin("::", 8080, None) == "http://127.0.0.1:8080"


@pytest.mark.parametrize(
    "path", ["/mcp/web", "/.well-known/oauth-authorization-server"]
)
def test_hub_checks_host_and_origin(path):
    with hub_client() as client:
        assert client.get(path, headers={"Host": "other.invalid"}).status_code == 421
        assert (
            client.get(path, headers={"Origin": "https://other.invalid"}).status_code
            == 403
        )
        expected = 405 if path == "/mcp/web" else 200
        assert (
            client.get(path, headers={"Origin": serve.BASE_URL}).status_code == expected
        )


def test_hub_routes_each_server():
    assert {"web", "youtube", "plexamp"} <= set(serve.server_names())
    with hub_client() as client:
        for name in ("web", "youtube"):
            resp = client.post(f"/mcp/{name}", json=INIT, headers=HEADERS)
            assert resp.status_code == 200, name
            assert f'"name":"{name}"' in resp.text

        # plexamp requires OAuth; its discovery routes live at the root
        resp = client.post("/mcp/plexamp", json=INIT, headers=HEADERS)
        assert resp.status_code == 401
        assert "oauth-protected-resource" in resp.headers["www-authenticate"]
        meta = client.get("/.well-known/oauth-authorization-server").json()
        assert meta["authorization_endpoint"] == f"{serve.BASE_URL}/authorize"

        assert client.get("/mcp/nope").status_code == 404


def test_health_check_uses_the_hub_without_upstream_access():
    with hub_client() as client:
        response = client.get("/healthz")
        assert response.status_code == 200
        assert response.text == "OK"


@pytest.mark.parametrize("path", ["/mcp/web", "/register", "/token", "/revoke"])
def test_hub_rejects_oversized_request_bodies(path):
    body = b" " * (DEFAULT_MAX_REQUEST_BODY_SIZE + 1)
    with hub_client() as client:
        assert client.post(path, content=body, headers=HEADERS).status_code == 413


def test_hub_is_stateless_and_logs_rejections(caplog):
    """No session ids, so requests after a restart still work; rejected
    requests log why."""
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    with hub_client(["web"]) as client:
        resp = client.post("/mcp/web", json=INIT, headers=HEADERS)
        assert "mcp-session-id" not in resp.headers
        stale = HEADERS | {"mcp-session-id": "from-before-restart"}
        resp = client.post("/mcp/web", json=call, headers=stale)
        assert resp.status_code == 200 and "search_web" in resp.text

        resp = client.post("/mcp/web", json=call, headers={"Accept": "text/plain"})
        assert resp.status_code == 406
    assert "POST /mcp/web -> 406: " in caplog.text


def test_event_stream_is_refused_so_shutdown_is_not_blocked():
    """Stateless servers have nothing to push; a held-open GET stream would
    make Ctrl+C wait forever."""
    with hub_client(["web"]) as client:
        resp = client.get("/mcp/web", headers={"Accept": "text/event-stream"})
        assert resp.status_code == 405 and "POST" in resp.headers["allow"]
        assert client.post("/mcp/web", json=INIT, headers=HEADERS).status_code == 200


def test_unknown_arguments_list_the_valid_ones():
    """A model with an outdated tool list learns the real argument names."""
    call = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {
            "name": "search_web",
            "arguments": {"query": "x", "exclude_ids": ["1"]},
        },
    }
    with hub_client(["web"]) as client:
        client.post("/mcp/web", json=INIT, headers=HEADERS)
        resp = client.post("/mcp/web", json=call, headers=HEADERS)
    assert '"isError":true' in resp.text
    assert "unknown_arguments" in resp.text and "exclude_ids" in resp.text
    assert "max_results" in resp.text  # a valid argument is listed


def test_every_tool_declares_approval_hints():
    for name in serve.server_names():
        tools = asyncio.run(serve.load_server(name).get_tools())
        for tool in tools.values():
            hints = tool.annotations
            assert hints and hints.readOnlyHint is not None, f"{name}.{tool.name}"
            if not hints.readOnlyHint:
                assert hints.destructiveHint is not None, f"{name}.{tool.name}"


def test_permissions_merge_into_claude_settings(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {
                "model": "opus",
                "permissions": {
                    "allow": ["Bash(git status)", "mcp__web__stale_tool"],
                    "deny": ["mcp__plexamp__music_play"],
                },
            }
        )
    )
    serve.write_permissions(["plexamp", "web"], path)
    settings = json.loads(path.read_text())
    allow, ask = settings["permissions"]["allow"], settings["permissions"]["ask"]

    assert settings["model"] == "opus"
    assert settings["permissions"]["deny"] == ["mcp__plexamp__music_play"]
    assert "Bash(git status)" in allow and "mcp__web__stale_tool" not in allow
    assert {"mcp__plexamp__music_search", "mcp__web__search_web"} <= set(allow)
    assert {"mcp__plexamp__music_delete_playlist", "mcp__web__http_request"} <= set(ask)
    assert "mcp__plexamp__music_create_playlist" not in allow + ask  # default prompt
