# MCP Servers

A collection of small [FastMCP](https://gofastmcp.com) servers. They all run from one local process at `http://127.0.0.1:8080/mcp/<name>`.

| Server | What it does |
|---|---|
| `web` | Web search (DuckDuckGo), fetch pages as HTML/markdown, extract links, search within pages, raw HTTP requests |
| `youtube` | Inspect videos with yt-dlp, download best audio as tagged FLAC (cover art embedded), set FLAC tags |
| `plexamp` | Music-only Plex control: search, sonic similarity, stations, audio/smart playlists, play queues, Plexamp player control, play history and "Wrapped"-style listening stats, cover art. See [docs/plexamp-mcp-spec.md](docs/plexamp-mcp-spec.md) |

## Run in Docker on Windows

Use Docker Desktop in Linux container mode with Docker Engine 28 or later. Check
the engine version with `docker version`. Compose publishes the MCP ports on
`127.0.0.1` so clients connect from this PC.

1. Stop the manual hub and any scheduled task that would restart it. Back up the
   directory containing `auth.json` before the first container run. By default,
   Compose mounts `%USERPROFILE%\.plexamp-mcp`. Set `MCP_PLEX_AUTH_DIR` in `.env`
   if your Plex auth directory lives elsewhere. The container uses the file name
   `auth.json` inside that directory.
2. Set `MCP_DOWNLOAD_DIR` in `.env` to choose a host download directory. It
   defaults to `downloads` in the repo. The tools see that directory as
   `/downloads`. Use paths inside `/downloads` if you pass an output or FLAC
   path explicitly. Compose runs as UID `10001` and needs write access to
   both mounted directories.
3. Set `PLEX_TIMEZONE` to the timezone you want for reports, such as
   `America/Los_Angeles`. Compose defaults to UTC. Its Plex client identifier
   uses the Windows computer name by default. Set `PLEX_CLIENT_ID` if you
   want to keep a specific identity across machines.
4. Start the service and check its health. The image includes FFmpeg, Deno,
   and the EJS components used by the locked yt-dlp release.

```powershell
docker compose up --build -d
docker compose ps
Invoke-RestMethod http://127.0.0.1:8080/healthz
```

The client URLs below work for both Docker and manual runs. Enable **Start
Docker Desktop when you sign in to your computer** in Docker Desktop settings
to restart the service after sign-in.

Test web access and browser-based Plex sign-in from your MCP client. If you
cast to Plexamp, choose a Plex server address that both the container and your
players can reach, and confirm playback. Check that a YouTube download lands
in the host folder with its FLAC tags and cover art. Recreate the service with
`docker compose up -d --force-recreate` and verify that the Plex sign-in still
works. MCP clients with grants from before the grant format change need to
authorize once. The existing Plex credentials and client registrations stay
in the auth file.

Use `docker compose logs -f mcp` to follow logs and `docker compose up --build -d`
to rebuild and start after an update. To stop, run `docker compose stop`.
Stopping during a download can leave a `.part` file in the download folder.
Inspect the output before retrying, especially if FFmpeg was converting the
audio at shutdown.

To return to manual runs, stop Compose first. Restore the auth directory
backup if the manual version needs the previous auth format, then launch
the manual hub on the same URL.

## Run manually

Requires Python 3.10+ and [uv](https://github.com/astral-sh/uv). For YouTube,
put `ffmpeg`, `ffprobe`, and a supported version of [Deno](https://github.com/yt-dlp/yt-dlp/wiki/ejs)
on your PATH.

```bash
make dev      # install dependencies
make run      # serve everything on http://127.0.0.1:8080/mcp/<name>
make config   # write configs/claude_desktop_config.json and print the commands below
```

On PowerShell, the manual start command is `uv run -m src.serve`.

## Connect MCP clients

**Claude Desktop** only launches stdio servers. Merge `configs/claude_desktop_config.json` into its `mcpServers`: each entry runs `npx -y mcp-remote <url>`, which bridges to the hub and opens the browser for plexamp sign-in. This needs Node.js.

**Claude Code** connects over HTTP directly:

```bash
claude mcp add --transport http web     http://127.0.0.1:8080/mcp/web
claude mcp add --transport http youtube http://127.0.0.1:8080/mcp/youtube
claude mcp add --transport http plexamp http://127.0.0.1:8080/mcp/plexamp
```

**Tool approvals:** `make config` also updates `~/.claude/settings.json`. Read-only tools (search, get, list) are always allowed, destructive ones (delete, remove, `http_request`) always ask, and everything else uses the normal prompt. The classification comes from each tool's MCP annotations, which Claude Desktop also sees.

**plexamp sign-in:** open `/mcp` → **plexamp** → **Authenticate**, then approve on the Plex page that opens. The sign-in is saved in `~/.plexamp-mcp/auth.json`, so it survives restarts. You can revoke it any time under Plex → *Authorized Devices* ("plexamp-mcp").

## Configuration

Settings come from environment variables or `.env`. See [.env.template](.env.template).
`MCP_HOST` and `MCP_PORT` configure the listener. `MCP_PUBLIC_URL` controls the
accepted Host and Origin, generated client URLs, and OAuth redirects.

## Development

```bash
make test                                  # pytest
make fix                                   # black + ruff
uv run fastmcp dev src/<server>/server.py  # MCP Inspector for one server
```

Adding a server is covered in [CLAUDE.md](CLAUDE.md).

## Notes

- `web` has **no network restrictions**; it can reach any URL. It still caps response size and redirects.
- The manual hub defaults to `127.0.0.1`. Compose uses loopback publishing on
  the host. The `web` and `youtube` MCP endpoints are intended for local clients.
- `plexamp` returns Plex file paths exactly as the server reports them. It only acts on music libraries.
- Plex provides measured listening minutes for matching whole-day totals.
  Reports with library filters, exclusions, or partial days show track-duration
  estimates and explain why measured minutes are unavailable.
