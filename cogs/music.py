"""Hybrid music commands backed by yt-dlp and a local audio library."""

import asyncio
import io
import os
import random
import re
import socket
import time
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp
import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands

from cogs.player_state import (
    MAX_QUEUE_SIZE,
    PlayerView,
    Song,
    get_guild_player,
    guild_players,
    member_shares_bot_voice,
    player_can_start,
)
from utils.audio import EQ_DESCRIPTIONS, EQ_PRESETS, SUPPORTED_MEDIA_EXTENSIONS, create_audio_source
from utils.checks import require_same_voice
from utils.helpers import format_duration, log

_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _finish_background_task(task: asyncio.Task) -> None:
    _BACKGROUND_TASKS.discard(task)
    if not task.cancelled() and task.exception() is not None:
        log.error("Music background task failed", exc_info=task.exception())

MEDIA_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "soundcloud.com",
    "sndcdn.com",
)
IMAGE_DOMAINS = (
    "ytimg.com",
    "ggpht.com",
    "googleusercontent.com",
    "sndcdn.com",
    "soundcloud.com",
    "discordapp.net",
    "discordapp.com",
    "discord.com",
)
ATTACHMENT_DOMAINS = ("discordapp.com", "discordapp.net")
ATTACHMENT_EXTENSIONS = SUPPORTED_MEDIA_EXTENSIONS + (".mp4", ".m4v", ".webm", ".mkv", ".mov")
MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
MAX_ART_BYTES = 5 * 1024 * 1024

YDL_OPTIONS = {
    "format": "bestaudio/best",
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch1",
    "noplaylist": True,
    # A bare playlist link would otherwise fully extract every entry just to play the first one.
    "playlistend": 1,
    "extract_flat": False,
    "socket_timeout": 15,
    "retries": 2,
}

# Song search / selection tuning.
ONLINE_SEARCH_SOURCES = ("ytsearch", "scsearch")
ONLINE_SEARCH_COUNT = 6
MAX_LOCAL_CHOICES = 10
MAX_ONLINE_CHOICES = 10
TRACK_CHOICE_TIMEOUT = 60.0
LOCAL_MATCH_THRESHOLD = 0.8      # weighted share of query words a local file must contain
AUTO_PICK_MARGIN = 0.15          # best result is played without a menu when it beats #2 by this much
LIBRARY_MISS_RESCAN_SECONDS = 20.0
MAX_QUERY_LENGTH = 200

# Stream URLs from YouTube carry their own expiry (~6 h). Without one, assume a short life.
STREAM_EXPIRY_MARGIN = 300.0
STREAM_FALLBACK_TTL = 240.0

# Words that barely identify a song: missing ones cost little, matching ones help little.
LOW_WEIGHT_WORDS = frozenset({
    "a", "an", "the", "of", "and", "by", "with", "feat", "ft", "featuring", "prod", "x",
    "official", "audio", "video", "music", "lyrics", "lyric", "hq", "hd", "mp3", "full", "song", "version",
})
# Online uploads containing these are usually not the version people mean unless they asked for it.
VARIANT_WORDS = frozenset({
    "live", "cover", "remix", "slowed", "reverb", "sped", "nightcore", "8d", "karaoke", "instrumental",
    "reaction", "mashup", "acoustic", "loop", "hour", "hours", "tutorial", "bassboosted", "boosted",
})
LIBRARY_ROOT_NAMES = frozenset({"music", "songs", "audio", "library", "local music"})
PLACEHOLDER_ARTISTS = frozenset({"local audio", "local music", "unknown artist", "unknown"})

_URL_PATTERN = re.compile(
    r"^(?:[a-z][a-z0-9+.-]*://|www\.|(?:[\w-]+\.)+(?:com|be|net|org|io|co|app|gg|ly)/)",
    re.IGNORECASE,
)
_ONLINE_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
_EXPIRY_PATTERN = re.compile(r"[?&/](?:expire|expires)[=/](\d{9,11})(?:\D|$)", re.IGNORECASE)
_APOSTROPHES = str.maketrans("", "", "'’‘`´ʼ")


def url_has_allowed_domain(value: str, domains: tuple[str, ...]) -> bool:
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        # Accessing .port validates malformed and out-of-range values.
        if parsed.port is not None and parsed.port not in {80, 443}:
            return False
        host = parsed.hostname.rstrip(".").lower().encode("idna").decode("ascii")
        ip_address(host)
        return False
    except (ValueError, UnicodeError):
        host = locals().get("host", "")
    return any(host == domain or host.endswith(f".{domain}") for domain in domains)


async def host_resolves_public(value: str) -> bool:
    try:
        host = urlsplit(value).hostname
        if not host:
            return False
        results = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError, ValueError):
        return False
    for result in results:
        try:
            address = ip_address(result[4][0])
        except ValueError:
            return False
        if not address.is_global:
            return False
    return bool(results)


def clean_query(query: str | None) -> str:
    """Trim a user query; Discord users often wrap links in <...> to suppress embeds."""
    text = " ".join(str(query or "").split())
    if text.startswith("<") and text.endswith(">"):
        text = text[1:-1].strip()
    return text[:MAX_QUERY_LENGTH]


def looks_like_url(query: str) -> bool:
    # Not urlsplit(): it reads song names such as "Interlude: Love" as a URL with scheme "interlude".
    return bool(_URL_PATTERN.match(query.strip()))


def resolve_media_query(query: str) -> str:
    query = clean_query(query)
    if not query:
        raise commands.BadArgument("Provide a song name or supported media URL.")
    if looks_like_url(query):
        url = query if "://" in query else f"https://{query}"
        if not url_has_allowed_domain(url, MEDIA_DOMAINS):
            raise commands.BadArgument("Only YouTube and SoundCloud media URLs are supported.")
        return url
    return f"ytsearch1:{query}"


# ---------------------------------------------------------------------------
# Fuzzy matching
# ---------------------------------------------------------------------------

@lru_cache(maxsize=32768)
def normalize_text(value: str) -> str:
    """Casefold, strip accents/apostrophes and punctuation: "Don’t Stop (feat. X)" -> "dont stop feat x"."""
    text = unicodedata.normalize("NFKD", value)
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.translate(_APOSTROPHES).casefold().replace("&", " and ")
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


def _tokens(value: Any) -> tuple[str, ...]:
    return tuple(normalize_text(str(value or "")).split())


def _word_similarity(word: str, other: str) -> float:
    if word == other:
        return 1.0
    if len(word) >= 3 and other.startswith(word):
        return 0.9
    if len(word) < 4 or abs(len(word) - len(other)) > 3:
        return 0.0
    matcher = SequenceMatcher(None, word, other)
    if matcher.real_quick_ratio() < 0.75 or matcher.quick_ratio() < 0.75:
        return 0.0
    ratio = matcher.ratio()
    return ratio if ratio >= 0.75 else 0.0


def match_score(query: str, candidate: str) -> float:
    """0..1: how much of the query is present in the candidate, tolerating typos and punctuation."""
    query_tokens = _tokens(query)
    candidate_tokens = _tokens(candidate)
    if not query_tokens or not candidate_tokens:
        return 0.0
    candidate_set = frozenset(candidate_tokens)
    total = matched = 0.0
    for word in query_tokens:
        weight = 0.3 if word in LOW_WEIGHT_WORDS else 1.0
        total += weight
        if word in candidate_set:
            matched += weight
        else:
            matched += weight * max((_word_similarity(word, other) for other in candidate_set), default=0.0)
    score = matched / total
    # "lucid dreams" vs "LucidDreams", "24 7" vs "247".
    compact = "".join(query_tokens)
    minimum = 4 if len(query_tokens) > 1 else 6
    if score < 0.95 and (compact in candidate_set or (len(compact) >= minimum and compact in "".join(candidate_tokens))):
        score = 0.95
    return round(score, 4)


def _local_fields(track: dict[str, Any]) -> tuple[str, str, str, str]:
    # Normalize Windows separators so POSIX hosts parse the path the same way.
    path = Path(str(track.get("path", "")).replace("\\", "/"))
    stem = path.stem
    title = str(track.get("title") or stem)
    artist = str(track.get("artist") or "")
    if normalize_text(artist) in PLACEHOLDER_ARTISTS:
        artist = ""
    folder = path.parent.name
    if normalize_text(folder) in LIBRARY_ROOT_NAMES:
        folder = ""
    return title, artist, stem, folder


def score_local_track(query: str, track: dict[str, Any]) -> tuple[float, bool, int]:
    """(score, exact title match, words in the name that the query did not ask for)."""
    title, artist, stem, folder = _local_fields(track)
    # Only the file's own names: the old full-path haystack made words like "music" or "desktop" match every file.
    score = match_score(query, " ".join(part for part in (artist, title, stem, folder) if part))
    wanted = normalize_text(query)
    names: set[str] = set()
    for name in (title, stem):
        names.add(normalize_text(name))
        # "Artist - Title" and "Title - Artist" file names.
        names.update(normalize_text(part) for part in re.split(r"\s+[-–—]\s+", name))
    if artist:
        names.add(normalize_text(f"{artist} {title}"))
    query_words = set(wanted.split())
    extra = min(len(set(_tokens(title)) - query_words), len(set(_tokens(stem)) - query_words))
    return score, wanted in names, extra


def rank_local_tracks(
    query: str,
    tracks: list[dict[str, Any]],
    threshold: float = LOCAL_MATCH_THRESHOLD,
) -> list[tuple[dict[str, Any], float, bool]]:
    ranked = []
    for track in tracks:
        if not isinstance(track, dict):
            continue
        score, exact, extra = score_local_track(query, track)
        if score >= threshold:
            ranked.append((score, exact, extra, str(track.get("title", "")).casefold(), track))
    ranked.sort(key=lambda item: (-item[0], not item[1], item[2], item[3]))
    return [(track, score, exact) for score, exact, _extra, _title, track in ranked]


def _safe_duration(value: Any) -> int:
    try:
        return max(0, int(float(value or 0)))
    except (TypeError, ValueError, OverflowError):
        return 0


def online_entry_url(entry: dict[str, Any]) -> str:
    """Page URL for a flat yt-dlp search entry (YouTube entries may only carry a bare video id)."""
    for key in ("webpage_url", "original_url", "url"):
        value = entry.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")) and url_has_allowed_domain(value, MEDIA_DOMAINS):
            return value
    video_id = entry.get("id")
    source = str(entry.get("_search_source") or "")
    ie_key = str(entry.get("ie_key") or "").casefold()
    if isinstance(video_id, str) and source != "scsearch" and ie_key in {"", "youtube"} and _ONLINE_ID_PATTERN.fullmatch(video_id):
        return f"https://www.youtube.com/watch?v={video_id}"
    return ""


def stream_url_expiry(url: str) -> float | None:
    match = _EXPIRY_PATTERN.search(url or "")
    return float(match.group(1)) if match else None


def stream_needs_refresh(song: Song) -> bool:
    # Uploads have no page to re-resolve from; their signed CDN links last about a day anyway.
    if song.is_local or not song.webpage_url:
        return False
    expiry = stream_url_expiry(song.url)
    if expiry is not None:
        return time.time() > expiry - STREAM_EXPIRY_MARGIN
    return time.monotonic() - song.resolved_at > STREAM_FALLBACK_TTL


def parse_timestamp(value: str) -> float | None:
    """'90', '1:30', '1:02:03' or '1m30s' -> seconds."""
    text = value.strip().casefold()
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    if re.fullmatch(r"\d+(?::\d{1,2}){1,2}", text):
        parts = [int(part) for part in text.split(":")]
        if any(part >= 60 for part in parts[1:]):
            return None
        seconds = 0
        for part in parts:
            seconds = seconds * 60 + part
        return float(seconds)
    match = re.fullmatch(r"(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?", text)
    if match and any(match.groups()):
        hours, minutes, seconds = (int(group or 0) for group in match.groups())
        return float(hours * 3600 + minutes * 60 + seconds)
    return None


def song_source_label(song: Song) -> str:
    if song.is_local:
        return "local library"
    if url_has_allowed_domain(song.webpage_url, ("soundcloud.com",)):
        return "SoundCloud"
    if song.webpage_url:
        return "YouTube"
    return "Discord upload"


def _escape(value: str) -> str:
    return discord.utils.escape_markdown(discord.utils.escape_mentions(value))


# ---------------------------------------------------------------------------
# Track selection menu
# ---------------------------------------------------------------------------

@dataclass
class TrackChoice:
    title: str
    artist: str
    duration: int
    is_local: bool
    local_track: dict[str, Any] | None = None
    webpage_url: str = ""
    source: str = "local"
    score: float = 0.0
    exact: bool = False

    @property
    def source_label(self) -> str:
        return {"local": "📁 Local", "soundcloud": "🌐 SoundCloud"}.get(self.source, "🌐 YouTube")


class TrackChoiceSelect(discord.ui.Select):
    def __init__(self, choices: list[TrackChoice]):
        options = []
        for index, choice in enumerate(choices[:25]):
            duration = format_duration(choice.duration) if choice.duration > 0 else "--:--"
            options.append(
                discord.SelectOption(
                    label=f"{index + 1}. {choice.title}"[:100],
                    description=f"{choice.source_label} • {choice.artist} • {duration}"[:100],
                    value=str(index),
                )
            )
        super().__init__(placeholder="🎶 Choose the track you meant…", min_values=1, max_values=1, options=options, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, TrackChoiceView):
            await interaction.response.send_message("This selection is no longer active.", ephemeral=True)
            return
        await interaction.response.defer()
        view.selected_index = int(self.values[0])
        view.outcome = "picked"
        view.stop()


class TrackChoiceView(discord.ui.View):
    def __init__(self, music: "Music", requester_id: int, choices: list[TrackChoice], *, allow_online: bool = False):
        super().__init__(timeout=TRACK_CHOICE_TIMEOUT)
        self.music = music
        self.requester_id = requester_id
        self.choices = choices[:25]
        self.selected_index: int | None = None
        self.outcome = "expired"
        self.add_item(TrackChoiceSelect(self.choices))
        if not allow_online:
            self.remove_item(self.online_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.requester_id:
            return True
        await interaction.response.send_message("Only the person who searched can pick from this list.", ephemeral=True)
        return False

    @discord.ui.button(label="Search YouTube/SoundCloud instead", emoji="🌐", style=discord.ButtonStyle.secondary, row=1)
    async def online_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        self.outcome = "online"
        self.stop()

    @discord.ui.button(label="Cancel", emoji="✖️", style=discord.ButtonStyle.danger, row=1)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        self.outcome = "cancelled"
        self.stop()


class Music(commands.Cog):
    """High-quality local-first music playback."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        config = getattr(bot, "config", None) or {}
        self.library_dir = os.path.abspath(config.get("library_path", "./library"))
        self.art_cache_dir = os.path.abspath(config.get("album_art_cache", "./data/album_art"))
        self.local_library: list[dict[str, Any]] = []
        self.library_lock = asyncio.Lock()
        # Bounded yt-dlp concurrency. A slot is held until the worker thread really finishes - even after the
        # caller times out - so rapid skips can't pile up runaway extraction threads.
        self._ydl_slots = asyncio.Semaphore(3)
        self._last_library_refresh = 0.0
        self.voice_locks: dict[int, asyncio.Lock] = {}
        self.http_session: aiohttp.ClientSession | None = None

    async def cog_load(self) -> None:
        os.makedirs(self.library_dir, exist_ok=True)
        os.makedirs(self.art_cache_dir, exist_ok=True)
        timeout = aiohttp.ClientTimeout(total=15)
        self.http_session = aiohttp.ClientSession(timeout=timeout)
        # Re-attach button/dropdown handlers to dashboards posted before a restart.
        self.bot.add_view(PlayerView(self.bot))
        await self.refresh_library()

    async def cog_unload(self) -> None:
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()

    async def refresh_library(self) -> None:
        from cogs.library import get_local_music_files

        self._last_library_refresh = time.monotonic()
        tracks = await asyncio.to_thread(get_local_music_files, None, (self.library_dir,))
        async with self.library_lock:
            self.local_library = tracks

    async def library_snapshot(self) -> list[dict[str, Any]]:
        async with self.library_lock:
            return list(self.local_library)

    def song_from_local(self, track: dict[str, Any], requester: discord.Member) -> Song:
        path = os.path.abspath(str(track["path"]))
        if not os.path.isfile(path):
            raise commands.CommandError("That local track is no longer available.")
        return Song(
            {
                "title": track.get("title", Path(path).stem),
                "artist": track.get("artist", "Local Audio"),
                "duration": track.get("duration", 0),
                "url": path,
                "webpage_url": "",
                "is_local": True,
                "local_path": path,
            },
            requester,
        )

    def song_from_attachment(self, attachment: discord.Attachment, requester: discord.Member) -> Song:
        filename = attachment.filename or "upload"
        content_type = (attachment.content_type or "").split(";", 1)[0].strip().lower()
        # Extension allowlist only. Playlist/manifest uploads (.m3u8 is served as audio/x-mpegurl) would make
        # FFmpeg fetch whatever URLs they list, including addresses on the host's own network.
        if Path(filename).suffix.lower() not in ATTACHMENT_EXTENSIONS or "mpegurl" in content_type:
            raise commands.BadArgument("Attach an audio or video file (MP3, WAV, FLAC, M4A, OGG, MP4, …).")
        if attachment.size > MAX_ATTACHMENT_BYTES:
            raise commands.BadArgument("Attached files must be 50 MB or smaller.")
        if not url_has_allowed_domain(attachment.url, ATTACHMENT_DOMAINS):
            raise commands.BadArgument("That attachment is not hosted on Discord's CDN.")
        return Song(
            {
                "title": Path(filename).stem.replace("_", " ").strip() or "Uploaded track",
                "artist": "Discord upload",
                "duration": 0,
                "url": attachment.url,
                "webpage_url": "",
                "is_local": False,
                "resolved_at": time.monotonic(),
            },
            requester,
        )

    # -- yt-dlp ----------------------------------------------------------------

    async def _run_ydl(self, func: Any, *args: Any, timeout: float = 35.0) -> Any:
        try:
            await asyncio.wait_for(self._ydl_slots.acquire(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise commands.CommandError("The media service is busy. Try again shortly.") from exc

        def release(done: asyncio.Future) -> None:
            self._ydl_slots.release()
            if not done.cancelled():
                done.exception()  # retrieved so a late failure after a timeout isn't logged as unhandled

        task = asyncio.ensure_future(asyncio.to_thread(func, *args))
        task.add_done_callback(release)
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise commands.CommandError("The media search timed out. Try again shortly.") from exc

    def _song_from_extracted_data(self, data: dict[str, Any], requester: discord.Member, choice: TrackChoice | None = None) -> Song:
        stream_url = str(data.get("url") or "")
        if not stream_url.startswith(("http://", "https://")):
            raise commands.CommandError("The selected result did not provide a playable stream.")
        title = data.get("title") or "Unknown Title"
        artist = data.get("artist") or data.get("uploader") or data.get("channel") or "Unknown Artist"
        if choice is not None:
            # Keep what the requester picked from the menu; flat search results sometimes lack the uploader.
            title = choice.title or title
            if choice.artist and choice.artist != "Unknown Artist":
                artist = choice.artist
        return Song(
            {
                "title": title,
                "artist": artist,
                "duration": data.get("duration") or (choice.duration if choice else 0),
                "url": stream_url,
                "webpage_url": data.get("webpage_url") or data.get("original_url") or (choice.webpage_url if choice else ""),
                "thumbnail": data.get("thumbnail"),
                "is_local": False,
                "resolved_at": time.monotonic(),
            },
            requester,
        )

    async def extract_web_track(self, query: str, requester: discord.Member, choice: TrackChoice | None = None) -> Song:
        resolved_query = resolve_media_query(query)
        is_link = resolved_query.startswith(("http://", "https://"))
        if is_link and not await host_resolves_public(resolved_query):
            raise commands.BadArgument("That media host did not resolve to a public address.")

        def extract() -> dict[str, Any]:
            with yt_dlp.YoutubeDL(YDL_OPTIONS) as ydl:
                data = ydl.extract_info(resolved_query, download=False)
            if not isinstance(data, dict):
                raise ValueError("yt-dlp returned no data.")
            if "entries" in data:
                entries = [entry for entry in data.get("entries") or [] if entry]
                if not entries:
                    raise ValueError("No playable search result was found.")
                data = entries[0]
            return data

        try:
            data = await self._run_ydl(extract)
        except commands.CommandError:
            raise
        except Exception as exc:
            log.info("yt-dlp could not load %s: %s", resolved_query, exc)
            if is_link:
                raise commands.CommandError("That link could not be played (it may be private, age-restricted, or region-locked).") from exc
            raise commands.CommandError("No playable YouTube or SoundCloud result was found.") from exc
        song = self._song_from_extracted_data(data, requester, choice)
        if not await host_resolves_public(song.url):
            raise commands.CommandError("The selected result did not provide a safe public stream URL.")
        return song

    def _search_online_entries(self, query: str, source: str) -> list[dict[str, Any]]:
        """Blocking flat search (titles/ids only, no stream extraction) - run via _run_ydl."""
        options = {
            **YDL_OPTIONS,
            "extract_flat": "in_playlist",
            "noplaylist": False,
            "skip_download": True,
            "playlistend": ONLINE_SEARCH_COUNT,
        }
        with yt_dlp.YoutubeDL(options) as ydl:
            data = ydl.extract_info(f"{source}{ONLINE_SEARCH_COUNT}:{query}", download=False)
        if not isinstance(data, dict):
            return []
        entries = [dict(entry, _search_source=source) for entry in data.get("entries") or [] if isinstance(entry, dict)]
        return entries[:ONLINE_SEARCH_COUNT]

    # -- searching & choosing ----------------------------------------------------

    async def _search_local_matches(self, query: str) -> list[dict[str, Any]]:
        async def ranked_matches() -> list[dict[str, Any]]:
            tracks = await self.library_snapshot()
            ranked = await asyncio.to_thread(rank_local_tracks, query, tracks)
            return [track for track, _score, _exact in ranked[: MAX_LOCAL_CHOICES * 3] if os.path.isfile(str(track.get("path", "")))]

        matches = await ranked_matches()
        # Rescan on a miss so newly copied files win over a web search. Rescans only re-read changed files.
        if not matches and time.monotonic() - self._last_library_refresh >= LIBRARY_MISS_RESCAN_SECONDS:
            await self.refresh_library()
            matches = await ranked_matches()
        return matches

    def _local_choices(self, query: str, tracks: list[dict[str, Any]]) -> list[TrackChoice]:
        choices = []
        for track, score, exact in rank_local_tracks(query, tracks, threshold=0.0)[:MAX_LOCAL_CHOICES]:
            title, _artist, _stem, _folder = _local_fields(track)
            choices.append(
                TrackChoice(
                    title=title,
                    artist=str(track.get("artist") or "Local Audio"),
                    duration=_safe_duration(track.get("duration")),
                    is_local=True,
                    local_track=track,
                    source="local",
                    score=score,
                    exact=exact,
                )
            )
        return choices

    def _online_choices(self, query: str, entries: list[dict[str, Any]]) -> list[TrackChoice]:
        query_words = set(_tokens(query))
        ranked: list[tuple[float, int, TrackChoice]] = []
        seen: set[str] = set()
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            url = online_entry_url(entry)
            if not url or url in seen:
                continue
            source = "soundcloud" if url_has_allowed_domain(url, ("soundcloud.com",)) else "youtube"
            duration = _safe_duration(entry.get("duration"))
            if source == "soundcloud" and 0 < duration <= 30:
                continue  # SoundCloud Go+ tracks only expose a 30-second preview
            if entry.get("live_status") in {"is_live", "is_upcoming", "post_live"}:
                continue
            title = str(entry.get("title") or "Unknown Title")
            artist = str(entry.get("artist") or entry.get("uploader") or entry.get("channel") or "Unknown Artist")
            score = match_score(query, f"{title} {artist}")
            variants = (set(_tokens(title)) & VARIANT_WORDS) - query_words
            score *= 0.85 ** min(len(variants), 2)
            if duration > 20 * 60 and not query_words & {"hour", "hours", "mix", "album", "full"}:
                score *= 0.8
            seen.add(url)
            choice = TrackChoice(
                title=title,
                artist=artist,
                duration=duration,
                is_local=False,
                webpage_url=url,
                source=source,
                score=round(score, 4),
            )
            # Coarse buckets keep the sites' own relevance order among similarly good titles.
            ranked.append((round(score, 1), index, choice))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        return [choice for _bucket, _index, choice in ranked[:MAX_ONLINE_CHOICES]]

    def build_track_choices(
        self,
        query: str,
        local_matches: list[dict[str, Any]],
        online_matches: list[dict[str, Any]],
    ) -> list[TrackChoice]:
        """Local matches win outright; online results are only offered when nothing local matched."""
        if local_matches:
            return self._local_choices(query, local_matches)
        return self._online_choices(query, online_matches)

    async def find_online_choices(self, query: str) -> list[TrackChoice]:
        results = await asyncio.gather(
            *(self._run_ydl(self._search_online_entries, query, source, timeout=25.0) for source in ONLINE_SEARCH_SOURCES),
            return_exceptions=True,
        )
        entries: list[dict[str, Any]] = []
        for source, result in zip(ONLINE_SEARCH_SOURCES, results):
            if isinstance(result, BaseException):
                log.info("%s search failed for %r: %s", source, query, result)
                continue
            entries.extend(result or [])
        return self.build_track_choices(query, [], entries)

    async def find_track_choices(self, query: str) -> list[TrackChoice]:
        local = await self._search_local_matches(query)
        if local:
            return self.build_track_choices(query, local, [])
        return await self.find_online_choices(query)

    @staticmethod
    def auto_pick(choices: list[TrackChoice]) -> TrackChoice | None:
        """The obvious choice, or None when the requester should pick from a menu."""
        if not choices:
            return None
        if len(choices) == 1:
            return choices[0]
        first, second = choices[0], choices[1]
        if first.is_local and first.exact and not second.exact:
            return first
        if first.score - second.score >= AUTO_PICK_MARGIN:
            return first
        return None

    async def build_song_from_choice(self, choice: TrackChoice, requester: discord.Member) -> Song:
        if choice.is_local:
            path = str((choice.local_track or {}).get("path", ""))
            return Song(
                {
                    "title": choice.title,
                    "artist": choice.artist,
                    "duration": choice.duration,
                    "url": path,
                    "webpage_url": "",
                    "is_local": True,
                    "local_path": path,
                },
                requester,
            )
        return await self.extract_web_track(choice.webpage_url, requester, choice=choice)

    async def resolve_track(self, query: str, requester: discord.Member) -> Song:
        """Non-interactive resolution (saved playlists): best local match, else best online result."""
        query = clean_query(query)
        if looks_like_url(query):
            return await self.extract_web_track(query, requester)
        for choice in (await self.find_track_choices(query))[:3]:
            if choice.is_local and not os.path.isfile(str((choice.local_track or {}).get("path", ""))):
                continue
            try:
                return await self.build_song_from_choice(choice, requester)
            except commands.CommandError:
                continue
        return await self.extract_web_track(query, requester)

    def build_track_choice_embed(
        self,
        query: str,
        choices: list[TrackChoice],
        requester: discord.abc.User,
        allow_online: bool,
    ) -> discord.Embed:
        lines = []
        for index, choice in enumerate(choices, 1):
            title = _escape(choice.title[:70])
            if choice.webpage_url:
                title = f"[{title.replace('[', '(').replace(']', ')')}]({choice.webpage_url})"
            artist = _escape(choice.artist[:40])
            duration = format_duration(choice.duration) if choice.duration > 0 else "--:--"
            lines.append(f"`{index:>2}.` **{title}** — {artist} `[{duration}]` {choice.source_label}")
        embed = discord.Embed(
            title=f"🔎 Results for “{query[:80]}”",
            description="\n".join(lines)[:4000],
            color=discord.Color.purple(),
        )
        footer = f"Pick below • only {requester.display_name} can choose • expires in {int(TRACK_CHOICE_TIMEOUT)}s"
        if allow_online:
            footer += " • not here? Search YouTube/SoundCloud"
        embed.set_footer(text=footer[:2048])
        return embed

    async def prompt_track_choice(
        self,
        ctx: commands.Context,
        query: str,
        choices: list[TrackChoice],
        message: discord.Message | None = None,
        *,
        allow_online: bool = False,
    ) -> tuple[TrackChoice | None, discord.Message, str]:
        view = TrackChoiceView(self, ctx.author.id, choices, allow_online=allow_online)
        embed = self.build_track_choice_embed(query, choices, ctx.author, allow_online)
        if message is None:
            message = await ctx.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        else:
            await message.edit(content=None, embed=embed, view=view)
        timed_out = await view.wait()
        if not timed_out and view.outcome == "picked" and view.selected_index is not None:
            return view.choices[view.selected_index], message, "picked"
        return None, message, "expired" if timed_out else view.outcome

    @staticmethod
    async def _edit_status(message: discord.Message | None, text: str) -> None:
        if message is None:
            return
        try:
            await message.edit(content=text, embed=None, view=None, allowed_mentions=discord.AllowedMentions.none())
        except discord.DiscordException:
            pass

    async def _choose_song(self, ctx: commands.Context, query: str) -> tuple[Song | None, discord.Message | None]:
        """Search, let the requester disambiguate when needed, and resolve the pick to a playable Song."""
        choices = await self.find_track_choices(query)
        if not choices:
            # The metadata search came back empty or failed; fall back to yt-dlp's own top result.
            return await self.extract_web_track(query, ctx.author), None
        online_searched = not choices[0].is_local
        pick = self.auto_pick(choices)
        message: discord.Message | None = None
        while pick is None:
            pick, message, outcome = await self.prompt_track_choice(
                ctx, query, choices, message, allow_online=not online_searched
            )
            if outcome == "online":
                await self._edit_status(message, "🔎 Searching YouTube and SoundCloud…")
                choices = await self.find_online_choices(query)
                online_searched = True
                if not choices:
                    await self._edit_status(message, f"❌ No YouTube or SoundCloud results for **{_escape(query)}**.")
                    return None, message
                pick = choices[0] if len(choices) == 1 else None
                continue
            if pick is None:
                text = "🚫 Track selection cancelled." if outcome == "cancelled" else "⌛ Track selection expired. Run the command again to search."
                await self._edit_status(message, text)
                return None, message
        await self._edit_status(message, f"⏳ Loading **{_escape(pick.title)}**…")
        try:
            if pick.is_local and not os.path.isfile(str((pick.local_track or {}).get("path", ""))):
                raise commands.CommandError("That local file is no longer available. Run `!rescan` and try again.")
            return await self.build_song_from_choice(pick, ctx.author), message
        except commands.CommandError as exc:
            if message is None:
                raise
            # The menu message is the requester's status line; show the failure there instead of a second message.
            await self._edit_status(message, f"❌ {exc}")
            return None, message

    # -- voice & queue -----------------------------------------------------------

    @staticmethod
    def _check_member_can_queue(guild: discord.Guild, member: discord.abc.User) -> None:
        """Fail fast, before a slow search, when playback could not start anyway."""
        channel = getattr(getattr(member, "voice", None), "channel", None)
        if channel is None:
            raise commands.CommandError("Join a voice channel first.")
        voice = guild.voice_client
        if voice and voice.is_connected() and not member_shares_bot_voice(member, voice):
            raise commands.CommandError("The bot is already playing in another voice channel; join that one to add songs.")

    async def ensure_voice(self, guild: discord.Guild, member: discord.Member) -> discord.VoiceClient:
        if not member.voice or not member.voice.channel:
            raise commands.CommandError("Join a voice channel first.")
        lock = self.voice_locks.setdefault(guild.id, asyncio.Lock())
        async with lock:
            voice = guild.voice_client
            if voice and not voice.is_connected():
                try:
                    await voice.disconnect(force=True)
                except discord.DiscordException:
                    pass
                voice = None
            if voice and not member_shares_bot_voice(member, voice):
                raise commands.CommandError("The bot is already active in another voice channel.")
            if not voice:
                try:
                    voice = await member.voice.channel.connect(timeout=20, reconnect=True)
                except asyncio.TimeoutError as exc:
                    raise commands.CommandError("Connecting to voice timed out.") from exc
                except discord.ClientException as exc:
                    raise commands.CommandError("A voice connection is already being established.") from exc
            return voice

    async def queue_resolved_song(self, ctx_or_interaction: Any, member: discord.Member, song: Song, play_next: bool = False) -> int:
        """Queue a song; returns 0 if it started playing now, otherwise its 1-based queue position."""
        guild = ctx_or_interaction.guild
        await self.ensure_voice(guild, member)
        player = get_guild_player(self.bot, guild.id)
        channel = getattr(ctx_or_interaction, "channel", None)
        if isinstance(channel, discord.TextChannel):
            player.text_channel = channel
        voice = guild.voice_client
        if not voice:
            raise commands.CommandError("The voice connection was not established.")
        async with player._lock:
            if len(player.queue) >= MAX_QUEUE_SIZE:
                raise commands.CommandError(f"The queue is full ({MAX_QUEUE_SIZE:,} waiting tracks).")
            if play_next:
                player.queue.insert(0, song)
            else:
                player.queue.append(song)
            should_start = player_can_start(player, voice)
        if should_start:
            await self.play_next(guild)
        else:
            await self.update_dashboard(guild)
        if player.current is song:
            return 0
        try:
            return next(index for index, queued in enumerate(player.queue, 1) if queued is song)
        except StopIteration:
            return 1 if play_next else len(player.queue)

    @staticmethod
    def _queued_message(song: Song, position: int, play_next: bool) -> str:
        title = _escape(song.title)
        source = song_source_label(song)
        if position == 0:
            return f"▶️ Now playing **{title}** ({source})."
        if play_next and position == 1:
            return f"⏭️ **{title}** will play next ({source})."
        return f"🎵 Queued **{title}** at position #{position} ({source})."

    async def _handle_play_request(
        self,
        ctx: commands.Context,
        query: str | None,
        file: discord.Attachment | None,
        *,
        play_next: bool,
    ) -> None:
        self._check_member_can_queue(ctx.guild, ctx.author)
        if file is None and ctx.interaction is None and ctx.message.attachments:
            file = ctx.message.attachments[0]
        status: discord.Message | None = None
        if file is not None:
            song = self.song_from_attachment(file, ctx.author)
        else:
            query = clean_query(query)
            if not query:
                raise commands.BadArgument("Provide a song name, a YouTube/SoundCloud link, or attach an audio file.")
            if looks_like_url(query):
                song = await self.extract_web_track(query, ctx.author)
            else:
                song, status = await self._choose_song(ctx, query)
                if song is None:
                    return
        try:
            position = await self.queue_resolved_song(ctx, ctx.author, song, play_next=play_next)
        except commands.CommandError as exc:
            if status is None:
                raise
            await self._edit_status(status, f"❌ {exc}")
            return
        text = self._queued_message(song, position, play_next)
        if status is not None:
            await self._edit_status(status, text)
        else:
            await ctx.send(text, allowed_mentions=discord.AllowedMentions.none())
        await self.update_dashboard(ctx.guild)

    async def _report_playback_error(self, guild: discord.Guild, message: str) -> None:
        player = get_guild_player(self.bot, guild.id)
        if player.text_channel:
            try:
                await player.text_channel.send(message, allowed_mentions=discord.AllowedMentions.none())
            except discord.DiscordException:
                pass

    def _play_source(
        self,
        voice: discord.VoiceClient,
        source: discord.AudioSource,
        guild_id: int,
        play_id: int,
    ) -> None:
        def after(error: Exception | None) -> None:
            def schedule() -> None:
                current_cog = self.bot.get_cog("Music")
                if current_cog:
                    # Keep a strong reference so the task can't be garbage-collected mid-run, and log failures
                    # instead of letting the queue stall silently.
                    task = asyncio.create_task(current_cog._after_track(guild_id, play_id, error))
                    _BACKGROUND_TASKS.add(task)
                    task.add_done_callback(_finish_background_task)

            self.bot.loop.call_soon_threadsafe(schedule)

        voice.play(source, after=after)

    async def _refreshed_song(self, song: Song) -> Song:
        refreshed = await self.extract_web_track(song.webpage_url, song.requester)
        refreshed.title = song.title
        refreshed.artist = song.artist
        refreshed.thumbnail = song.thumbnail or refreshed.thumbnail
        return refreshed

    async def _start_song(self, guild: discord.Guild, player: Any, song: Song, play_id: int) -> bool | None:
        """True when playing, False when the song failed (state already advanced), None when superseded."""
        source: discord.AudioSource | None = None
        try:
            if stream_needs_refresh(song):
                refreshed = await self._refreshed_song(song)
                async with player._lock:
                    if player.play_id != play_id or player.current is not song:
                        return None
                    player.current = song = refreshed
            source_value = song.local_path if song.is_local else song.url
            if not source_value:
                raise commands.CommandError("Track source is unavailable.")
            if song.is_local and not os.path.isfile(source_value):
                raise commands.CommandError("The local file is no longer available.")
            source = create_audio_source(source_value, song.is_local, player.eq_preset, player.volume)
            async with player._lock:
                current_voice = guild.voice_client
                if player.play_id != play_id or player.current is not song:
                    source.cleanup()
                    return None
                if not current_voice:
                    player.queue.insert(0, song)
                    player.current = None
                    source.cleanup()
                    return None
                if current_voice.is_playing() or current_voice.is_paused():
                    source.cleanup()
                    return None
                self._play_source(current_voice, source, guild.id, play_id)
                player.reset_track_timing()
                player.starting_id = None
            return True
        except Exception:
            log.warning("Could not start track %r", song.title, exc_info=True)
            if source is not None:
                source.cleanup()
            async with player._lock:
                if player.play_id == play_id and player.current is song:
                    player.current = None
                    player.play_id += 1
                    player.starting_id = None
                    return False
            return None

    async def play_next(
        self,
        guild: discord.Guild,
        expected_play_id: int | None = None,
        *,
        previous_failed: bool = False,
    ) -> None:
        player = get_guild_player(self.bot, guild.id)
        expected = expected_play_id
        suppress_loop = previous_failed
        while True:
            voice = guild.voice_client
            if not voice:
                # Kicked/disconnected: drop the stale "now playing" so the next !play can start fresh.
                async with player._lock:
                    if expected is None or expected == player.play_id:
                        player.current = None
                return
            song: Song | None = None
            async with player._lock:
                if expected is not None and expected != player.play_id:
                    return
                expected = None
                if player.is_reloading or player.starting_id is not None or voice.is_playing() or voice.is_paused():
                    return
                finished = player.current
                if finished:
                    skipped = player.skip_requested
                    player.skip_requested = False
                    if not suppress_loop:
                        if player.loop_mode == "song" and not skipped:
                            player.queue.insert(0, finished)
                        elif player.loop_mode == "queue":
                            # Skipping in queue-loop moves on without dropping the song from the rotation.
                            player.queue.append(finished)
                    player.current = None
                suppress_loop = False
                if player.queue:
                    song = player.queue.pop(0)
                    player.current = song
                    player.play_id += 1
                    play_id = player.play_id
                    # Until the voice client is playing, other queue additions must not start a second track.
                    player.starting_id = play_id
                    player.reset_track_timing()
            if song is None:
                await self.update_presence(None)
                await self.update_dashboard(guild)
                return
            try:
                started = await self._start_song(guild, player, song, play_id)
            finally:
                async with player._lock:
                    if player.starting_id == play_id:
                        player.starting_id = None
            if started is None:
                return
            if started:
                await self.update_presence(player.current)
                await self.update_dashboard(guild)
                return
            await self._report_playback_error(
                guild, f"⚠️ **{_escape(song.title)}** could not be played; trying the next track."
            )

    async def _after_track(self, guild_id: int, play_id: int, error: Exception | None) -> None:
        guild = self.bot.get_guild(guild_id)
        if not guild:
            return
        player = get_guild_player(self.bot, guild_id)
        # FFmpeg can invoke its callback immediately after a replacement starts.
        # Give the bounded reload critical section time to publish its final state.
        for _ in range(40):
            if play_id != player.play_id or not player.is_reloading:
                break
            await asyncio.sleep(0.05)
        if error and play_id == player.play_id:
            await self._report_playback_error(guild, "⚠️ FFmpeg reported a playback error; moving to the next track.")
        await self.play_next(guild, expected_play_id=play_id, previous_failed=error is not None)

    async def reload_current_stream(self, guild: discord.Guild, seek_seconds: float | None = None) -> None:
        player = get_guild_player(self.bot, guild.id)
        requested_seek = seek_seconds
        while True:
            voice = guild.voice_client
            async with player._lock:
                if player.is_reloading:
                    player.reload_pending = True
                    return
                if not player.current or not voice:
                    return
                player.is_reloading = True
                player.reload_pending = False
                song = player.current
                old_play_id = player.play_id
                player.play_id += 1
                reload_id = player.play_id
                position = player.get_position() if requested_seek is None else max(0.0, float(requested_seek))
                eq_preset = player.eq_preset
                volume = player.volume
            source: discord.AudioSource | None = None
            failure = False
            stale = False
            try:
                # Only re-resolve web streams that are about to expire: volume/EQ changes used to trigger a
                # multi-second YouTube lookup every time.
                if stream_needs_refresh(song):
                    refreshed = await self.extract_web_track(song.webpage_url, song.requester)
                    song.url = refreshed.url
                    song.resolved_at = refreshed.resolved_at
                source_value = song.local_path if song.is_local else song.url
                if not source_value:
                    raise commands.CommandError("Track source is unavailable.")
                source = create_audio_source(source_value, song.is_local, eq_preset, volume, position)
                async with player._lock:
                    current_voice = guild.voice_client
                    if player.play_id != reload_id or player.current is not song or not current_voice:
                        stale = True
                    else:
                        if current_voice.is_playing() or current_voice.is_paused():
                            current_voice.stop()
                        self._play_source(current_voice, source, guild.id, reload_id)
                        player.reset_track_timing(position)
            except Exception:
                failure = True
            if stale and source is not None:
                source.cleanup()
            needs_advance = False
            async with player._lock:
                if player.play_id == reload_id and player.current is song:
                    if failure:
                        current_voice = guild.voice_client
                        if current_voice and (current_voice.is_playing() or current_voice.is_paused()):
                            player.play_id = old_play_id
                        else:
                            needs_advance = True
                    player.is_reloading = False
                    run_again = player.reload_pending and not needs_advance
                    player.reload_pending = False
                else:
                    player.is_reloading = False
                    player.reload_pending = False
                    run_again = False
            if failure:
                if source is not None:
                    source.cleanup()
                await self._report_playback_error(guild, "⚠️ The active track could not be reloaded; playback state was preserved where possible.")
            if needs_advance:
                await self.play_next(guild, expected_play_id=reload_id, previous_failed=True)
            await self.update_dashboard(guild)
            if not run_again:
                return
            requested_seek = None

    def dashboard_embed(self, guild: discord.Guild) -> discord.Embed:
        player = get_guild_player(self.bot, guild.id)
        embed = discord.Embed(title="🎧 PermBot • Music Player", color=discord.Color.purple())
        song = player.current
        if not song:
            embed.description = "Nothing is playing. Use `!play <song>` or `/play`."
            embed.add_field(name="Queue", value=f"{len(player.queue)} track(s)", inline=True)
            return embed
        position = int(player.get_position())
        total = max(song.duration, 1)
        blocks = 18
        filled = min(blocks, int((position / total) * blocks)) if song.duration else 0
        progress = "▬" * filled + "🔘" + "▬" * max(0, blocks - filled)
        requester = discord.utils.escape_markdown(song.requester.display_name)
        embed.description = f"**{discord.utils.escape_markdown(song.title)}**\nby **{discord.utils.escape_markdown(song.artist)}**"
        embed.add_field(name="Timeline", value=f"`{format_duration(position)}` {progress} `{format_duration(song.duration)}`", inline=False)
        embed.add_field(name="Audio", value=f"EQ: `{player.eq_preset}`\nVolume: `{int(player.volume * 100)}%`", inline=True)
        up_next = f"\nNext: {discord.utils.escape_markdown(player.queue[0].title[:60])}" if player.queue else ""
        embed.add_field(name="Queue", value=f"{len(player.queue)} upcoming\nLoop: `{player.loop_mode}`{up_next}"[:1024], inline=True)
        embed.add_field(name="Requested by", value=requester[:1024], inline=True)
        if song.thumbnail and url_has_allowed_domain(song.thumbnail, IMAGE_DOMAINS):
            embed.set_thumbnail(url=song.thumbnail)
        embed.set_footer(text="Dashboard stays at the bottom of the active music channel.")
        return embed

    def _schedule_sticky_refresh(self, guild: discord.Guild) -> None:
        player = get_guild_player(self.bot, guild.id)
        if player._sticky_task and not player._sticky_task.done():
            return

        async def delayed_refresh() -> None:
            await asyncio.sleep(1.5)
            await self.update_dashboard(guild)

        player._sticky_task = asyncio.create_task(delayed_refresh())

    async def update_dashboard(self, guild: discord.Guild) -> None:
        player = get_guild_player(self.bot, guild.id)
        channel = player.text_channel
        if not channel:
            return
        async with player._sticky_lock:
            view = PlayerView(self.bot, guild.id)
            embed = self.dashboard_embed(guild)
            should_replace = player.dashboard_message is None
            if player.dashboard_message:
                try:
                    async for latest in channel.history(limit=1):
                        should_replace = latest.id != player.dashboard_message.id
                except (discord.Forbidden, discord.HTTPException):
                    should_replace = False
            try:
                if should_replace:
                    if player.dashboard_message:
                        try:
                            await player.dashboard_message.delete()
                        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                            pass
                    player.dashboard_message = await channel.send(embed=embed, view=view)
                else:
                    await player.dashboard_message.edit(embed=embed, view=view)
                player.dashboard_view = view
            except (discord.Forbidden, discord.HTTPException):
                pass

    async def update_presence(self, song: Song | None) -> None:
        if song is None:
            song = next((state.current for state in guild_players.values() if state.current), None)
        if song:
            activity = discord.Activity(type=discord.ActivityType.listening, name=song.title[:128])
        else:
            activity = discord.Game(name=f"{self.bot.config.get('prefix', '!')}help | /help")
        try:
            await self.bot.change_presence(activity=activity)
        except discord.DiscordException:
            pass

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return
        player = get_guild_player(self.bot, message.guild.id)
        if player.text_channel and message.channel.id == player.text_channel.id and player.dashboard_message:
            self._schedule_sticky_refresh(message.guild)

    # -- commands ----------------------------------------------------------------

    @commands.hybrid_command(name="play", aliases=["p"], description="Play a song: local library first, then YouTube/SoundCloud.")
    @commands.guild_only()
    @commands.cooldown(3, 20, commands.BucketType.user)
    @app_commands.describe(
        query="Song name or YouTube/SoundCloud link",
        file="Audio or video file to play (up to 50 MB)",
        folder="Queue every track from a folder in your music library",
    )
    async def play(
        self,
        ctx: commands.Context,
        file: discord.Attachment | None = None,
        *,
        query: str | None = None,
        folder: str | None = None,
    ) -> None:
        # Keyword-only: for !play the whole rest of the message is the query (folder stays None);
        # prefix users can still queue a folder with "!play folder:Name".
        if not folder and query and query.casefold().startswith("folder:"):
            folder, query = query[len("folder:"):].strip(), None
        await ctx.defer()
        if folder:
            self._check_member_can_queue(ctx.guild, ctx.author)
            await self.refresh_library()
            tracks = self.tracks_in_folder(await self.library_snapshot(), folder)
            if not tracks:
                raise commands.CommandError(f"No local tracks found in folder **{_escape(folder)}**.")
            count = await self.queue_local_tracks(ctx, tracks, shuffle=False)
            await ctx.send(f"🎶 Queued **{count} tracks** from folder **{_escape(folder)}**.", allowed_mentions=discord.AllowedMentions.none())
            await self.update_dashboard(ctx.guild)
            return
        await self._handle_play_request(ctx, query, file, play_next=False)

    @staticmethod
    def tracks_in_folder(tracks: list[dict[str, Any]], folder: str) -> list[dict[str, Any]]:
        """Match a folder by its relative path or any directory name in the path."""
        wanted = folder.strip().replace("\\", "/").strip("/").casefold()
        if not wanted:
            return []
        matches = []
        for track in tracks:
            path = Path(str(track.get("path", "")).replace("\\", "/"))
            parts = [part.casefold() for part in path.parent.parts]
            wanted_parts = wanted.split("/")
            found = any(parts[index:index + len(wanted_parts)] == wanted_parts for index in range(len(parts) - len(wanted_parts) + 1))
            if found:
                matches.append(track)
        return matches

    async def queue_local_tracks(self, ctx: commands.Context, tracks: list[dict[str, Any]], shuffle: bool) -> int:
        # Delegate to Library.queue_tracks: it locks the queue, enforces capacity, skips files that vanished
        # since the last scan (instead of failing the whole folder) and checks the real voice state.
        library = self.bot.get_cog("Library")
        if library is None:
            raise commands.CommandError("The music library service is unavailable.")
        return await library.queue_tracks(ctx.guild, ctx.channel, ctx.author, tracks, shuffle=shuffle)

    @commands.hybrid_command(name="playnext", aliases=["pn", "nextsong", "playtop"], description="Play a song right after the current one.")
    @commands.guild_only()
    @commands.cooldown(3, 20, commands.BucketType.user)
    @app_commands.describe(query="Song name or YouTube/SoundCloud link", file="Audio or video file to play next (up to 50 MB)")
    async def playnext(self, ctx: commands.Context, file: discord.Attachment | None = None, *, query: str | None = None) -> None:
        await ctx.defer()
        await self._handle_play_request(ctx, query, file, play_next=True)

    @commands.hybrid_command(name="pause", description="Pause playback.")
    @commands.guild_only()
    @require_same_voice()
    async def pause(self, ctx: commands.Context) -> None:
        voice = ctx.guild.voice_client
        if not voice or not voice.is_playing():
            raise commands.CommandError("Nothing is playing.")
        player = get_guild_player(self.bot, ctx.guild.id)
        async with player._lock:
            voice.pause()
            player.mark_paused()
        await ctx.send("⏸️ Paused.")
        await self.update_dashboard(ctx.guild)

    @commands.hybrid_command(name="resume", description="Resume playback.")
    @commands.guild_only()
    @require_same_voice()
    async def resume(self, ctx: commands.Context) -> None:
        voice = ctx.guild.voice_client
        if not voice or not voice.is_paused():
            raise commands.CommandError("Playback is not paused.")
        player = get_guild_player(self.bot, ctx.guild.id)
        async with player._lock:
            voice.resume()
            player.mark_resumed()
        await ctx.send("▶️ Resumed.")
        await self.update_dashboard(ctx.guild)

    @commands.hybrid_command(name="skip", aliases=["s", "next"], description="Skip the active song.")
    @commands.guild_only()
    @require_same_voice()
    async def skip(self, ctx: commands.Context) -> None:
        voice = ctx.guild.voice_client
        if not voice or not (voice.is_playing() or voice.is_paused()):
            raise commands.CommandError("Nothing is playing.")
        player = get_guild_player(self.bot, ctx.guild.id)
        async with player._lock:
            player.skip_requested = True
        voice.stop()
        await ctx.send("⏭️ Skipped.")

    @commands.hybrid_command(name="seek", description="Jump to a timestamp in the current song (e.g. 1:30 or 90).")
    @commands.guild_only()
    @require_same_voice()
    @app_commands.describe(timestamp="Position such as 1:30, 1:02:03, 2m10s, or a number of seconds")
    async def seek(self, ctx: commands.Context, timestamp: str) -> None:
        seconds = parse_timestamp(timestamp)
        if seconds is None:
            raise commands.BadArgument("Use a timestamp like `1:30`, `1:02:03`, `2m10s`, or `90`.")
        player = get_guild_player(self.bot, ctx.guild.id)
        song = player.current
        voice = ctx.guild.voice_client
        if not song or not voice or not (voice.is_playing() or voice.is_paused()):
            raise commands.CommandError("Nothing is playing.")
        if song.duration and seconds >= song.duration:
            raise commands.BadArgument(f"This song is only `{format_duration(song.duration)}` long.")
        await self.reload_current_stream(ctx.guild, seek_seconds=seconds)
        await ctx.send(f"⏩ Jumped to `{format_duration(seconds)}`.")
        await self.update_dashboard(ctx.guild)

    async def stop_guild_player(self, guild: discord.Guild) -> None:
        player = get_guild_player(self.bot, guild.id)
        async with player._lock:
            player.queue.clear()
            player.current = None
            player.play_id += 1
            player.is_reloading = False
            player.reload_pending = False
            player.starting_id = None
            player.skip_requested = False
        voice_lock = self.voice_locks.setdefault(guild.id, asyncio.Lock())
        async with voice_lock:
            voice = guild.voice_client
            if voice:
                voice.stop()
                try:
                    await voice.disconnect(force=True)
                except discord.DiscordException:
                    pass

    @commands.hybrid_command(name="stop", aliases=["disconnect", "leave"], description="Stop playback and leave voice.")
    @commands.guild_only()
    @require_same_voice()
    async def stop(self, ctx: commands.Context) -> None:
        await self.stop_guild_player(ctx.guild)
        await ctx.send("⏹️ Stopped playback and cleared the queue.")
        await self.update_dashboard(ctx.guild)
        await self.update_presence(None)

    @commands.hybrid_command(name="queue", aliases=["q"], description="Show the active queue.")
    @commands.guild_only()
    async def queue(self, ctx: commands.Context) -> None:
        player = get_guild_player(self.bot, ctx.guild.id)
        embed = discord.Embed(title="📜 Active Queue", color=discord.Color.blurple())
        if player.current:
            now = f"**{_escape(player.current.title)}** — {_escape(player.current.artist)}"
            embed.add_field(name="Now Playing", value=now[:1024], inline=False)
        if player.queue:
            shown = 15
            lines = []
            for index, song in enumerate(player.queue[:shown], 1):
                duration = f" `[{format_duration(song.duration)}]`" if song.duration else ""
                lines.append(f"`{index}.` **{_escape(song.title[:70])}** — {_escape(song.artist[:50])}{duration}")
            if len(player.queue) > shown:
                lines.append(f"…and **{len(player.queue) - shown}** more")
            embed.description = "**Up Next**\n" + "\n".join(lines)
            total = sum(song.duration for song in player.queue)
            embed.set_footer(text=f"{len(player.queue)} waiting • {format_duration(total)} total • loop: {player.loop_mode}")
        elif not player.current:
            embed.description = "The queue is empty."
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        await self.update_dashboard(ctx.guild)

    @commands.hybrid_command(name="remove", aliases=["rm"], description="Remove a waiting song by its queue position.")
    @commands.guild_only()
    @require_same_voice()
    @app_commands.describe(position="Queue position shown by /queue (1 = next song)")
    async def remove(self, ctx: commands.Context, position: commands.Range[int, 1, MAX_QUEUE_SIZE]) -> None:
        player = get_guild_player(self.bot, ctx.guild.id)
        async with player._lock:
            if position > len(player.queue):
                raise commands.BadArgument(f"The queue only has {len(player.queue)} waiting track(s).")
            song = player.queue.pop(position - 1)
        await ctx.send(f"🗑️ Removed **{_escape(song.title)}** (was #{position}).", allowed_mentions=discord.AllowedMentions.none())
        await self.update_dashboard(ctx.guild)

    @commands.hybrid_command(name="nowplaying", aliases=["np"], description="Show the active player dashboard.")
    @commands.guild_only()
    async def nowplaying(self, ctx: commands.Context) -> None:
        player = get_guild_player(self.bot, ctx.guild.id)
        if isinstance(ctx.channel, discord.TextChannel):
            player.text_channel = ctx.channel
        await self.update_dashboard(ctx.guild)
        await ctx.send("🎧 Player dashboard refreshed.", ephemeral=ctx.interaction is not None)
        await self.update_dashboard(ctx.guild)

    @commands.hybrid_command(name="volume", aliases=["vol"], description="Set playback volume from 1 to 200 percent.")
    @commands.guild_only()
    @require_same_voice()
    @app_commands.describe(percent="Volume percentage (1-200)")
    async def volume(self, ctx: commands.Context, percent: commands.Range[int, 1, 200]) -> None:
        player = get_guild_player(self.bot, ctx.guild.id)
        async with player._lock:
            player.volume = percent / 100.0
        await self.reload_current_stream(ctx.guild)
        await ctx.send(f"🔊 Volume set to **{percent}%**.")
        await self.update_dashboard(ctx.guild)

    @commands.hybrid_command(name="clear", description="Clear all waiting tracks without stopping the active song.")
    @commands.guild_only()
    @require_same_voice()
    async def clear(self, ctx: commands.Context) -> None:
        player = get_guild_player(self.bot, ctx.guild.id)
        async with player._lock:
            count = len(player.queue)
            player.queue.clear()
        await ctx.send(f"🗑️ Cleared **{count}** waiting track(s).")
        await self.update_dashboard(ctx.guild)

    @commands.hybrid_command(name="loop", description="Set loop mode: off, song, or queue (no mode toggles song loop).")
    @commands.guild_only()
    @require_same_voice()
    @app_commands.choices(mode=[
        app_commands.Choice(name="Off", value="off"),
        app_commands.Choice(name="Current song", value="song"),
        app_commands.Choice(name="Whole queue", value="queue"),
    ])
    async def loop(self, ctx: commands.Context, mode: str | None = None) -> None:
        aliases = {"track": "song", "one": "song", "single": "song", "all": "queue", "none": "off", "disable": "off"}
        player = get_guild_player(self.bot, ctx.guild.id)
        async with player._lock:
            if mode is None:
                new_mode = "off" if player.loop_mode != "off" else "song"
            else:
                new_mode = aliases.get(mode.casefold().strip(), mode.casefold().strip())
            if new_mode not in {"off", "song", "queue"}:
                raise commands.BadArgument("Mode must be `off`, `song` (or `track`), or `queue`.")
            player.loop_mode = new_mode
        await ctx.send(f"🔁 Loop mode set to **{new_mode}**.")
        await self.update_dashboard(ctx.guild)

    @commands.hybrid_command(name="shuffle", description="Shuffle the queue, all local tracks, or a named music folder.")
    @commands.guild_only()
    @require_same_voice()
    @app_commands.describe(scope="Use queue (default), all, or a folder name/path in your music library")
    async def shuffle(self, ctx: commands.Context, scope: str = "queue") -> None:
        player = get_guild_player(self.bot, ctx.guild.id)
        all_tracks = scope.casefold() in {"all", "library", "shuffleall"}
        folder_tracks = False
        tracks: list[dict[str, Any]] = []
        if all_tracks or scope.casefold() != "queue":
            await self.ensure_voice(ctx.guild, ctx.author)
            await self.refresh_library()
            tracks = await self.library_snapshot()
            if not all_tracks:
                tracks = self.tracks_in_folder(tracks, scope)
                folder_tracks = True
        voice = ctx.guild.voice_client
        async with player._lock:
            if all_tracks or folder_tracks:
                capacity = max(0, MAX_QUEUE_SIZE - len(player.queue))
                additions = []
                for track in tracks:
                    if len(additions) >= capacity:
                        break
                    try:
                        additions.append(self.song_from_local(track, ctx.author))
                    except commands.CommandError:
                        continue  # a file removed since the last scan shouldn't fail the whole shuffle
                if not additions:
                    label = f"folder **{_escape(scope)}**" if folder_tracks else "the library"
                    raise commands.CommandError(f"No local tracks could be added from {label}; it may be empty or the queue full.")
                random.shuffle(additions)
                player.queue.extend(additions)
                message = f"🔀 Added and shuffled **{len(additions)}** local tracks" + (f" from **{_escape(scope)}**." if folder_tracks else ".")
            else:
                random.shuffle(player.queue)
                message = f"🔀 Shuffled **{len(player.queue)}** queued tracks."
            should_start = bool(voice) and bool(player.queue) and player_can_start(player, voice)
        await ctx.send(message, allowed_mentions=discord.AllowedMentions.none())
        if should_start:
            await self.play_next(ctx.guild)
        await self.update_dashboard(ctx.guild)

    @commands.hybrid_command(name="rescan", description="Rescan the local audio library.")
    @commands.guild_only()
    @commands.cooldown(2, 30, commands.BucketType.guild)
    async def rescan(self, ctx: commands.Context) -> None:
        await ctx.defer()
        await self.refresh_library()
        await ctx.send(f"🔄 Found **{len(await self.library_snapshot())}** local tracks.")
        await self.update_dashboard(ctx.guild)

    @commands.hybrid_command(name="eq", aliases=["equalizer"], description="View or select a studio EQ preset.")
    @commands.guild_only()
    @require_same_voice()
    async def eq(self, ctx: commands.Context, preset: str | None = None) -> None:
        if preset is None:
            current = get_guild_player(self.bot, ctx.guild.id).eq_preset
            lines = [f"**{name}** — {description}" for name, description in EQ_DESCRIPTIONS.items()]
            await ctx.send(embed=discord.Embed(title=f"🎚️ EQ Presets • Current: {current}", description="\n".join(lines), color=discord.Color.purple()))
            await self.update_dashboard(ctx.guild)
            return
        preset = preset.casefold().strip()
        if preset not in EQ_PRESETS:
            raise commands.BadArgument(f"Unknown preset. Choose: {', '.join(EQ_PRESETS)}")
        player = get_guild_player(self.bot, ctx.guild.id)
        async with player._lock:
            player.eq_preset = preset
        await self.reload_current_stream(ctx.guild)
        await ctx.send(f"🎚️ EQ set to **{preset}** — {EQ_DESCRIPTIONS[preset]}")
        await self.update_dashboard(ctx.guild)

    async def _fetch_artwork(self, image_url: str) -> tuple[bytes, str]:
        if not self.http_session:
            raise commands.CommandError("The artwork service is not ready.")
        current_url = image_url
        for _ in range(4):
            if not url_has_allowed_domain(current_url, IMAGE_DOMAINS) or not await host_resolves_public(current_url):
                raise commands.BadArgument("Artwork must use a supported public image host.")
            async with self.http_session.get(current_url, allow_redirects=False) as response:
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.headers.get("Location")
                    if not location:
                        raise commands.CommandError("Artwork redirected without a destination.")
                    current_url = urljoin(current_url, location)
                    continue
                if response.status != 200:
                    raise commands.CommandError(f"Artwork download failed with HTTP {response.status}.")
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
                if content_type not in {"image/jpeg", "image/png", "image/webp"}:
                    raise commands.BadArgument("Artwork must be a JPEG, PNG, or WebP image.")
                declared = response.content_length
                if declared is not None and declared > MAX_ART_BYTES:
                    raise commands.BadArgument("Artwork exceeds the 5 MB limit.")
                body = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    body.extend(chunk)
                    if len(body) > MAX_ART_BYTES:
                        raise commands.BadArgument("Artwork exceeds the 5 MB limit.")
                if not body:
                    raise commands.CommandError("Artwork download returned an empty image.")
                return bytes(body), content_type
        raise commands.CommandError("Artwork redirected too many times.")

    @commands.hybrid_command(name="art", aliases=["albumart"], description="Show or safely download artwork for the current song.")
    @commands.guild_only()
    async def art(self, ctx: commands.Context, download: bool = False) -> None:
        player = get_guild_player(self.bot, ctx.guild.id)
        if not player.current or not player.current.thumbnail:
            raise commands.CommandError("The current track has no artwork.")
        image_url = player.current.thumbnail
        if not url_has_allowed_domain(image_url, IMAGE_DOMAINS):
            raise commands.CommandError("The artwork host is not supported.")
        if not download:
            embed = discord.Embed(title=player.current.title, color=discord.Color.purple())
            embed.set_image(url=image_url)
            await ctx.send(embed=embed)
            await self.update_dashboard(ctx.guild)
            return
        await ctx.defer()
        body, content_type = await self._fetch_artwork(image_url)
        suffix = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}[content_type]
        await ctx.send(file=discord.File(io.BytesIO(body), filename=f"album_art{suffix}"))
        await self.update_dashboard(ctx.guild)



async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Music(bot))
