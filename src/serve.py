"""Serve every MCP server in src/ from one process at http://HOST:PORT/mcp/<name>.

    uv run -m src.serve          # start all servers
    uv run -m src.serve config   # client configs + Claude Code permission rules

A server is any `src/<name>/server.py` exposing `mcp = FastMCP(...)`. Each keeps
its own middleware/auth; requests are routed by exact path to the server that
owns it (its `/mcp/<name>` endpoint, plus any root routes such as OAuth).

Servers run stateless (no Mcp-Session-Id): a restart can't strand clients on a
dead session, which the MCP SDK answers with a 400 that clients don't recover from.
Stateless servers can't push notifications, so the optional GET event stream is
refused with 405 (as the spec allows); otherwise clients hold it open forever and
Ctrl+C waits on it.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from dotenv import load_dotenv
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.routing import Mount
from starlette.types import ASGIApp, Message, Receive, Scope, Send

load_dotenv()

MCP_HOST = os.getenv("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("MCP_PORT", "8080"))


def public_origin(host: str, port: int, configured: str | None) -> str:
    if host in {"0.0.0.0", "::"}:
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    error = (
        "MCP_PUBLIC_URL must be an HTTP(S) origin, for example http://127.0.0.1:8080"
    )
    try:
        url = urlsplit(configured or f"http://{host}:{port}")
        default_port = {"http": 80, "https": 443}[url.scheme]
        name, public_port = url.hostname, url.port
    except (KeyError, ValueError) as exc:
        raise ValueError(error) from exc
    if (
        not name
        or any(c.isspace() for c in url.netloc)
        or url.username is not None
        or url.path not in {"", "/"}
        or url.query
        or url.fragment
    ):
        raise ValueError(error)
    authority = f"[{name}]" if ":" in name else name
    if public_port is not None and public_port != default_port:
        authority = f"{authority}:{public_port}"
    return f"{url.scheme}://{authority}"


BASE_URL = public_origin(MCP_HOST, MCP_PORT, os.getenv("MCP_PUBLIC_URL"))

SRC = Path(__file__).parent
CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"
SHUTDOWN_GRACE = 3  # seconds in-flight requests get after Ctrl+C
logger = logging.getLogger(__name__)


def server_names() -> list[str]:
    return sorted(
        d.name
        for d in SRC.iterdir()
        if (d / "server.py").exists() and not d.name.startswith("_")
    )


def server_url(name: str) -> str:
    return f"{BASE_URL}/mcp/{name}"


def load_server(name: str):
    return importlib.import_module(f"src.{name}.server").mcp


def permission_rules(names: list[str]) -> dict[str, list[str]]:
    """Claude Code rules from tool annotations: read-only tools are allowed,
    destructive ones always ask (MCP default: non-read-only is destructive)."""
    rules: dict[str, list[str]] = {"allow": [], "ask": []}
    for name in names:
        for tool in asyncio.run(load_server(name).get_tools()).values():
            hints = tool.annotations
            rule = f"mcp__{name}__{tool.name}"
            if hints and hints.readOnlyHint:
                rules["allow"].append(rule)
            elif not hints or hints.destructiveHint is not False:
                rules["ask"].append(rule)
    return rules


def write_permissions(names: list[str], path: Path = CLAUDE_SETTINGS) -> dict:
    """Replace this repo's mcp__<server>__ rules in Claude Code settings,
    leaving every other setting and rule untouched."""
    settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    perms = settings.setdefault("permissions", {})
    ours = tuple(f"mcp__{n}__" for n in names)
    rules = permission_rules(names)
    for key, new in rules.items():
        perms[key] = [r for r in perms.get(key, []) if not r.startswith(ours)] + new
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    return rules


def log_errors(scope: Scope, send: Send) -> Send:
    """Wrap `send` to log the body of 4xx/5xx responses (uvicorn only logs the
    status, which hides why a client's request was rejected)."""
    status = 0

    async def wrapped(message: Message) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        elif message["type"] == "http.response.body" and status >= 400:
            body = message.get("body", b"").decode(errors="replace")[:500]
            logger.warning(
                "%s %s -> %d: %s", scope.get("method"), scope["path"], status, body
            )
        await send(message)

    return wrapped


class UnknownArguments(Middleware):
    """Answer unknown tool arguments with the valid ones.

    Clients cache tool lists, so after a server update a model may call a tool
    with outdated or guessed argument names. A bare validation error doesn't
    say what to use instead; this one does, and suggests refreshing.
    """

    def __init__(self, server):
        self.server = server

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        tool = (await self.server.get_tools()).get(context.message.name)
        if tool is not None:
            valid = sorted(tool.parameters.get("properties", {}))
            unknown = sorted(set(context.message.arguments or {}) - set(valid))
            if unknown:
                raise ToolError(
                    json.dumps(
                        {
                            "code": "unknown_arguments",
                            "message": f"{tool.name} has no argument "
                            f"{', '.join(unknown)}. Use only the valid arguments; "
                            "if they differ from your tool list, it is outdated "
                            "(the server was updated): reconnect to refresh it.",
                            "details": {"unknown": unknown, "valid": valid},
                        }
                    )
                )
        return await call_next(context)


def with_middleware(server):
    if not any(isinstance(m, UnknownArguments) for m in server.middleware):
        server.add_middleware(UnknownArguments(server))
    return server


def build_app(names: list[str] | None = None) -> Starlette:
    apps: dict[str, Starlette] = {}
    owners: dict[str, ASGIApp] = {}
    for name in names or server_names():
        app = apps[name] = with_middleware(load_server(name)).http_app(
            path=f"/mcp/{name}", stateless_http=True
        )
        for route in app.routes:
            if route.path in owners:
                raise RuntimeError(f"Two servers both serve {route.path} ({name})")
            owners[route.path] = app

    endpoints = {f"/mcp/{name}" for name in apps}
    no_stream = PlainTextResponse(
        "No event stream: this server is stateless",
        status_code=405,
        headers={"Allow": "POST, DELETE"},
    )
    authority = urlsplit(BASE_URL).netloc

    async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        headers = Headers(scope=scope)
        hosts = headers.getlist("host")
        origins = headers.getlist("origin")
        if len(hosts) != 1 or hosts[0].lower() != authority:
            await PlainTextResponse("Invalid Host header", 421)(scope, receive, send)
            return
        if origins and origins != [BASE_URL]:
            await PlainTextResponse("Invalid Origin header", 403)(scope, receive, send)
            return
        path = scope["path"].rstrip("/") or "/"
        if path == "/healthz" and scope.get("method") in {"GET", "HEAD"}:
            await PlainTextResponse("OK")(scope, receive, send)
            return
        app = owners.get(path)
        if app is None:
            app = PlainTextResponse("Not Found", status_code=404)
        elif scope.get("method") == "GET" and path in endpoints:
            app = no_stream
        await app(scope, receive, log_errors(scope, send))

    @asynccontextmanager
    async def lifespan(_: Starlette):
        async with AsyncExitStack() as stack:
            for app in apps.values():
                await stack.enter_async_context(app.lifespan(app))
            yield

    return Starlette(routes=[Mount("", app=dispatch)], lifespan=lifespan)


def write_config() -> None:
    """Claude Desktop only launches stdio servers, so its entries bridge to the
    hub with mcp-remote (which also runs OAuth sign-in). Claude Code connects
    over HTTP directly."""
    names = server_names()
    out = SRC.parent / "configs" / "claude_desktop_config.json"
    out.parent.mkdir(exist_ok=True)
    servers = {
        n: {"command": "npx", "args": ["-y", "mcp-remote", server_url(n)]}
        for n in names
    }
    out.write_text(json.dumps({"mcpServers": servers}, indent=2))
    print(f"Claude Desktop: merge {out} into claude_desktop_config.json\n")
    print("Claude Code:")
    for n in names:
        print(f"  claude mcp add --transport http {n} {server_url(n)}")
    rules = write_permissions(names)
    print(
        f"\nClaude Code permissions ({CLAUDE_SETTINGS}): "
        f"{len(rules['allow'])} tools always allowed, {len(rules['ask'])} always ask"
    )


def main() -> None:
    if sys.argv[1:] == ["config"]:
        write_config()
        return
    logging.basicConfig(level=logging.INFO)
    app = build_app()
    for name in server_names():
        logger.info("serving %s", server_url(name))
    uvicorn.run(
        app,
        host=MCP_HOST,
        port=MCP_PORT,
        workers=1,
        timeout_graceful_shutdown=SHUTDOWN_GRACE,
    )


if __name__ == "__main__":
    main()
