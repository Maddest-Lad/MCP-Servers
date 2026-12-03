"""Fake PMS shared by the plexamp tests."""

from __future__ import annotations

import httpx
import pytest

from src.plexamp import helpers, server
from src.plexamp.helpers import PlexClient

METADATA = "/library/metadata/"


def track(rk, title, artist="Artist", section=1, **extra):
    return {
        "ratingKey": str(rk),
        "key": f"/library/metadata/{rk}",
        "type": "track",
        "title": title,
        "grandparentTitle": artist,
        "parentTitle": "Album",
        "librarySectionID": section,
        **extra,
    }


def mc(**kw):
    return {"MediaContainer": kw}


class FakePlex:
    """Routes (method, path) -> JSON (or callable); records every request."""

    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.routes = {
            ("GET", "/identity"): mc(machineIdentifier="mid"),
            ("GET", "/library/sections"): mc(
                Directory=[
                    {"key": "1", "type": "artist", "title": "Music"},
                    {"key": "2", "type": "artist", "title": "Classical", "uuid": "c-1"},
                    {"key": "3", "type": "movie", "title": "Movies"},
                ]
            ),
            ("GET", "/clients"): mc(Server=[]),
            ("GET", "/status/sessions"): mc(Metadata=[]),
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if request.method == "GET" and path.startswith(METADATA) and "," in path:
            return self._batch(path)
        route = self.routes.get((request.method, path))
        if callable(route):
            return route(request)
        if route is None:
            return httpx.Response(404)
        if isinstance(route, str):
            return httpx.Response(200, text=route)
        return httpx.Response(200, json=route)

    def _batch(self, path: str) -> httpx.Response:
        """/library/metadata/a,b,c merges the single-item routes; unknown
        (deleted) items are left out, as PMS does."""
        items = []
        for key in path[len(METADATA) :].split(","):
            route = self.routes.get(("GET", METADATA + key))
            if isinstance(route, dict):
                items += route["MediaContainer"].get("Metadata", [])
        if not items:
            return httpx.Response(404)
        return httpx.Response(200, json=mc(size=len(items), Metadata=items))

    def sent(self, method, path_prefix):
        return [
            c
            for c in self.calls
            if c.method == method and c.url.path.startswith(path_prefix)
        ]


@pytest.fixture
def fake(monkeypatch):
    fake = FakePlex()
    client = PlexClient(
        "http://pms.local:32400", "tok", transport=httpx.MockTransport(fake)
    )
    monkeypatch.setattr(server, "plex", client)
    monkeypatch.setattr(helpers, "PLEX_MUSIC_SECTIONS", set())  # ignore .env

    async def no_sleep(_):
        return None

    monkeypatch.setattr("src.plexamp.players.asyncio.sleep", no_sleep)
    return fake
