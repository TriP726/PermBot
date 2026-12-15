"""Persistent AFK status with exact nickname restoration."""

import os
import time
from datetime import datetime, timezone

import discord
from discord.ext import commands

from utils.helpers import aload_json, aupdate_json

AFK_PATH = os.path.join("data", "afk.json")


class AFK(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.mention_cooldowns: dict[tuple[int, int], float] = {}

    @commands.hybrid_command(name="afk", description="Set your AFK status and optional reason.")
    @commands.guild_only()
    async def set_afk(self, ctx: commands.Context, *, reason: str = "AFK") -> None:
        reason = reason.strip()[:500] or "AFK"
        guild_id = str(ctx.guild.id)
        user_id = str(ctx.author.id)
        current_nick = ctx.author.nick
        if current_nick and current_nick.startswith("[AFK] "):
            current_nick = current_nick.removeprefix("[AFK] ") or None
        entry = {
            "reason": reason,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "display_name": ctx.author.display_name,
            "original_nick": current_nick,
        }

        def set_status(data: dict) -> None:
            guild_data = data.setdefault(guild_id, {})
            if not isinstance(guild_data, dict):
                data[guild_id] = guild_data = {}
            previous = guild_data.get(user_id)
            # Re-running !afk while already AFK must not record the "[AFK] ..." nick as the one to restore.
            if isinstance(previous, dict) and "original_nick" in previous:
                entry["original_nick"] = previous["original_nick"]
            guild_data[user_id] = entry

        await aupdate_json(AFK_PATH, set_status, {})
        try:
            if not ctx.author.display_name.startswith("[AFK] "):
                await ctx.author.edit(nick=f"[AFK] {ctx.author.display_name}"[:32], reason="Member enabled AFK status")
        except (discord.Forbidden, discord.HTTPException):
            pass

        embed = discord.Embed(
            description=f"💤 **{discord.utils.escape_markdown(ctx.author.display_name)}** is now AFK:\n*{discord.utils.escape_markdown(reason)}*",
            color=discord.Color.blurple(),
        )
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none(), delete_after=10)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not message.guild or message.author.bot:
            return
        guild_id = str(message.guild.id)
        author_id = str(message.author.id)
        removed: dict | None = None
        snapshot = await aload_json(AFK_PATH, {})
        if not isinstance(snapshot, dict):
            snapshot = {}
        stored_guild = snapshot.get(guild_id, {})
        if not isinstance(stored_guild, dict):
            stored_guild = {}
        is_afk_command = False
        if author_id in stored_guild:
            # Only parse the message as a command when the author is actually AFK.
            command_context = await self.bot.get_context(message)
            is_afk_command = bool(command_context.valid and command_context.command and command_context.command.qualified_name == "afk")
        if not is_afk_command and author_id in stored_guild:
            def clear_status(data: dict) -> dict | None:
                guild_data = data.get(guild_id, {})
                return guild_data.pop(author_id, None) if isinstance(guild_data, dict) else None

            removed = await aupdate_json(AFK_PATH, clear_status, {})

        if removed:
            try:
                original_nick = removed.get("original_nick")
                if "original_nick" not in removed and message.author.display_name.startswith("[AFK] "):
                    original_nick = message.author.display_name.removeprefix("[AFK] ")
                await message.author.edit(nick=original_nick, reason="Member returned from AFK")
            except (discord.Forbidden, discord.HTTPException):
                pass
            try:
                afk_time = datetime.fromisoformat(str(removed["timestamp"]))
                if afk_time.tzinfo is None:
                    afk_time = afk_time.replace(tzinfo=timezone.utc)
                time_text = discord.utils.format_dt(afk_time, "R")
            except (KeyError, TypeError, ValueError):
                time_text = "a while ago"
            await message.channel.send(
                f"👋 Welcome back {message.author.mention}! Your AFK status was set {time_text}.",
                allowed_mentions=discord.AllowedMentions(users=[message.author]),
                delete_after=8,
            )

        afk_data = await aload_json(AFK_PATH, {}) if removed else snapshot
        guild_data = afk_data.get(guild_id, {}) if isinstance(afk_data, dict) else {}
        if not isinstance(guild_data, dict) or not message.mentions or not guild_data:
            return
        now = time.monotonic()
        # Forget expired cooldowns so the dict can't grow for the life of the process.
        self.mention_cooldowns = {key: stamp for key, stamp in self.mention_cooldowns.items() if now - stamp < 10}
        for mentioned in message.mentions:
            member_id = str(mentioned.id)
            if member_id not in guild_data or mentioned.id == message.author.id:
                continue
            cooldown_key = (message.guild.id, mentioned.id)
            if now - self.mention_cooldowns.get(cooldown_key, 0.0) < 10:
                continue
            self.mention_cooldowns[cooldown_key] = now
            info = guild_data[member_id]
            if not isinstance(info, dict):
                continue
            reason = str(info.get("reason", "AFK"))[:500]
            try:
                afk_time = datetime.fromisoformat(str(info["timestamp"]))
                if afk_time.tzinfo is None:
                    afk_time = afk_time.replace(tzinfo=timezone.utc)
                time_text = discord.utils.format_dt(afk_time, "R")
            except (KeyError, TypeError, ValueError):
                time_text = "earlier"
            embed = discord.Embed(
                description=(
                    f"💤 **{discord.utils.escape_markdown(mentioned.display_name)}** is currently AFK:\n"
                    f"*{discord.utils.escape_markdown(reason)}* — ({time_text})"
                ),
                color=discord.Color.gold(),
            )
            await message.channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none(), delete_after=12)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AFK(bot))
