"""Play history and listening stats against a fake PMS (local time)."""

from __future__ import annotations

import json
from datetime import datetime

import httpx
import pytest
from zoneinfo import ZoneInfo

from src.plexamp import auth, server, stats
from src.plexamp.helpers import PlexError
from tests.plexamp.conftest import mc, track


@pytest.fixture(autouse=True)
def use_system_timezone(monkeypatch):
    monkeypatch.setattr(stats, "REPORT_TIMEZONE", None)


def ts(*args) -> int:
    return int(datetime(*args).timestamp())


def play(rk, when, artist_id, album_id, artist, album, device=90, account=1):
    return {
        "historyKey": f"/status/sessions/history/{rk}{when}",
        "key": f"/library/metadata/{rk}",
        "ratingKey": str(rk),
        "librarySectionID": "1",
        "parentKey": f"/library/metadata/{album_id}",
        "grandparentKey": f"/library/metadata/{artist_id}",
        "title": f"Track {rk}",
        "parentTitle": album,
        "grandparentTitle": artist,
        "type": "track",
        "viewedAt": when,
        "accountID": account,
        "deviceID": device,
    }


def a(rk, when, **kw):
    return play(rk, when, 100, 200, "Circle A", "Album A", **kw)


def b(rk, when, **kw):
    return play(rk, when, 101, 201, "Circle B", "Album B", **kw)


# Oldest first; PMS returns them newest first.
PLAYS = [
    a(1, ts(2026, 3, 1, 9, 0)),
    a(1, ts(2026, 3, 1, 22, 0), device=99),
    a(2, ts(2026, 3, 2, 9, 30)),
    a(1, ts(2026, 3, 3, 10, 0)),
    b(3, ts(2026, 3, 3, 10, 5)),
    a(1, ts(2026, 3, 3, 23, 0)),
    b(3, ts(2026, 3, 5, 12, 0)),
    {"type": "episode", "librarySectionID": "5", "viewedAt": ts(2026, 3, 4)},
]


@pytest.fixture
def history(fake, monkeypatch):
    monkeypatch.setattr(auth, "load", lambda: {"plex": {"username": "samhar30"}})
    fake.routes[("GET", "/accounts")] = mc(
        Account=[
            {"id": 0, "name": ""},
            {"id": 1, "name": "samhar30"},
            {"id": 72, "name": "Friend"},
        ]
    )
    fake.routes[("GET", "/devices")] = mc(
        Device=[
            {"id": 90, "name": "Rime", "platform": "Windows"},
            {"id": 99, "name": "iPhone", "platform": "iOS"},
        ]
    )

    def history_route(request):
        params = request.url.params
        if "metadataItemID" in params:  # "played before?" checks
            seen = {"100": 5, "101": 0}[params["metadataItemID"]]
            return httpx.Response(200, json=mc(size=0, totalSize=seen))
        section = params.get("librarySectionID")
        newest = [p for p in PLAYS[::-1] if p["librarySectionID"] == section]
        start = int(request.headers.get("X-Plex-Container-Start", 0))
        size = int(request.headers.get("X-Plex-Container-Size", len(newest)))
        return httpx.Response(
            200,
            json=mc(totalSize=len(newest), Metadata=newest[start : start + size]),
        )

    fake.routes[("GET", stats.HISTORY_PATH)] = history_route
    fake.routes[("GET", "/library/metadata/1")] = mc(
        Metadata=[track(1, "Track 1", "Circle A", duration=180000)]
    )
    fake.routes[("GET", "/library/metadata/2")] = mc(
        Metadata=[
            track(2, "Track 2", "Circle A", duration=240000, originalTitle="X feat. Y")
        ]
    )
    # Track 3 and album 201 were deleted; artist 101 still has a genre.
    fake.routes[("GET", "/library/metadata/200")] = mc(
        Metadata=[{"ratingKey": "200", "type": "album", "Genre": [{"tag": "Touhou"}]}]
    )
    fake.routes[("GET", "/library/metadata/100")] = mc(
        Metadata=[{"ratingKey": "100", "type": "artist"}]
    )
    fake.routes[("GET", "/library/metadata/101")] = mc(
        Metadata=[{"ratingKey": "101", "type": "artist", "Genre": [{"tag": "Chip"}]}]
    )
    fake.routes[("GET", "/statistics/media")] = mc(
        totalSize=5,
        StatisticsMedia=[
            {"accountID": 1, "metadataType": 10, "at": ts(2026, 3, 1), "duration": 600},
            {"accountID": 1, "metadataType": 10, "at": ts(2026, 3, 3), "duration": 300},
            {"accountID": 72, "metadataType": 10, "at": ts(2026, 3, 1), "duration": 9},
            {"accountID": 1, "metadataType": 4, "at": ts(2026, 3, 1), "duration": 9},
            {"accountID": 1, "metadataType": 10, "at": ts(2026, 2, 1), "duration": 9},
        ],
    )
    return fake


async def expect(code, coro):
    with pytest.raises(PlexError) as err:
        await coro
    assert err.value.code == code, str(err.value)
    return json.loads(str(err.value))


# ---------- Ranges ----------

NOW = datetime(2026, 12, 2, 22, 0)


@pytest.mark.parametrize(
    ("period", "since", "until"),
    [
        ("7d", datetime(2026, 11, 25, 22, 0), NOW),
        ("2w", datetime(2026, 11, 18, 22, 0), NOW),
        ("1y", datetime(2025, 12, 2, 22, 0), NOW),
        ("2026", datetime(2026, 1, 1), datetime(2027, 1, 1)),
        ("2026-12", datetime(2026, 12, 1), datetime(2027, 1, 1)),
        ("2026-02", datetime(2026, 2, 1), datetime(2026, 3, 1)),
        ("2026-12-02", datetime(2026, 12, 2), datetime(2026, 12, 3)),
    ],
)
def test_parse_range(period, since, until):
    rng = stats.parse_range(period, now=NOW)
    assert (rng["since"], rng["until"]) == (
        int(since.timestamp()),
        int(until.timestamp()),
    )


def test_parse_range_edges():
    assert stats.parse_range("all", now=NOW)["since"] is None
    month_end = datetime(2026, 3, 31, 12, 0)
    assert stats.parse_range("1m", now=month_end)["since"] == ts(2026, 2, 28, 12, 0)
    rng = stats.parse_range(None, since="2026-06-01", now=NOW)
    assert (rng["since"], rng["until"]) == (ts(2026, 6, 1), int(NOW.timestamp()))
    for bad in (
        lambda: stats.parse_range("7d", since="2026-01-01"),
        lambda: stats.parse_range("yesterday"),
        lambda: stats.parse_range(None, since="2026-02-01", until="2026-01-01"),
        lambda: stats.parse_range(None, since="soon"),
        lambda: stats.parse_range("2026-02-30"),
    ):
        with pytest.raises(PlexError) as err:
            bad()
        assert err.value.code == "unsupported"


@pytest.mark.parametrize(
    ("day", "next_day", "hours"),
    [
        ("2026-03-08", "2026-03-09T00:00:00-07:00", 23),
        ("2026-11-01", "2026-11-02T00:00:00-08:00", 25),
    ],
)
def test_calendar_day_ends_at_local_midnight(monkeypatch, day, next_day, hours):
    monkeypatch.setattr(stats, "REPORT_TIMEZONE", ZoneInfo("America/Los_Angeles"))
    rng = stats.parse_range(day)
    assert stats.range_view(rng)["until"] == next_day
    assert rng["until"] - rng["since"] == hours * 3600
    assert stats._days_in(rng, []) == 1


# ---------- History ----------


async def test_play_history_params_and_views(history):
    result = await server.music_play_history.fn(
        period="2026-03", section_id="1", limit=2, start=1
    )
    sent = history.sent("GET", stats.HISTORY_PATH)[-1]
    params = sent.url.params
    assert params["viewedAt>"] == str(ts(2026, 3, 1) - 1)  # PMS ignores >=
    assert params["viewedAt<"] == str(ts(2026, 4, 1))
    assert "viewedAt>=" not in params
    assert params["accountID"] == "1" and params["librarySectionID"] == "1"
    assert sent.headers["X-Plex-Container-Start"] == "1"

    assert result["total"] == 7 and result["truncated"]
    first = result["items"][0]
    assert first["track"] == {  # second newest play (start=1)
        "id": "1",
        "title": "Track 1",
        "artist": "Circle A",
        "artist_id": "100",
        "album": "Album A",
        "album_id": "200",
    }
    assert first["device"] == "Rime" and first["platform"] == "Windows"
    assert first["played_at"].startswith("2026-03-03T23:00")
    assert "account" not in first


async def test_play_history_accounts(history):
    for account, expected in (("Friend", "72"), ("72", "72"), (None, "1")):
        await server.music_play_history.fn(account=account, section_id="1")
        params = history.sent("GET", stats.HISTORY_PATH)[-1].url.params
        assert params["accountID"] == expected

    result = await server.music_play_history.fn(account="all", section_id="1")
    params = history.sent("GET", stats.HISTORY_PATH)[-1].url.params
    assert "accountID" not in params
    assert result["items"][0]["account"] == "samhar30"  # named when mixed

    await server.music_play_history.fn(id="100", section_id="1")
    params = history.sent("GET", stats.HISTORY_PATH)[-1].url.params
    assert params["metadataItemID"] == "100"

    body = await expect(
        "not_found", server.music_play_history.fn(account="nobody", section_id="1")
    )
    assert [a["name"] for a in body["details"]["accounts"]] == ["samhar30", "Friend"]


async def test_account_defaults_to_owner_without_stored_username(history, monkeypatch):
    monkeypatch.setattr(auth, "load", lambda: {})
    accounts = (await server.music_list_accounts.fn())["accounts"]
    assert accounts == [
        {"id": 1, "name": "samhar30", "is_me": True},
        {"id": 72, "name": "Friend", "is_me": False},
    ]


# ---------- Stats ----------


async def test_listening_stats_report(history):
    report = await server.music_listening_stats.fn(period="2026-03", top=5)
    assert report["range"]["label"] == "2026-03"
    assert report["totals"] == {
        "plays": 7,
        "estimated_minutes": 16.0,  # 4 x 3min + 1 x 4min; track 3 is deleted
        "unique_tracks": 3,
        "unique_albums": 2,
        "unique_artists": 2,
        "active_days": 4,
        "listening_minutes": 15.0,  # only account 1's track buckets in range
        "days": 31,
    }
    assert report["missing_items"] == 2

    assert [(t["id"], t["plays"], t["minutes"]) for t in report["top_tracks"]] == [
        ("1", 4, 12.0),
        ("3", 2, 0.0),
        ("2", 1, 4.0),
    ]
    assert report["top_tracks"][2]["artist"] == "X feat. Y"  # credited artist
    assert report["top_artists"][0] == {
        "id": "100",
        "name": "Circle A",  # album artist, with a stable id
        "plays": 5,
        "minutes": 16.0,
        "unique_tracks": 2,
    }
    assert report["top_albums"][1]["id"] == "201"
    assert report["top_genres"] == [
        {"genre": "Touhou", "plays": 5},
        {"genre": "Chip", "plays": 2},  # album gone: falls back to the artist
    ]

    assert report["by_hour"][9] == 2 and report["by_hour"][23] == 1
    assert sum(report["by_hour"]) == 7
    assert report["by_weekday"] == {
        "Mon": 1,
        "Tue": 3,
        "Wed": 0,
        "Thu": 1,
        "Fri": 0,
        "Sat": 0,
        "Sun": 2,
    }
    assert report["by_month"] == {
        "2026-03": {"plays": 7, "estimated_minutes": 16.0, "minutes": 15.0}
    }
    assert report["listening_minutes_unavailable_reason"] is None
    assert report["peak_day"] == {"date": "2026-03-03", "plays": 3}
    assert report["longest_streak"] == {
        "days": 3,
        "start": "2026-03-01",
        "end": "2026-03-03",
    }
    assert report["devices"] == [
        {"name": "Rime", "platform": "Windows", "plays": 6},
        {"name": "iPhone", "platform": "iOS", "plays": 1},
    ]
    assert report["first_play"]["played_at"].startswith("2026-03-01T09:00")
    assert report["last_play"]["track"]["id"] == "3"
    assert report["new_artists"] == [{"id": "101", "name": "Circle B", "plays": 2}]

    # Metadata is fetched in batches and cached across reports.
    batched = [
        c for c in history.sent("GET", "/library/metadata/") if "," in c.url.path
    ]
    assert len(batched) == 2
    await server.music_listening_stats.fn(period="2026-03")
    assert (
        len([c for c in history.sent("GET", "/library/metadata/") if "," in c.url.path])
        == 2
    )


async def test_all_time_stats_skip_new_artists(history):
    report = await server.music_listening_stats.fn(until="2026-04-01")
    assert report["new_artists"] is None
    assert not [
        c
        for c in history.sent("GET", stats.HISTORY_PATH)
        if "metadataItemID" in c.url.params
    ]
    assert report["totals"]["listening_minutes"] == 15.2  # all account-1 track rows


async def test_selected_empty_library_excludes_server_wide_minutes(history):
    report = await server.music_listening_stats.fn(period="2026-03", section_id="2")
    assert report["totals"]["plays"] == 0
    assert report["totals"]["estimated_minutes"] == 0
    assert report["totals"]["listening_minutes"] is None
    assert report["listening_minutes_unavailable_reason"] == "library_filter"
    assert not history.sent("GET", "/statistics/media")


async def test_partial_days_report_estimates_at_both_levels(history):
    report = await server.music_listening_stats.fn(
        since="2026-03-01T08:00", until="2026-03-05T13:00"
    )
    assert report["totals"]["listening_minutes"] is None
    assert report["listening_minutes_unavailable_reason"] == "partial_day"
    assert report["by_month"]["2026-03"] == {
        "plays": 7, "estimated_minutes": 16.0, "minutes": None
    }
    assert not history.sent("GET", "/statistics/media")


async def test_server_buckets_must_align_with_report_days(history):
    history.routes[("GET", "/statistics/media")] = mc(
        totalSize=1,
        StatisticsMedia=[
            {"accountID": 1, "metadataType": 10, "at": ts(2026, 3, 1, 5), "duration": 600},
        ],
    )
    report = await server.music_listening_stats.fn(period="2026-03")
    assert report["totals"]["listening_minutes"] is None
    assert report["listening_minutes_unavailable_reason"] == "daily_bucket_timezone"


def test_deleted_items_are_grouped_by_title():
    """History of deleted items has titles but no keys: reuse a live item's id
    when the names match (re-added album), else group by title without an id."""

    def gone(title, album, artist, when):
        p = play(0, when, 0, 0, artist, album)
        for k in ("key", "ratingKey", "parentKey", "grandparentKey"):
            del p[k]
        return p | {"title": title}

    plays = [
        gone("Track 2", "Album A", "Circle A", ts(2026, 3, 4)),
        gone("Lost", "Album C", "Circle C", ts(2026, 3, 3)),
        gone("Lost", "Album C", "Circle C", ts(2026, 3, 2)),
        a(2, ts(2026, 3, 1)),
    ]
    tracks = {"2": {"ratingKey": "2", "duration": 60000}}
    report = stats.aggregate(plays, tracks, {}, {}, top=5)
    assert [(t.get("id"), t["title"], t["plays"]) for t in report["top_tracks"]] == [
        ("2", "Track 2", 2),  # ties break on minutes; deleted tracks have none
        (None, "Lost", 2),
    ]
    assert [(r.get("id"), r["name"]) for r in report["top_artists"]] == [
        ("100", "Circle A"),
        (None, "Circle C"),
    ]
    assert report["totals"]["estimated_minutes"] == 2.0
    assert report["missing_items"] == 2
    assert stats.artist_ranking(plays) == [
        {"id": "100", "name": "Circle A", "plays": 2}
    ]
    assert "id" not in report["last_play"]["track"]


# ---------- Review fixes ----------


async def test_invalid_utf8_does_not_empty_a_page(fake):
    """A mis-encoded title in history must not make PMS pages look empty."""
    body = (
        b'{"MediaContainer":{"totalSize":1,'
        b'"Metadata":[{"title":"Bad \xeb\xe0 Ver."}]}}'
    )
    fake.routes[("GET", "/raw")] = lambda request: httpx.Response(200, content=body)
    data = await server.plex.request("GET", "/raw")
    assert data["Metadata"][0]["title"].startswith("Bad ")


async def test_check_music_is_batched(fake):
    fake.routes[("GET", "/library/metadata/10")] = mc(Metadata=[track(10, "A")])
    fake.routes[("GET", "/library/metadata/11")] = mc(Metadata=[track(11, "B")])
    items = await server.plex.check_music(["10", "11"])
    assert [i["ratingKey"] for i in items] == ["10", "11"]
    assert [c.url.path for c in fake.sent("GET", "/library/metadata/")] == [
        "/library/metadata/10,11"
    ]
    body = await expect("not_found", server.plex.check_music(["10", "12"]))
    assert body["details"]["missing"] == ["12"]
    fake.routes[("GET", "/library/metadata/13")] = mc(
        Metadata=[{"ratingKey": "13", "type": "movie", "librarySectionID": 3}]
    )
    await expect("not_music", server.plex.check_music(["10", "13"]))


async def test_move_playlist_item_rejects_video_playlist(fake):
    fake.routes[("GET", "/playlists/8")] = mc(
        Metadata=[{"ratingKey": "8", "type": "playlist", "playlistType": "video"}]
    )
    await expect("not_music", server.music_move_playlist_item.fn("8", "1"))
    assert not fake.sent("PUT", "/playlists")


def test_track_summary_names_the_album_artist():
    from src.plexamp.helpers import item_summary

    s = item_summary(
        track(1, "T", "Circle", originalTitle="X feat. Y", viewCount=3, lastViewedAt=9)
    )
    assert (s["artist"], s["album_artist"]) == ("X feat. Y", "Circle")
    assert (s["play_count"], s["last_played_at"]) == (3, 9)
    assert "album_artist" not in item_summary(track(2, "T", "Circle"))


# ---------- Exclusions ----------


@pytest.fixture
def playlists(history, monkeypatch):
    monkeypatch.setattr(stats, "PLAYLIST_PAGE", 1)  # force paging
    history.routes[("GET", "/playlists")] = mc(
        Metadata=[
            {"ratingKey": "7", "title": "Relaxing Sleep", "playlistType": "audio"},
            {"ratingKey": "6", "title": "Relaxing Sleep!", "playlistType": "audio"},
            {"ratingKey": "10", "title": "Night 😴", "playlistType": "audio"},
            {"ratingKey": "8", "title": "Dup", "playlistType": "audio"},
            {"ratingKey": "9", "title": "dup", "playlistType": "audio"},
        ]
    )
    history.routes[("GET", "/playlists/7")] = mc(
        Metadata=[
            {"ratingKey": "7", "title": "Relaxing Sleep", "playlistType": "audio"}
        ]
    )
    history.routes[("GET", "/playlists/5")] = mc(
        Metadata=[{"ratingKey": "5", "title": "Films", "playlistType": "video"}]
    )
    sleep = [track(1, "Track 1"), track(2, "Track 2")]

    def items(request):
        start = int(request.headers["X-Plex-Container-Start"])
        size = int(request.headers["X-Plex-Container-Size"])
        page = sleep[start : start + size]
        return httpx.Response(200, json=mc(totalSize=len(sleep), Metadata=page))

    history.routes[("GET", "/playlists/7/items")] = items
    return history


async def test_exclude_album_recomputes_everything(history):
    report = await server.music_listening_stats.fn(period="2026-03", exclude=["200"])
    assert report["totals"]["plays"] == 2
    assert report["totals"]["listening_minutes"] is None
    assert report["listening_minutes_unavailable_reason"] == "exclusions"
    assert report["by_month"]["2026-03"] == {
        "plays": 2, "estimated_minutes": 0.0, "minutes": None
    }
    assert [t["id"] for t in report["top_tracks"]] == ["3"]
    assert [a["id"] for a in report["top_artists"]] == ["101"]
    assert sum(report["by_hour"]) == 2 and report["by_weekday"]["Tue"] == 1
    assert report["new_artists"] == [{"id": "101", "name": "Circle B", "plays": 2}]
    assert report["excluded"] == {
        "plays": 5,
        "estimated_minutes": 16.0,
        "ids": ["200"],
        "playlists": [],
    }


async def test_exclude_track_and_artist(history):
    report = await server.music_listening_stats.fn(period="2026-03", exclude=["2"])
    assert report["totals"]["plays"] == 6
    assert report["totals"]["estimated_minutes"] == 12.0
    assert report["totals"]["listening_minutes"] is None
    report = await server.music_listening_stats.fn(period="2026-03", exclude=["101"])
    assert [a["id"] for a in report["top_artists"]] == ["100"]
    assert report["excluded"]["plays"] == 2


async def test_no_exclusions_reports_null(history):
    report = await server.music_listening_stats.fn(period="2026-03")
    assert report["excluded"] is None


async def test_exclude_playlists_by_title_and_id(playlists):
    for ref in ("relaxing sleep", "7"):
        report = await server.music_listening_stats.fn(
            period="2026-03", exclude_playlists=[ref]
        )
        assert report["totals"]["plays"] == 2
        assert report["excluded"]["playlists"] == [
            {"id": "7", "title": "Relaxing Sleep", "tracks": 2}
        ]
    assert len(playlists.sent("GET", "/playlists/7/items")) >= 2  # paged

    # Emoji and punctuation are ignored when no title matches exactly.
    found = await stats._find_playlist(server.plex, "night")
    assert found["ratingKey"] == "10"
    assert (await stats._find_playlist(server.plex, "Relaxing Sleep"))[
        "ratingKey"
    ] == "7"

    body = await expect(
        "not_found",
        server.music_listening_stats.fn(exclude_playlists=["Relaxing Guitar"]),
    )
    assert "Relaxing Sleep" in [p["title"] for p in body["details"]["playlists"]]
    body = await expect(
        "ambiguous", server.music_listening_stats.fn(exclude_playlists=["DUP"])
    )
    assert {c["id"] for c in body["details"]["candidates"]} == {"8", "9"}
    await expect("not_music", server.music_listening_stats.fn(exclude_playlists=["5"]))
