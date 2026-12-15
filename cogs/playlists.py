"""Persistent personal playlists and favorites with hybrid commands."""

import asyncio
import os
from typing import Any

import discord
from discord.ext import commands

from cogs.player_state import MAX_QUEUE_SIZE, get_guild_player, player_can_start
from utils.helpers import delete_after_delay, format_duration, load_json, safe_int, aupdate_json

DATA_FILE = os.path.join("data", "playlists.json")
DEFAULT_DATA = {"users": {}, "favorites": {}}
MAX_SAVED_TRACKS = 100


def load_data() -> dict[str, Any]:
    data = load_json(DATA_FILE, DEFAULT_DATA)
    if not isinstance(data, dict):
        return {"users": {}, "favorites": {}}
    if not isinstance(data.get("users"), dict):
        data["users"] = {}
    if not isinstance(data.get("favorites"), dict):
        data["favorites"] = {}
    return data


def mutable_user_playlists(data: dict[str, Any], user_id: str) -> dict[str, list[dict[str, Any]]]:
    users = data.setdefault("users", {})
    if not isinstance(users, dict):
        data["users"] = users = {}
    playlists = users.setdefault(user_id, {})
    if not isinstance(playlists, dict):
        users[user_id] = playlists = {}
    return playlists


def mutable_user_favorites(data: dict[str, Any], user_id: str) -> list[dict[str, Any]]:
    all_favorites = data.setdefault("favorites", {})
    if not isinstance(all_favorites, dict):
        data["favorites"] = all_favorites = {}
    favorites = all_favorites.setdefault(user_id, [])
    if not isinstance(favorites, list):
        all_favorites[user_id] = favorites = []
    return favorites


def clean_playlist_name(name: str) -> str:
    result = " ".join(name.casefold().split())[:50]
    if not result:
        raise commands.BadArgument("Playlist name cannot be empty.")
    return result


def track_record(track: Any) -> dict[str, Any]:
    return {
        "title": str(getattr(track, "title", "Unknown"))[:200],
        "url": str(getattr(track, "webpage_url", "") or getattr(track, "url", ""))[:2000],
        "duration": max(0, int(getattr(track, "duration", 0) or 0)),
        "artist": str(getattr(track, "artist", "Unknown"))[:200],
        "is_local": bool(getattr(track, "is_local", False)),
    }


class Playlists(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    def user_playlists(self, user_id: int) -> dict[str, list[dict[str, Any]]]:
        playlists = load_data()["users"].get(str(user_id), {})
        return playlists if isinstance(playlists, dict) else {}

    def user_favorites(self, user_id: int) -> list[dict[str, Any]]:
        favorites = load_data()["favorites"].get(str(user_id), [])
        return [record for record in favorites[:MAX_SAVED_TRACKS] if isinstance(record, dict)] if isinstance(favorites, list) else []

    async def queue_saved_tracks(self, ctx: commands.Context, records: list[dict[str, Any]]) -> int:
        music = self.bot.get_cog("Music")
        if not music:
            raise commands.CommandError("The music service is unavailable.")
        voice = await music.ensure_voice(ctx.guild, ctx.author)
        resolved = []
        for record in records[:MAX_SAVED_TRACKS]:
            if not isinstance(record, dict):
                continue
            query = str(record.get("title", "")) if record.get("is_local") else str(record.get("url") or record.get("title", ""))
            if not query:
                continue
            try:
                resolved.append(await music.resolve_track(query, ctx.author))
            except commands.CommandError:
                # Expired/unsupported historic URLs can still be recovered by title.
                title = str(record.get("title", ""))
                if title and title != query:
                    try:
                        resolved.append(await music.resolve_track(title, ctx.author))
                    except commands.CommandError:
                        pass
        if not resolved:
            raise commands.CommandError("No saved tracks could be resolved.")
        player = get_guild_player(self.bot, ctx.guild.id)
        if isinstance(ctx.channel, discord.TextChannel):
            player.text_channel = ctx.channel
        async with player._lock:
            capacity = max(0, MAX_QUEUE_SIZE - len(player.queue))
            resolved = resolved[:capacity]
            if not resolved:
                raise commands.CommandError("The active queue is full.")
            player.queue.extend(resolved)
            should_start = player_can_start(player, voice)
        if should_start:
            await music.play_next(ctx.guild)
        else:
            await music.update_dashboard(ctx.guild)
        return len(resolved)

    @commands.hybrid_command(name="favorite", aliases=["fav", "star"], description="Save the currently playing track to your favorites.")
    @commands.guild_only()
    async def favorite_current_song(self, ctx: commands.Context) -> None:
        player = get_guild_player(self.bot, ctx.guild.id)
        if not player.current:
            await ctx.send("❌ Nothing is currently playing.", ephemeral=ctx.interaction is not None)
            return
        record = track_record(player.current)
        user_id = str(ctx.author.id)

        def add_favorite(data: dict) -> tuple[bool, int]:
            favorites = mutable_user_favorites(data, user_id)
            duplicate = any(
                isinstance(item, dict)
                and (
                    (str(item.get("url", "")) == record["url"] and bool(record["url"]))
                    or str(item.get("title", "")).casefold() == record["title"].casefold()
                )
                for item in favorites
            )
            if duplicate:
                return False, len(favorites)
            if len(favorites) >= MAX_SAVED_TRACKS:
                return False, len(favorites)
            favorites.append(record)
            return True, len(favorites)

        added, count = await aupdate_json(DATA_FILE, add_favorite, DEFAULT_DATA)
        title = discord.utils.escape_markdown(record["title"])
        message = f"⭐ Added **{title}** to Favorites (`{count}` total)." if added else f"⭐ **{title}** is already saved, or Favorites reached {MAX_SAVED_TRACKS} tracks."
        response = await ctx.send(message, allowed_mentions=discord.AllowedMentions.none())
        if ctx.interaction is None:
            asyncio.create_task(delete_after_delay(response, 10))

    @commands.hybrid_command(name="favorites", aliases=["favs", "stars"], description="List your favorite tracks.")
    async def list_favorites(self, ctx: commands.Context) -> None:
        favorites = self.user_favorites(ctx.author.id)
        if not favorites:
            await ctx.send("⭐ You have not saved any favorites yet.")
            return
        embed = discord.Embed(
            title=f"⭐ {ctx.author.display_name}'s Favorite Tracks",
            description=f"{len(favorites)} saved track(s) • Use `!playfavs` or `/playfavs`.",
            color=discord.Color.gold(),
        )
        for index, record in enumerate(favorites[:15], 1):
            title = discord.utils.escape_markdown(str(record.get("title", "Unknown"))[:100])
            artist = discord.utils.escape_markdown(str(record.get("artist", "Unknown"))[:100])
            embed.add_field(name=f"`{index}.` {title}", value=f"`{format_duration(safe_int(record.get('duration', 0)))}` • {artist}", inline=False)
        if len(favorites) > 15:
            embed.set_footer(text=f"…and {len(favorites) - 15} more")
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @commands.hybrid_command(name="playfavs", aliases=["playfav", "favplay"], description="Queue your favorite tracks.")
    @commands.guild_only()
    async def play_favorites(self, ctx: commands.Context) -> None:
        favorites = self.user_favorites(ctx.author.id)
        if not favorites:
            await ctx.send("❌ Your Favorites list is empty.", ephemeral=True)
            return
        await ctx.defer()
        count = await self.queue_saved_tracks(ctx, favorites)
        await ctx.send(f"⭐ Queued **{count}** favorite track(s).")

    @commands.hybrid_group(name="playlist", aliases=["pl"], invoke_without_command=True, fallback="help", description="Create and play personal playlists.")
    async def playlist_group(self, ctx: commands.Context) -> None:
        embed = discord.Embed(title="📂 Personal Playlists", color=discord.Color.blurple())
        embed.description = (
            "`playlist create <name>` • `delete <name>` • `add <name> [query]`\n"
            "`remove <name> <number>` • `list` • `view <name>` • `play <name>`\n"
            "Every subcommand supports both `!playlist …` and `/playlist …`."
        )
        await ctx.send(embed=embed)

    @playlist_group.command(name="create", aliases=["new"], description="Create a personal playlist.")
    async def create_playlist(self, ctx: commands.Context, name: str) -> None:
        clean_name = clean_playlist_name(name)
        user_id = str(ctx.author.id)

        def create(data: dict) -> bool:
            playlists = mutable_user_playlists(data, user_id)
            if clean_name in playlists:
                return False
            playlists[clean_name] = []
            return True

        created = await aupdate_json(DATA_FILE, create, DEFAULT_DATA)
        await ctx.send(f"✅ Playlist **{discord.utils.escape_markdown(clean_name)}** {'created' if created else 'already exists'}.", allowed_mentions=discord.AllowedMentions.none())

    @playlist_group.command(name="delete", aliases=["del", "removepl"], description="Delete one of your playlists.")
    async def delete_playlist(self, ctx: commands.Context, name: str) -> None:
        clean_name = clean_playlist_name(name)
        user_id = str(ctx.author.id)

        def delete(data: dict) -> bool:
            playlists = mutable_user_playlists(data, user_id)
            return playlists.pop(clean_name, None) is not None

        deleted = await aupdate_json(DATA_FILE, delete, DEFAULT_DATA)
        await ctx.send(("🗑️ Deleted" if deleted else "❌ Could not find") + f" playlist **{discord.utils.escape_markdown(clean_name)}**.")

    @playlist_group.command(name="add", description="Add a query, or the active track, to a playlist.")
    @commands.guild_only()
    async def add_to_playlist(self, ctx: commands.Context, name: str, *, query: str | None = None) -> None:
        clean_name = clean_playlist_name(name)
        if query:
            record = {"title": query[:200], "url": query[:2000], "duration": 0, "artist": "Custom", "is_local": False}
        else:
            current = get_guild_player(self.bot, ctx.guild.id).current
            if not current:
                raise commands.CommandError("Nothing is playing; provide a song query.")
            record = track_record(current)
        user_id = str(ctx.author.id)

        def add(data: dict) -> int:
            playlists = mutable_user_playlists(data, user_id)
            if clean_name not in playlists:
                return -1
            tracks = playlists[clean_name]
            if not isinstance(tracks, list):
                return -3
            if len(tracks) >= MAX_SAVED_TRACKS:
                return -2
            tracks.append(record)
            return len(tracks)

        count = await aupdate_json(DATA_FILE, add, DEFAULT_DATA)
        if count == -1:
            raise commands.BadArgument("That playlist does not exist.")
        if count == -2:
            raise commands.CommandError(f"Playlists are limited to {MAX_SAVED_TRACKS} tracks.")
        if count == -3:
            raise commands.CommandError("That playlist has malformed stored data; restore it from a backup.")
        await ctx.send(f"✅ Added **{discord.utils.escape_markdown(record['title'])}** to **{discord.utils.escape_markdown(clean_name)}** (`{count}` tracks).", allowed_mentions=discord.AllowedMentions.none())

    @playlist_group.command(name="remove", aliases=["rem"], description="Remove a track by its displayed number.")
    async def remove_from_playlist(self, ctx: commands.Context, name: str, index: commands.Range[int, 1, 100]) -> None:
        clean_name = clean_playlist_name(name)
        user_id = str(ctx.author.id)

        def remove(data: dict) -> dict[str, Any] | None:
            tracks = mutable_user_playlists(data, user_id).get(clean_name)
            if not isinstance(tracks, list) or index > len(tracks):
                return None
            return tracks.pop(index - 1)

        removed = await aupdate_json(DATA_FILE, remove, DEFAULT_DATA)
        if not removed:
            raise commands.BadArgument("Playlist or track number was not found.")
        await ctx.send(f"🗑️ Removed **{discord.utils.escape_markdown(str(removed.get('title', 'Unknown')))}**.", allowed_mentions=discord.AllowedMentions.none())

    @playlist_group.command(name="list", aliases=["all"], description="List your personal playlists.")
    async def list_user_playlists(self, ctx: commands.Context) -> None:
        playlists = self.user_playlists(ctx.author.id)
        if not playlists:
            await ctx.send("📂 You have no saved playlists.")
            return
        embed = discord.Embed(title=f"📂 {ctx.author.display_name}'s Playlists", color=discord.Color.blurple())
        for name, tracks in list(playlists.items())[:25]:
            if not isinstance(tracks, list):
                continue
            valid_tracks = [track for track in tracks if isinstance(track, dict)]
            duration = sum(max(0, safe_int(track.get("duration", 0))) for track in valid_tracks)
            embed.add_field(
                name=f"📁 {discord.utils.escape_markdown(str(name))[:200]}",
                value=f"`{len(valid_tracks)}` tracks • `{format_duration(duration)}`",
                inline=True,
            )
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @playlist_group.command(name="view", aliases=["show"], description="View tracks in one playlist.")
    async def view_playlist(self, ctx: commands.Context, name: str) -> None:
        clean_name = clean_playlist_name(name)
        tracks = self.user_playlists(ctx.author.id).get(clean_name)
        if tracks is None:
            raise commands.BadArgument("That playlist does not exist.")
        if not isinstance(tracks, list):
            raise commands.CommandError("That playlist has malformed stored data; restore it from a backup.")
        tracks = [record for record in tracks[:MAX_SAVED_TRACKS] if isinstance(record, dict)]
        embed = discord.Embed(title=f"📁 {clean_name}", color=discord.Color.blurple())
        if not tracks:
            embed.description = "This playlist is empty."
        for index, record in enumerate(tracks[:15], 1):
            title = discord.utils.escape_markdown(str(record.get("title", "Unknown"))[:100])
            artist = discord.utils.escape_markdown(str(record.get("artist", "Unknown"))[:100])
            embed.add_field(name=f"`{index}.` {title}", value=f"`{format_duration(safe_int(record.get('duration', 0)))}` • {artist}", inline=False)
        if len(tracks) > 15:
            embed.set_footer(text=f"…and {len(tracks) - 15} more")
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @playlist_group.command(name="play", description="Queue every track in a playlist.")
    @commands.guild_only()
    async def play_playlist(self, ctx: commands.Context, name: str) -> None:
        clean_name = clean_playlist_name(name)
        tracks = self.user_playlists(ctx.author.id).get(clean_name)
        if tracks is None:
            raise commands.BadArgument("That playlist does not exist.")
        if not isinstance(tracks, list):
            raise commands.CommandError("That playlist has malformed stored data; restore it from a backup.")
        tracks = [record for record in tracks[:MAX_SAVED_TRACKS] if isinstance(record, dict)]
        if not tracks:
            raise commands.CommandError("That playlist is empty.")
        await ctx.defer()
        count = await self.queue_saved_tracks(ctx, tracks)
        await ctx.send(f"🎵 Queued **{count}** track(s) from **{discord.utils.escape_markdown(clean_name)}**.")

    @commands.hybrid_command(name="playlists", description="List your personal playlists.")
    async def playlists_alias(self, ctx: commands.Context) -> None:
        await self.list_user_playlists.callback(self, ctx)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Playlists(bot))
