"""Regression tests for /play and /playnext query handling and queue start-up."""

import asyncio
import time
from types import SimpleNamespace

import pytest
from discord.ext import commands

from cogs.music import (
    Music,
    TrackChoice,
    looks_like_url,
    parse_timestamp,
    rank_local_tracks,
    resolve_media_query,
    stream_needs_refresh,
)
from cogs.player_state import GuildPlayer, Song, player_can_start

LIBRARY_ROOT = r"C:\Users\someone\Desktop\discord-music-bot\Music"


def track(name: str, folder: str = "", **tags) -> dict:
    path = "\\".join(part for part in (LIBRARY_ROOT, folder, f"{name}.mp3") if part)
    return {"path": path, "title": tags.get("title", name), "artist": tags.get("artist", "Local Audio"), "duration": 200}


LIBRARY = [
    track("Juice WRLD - Lucid Dreams"),
    track("Lucid Dreams (Remix)"),
    track("Juice WRLD - Cold Winters"),
    track("Juice WRLD - Retro J's"),
    track("JW - Don’t Care v1", folder="hmmh"),
    track("Juice WRLD - 247"),
    track("Gods Plan (Juice WRLD remix)"),
]


def titles(query: str) -> list[str]:
    return [item["title"] for item, _score, _exact in rank_local_tracks(query, LIBRARY)]


def test_path_words_no_longer_match_every_file():
    # The old search included the full path, so these matched (and played) an arbitrary file.
    for query in ("music", "desktop", "discord bot", "users"):
        assert titles(query) == []


def test_partial_artist_query_does_not_steal_a_web_search():
    assert titles("drake gods plan") == []


def test_punctuation_typos_and_spacing_are_tolerated():
    assert titles("retro js") == ["Juice WRLD - Retro J's"]
    assert titles("dont care") == ["JW - Don’t Care v1"]
    assert titles("cold wintres") == ["Juice WRLD - Cold Winters"]
    assert titles("24 7") == ["Juice WRLD - 247"]


def test_exact_title_ranks_first_and_auto_plays():
    music = Music(None)
    choices = music.build_track_choices("lucid dreams", [item for item, *_ in rank_local_tracks("lucid dreams", LIBRARY)], [])
    assert [choice.title for choice in choices] == ["Juice WRLD - Lucid Dreams", "Lucid Dreams (Remix)"]
    assert Music.auto_pick(choices) is choices[0]


def test_ambiguous_results_ask_the_requester():
    online = [
        TrackChoice("Song (Official Video)", "Artist", 200, False, webpage_url="https://youtu.be/a", source="youtube", score=1.0),
        TrackChoice("Song (Lyrics)", "Lyrics Channel", 200, False, webpage_url="https://youtu.be/b", source="youtube", score=1.0),
    ]
    assert Music.auto_pick(online) is None
    online[1].score = 0.6
    assert Music.auto_pick(online) is online[0]


@pytest.mark.parametrize("query", ["Interlude: Love", "Re: Stacks", "Mr. Brightside", "6:00 AM"])
def test_song_names_with_colons_or_dots_are_searched_not_rejected(query):
    assert not looks_like_url(query)
    assert resolve_media_query(query) == f"ytsearch1:{query}"


def test_bracketed_and_schemeless_links_are_accepted():
    assert resolve_media_query("<https://youtu.be/abc>") == "https://youtu.be/abc"
    assert resolve_media_query("youtube.com/watch?v=abc") == "https://youtube.com/watch?v=abc"
    with pytest.raises(commands.BadArgument):
        resolve_media_query("example.com/song.mp3")


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("90", 90), ("1:30", 90), ("1:02:03", 3723), ("2m10s", 130), ("1h", 3600)],
)
def test_seek_timestamps(value, seconds):
    assert parse_timestamp(value) == seconds


@pytest.mark.parametrize("value", ["", "abc", "1:75", "-5"])
def test_bad_seek_timestamps(value):
    assert parse_timestamp(value) is None


def test_streams_are_only_refreshed_near_expiry():
    def web_song(url: str, resolved_at: float) -> Song:
        return Song({"url": url, "webpage_url": "https://youtu.be/x", "resolved_at": resolved_at}, None)

    later = int(time.time()) + 6 * 3600
    assert not stream_needs_refresh(web_song(f"https://rr1.googlevideo.com/videoplayback?expire={later}&id=1", 0.0))
    soon = int(time.time()) + 60
    assert stream_needs_refresh(web_song(f"https://rr1.googlevideo.com/videoplayback?expire={soon}&id=1", time.monotonic()))
    # No expiry in the URL: fall back to a short lifetime.
    assert not stream_needs_refresh(web_song("https://cf-media.sndcdn.com/a.mp3", time.monotonic()))
    assert stream_needs_refresh(web_song("https://cf-media.sndcdn.com/a.mp3", time.monotonic() - 600))
    # Uploads have no page to re-resolve from.
    upload = Song({"url": "https://cdn.discordapp.com/a.mp3", "webpage_url": "", "resolved_at": 0.0}, None)
    assert not stream_needs_refresh(upload)


def test_attachments_must_be_real_media_files_not_playlists():
    music = Music(None)

    def upload(filename: str, content_type: str, size: int = 1000):
        return SimpleNamespace(
            filename=filename,
            content_type=content_type,
            size=size,
            url=f"https://cdn.discordapp.com/attachments/1/2/{filename}",
        )

    assert music.song_from_attachment(upload("my_song.mp3", "audio/mpeg"), None).title == "my song"
    for bad in (
        upload("stream.m3u8", "audio/x-mpegurl"),      # playlist: FFmpeg would fetch the URLs inside it
        upload("stream.mp3", "application/vnd.apple.mpegurl"),
        upload("notes.txt", "audio/mpeg"),
        upload("huge.mp3", "audio/mpeg", size=60 * 1024 * 1024),
    ):
        with pytest.raises(commands.BadArgument):
            music.song_from_attachment(bad, None)


def test_queueing_during_a_track_start_does_not_start_a_second_track():
    player = GuildPlayer(None, 1)
    idle_voice = SimpleNamespace(is_playing=lambda: False, is_paused=lambda: False)
    assert player_can_start(player, idle_voice)
    # play_next has popped a song and is still preparing it (e.g. refreshing an expired stream).
    player.starting_id = 7
    assert not player_can_start(player, idle_voice)


def test_playnext_lands_at_position_one_and_reports_it():
    music = Music(None)
    song = Song({"title": "Next Up", "url": "x"}, None)
    assert "will play next" in music._queued_message(song, 1, play_next=True)
    assert "Now playing" in music._queued_message(song, 0, play_next=True)
    assert "position #3" in music._queued_message(song, 3, play_next=False)


def test_queue_loop_keeps_skipped_songs_in_rotation():
    async def scenario() -> list[str]:
        music = Music(SimpleNamespace(loop=None))
        guild = SimpleNamespace(id=42, voice_client=SimpleNamespace(is_playing=lambda: False, is_paused=lambda: False))
        player = GuildPlayer(None, 42)
        player.loop_mode = "queue"
        player.current = Song({"title": "A", "url": "a"}, None)
        player.queue = [Song({"title": "B", "url": "b"}, None)]
        player.skip_requested = True

        async def fake_start(_guild, _player, _song, _play_id):
            return None  # stop after the queue bookkeeping

        music._start_song = fake_start
        import cogs.music as module

        original = module.get_guild_player
        module.get_guild_player = lambda _bot, _guild_id: player
        try:
            await music.play_next(guild)
        finally:
            module.get_guild_player = original
        return [song.title for song in player.queue]

    assert asyncio.run(scenario()) == ["A"]
