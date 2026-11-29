"""MCP server exposing surgical Spotify playlist tools.

Eleven tools: find_playlists, search_tracks, create_playlist, save_playlist,
get_playlist, add_tracks, remove_tracks, dedupe_playlist, reorder_tracks,
shuffle_playlist, sort_playlist. Together they let the model locate a playlist
and resolve tracks to URIs, then edit precisely — the curation taste comes from
the model, the precise placement comes from the Spotify Web API.

Local patch (2026-10-24): a twelfth, read-only tool, export_liked_tracks, writes
the Liked Songs library to a CSV backup.
Local patch (2026-11-28): save_to_liked adds tracks to Liked Songs (add only).
Local patch (2026-11-28): top_items and recently_played, read-only listening stats.
"""

from __future__ import annotations

import csv
import os
import random
from datetime import datetime
from pathlib import Path

from mcp.server import MCPServer

from . import auth
from .normalize import (
    artist_spread_order,
    batched,
    compact_playlist,
    compact_track,
    resolve_id,
    to_uri,
)

mcp = MCPServer("spotify")

_TRACK_BATCH = 100  # Spotify caps add/remove at 100 items per request.
_LIBRARY_BATCH = 40  # /me/library caps URIs per request.


@mcp.tool()
def find_playlists(name: str = "") -> list[dict]:
    """Find the user's own playlists by name (case-insensitive substring match).

    Returns the user's library — owned and followed — as compact dicts:
    {name, uri, owner, tracks, public, owned}. An empty ``name`` returns all.

    Use this to resolve a playlist by title before get_playlist / editing, since
    the catalog search tool can't reliably find a user's own private playlists.
    """
    client = auth.get_client()
    me = client.current_user()["id"]
    needle = name.strip().lower()
    out: list[dict] = []
    offset = 0
    while True:
        page = client.current_user_playlists(limit=50, offset=offset)
        items = page.get("items", [])
        for pl in items:
            compact = compact_playlist(pl)
            if compact is None:
                continue
            if needle and needle not in (compact["name"] or "").lower():
                continue
            compact["owned"] = compact["owner"] == me
            out.append(compact)
        offset += len(items)
        if not page.get("next") or not items:
            break
    return out


@mcp.tool()
def search_tracks(query: str, limit: int = 10) -> list[dict]:
    """Search for tracks. Returns compact dicts: {name, artist, album, year, uri}.

    Use this to turn a request like "some upbeat Pearl Jam" into concrete track
    URIs that the edit tools can act on.
    """
    limit = max(1, min(limit, 10))  # Spotify's search max since the Feb 2026 migration
    results = auth.get_client().search(q=query, type="track", limit=limit)
    items = (results.get("tracks") or {}).get("items", [])
    return [t for t in (compact_track(i) for i in items) if t]


@mcp.tool()
def create_playlist(name: str, description: str = "", public: bool = False) -> dict:
    """Create a new, empty playlist owned by the authenticated user.

    Returns {playlist_id, uri, url}. Add tracks with add_tracks.
    """
    client = auth.get_client()
    pl = client.current_user_playlist_create(name, public=public, description=description)
    return {
        "playlist_id": pl["id"],
        "uri": pl["uri"],
        "url": (pl.get("external_urls") or {}).get("spotify"),
    }


@mcp.tool()
def save_playlist(uri: str) -> dict:
    """Add a playlist to the user's library — i.e. "Save"/follow it.

    Mainly for rescuing connector/AI-generated playlists, which are created in an
    unsaved state and don't appear in the library (or in find_playlists) until
    saved. Accepts a playlist URI, URL, or bare ID. Returns {playlist_id, saved}.
    """
    client = auth.get_client()
    pid = resolve_id(uri, "playlist")
    # spotipy's current_user_follow_playlist() currently routes through a
    # /me/library endpoint that returns repeated 500s; call the canonical
    # PUT /playlists/{id}/followers endpoint directly, which works. Follow
    # privately so saving doesn't expose the playlist on the user's profile.
    client._put(f"playlists/{pid}/followers", payload={"public": False})
    return {"playlist_id": pid, "saved": True}


@mcp.tool()
def get_playlist(playlist_id: str) -> dict:
    """Read a playlist's full tracklist WITH positions (handles >100 tracks).

    Returns {name, total, tracks: [{position, name, artist, album, year, uri}]}.
    Read this before editing so you know which index maps to which track.
    """
    client = auth.get_client()
    pid = resolve_id(playlist_id, "playlist")
    meta = client.playlist(pid, fields="name")
    tracks: list[dict] = []
    index = 0  # absolute playlist index, counts every item (matches reorder_tracks)
    while True:
        page = client.playlist_items(pid, offset=index, limit=100, additional_types=("track",))
        items = page.get("items", [])
        for item in items:
            compact = compact_track(item)
            if compact:
                # `position` is the true playlist index, so it can be passed
                # straight to reorder_tracks even when local files/podcasts are
                # interleaved (those are skipped from output but still counted).
                compact["position"] = index
                tracks.append(compact)
            index += 1
        if not page.get("next") or not items:
            break
    return {"name": meta.get("name"), "total": len(tracks), "tracks": tracks}


@mcp.tool()
def add_tracks(
    playlist_id: str,
    uris: list[str],
    position: int | None = None,
    skip_existing: bool = False,
) -> dict:
    """Add tracks to a playlist, appending or inserting at ``position``.

    ``uris`` may be track URIs, URLs, or bare IDs. Auto-chunks to 100/request.
    When ``skip_existing`` is true, tracks already in the playlist — and duplicate
    URIs within ``uris`` — are dropped before adding, so no duplicates are created.
    Returns {snapshot_id, added, skipped}.
    """
    client = auth.get_client()
    pid = resolve_id(playlist_id, "playlist")
    track_uris = [to_uri(u, "track") for u in uris]
    skipped = 0
    if skip_existing:
        existing = {t["uri"] for t in get_playlist(pid)["tracks"]}
        deduped: list[str] = []
        seen: set[str] = set()
        for u in track_uris:
            if u in existing or u in seen:
                skipped += 1
                continue
            seen.add(u)
            deduped.append(u)
        track_uris = deduped
    snapshot_id = None
    pos = position
    for chunk in batched(track_uris, _TRACK_BATCH):
        resp = client.playlist_add_items(pid, chunk, position=pos)
        snapshot_id = resp.get("snapshot_id")
        if pos is not None:
            pos += len(chunk)  # keep insertion order across chunks
    return {"snapshot_id": snapshot_id, "added": len(track_uris), "skipped": skipped}


@mcp.tool()
def remove_tracks(playlist_id: str, uris: list[str]) -> dict:
    """Remove all occurrences of the given tracks from a playlist.

    ``uris`` may be track URIs, URLs, or bare IDs. Auto-chunks to 100/request.
    Returns {snapshot_id, removed}.
    """
    client = auth.get_client()
    pid = resolve_id(playlist_id, "playlist")
    track_uris = [to_uri(u, "track") for u in uris]
    snapshot_id = None
    for chunk in batched(track_uris, _TRACK_BATCH):
        resp = client.playlist_remove_all_occurrences_of_items(pid, chunk)
        snapshot_id = resp.get("snapshot_id")
    return {"snapshot_id": snapshot_id, "removed": len(track_uris)}


@mcp.tool()
def dedupe_playlist(uri: str) -> dict:
    """Remove exact-duplicate tracks from a playlist, keeping the first occurrence.

    Only literal repeats of the same track are removed (matched by URI) — different
    versions of a song (remaster, live, single edit) are left alone, since deciding
    whether those are "duplicates" is a judgment call best left to the caller.

    Works by rebuilding the playlist from the first-occurrence-deduped track list
    (Spotify deprecated removing items by position, so keeping one occurrence while
    dropping the rest is not possible via remove). Order is otherwise preserved.
    Note: only standard tracks are kept — local files and podcast episodes are
    dropped. Returns {playlist_id, removed}.
    """
    client = auth.get_client()
    pid = resolve_id(uri, "playlist")
    tracks = get_playlist(pid)["tracks"]
    seen: set[str] = set()
    deduped: list[str] = []
    for track in tracks:
        if track["uri"] not in seen:
            seen.add(track["uri"])
            deduped.append(track["uri"])
    removed = len(tracks) - len(deduped)
    if removed:
        _persist_track_order(client, pid, deduped)
    return {"playlist_id": pid, "removed": removed}


@mcp.tool()
def reorder_tracks(
    playlist_id: str, range_start: int, insert_before: int, range_length: int = 1
) -> dict:
    """Move a block of ``range_length`` tracks starting at ``range_start`` so it
    lands before index ``insert_before``. Returns {snapshot_id}.

    Example: move the track at index 7 to the top -> range_start=7, insert_before=0.
    """
    client = auth.get_client()
    pid = resolve_id(playlist_id, "playlist")
    resp = client.playlist_reorder_items(pid, range_start, insert_before, range_length=range_length)
    return {"snapshot_id": resp.get("snapshot_id")}


@mcp.tool()
def shuffle_playlist(uri: str, method: str = "artist_spread") -> dict:
    """Reorder a playlist into a randomized order and persist it.

    ``method`` selects the shuffle:
    - "artist_spread" (default): spreads each artist's tracks across the playlist
      so the same artist rarely lands back-to-back — good for un-grouping a
      playlist built artist-by-artist.
    - "random": a plain uniform shuffle, no artist awareness.

    Persists the new order in a single bulk replace. Note: only standard tracks are
    preserved; local files and podcast episodes are dropped. Returns
    {playlist_id, tracks, method}.
    """
    client = auth.get_client()
    pid = resolve_id(uri, "playlist")
    tracks = get_playlist(pid)["tracks"]
    if not tracks:
        return {"playlist_id": pid, "tracks": 0, "method": method}
    if method == "artist_spread":
        ordered = artist_spread_order(tracks, random.Random())
    elif method == "random":
        ordered = list(tracks)
        random.Random().shuffle(ordered)
    else:
        raise ValueError(f"unknown shuffle method: {method!r} (use 'artist_spread' or 'random')")
    _persist_track_order(client, pid, [t["uri"] for t in ordered])
    return {"playlist_id": pid, "tracks": len(ordered), "method": method}


_SORT_KEYS = {
    "year": lambda t: (
        (t.get("year") or ""),
        (t.get("artist") or "").lower(),
        (t.get("name") or "").lower(),
    ),
    "artist": lambda t: (
        (t.get("artist") or "").lower(),
        (t.get("year") or ""),
        (t.get("name") or "").lower(),
    ),
    "title": lambda t: ((t.get("name") or "").lower(), (t.get("artist") or "").lower()),
}


@mcp.tool()
def sort_playlist(uri: str, by: str = "year", order: str = "asc") -> dict:
    """Sort a playlist and persist the new order.

    ``by`` is one of "year" (album release year — chronological), "artist", or
    "title"; ``order`` is "asc" or "desc". Note: "year" reflects the album's
    release date, so reissues/compilations may sort by the reissue year, not the
    song's original release. Only standard tracks are preserved (local files and
    podcast episodes are dropped). Returns {playlist_id, tracks, by, order}.
    """
    if by not in _SORT_KEYS:
        raise ValueError(f"unknown sort key: {by!r} (use {', '.join(_SORT_KEYS)})")
    if order not in ("asc", "desc"):
        raise ValueError(f"unknown order: {order!r} (use 'asc' or 'desc')")
    client = auth.get_client()
    pid = resolve_id(uri, "playlist")
    tracks = get_playlist(pid)["tracks"]
    if not tracks:
        return {"playlist_id": pid, "tracks": 0, "by": by, "order": order}
    ordered = sorted(tracks, key=_SORT_KEYS[by], reverse=(order == "desc"))
    _persist_track_order(client, pid, [t["uri"] for t in ordered])
    return {"playlist_id": pid, "tracks": len(ordered), "by": by, "order": order}


def _persist_track_order(client, pid: str, uris: list[str]) -> None:
    """Persist an exact track order: bulk-replace the first 100, append the rest."""
    client.playlist_replace_items(pid, uris[:_TRACK_BATCH])
    for chunk in batched(uris[_TRACK_BATCH:], _TRACK_BATCH):
        client.playlist_add_items(pid, chunk)


_EXPORT_DIR = Path.home() / ".spotify-mcp" / "exports"


@mcp.tool()
def export_liked_tracks() -> dict:
    """Export the user's Liked Songs library to a CSV backup. Read-only.

    Writes ~/.spotify-mcp/exports/liked-songs-<timestamp>.csv (mode 600) with columns
    added_at, name, artist, album, year, uri. Returns {path, total, skipped}; the
    tracklist itself is NOT returned, so large libraries stay out of the conversation.
    Read the CSV from disk to analyse it.
    """
    client = auth.get_client()
    rows: list[dict] = []
    skipped = 0
    offset = 0
    while True:
        page = client.current_user_saved_tracks(limit=50, offset=offset)
        items = page.get("items", [])
        for item in items:
            compact = compact_track(item)
            if compact is None:
                skipped += 1
                continue
            compact["added_at"] = item.get("added_at")
            rows.append(compact)
        offset += len(items)
        if not page.get("next") or not items:
            break
    _EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(_EXPORT_DIR, 0o700)
    path = _EXPORT_DIR / f"liked-songs-{datetime.now():%Y%m%d-%H%M%S}.csv"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["added_at", "name", "artist", "album", "year", "uri"]
        )
        writer.writeheader()
        writer.writerows(rows)
    return {"path": str(path), "total": len(rows), "skipped": skipped}


@mcp.tool()
def save_to_liked(uris: list[str]) -> dict:
    """Add tracks to the user's Liked Songs. Add-only; never removes.

    ``uris`` may be track URIs, URLs, or bare IDs. Tracks already liked (same
    URI) and duplicates within ``uris`` are skipped, so their added date is kept.
    Returns {added, skipped, unconfirmed}; ``unconfirmed`` lists URIs that the
    post-write check did not find in the library.
    """
    client = auth.get_client()
    wanted = list(dict.fromkeys(to_uri(u, "track") for u in uris))

    def liked(items: list[str]) -> list[bool]:
        flags: list[bool] = []
        for chunk in batched(items, _LIBRARY_BATCH):
            flags.extend(client.current_user_saved_tracks_contains(chunk))
        return flags

    new = [u for u, f in zip(wanted, liked(wanted), strict=True) if not f]
    for chunk in batched(new, _LIBRARY_BATCH):
        client.current_user_saved_tracks_add(chunk)
    unconfirmed = [u for u, f in zip(new, liked(new), strict=True) if not f]
    return {
        "added": len(new) - len(unconfirmed),
        "skipped": len(uris) - len(new),
        "unconfirmed": unconfirmed,
    }


@mcp.tool()
def top_items(kind: str = "artists", time_range: str = "short_term", limit: int = 50) -> dict:
    """The user's top artists or tracks, ranked by Spotify. Read-only.

    ``kind`` is "artists" or "tracks". ``time_range`` is "short_term" (about 4
    weeks), "medium_term" (about 6 months) or "long_term". ``limit`` is 1-50.
    Spotify returns rank order only, with no play counts.
    """
    if kind not in ("artists", "tracks"):
        raise ValueError('kind must be "artists" or "tracks"')
    if time_range not in ("short_term", "medium_term", "long_term"):
        raise ValueError('time_range must be "short_term", "medium_term" or "long_term"')
    client = auth.get_client()
    fetch = client.current_user_top_artists if kind == "artists" else client.current_user_top_tracks
    page = fetch(limit=max(1, min(limit, 50)), time_range=time_range)
    items: list[dict] = []
    for raw in page.get("items", []):
        if kind == "artists":
            entry = {"name": raw.get("name"), "uri": raw.get("uri")}
        else:
            entry = compact_track(raw)
        if entry:
            items.append({"rank": len(items) + 1, **entry})
    return {"kind": kind, "time_range": time_range, "items": items}


@mcp.tool()
def recently_played(limit: int = 50) -> list[dict]:
    """The user's most recently played tracks (Spotify keeps at most 50). Read-only.

    Returns {played_at, name, artist, album, year, uri, duration_ms}, newest first.
    ``duration_ms`` is the track length, not the time actually listened.
    """
    page = auth.get_client().current_user_recently_played(limit=max(1, min(limit, 50)))
    out: list[dict] = []
    for item in page.get("items", []):
        compact = compact_track(item)
        if compact is None:
            continue
        compact["played_at"] = item.get("played_at")
        compact["duration_ms"] = (item.get("track") or {}).get("duration_ms")
        out.append(compact)
    return out


def main() -> None:
    """Console-script entry point: run the server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
