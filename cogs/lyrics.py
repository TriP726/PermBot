"""Optional LRCLIB lyric lookup."""

import asyncio
import json

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from cogs.player_state import guild_players


class Lyrics(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.session: aiohttp.ClientSession | None = None

    async def cog_load(self) -> None:
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8))

    async def cog_unload(self) -> None:
        if self.session and not self.session.closed:
            await self.session.close()

    async def fetch_lyrics(self, track_name: str) -> str | None:
        cleaned = track_name.strip()
        for extension in (".mp3", ".wav", ".ogg", ".m4a", ".flac", ".mp4", ".mkv", ".webm"):
            if cleaned.casefold().endswith(extension):
                cleaned = cleaned[: -len(extension)]
                break
        if not cleaned or not self.session:
            return None
        try:
            async with self.session.get(
                "https://lrclib.net/api/search",
                params={"q": cleaned[:300]},
                headers={"Accept": "application/json"},
            ) as response:
                if response.status != 200 or response.content_length and response.content_length > 2_000_000:
                    return None
                # content.read(n) returns whatever is buffered (possibly a partial chunk); accumulate the full
                # body with a hard 2 MB cap instead.
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.content.iter_chunked(65_536):
                    size += len(chunk)
                    if size > 2_000_000:
                        return None
                    chunks.append(chunk)
                payload = b"".join(chunks)
                data = json.loads(payload)
        except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(data, list):
            return None
        for item in data:
            if isinstance(item, dict):
                lyrics = item.get("plainLyrics") or item.get("syncedLyrics")
                if isinstance(lyrics, str) and lyrics.strip():
                    return lyrics
        return None

    @commands.hybrid_command(name="lyrics", description="Look up lyrics for the active song or a supplied title via LRCLIB.")
    @commands.cooldown(2, 10, commands.BucketType.user)
    @app_commands.describe(query="Song title; leave blank to use the active track")
    async def lyrics(self, ctx: commands.Context, *, query: str | None = None) -> None:
        target_title = query.strip() if query else None
        if not target_title and ctx.guild:
            player = guild_players.get(ctx.guild.id)
            if player and player.current:
                target_title = player.current.title
        if not target_title:
            await ctx.send("❌ No active track or song title was provided.", ephemeral=True)
            return
        await ctx.defer(ephemeral=ctx.interaction is not None)
        lyrics_text = await self.fetch_lyrics(target_title)
        if not lyrics_text:
            await ctx.send("❌ LRCLIB did not return lyrics for that title.", ephemeral=ctx.interaction is not None)
            return
        chunks = [lyrics_text[index : index + 3900] for index in range(0, min(len(lyrics_text), 19_500), 3900)]
        safe_title = target_title.replace("\n", " ")[:200]
        for index, chunk in enumerate(chunks, 1):
            suffix = f" (Part {index}/{len(chunks)})" if len(chunks) > 1 else ""
            embed = discord.Embed(title=f"📜 Lyrics: {safe_title}{suffix}"[:256], description=chunk, color=discord.Color.purple())
            embed.set_footer(text="Lyrics query and results provided by LRCLIB")
            await ctx.send(embed=embed, ephemeral=ctx.interaction is not None, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Lyrics(bot))
