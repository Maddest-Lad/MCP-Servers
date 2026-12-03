# MCP Servers

A collection of small [FastMCP](https://gofastmcp.com) servers. They all run from one local process at `http://127.0.0.1:8080/mcp/<name>`.

| Server | What it does |
|---|---|
| `web` | Web search (DuckDuckGo), fetch pages as HTML/markdown, extract links, search within pages, raw HTTP requests |
| `youtube` | Inspect videos with yt-dlp, download best audio as tagged FLAC (cover art embedded), set FLAC tags |
| `plexamp` | Music-only Plex control: search, sonic similarity, stations, audio/smart playlists, play queues, Plexamp player control, play history and "Wrapped"-style listening stats, cover art. See [docs/plexamp-mcp-spec.md](docs/plexamp-mcp-spec.md) |

## Setup

Requires Python 3.10+ and [uv](https://github.com/astral-sh/uv). `youtube` also needs `ffmpeg` on your PATH.

```bash
make dev      # install dependencies
make run      # serve everything on http://127.0.0.1:8080/mcp/<name>
make config   # write configs/claude_desktop_config.json and print the commands below
```

**Claude Desktop** only launches stdio servers. Merge `configs/claude_desktop_config.json` into its `mcpServers`: each entry runs `npx -y mcp-remote <url>`, which bridges to the hub and opens the browser for plexamp sign-in. This needs Node.js.

**Claude Code** connects over HTTP directly:

```bash
claude mcp add --transport http web     http://127.0.0.1:8080/mcp/web
claude mcp add --transport http youtube http://127.0.0.1:8080/mcp/youtube
claude mcp add --transport http plexamp http://127.0.0.1:8080/mcp/plexamp
```

**Tool approvals:** `make config` also updates `~/.claude/settings.json`. Read-only tools (search, get, list) are always allowed, destructive ones (delete, remove, `http_request`) always ask, and everything else uses the normal prompt. The classification comes from each tool's MCP annotations, which Claude Desktop also sees.

**plexamp sign-in:** open `/mcp` → **plexamp** → **Authenticate**, then approve on the Plex page that opens. The sign-in is saved in `~/.plexamp-mcp/auth.json`, so it survives restarts. You can revoke it any time under Plex → *Authorized Devices* ("plexamp-mcp").

**Keep it running:** clients don't start HTTP servers themselves. To start it automatically, add a Task Scheduler task that runs at log on: program `uv`, arguments `run -m src.serve`, start in the repo folder.

## Configuration

Settings come from environment variables or `.env`. Everything is optional; see [.env.template](.env.template).

## Development

```bash
make test                                  # pytest
make fix                                   # black + ruff
uv run fastmcp dev src/<server>/server.py  # MCP Inspector for one server
```

Adding a server is covered in [CLAUDE.md](CLAUDE.md).

## Notes

- `web` has **no network restrictions**; it can reach any URL. It still caps response size and redirects.
- The hub listens on `127.0.0.1` only. Only `plexamp` requires sign-in, so don't expose the port to your network.
- `plexamp` returns Plex file paths exactly as the server reports them. It only acts on music libraries.
