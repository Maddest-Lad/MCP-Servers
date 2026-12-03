"""Play history and listening statistics (the data behind Plex's Play History).

History entries carry ids, titles, viewedAt, accountID and deviceID but no
duration, so durations and genres come from batched metadata. Real playback
time comes from /statistics/media daily buckets. Times use PLEX_TIMEZONE or
the system timezone. Artists are album artists (grandparent).
"""

from __future__ import annotations

import asyncio
import calendar
import os
import re
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from zoneinfo import ZoneInfo

from src.plexamp.helpers import PlexClient, PlexError

HISTORY_PATH = "/status/sessions/history/all"
HISTORY_PAGE = 5000
TRACK_TYPE = 10  # metadataType of tracks in /statistics/media
DAILY = 3  # /statistics/media timespan with daily buckets
STATS_PAGE = 10000
PLAYLIST_PAGE = 1000
MAX_TOP = 100
NEW_ARTIST_CANDIDATES = 50
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_RELATIVE = re.compile(r"^(\d+)\s*([dwmy])$")
_TIMEZONE_NAME = os.getenv("PLEX_TIMEZONE", "").strip()
REPORT_TIMEZONE = ZoneInfo(_TIMEZONE_NAME) if _TIMEZONE_NAME else None


# ---------- Time ranges ----------


def _local(dt: datetime) -> datetime:
    """Interpret naive values in the reporting timezone."""
    if REPORT_TIMEZONE is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=REPORT_TIMEZONE)
    return dt.astimezone(REPORT_TIMEZONE)


def _at(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(REPORT_TIMEZONE)


def _midnight(day: date) -> datetime:
    return _local(datetime.combine(day, time.min))


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return _at(ts).isoformat(timespec="seconds")


def _months_back(d: datetime, months: int) -> datetime:
    year, month0 = divmod(d.year * 12 + d.month - 1 - months, 12)
    day = min(d.day, calendar.monthrange(year, month0 + 1)[1])
    return _local(d.replace(tzinfo=None, year=year, month=month0 + 1, day=day))


def _parse_when(value: str, name: str) -> datetime:
    try:
        return _local(datetime.fromisoformat(value))
    except ValueError:
        raise PlexError(
            "unsupported", f"{name} must be an ISO date or datetime, got '{value}'"
        )


def parse_range(
    period: str | None,
    since: str | None = None,
    until: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return {since, until (unix seconds, since None for all time), label}.

    period: "7d", "4w", "6m", "1y" (relative to now), "2026", "2026-11",
    "2026-12-02" (that whole year/month/day), or "all". Or pass since
    (inclusive) / until (exclusive) as ISO dates instead.
    """
    now = _local(now or datetime.now())
    if period and (since or until):
        raise PlexError("unsupported", "Pass either period or since/until, not both")
    start: datetime | None
    end = now
    if not period:
        start = _parse_when(since, "since") if since else None
        end = _parse_when(until, "until") if until else now
        label = (
            f"{start.date() if start else 'start'} to {end.date() if until else 'now'}"
        )
    elif period == "all":
        start, label = None, "all time"
    else:
        try:
            start, end, label = _period_bounds(period, now)
        except (ValueError, OverflowError) as exc:
            raise PlexError("unsupported", f"Invalid period '{period}'") from exc
    start_ts = int(start.timestamp()) if start is not None else None
    end_ts = int(end.timestamp())
    if start_ts is not None and start_ts >= end_ts:
        raise PlexError("unsupported", "The range is empty (since >= until)")
    return {"since": start_ts, "until": end_ts, "label": label}


def _period_bounds(period: str, now: datetime) -> tuple[datetime, datetime, str]:
    if match := _RELATIVE.fullmatch(period.strip().lower()):
        n, unit = int(match[1]), match[2]
        if unit in {"d", "w"}:
            days = n * (7 if unit == "w" else 1)
            start = _local(now.replace(tzinfo=None) - timedelta(days=days))
        else:
            start = _months_back(now, n * (12 if unit == "y" else 1))
        return start, now, f"last {period}"
    if re.fullmatch(r"\d{4}", period):
        year = int(period)
        return _midnight(date(year, 1, 1)), _midnight(date(year + 1, 1, 1)), period
    if re.fullmatch(r"\d{4}-\d{2}", period):
        year, month = map(int, period.split("-"))
        return (
            _midnight(date(year, month, 1)),
            _midnight(date(year + month // 12, month % 12 + 1, 1)),
            period,
        )
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", period):
        day = date.fromisoformat(period)
        return _midnight(day), _midnight(day + timedelta(days=1)), period
    raise PlexError(
        "unsupported",
        f"Unknown period '{period}'",
        examples=["7d", "4w", "6m", "1y", "2026", "2026-11", "2026-12-02", "all"],
    )


def range_view(rng: dict) -> dict:
    return {
        "since": _iso(rng["since"]),
        "until": _iso(rng["until"]),
        "label": rng["label"],
    }


# ---------- Accounts ----------


async def my_account_id(plex: PlexClient) -> int:
    """The signed-in Plex user's server account; the owner (1) if unknown."""
    from src.plexamp import auth

    username = (auth.load().get("plex") or {}).get("username")
    for a in await plex.accounts():
        if username and (a["name"] or "").casefold() == username.casefold():
            return a["id"]
    return 1


async def resolve_account(plex: PlexClient, account: str | int | None) -> int | None:
    """None -> the signed-in user; "all" -> None (no filter); else id or name."""
    if account is None:
        return await my_account_id(plex)
    if str(account).casefold() == "all":
        return None
    accounts = await plex.accounts()
    wanted = str(account).casefold()
    for a in accounts:
        if wanted in (str(a["id"]), (a["name"] or "").casefold()):
            return a["id"]
    raise PlexError("not_found", f"No account '{account}'", accounts=accounts)


# ---------- History ----------


def _key_id(key: str | None) -> str | None:
    return key.rpartition("/")[2] if key else None


def history_params(
    section_id: str,
    account_id: int | None,
    rng: dict,
    item_id: str | None = None,
) -> dict[str, Any]:
    # PMS silently ignores `viewedAt>=`; only strict > and < filter.
    return {
        "sort": "viewedAt:desc",
        "librarySectionID": section_id,
        "accountID": account_id,
        "metadataItemID": item_id,
        "viewedAt>": rng["since"] - 1 if rng["since"] is not None else None,
        "viewedAt<": rng["until"],
    }


async def fetch_history(
    plex: PlexClient,
    section_ids: list[str],
    account_id: int | None,
    rng: dict,
    item_id: str | None = None,
) -> list[dict]:
    """Every music play in the range, newest first."""
    plays: list[dict] = []
    for section in section_ids:
        params = history_params(section, account_id, rng, item_id)
        start = 0
        while True:
            data = await plex.request(
                "GET", HISTORY_PATH, params, start=start, size=HISTORY_PAGE
            )
            batch = data.get("Metadata", [])
            plays += [p for p in batch if p.get("type") == "track"]
            start += len(batch)
            if not batch or start >= int(data.get("totalSize", 0) or 0):
                break
    plays.sort(key=lambda p: p.get("viewedAt", 0), reverse=True)
    return plays


def play_view(
    p: dict, devices: dict[str, dict], accounts: dict[int, str] | None
) -> dict:
    """Compact view of one history entry."""
    device = devices.get(str(p.get("deviceID")), {})
    out = {
        "history_id": _key_id(p.get("historyKey")),
        "played_at": _iso(p.get("viewedAt")),
        "track": {  # ids are absent when the item was deleted from Plex
            k: v
            for k, v in {
                "id": p.get("ratingKey"),
                "title": p.get("title"),
                "artist": p.get("grandparentTitle"),
                "artist_id": _key_id(p.get("grandparentKey")),
                "album": p.get("parentTitle"),
                "album_id": _key_id(p.get("parentKey")),
            }.items()
            if v is not None
        },
        "device": device.get("name"),
        "platform": device.get("platform"),
    }
    if accounts is not None:
        out["account"] = accounts.get(p.get("accountID"), str(p.get("accountID")))
    return out


async def listening_seconds(
    plex: PlexClient, account_id: int | None, rng: dict
) -> tuple[int, dict[str, int]] | None:
    """Measured playback for whole days when Plex's buckets align with them."""
    total, by_month = 0, defaultdict(int)
    since, until = rng["since"], rng["until"]
    first_candidate = (
        _at(since).date() - timedelta(days=1) if since is not None else None
    )
    start = 0
    while True:
        data = await plex.request(
            "GET",
            "/statistics/media",
            {"timespan": DAILY},
            start=start,
            size=STATS_PAGE,
        )
        rows = data.get("StatisticsMedia", [])
        for r in rows:
            if (
                r.get("metadataType") != TRACK_TYPE
                or (account_id is not None and r.get("accountID") != account_id)
                or r.get("at") is None
            ):
                continue
            at = int(r["at"])
            when = _at(at)
            # A bucket starting just before the range can still overlap it.
            if at >= until or (first_candidate and when.date() < first_candidate):
                continue
            if when.time() != time.min:
                return None
            if since is None or at >= since:
                seconds = int(r.get("duration") or 0)
                total += seconds
                by_month[when.strftime("%Y-%m")] += seconds
        start += len(rows)
        if not rows or start >= int(data.get("totalSize", 0) or 0):
            return total, dict(by_month)


async def artists_played_before(
    plex: PlexClient,
    section_ids: list[str],
    artist_ids: list[str],
    account_id: int | None,
    since: int,
) -> set[str]:
    """Which of these artists already had plays before `since`."""
    limit = asyncio.Semaphore(8)
    before = {"since": None, "until": since, "label": ""}

    async def played(artist_id: str) -> bool:
        async with limit:
            for section in section_ids:
                params = history_params(section, account_id, before, artist_id)
                data = await plex.request("GET", HISTORY_PATH, params, start=0, size=0)
                if int(data.get("totalSize", 0) or 0):
                    return True
            return False

    flags = await asyncio.gather(*(played(a) for a in artist_ids))
    return {a for a, f in zip(artist_ids, flags) if f}


# ---------- Aggregation ----------


def _minutes(ms: float) -> float:
    return round(ms / 60000, 1)


def _top(rows: dict[str, dict], n: int) -> list[dict]:
    ranked = sorted(
        rows.values(),
        key=lambda r: (-r["plays"], -r["ms"], str(r.get("title") or r.get("name"))),
    )[:n]
    out = []
    for r in ranked:
        r = dict(r)
        r["minutes"] = _minutes(r.pop("ms"))
        if "tracks" in r:
            r["unique_tracks"] = len(r.pop("tracks"))
        out.append({k: v for k, v in r.items() if v is not None})
    return out


def _longest_streak(days: list[date]) -> dict | None:
    if not days:
        return None
    best = run = (days[0], days[0])
    for d in days[1:]:
        run = (run[0], d) if d - run[1] == timedelta(days=1) else (d, d)
        if (run[1] - run[0]) > (best[1] - best[0]):
            best = run
    return {
        "days": (best[1] - best[0]).days + 1,
        "start": best[0].isoformat(),
        "end": best[1].isoformat(),
    }


def play_keys(plays: list[dict]) -> list[tuple[str, str, str]]:
    """(track, album, artist) grouping keys for each play.

    Plays of items since deleted from Plex carry only titles. They reuse the id
    of a same-named item when one exists (e.g. re-added albums); otherwise
    they are grouped by title under a key starting with "~" (no id).
    """
    by_name: dict[tuple, str] = {}
    for p in plays:
        if p.get("ratingKey"):
            artist, album = p.get("grandparentTitle"), p.get("parentTitle")
            for name, key in (
                (("track", artist, album, p.get("title")), p["ratingKey"]),
                (("album", artist, album), _key_id(p.get("parentKey"))),
                (("artist", artist), _key_id(p.get("grandparentKey"))),
            ):
                if key:
                    by_name.setdefault(name, str(key))
    keys = []
    for p in plays:
        artist, album, title = (
            p.get("grandparentTitle"),
            p.get("parentTitle"),
            p.get("title"),
        )
        if p.get("ratingKey"):
            keys.append(
                (
                    str(p["ratingKey"]),
                    _key_id(p.get("parentKey")) or f"~{artist}/{album}",
                    _key_id(p.get("grandparentKey")) or f"~{artist}",
                )
            )
        else:
            keys.append(
                (
                    by_name.get(("track", artist, album, title))
                    or f"~{artist}/{album}/{title}",
                    by_name.get(("album", artist, album)) or f"~{artist}/{album}",
                    by_name.get(("artist", artist)) or f"~{artist}",
                )
            )
    return keys


def _id(key: str) -> str | None:
    return None if key.startswith("~") else key


def _genres(item: dict | None) -> list[str]:
    return [g["tag"] for g in (item or {}).get("Genre", []) if g.get("tag")]


def aggregate(
    plays: list[dict],
    tracks: dict[str, dict],
    parents: dict[str, dict],
    devices: dict[str, dict],
    top: int = 10,
) -> dict[str, Any]:
    """Wrapped-style report from history entries (newest first).

    tracks: track metadata by id (duration, credited artist); parents: album
    and artist metadata by id (genres). Missing entries were deleted from Plex.
    """
    top_tracks: dict[str, dict] = {}
    top_albums: dict[str, dict] = {}
    top_artists: dict[str, dict] = {}
    genres: Counter[str] = Counter()
    device_plays: Counter[tuple] = Counter()  # by (name, platform)
    by_day: Counter[date] = Counter()
    by_month: Counter[str] = Counter()
    month_ms: Counter[str] = Counter()
    by_hour = [0] * 24
    by_weekday = [0] * 7
    total_ms = missing = 0

    for p, (rk, album_id, artist_id) in zip(plays, play_keys(plays)):
        meta = tracks.get(rk)
        if meta is None:
            missing += 1
        ms = (meta or {}).get("duration") or 0
        total_ms += ms

        t = top_tracks.setdefault(
            rk,
            {
                "id": _id(rk),
                "title": p.get("title"),
                "artist": (meta or {}).get("originalTitle")
                or p.get("grandparentTitle"),
                "album": p.get("parentTitle"),
                "album_id": _id(album_id),
                "plays": 0,
                "ms": 0,
            },
        )
        t["plays"] += 1
        t["ms"] += ms
        a = top_albums.setdefault(
            album_id,
            {
                "id": _id(album_id),
                "title": p.get("parentTitle"),
                "artist": p.get("grandparentTitle"),
                "plays": 0,
                "ms": 0,
            },
        )
        a["plays"] += 1
        a["ms"] += ms
        ar = top_artists.setdefault(
            artist_id,
            {
                "id": _id(artist_id),
                "name": p.get("grandparentTitle"),
                "plays": 0,
                "ms": 0,
                "tracks": set(),
            },
        )
        ar["plays"] += 1
        ar["ms"] += ms
        ar["tracks"].add(rk)
        genres.update(_genres(parents.get(album_id)) or _genres(parents.get(artist_id)))
        device = devices.get(str(p.get("deviceID")), {})
        name = device.get("name") or f"device {p.get('deviceID')}"
        device_plays[(name, device.get("platform"))] += 1

        when = _at(p.get("viewedAt", 0))
        month = when.strftime("%Y-%m")
        by_day[when.date()] += 1
        by_month[month] += 1
        month_ms[month] += ms
        by_hour[when.hour] += 1
        by_weekday[when.weekday()] += 1

    peak = min(by_day.items(), key=lambda kv: (-kv[1], kv[0]), default=None)
    first, last = (plays[-1], plays[0]) if plays else (None, None)
    return {
        "totals": {
            "plays": len(plays),
            "estimated_minutes": _minutes(total_ms),
            "unique_tracks": len(top_tracks),
            "unique_albums": len(top_albums),
            "unique_artists": len(top_artists),
            "active_days": len(by_day),
        },
        "top_tracks": _top(top_tracks, top),
        "top_albums": _top(top_albums, top),
        "top_artists": _top(top_artists, top),
        "top_genres": [{"genre": g, "plays": n} for g, n in genres.most_common(top)],
        "by_hour": by_hour,
        "by_weekday": dict(zip(WEEKDAYS, by_weekday)),
        "by_month": {
            m: {"plays": n, "estimated_minutes": _minutes(month_ms[m])}
            for m, n in sorted(by_month.items())
        },
        "peak_day": peak and {"date": peak[0].isoformat(), "plays": peak[1]},
        "longest_streak": _longest_streak(sorted(by_day)),
        "devices": [
            {"name": name, "platform": platform, "plays": n}
            for (name, platform), n in device_plays.most_common(top)
        ],
        "first_play": first and play_view(first, devices, None),
        "last_play": last and play_view(last, devices, None),
        "missing_items": missing,
    }


def artist_ranking(plays: list[dict]) -> list[dict]:
    """Album artists by plays ({id, name, plays}), most played first."""
    rows: dict[str, dict] = {}
    for p, (_, _, a) in zip(plays, play_keys(plays)):
        if _id(a):
            row = rows.setdefault(
                a, {"id": a, "name": p.get("grandparentTitle"), "plays": 0}
            )
            row["plays"] += 1
    return sorted(rows.values(), key=lambda r: (-r["plays"], str(r["name"])))


# ---------- Exclusions ----------


def _loose(title: str | None) -> str:
    """Title reduced to letters and digits ("Relaxing Sleep 😴" -> "relaxingsleep")."""
    return "".join(c for c in (title or "").casefold() if c.isalnum())


async def _find_playlist(plex: PlexClient, ref: str) -> dict:
    """An audio playlist by id, or by title: exact (case-insensitive) first,
    then ignoring emoji, punctuation and spacing."""
    if ref.isdigit():
        return await plex.playlist(ref)
    data = await plex.request("GET", "/playlists", {"playlistType": "audio"})
    playlists = data.get("Metadata", [])
    matches = [
        pl for pl in playlists if (pl.get("title") or "").casefold() == ref.casefold()
    ] or [
        pl for pl in playlists if _loose(ref) and _loose(pl.get("title")) == _loose(ref)
    ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise PlexError(
            "not_found",
            f"No audio playlist titled '{ref}'",
            playlists=[
                {"id": pl.get("ratingKey"), "title": pl.get("title")}
                for pl in playlists
            ],
        )
    raise PlexError(
        "ambiguous",
        f"Several playlists are titled '{ref}'; pass an id",
        candidates=[
            {"id": pl.get("ratingKey"), "title": pl.get("title")} for pl in matches
        ],
    )


async def playlist_track_ids(
    plex: PlexClient, refs: list[str]
) -> tuple[set[str], list[dict]]:
    """Track ids in these playlists (ids or titles; smart ones expand too),
    plus a summary {id, title, tracks} per playlist."""
    ids: set[str] = set()
    summary = []
    for ref in refs:
        pl = await _find_playlist(plex, str(ref))
        pid, start, tracks = str(pl["ratingKey"]), 0, set()
        while True:
            data = await plex.request(
                "GET", f"/playlists/{pid}/items", start=start, size=PLAYLIST_PAGE
            )
            items = data.get("Metadata", [])
            tracks |= {str(m["ratingKey"]) for m in items if m.get("ratingKey")}
            start += len(items)
            if not items or start >= int(data.get("totalSize", 0) or 0):
                break
        ids |= tracks
        summary.append({"id": pid, "title": pl.get("title"), "tracks": len(tracks)})
    return ids, summary


def exclude_plays(
    plays: list[dict], excluded: set[str]
) -> tuple[list[dict], list[dict]]:
    """Split plays into (kept, dropped): dropped when the track, album or album
    artist id is excluded (deleted items count via their title match)."""
    kept, dropped = [], []
    for p, keys in zip(plays, play_keys(plays)):
        (dropped if excluded.intersection(keys) else kept).append(p)
    return kept, dropped


def _measurement_limit(
    section_limited: bool, excluded_ids: set[str], rng: dict
) -> str | None:
    if section_limited:
        return "library_filter"
    if excluded_ids:
        return "exclusions"
    if any(
        _at(ts).time() != time.min
        for ts in (rng["since"], rng["until"])
        if ts is not None
    ):
        return "partial_day"
    return None


async def listening_report(
    plex: PlexClient,
    section_ids: list[str],
    account_id: int | None,
    rng: dict,
    top: int = 10,
    include_new_artists: bool = True,
    exclude: list[str] | None = None,
    exclude_playlists: list[str] | None = None,
    *,
    section_limited: bool = False,
) -> dict[str, Any]:
    excluded_ids = {str(i) for i in exclude or []}
    playlists: list[dict] = []
    if exclude_playlists:
        playlist_ids, playlists = await playlist_track_ids(plex, exclude_playlists)
        excluded_ids |= playlist_ids
    unavailable = _measurement_limit(section_limited, excluded_ids, rng)

    async def measure():
        if unavailable is None:
            return await listening_seconds(plex, account_id, rng)
        return None

    plays, devices, measured = await asyncio.gather(
        fetch_history(plex, section_ids, account_id, rng),
        plex.devices(),
        measure(),
    )
    tracks = await plex.metadata_many(
        (p["ratingKey"] for p in plays if p.get("ratingKey")), cache=True
    )
    parent_ids = {
        _key_id(p.get(k)) for p in plays for k in ("parentKey", "grandparentKey")
    } - {None}
    parents = await plex.metadata_many(parent_ids, cache=True)
    top = max(1, min(MAX_TOP, int(top)))
    all_plays = plays
    plays, dropped = exclude_plays(plays, excluded_ids)
    report = aggregate(plays, tracks, parents, devices, top)

    report["new_artists"] = None  # all-time ranges have nothing to compare
    if include_new_artists and rng["since"] is not None:
        # Only the most played artists are checked: one small request each.
        candidates = artist_ranking(plays)[: max(top, NEW_ARTIST_CANDIDATES)]
        old = await artists_played_before(
            plex, section_ids, [a["id"] for a in candidates], account_id, rng["since"]
        )
        report["new_artists"] = [a for a in candidates if a["id"] not in old][:top]

    dropped_ms = sum(
        (tracks.get(rk) or {}).get("duration") or 0 for rk, _, _ in play_keys(dropped)
    )
    if measured is None and unavailable is None:
        unavailable = "daily_bucket_timezone"
    report["listening_minutes_unavailable_reason"] = unavailable
    report["totals"]["listening_minutes"] = (
        round(measured[0] / 60, 1) if measured is not None else None
    )
    report["totals"]["days"] = _days_in(rng, all_plays)
    by_month = report["by_month"]
    month_seconds = measured[1] if measured is not None else {}
    for month in by_month.keys() | month_seconds.keys():
        data = by_month.setdefault(month, {"plays": 0, "estimated_minutes": 0.0})
        data["minutes"] = (
            round(month_seconds.get(month, 0) / 60, 1)
            if measured is not None
            else None
        )
    report["by_month"] = dict(sorted(report["by_month"].items()))
    report["excluded"] = (
        {
            "plays": len(dropped),
            "estimated_minutes": _minutes(dropped_ms),
            "ids": sorted(str(i) for i in exclude or []),
            "playlists": playlists,
        }
        if excluded_ids
        else None
    )
    return {"range": range_view(rng)} | report


def _days_in(rng: dict, plays: list[dict]) -> int:
    since = rng["since"]
    if since is None:
        since = plays[-1]["viewedAt"] if plays else rng["until"]
    return max(1, (_at(rng["until"] - 1).date() - _at(since).date()).days + 1)
