"""Paginated, filterable, click-to-play local music library."""

import asyncio
import math
import os
import random
from pathlib import Path
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.player_state import MAX_QUEUE_SIZE, Song, get_guild_player, player_can_start
from utils.audio import scan_library
from utils.helpers import format_duration

ROOT = Path(__file__).resolve().parent.parent
MUSIC_DIRECTORIES = ("music", "songs", "audio", "library", "local_music")


def get_local_music_files(
    filter_query: str | None = None,
    extra_directories: list[str] | tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Scan every supported/configured local directory and deduplicate file paths."""
    all_files: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    directories = [ROOT / name for name in MUSIC_DIRECTORIES]
    directories.extend(Path(value).expanduser() for value in extra_directories if str(value).strip())
    seen_directories: set[str] = set()
    for directory in directories:
        canonical_directory = os.path.normcase(os.path.realpath(directory))
        if canonical_directory in seen_directories:
            continue
        seen_directories.add(canonical_directory)
        if not directory.is_dir():
            continue
        for item in scan_library(str(directory)):
            canonical = os.path.normcase(os.path.realpath(str(item.get("path", ""))))
            if not canonical or canonical in seen_paths:
                continue
            seen_paths.add(canonical)
            item["path"] = canonical
            all_files.append(item)
    all_files.sort(key=lambda track: (str(track.get("artist", "")).casefold(), str(track.get("title", "")).casefold()))
    if filter_query and filter_query.strip():
        words = filter_query.casefold().split()
        all_files = [
            track
            for track in all_files
            if all(
                word in f"{track.get('artist', '')} {track.get('title', '')} {Path(str(track.get('path', ''))).name}".casefold()
                for word in words
            )
        ]
    return all_files


def song_from_metadata(metadata: dict[str, Any], requester: discord.Member) -> Song:
    path = str(metadata["path"])
    return Song(
        {
            "title": metadata.get("title", Path(path).stem),
            "artist": metadata.get("artist", "Local Music"),
            "duration": metadata.get("duration", 0),
            "url": path,
            "webpage_url": "",
            "thumbnail": None,
            "is_local": True,
            "local_path": path,
        },
        requester,
    )


class LibrarySongSelect(discord.ui.Select):
    def __init__(self, page_files: list[dict[str, Any]], bot: commands.Bot):
        self.bot = bot
        self.page_files = page_files
        options = []
        for index, track in enumerate(page_files):
            options.append(
                discord.SelectOption(
                    label=f"{index + 1}. {str(track.get('title', 'Unknown'))}"[:100],
                    description=f"{track.get('artist', 'Local')} • {format_duration(track.get('duration', 0))}"[:100],
                    value=str(index),
                    emoji="🎵",
                )
            )
        super().__init__(placeholder="Select a local track to play…", options=options, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("This control is only available in a server.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        track = self.page_files[int(self.values[0])]
        if not Path(str(track.get("path", ""))).is_file():
            await interaction.followup.send("❌ That local file is no longer available; reopen the library.", ephemeral=True)
            return
        music = self.bot.get_cog("Music")
        if not music:
            await interaction.followup.send("❌ The music service is unavailable.", ephemeral=True)
            return
        song = song_from_metadata(track, interaction.user)
        try:
            await music.queue_resolved_song(interaction, interaction.user, song)
        except commands.CommandError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        await interaction.followup.send(f"🎵 Queued **{song.title}**.", ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class LibraryPaginationView(discord.ui.View):
    def __init__(
        self,
        bot: commands.Bot,
        owner_id: int,
        files: list[dict[str, Any]],
        page: int = 0,
        query: str | None = None,
    ):
        super().__init__(timeout=180)
        self.bot = bot
        self.owner_id = owner_id
        self.files = files
        self.per_page = 10
        self.total_pages = max(1, math.ceil(len(files) / self.per_page))
        self.page = max(0, min(page, self.total_pages - 1))
        self.query = query
        self.refresh_items()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message("Open your own library with `!list` or `/list`.", ephemeral=True)
        return False

    def current_page_files(self) -> list[dict[str, Any]]:
        start = self.page * self.per_page
        return self.files[start : start + self.per_page]

    def refresh_items(self) -> None:
        self.clear_items()
        page_files = self.current_page_files()
        if page_files:
            self.add_item(LibrarySongSelect(page_files, self.bot))
        previous = discord.ui.Button(label="Previous", emoji="◀️", style=discord.ButtonStyle.secondary, disabled=self.page == 0, row=1)
        previous.callback = self.previous_page
        self.add_item(previous)
        next_button = discord.ui.Button(
            label="Next",
            emoji="▶️",
            style=discord.ButtonStyle.secondary,
            disabled=self.page >= self.total_pages - 1,
            row=1,
        )
        next_button.callback = self.next_page
        self.add_item(next_button)
        shuffle = discord.ui.Button(label="Shuffle All", emoji="🔀", style=discord.ButtonStyle.primary, row=1)
        shuffle.callback = self.shuffle_all
        self.add_item(shuffle)

    def build_embed(self) -> discord.Embed:
        embed = discord.Embed(title="📁 Local Audio Library", color=discord.Color.blurple())
        if not self.files:
            embed.description = "No matching local audio files were found."
        else:
            start = self.page * self.per_page
            lines = []
            for index, track in enumerate(self.current_page_files(), start=start + 1):
                title = discord.utils.escape_markdown(str(track.get("title", "Unknown"))[:80])
                artist = discord.utils.escape_markdown(str(track.get("artist", "Local"))[:60])
                lines.append(f"`{index:03d}.` **{title}** • *{artist}* `[{format_duration(track.get('duration', 0))}]`")
            embed.description = "\n".join(lines)
        footer = f"Page {self.page + 1}/{self.total_pages} • {len(self.files)} track(s)"
        if self.query:
            footer += f" • Filter: {self.query[:80]}"
        embed.set_footer(text=footer)
        return embed

    async def previous_page(self, interaction: discord.Interaction) -> None:
        self.page = max(0, self.page - 1)
        self.refresh_items()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def next_page(self, interaction: discord.Interaction) -> None:
        self.page = min(self.total_pages - 1, self.page + 1)
        self.refresh_items()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def shuffle_all(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        cog = self.bot.get_cog("Library")
        if not cog:
            await interaction.followup.send("❌ The library service is unavailable.", ephemeral=True)
            return
        try:
            count = await cog.queue_tracks(interaction.guild, interaction.channel, interaction.user, self.files, shuffle=True)
        except commands.CommandError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        await interaction.followup.send(f"🔀 Added **{count}** shuffled local tracks.", ephemeral=True)


class Library(commands.Cog):
    """Local music browsing and bulk queue commands."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.extra_directories = (str(bot.config.get("library_path", ROOT / "library")),)

    async def scan(self, query: str | None = None) -> list[dict[str, Any]]:
        return await asyncio.to_thread(get_local_music_files, query, self.extra_directories)

    async def queue_tracks(
        self,
        guild: discord.Guild,
        channel: discord.abc.Messageable,
        member: discord.Member,
        tracks: list[dict[str, Any]],
        *,
        shuffle: bool,
    ) -> int:
        music = self.bot.get_cog("Music")
        if not music:
            raise commands.CommandError("The music service is unavailable.")
        player = get_guild_player(self.bot, guild.id)
        async with player._lock:
            capacity = max(0, MAX_QUEUE_SIZE - len(player.queue))
        if capacity == 0:
            raise commands.CommandError("The active queue is full.")
        voice = await music.ensure_voice(guild, member)
        ordered = list(tracks)
        if shuffle:
            random.shuffle(ordered)
        songs: list[Song] = []
        for track in ordered:
            if isinstance(track, dict) and Path(str(track.get("path", ""))).is_file():
                songs.append(song_from_metadata(track, member))
                if len(songs) >= capacity:
                    break
        if not songs:
            raise commands.CommandError("No playable local files were found.")
        if isinstance(channel, discord.TextChannel):
            player.text_channel = channel
        async with player._lock:
            capacity = max(0, MAX_QUEUE_SIZE - len(player.queue))
            songs = songs[:capacity]
            if not songs:
                raise commands.CommandError("The active queue is full.")
            player.queue.extend(songs)
            should_start = player_can_start(player, voice)
        if should_start:
            await music.play_next(guild)
        else:
            await music.update_dashboard(guild)
        return len(songs)

    @commands.hybrid_command(
        name="list",
        aliases=["library", "songs", "tracks", "locallist"],
        description="Browse/filter local songs with pagination and click-to-play selection.",
    )
    @commands.guild_only()
    @app_commands.describe(search="Optional artist, title, or filename filter")
    async def list_cmd(self, ctx: commands.Context, *, search: str | None = None) -> None:
        files = await self.scan(search)
        view = LibraryPaginationView(self.bot, ctx.author.id, files, query=search)
        await ctx.send(embed=view.build_embed(), view=view)

    @commands.hybrid_command(name="shuffleall", aliases=["shuffle_all", "randomall"], description="Add every local-library track in shuffled order.")
    @commands.guild_only()
    async def shuffleall(self, ctx: commands.Context) -> None:
        await ctx.defer()
        files = await self.scan()
        count = await self.queue_tracks(ctx.guild, ctx.channel, ctx.author, files, shuffle=True)
        await ctx.send(f"🔀 Added **{count}** shuffled local tracks.")

    @commands.hybrid_command(name="playall", aliases=["queueall"], description="Queue every local-library track in sorted order.")
    @commands.guild_only()
    async def playall(self, ctx: commands.Context) -> None:
        await ctx.defer()
        files = await self.scan()
        count = await self.queue_tracks(ctx.guild, ctx.channel, ctx.author, files, shuffle=False)
        await ctx.send(f"🎶 Added **{count}** local tracks in library order.")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Library(bot))
