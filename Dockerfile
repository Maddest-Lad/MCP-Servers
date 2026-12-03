FROM ghcr.io/astral-sh/uv:0.8.0 AS uv
FROM denoland/deno:bin-2.9.8 AS deno
FROM python:3.12-slim-bookworm AS python-base

FROM python-base AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

FROM python-base
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 mcp \
    && useradd --uid 10001 --gid mcp --create-home mcp \
    && install -d -o mcp -g mcp /var/lib/mcp/plexamp /downloads

WORKDIR /app
COPY --from=deno /deno /usr/local/bin/deno
COPY --from=build /app/.venv /app/.venv
COPY src ./src
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER mcp
EXPOSE 8080
CMD ["/app/.venv/bin/python", "-m", "src.serve"]
