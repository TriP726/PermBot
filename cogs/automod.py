"""Automatic message filters: invite links, mass mentions and message floods."""

import datetime
import os
import re
import time
from collections import deque
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from utils.helpers import aupdate_json, aload_json, load_json, log, safe_int

MODCONFIG_FILE = os.path.join("data", "modconfig.json")

DEFAULTS = {
    "automod_enabled": False,
    "anti_invite": True,
    "anti_mention": True,
    "anti_spam": True,
    "mention_threshold": 5,
    "spam_threshold": 5,
    "spam_window": 3,
}

FILTER_KEYS = {"invite": "anti_invite", "mention": "anti_mention", "spam": "anti_spam"}

INVITE_PATTERN = re.compile(
    r"(?:https?://)?(?:www\.)?(?:discord(?:app)?\.com/invite|discord\.gg|discord\.me|dsc\.gg)/[A-Za-z0-9-]{2,}",
    re.IGNORECASE,
)

NOTICES = {
    "invite": "invite links are not allowed here",
    "mention": "mass mentions are not allowed here",
    "flood": "please slow down — you have been timed out for 60 seconds",
}
NOTICES_UNTIMED = {
    "flood": "please slow down",
}


def contains_invite(text: str) -> bool:
    return bool(INVITE_PATTERN.search(text or ""))


def mention_count(user_ids: list[int], role_ids: list[int]) -> int:
    """Distinct users plus distinct roles mentioned."""
    return len(set(user_ids)) + len(set(role_ids))


class FloodTracker:
    """Per-key sliding window of message times. Holds timestamps only, never message text."""

    def __init__(self, max_keys: int = 2_000):
        self.max_keys = max_keys
        self._hits: dict[tuple[int, int], deque[float]] = {}

    def hit(self, key: tuple[int, int], now: float, threshold: int, window: float) -> bool:
        """Record one message; True when `threshold` messages fall inside `window` seconds.

        The key is cleared on True so a blocked burst cannot immediately re-trigger.
        """
        if len(self._hits) > self.max_keys:
            self.prune(now)
        hits = self._hits.setdefault(key, deque())
        hits.append(now)
        cutoff = now - window
        while hits and hits[0] < cutoff:
            hits.popleft()
        if len(hits) >= threshold:
            self._hits.pop(key, None)
            return True
        return False

    def prune(self, now: float, max_age: float = 120.0) -> None:
        """Drop keys with no recent activity so the dict cannot grow without bound."""
        stale = [key for key, hits in self._hits.items() if not hits or hits[-1] < now - max_age]
        for key in stale:
            self._hits.pop(key, None)


def normalise_settings(stored: Any) -> dict[str, Any]:
    merged = {**DEFAULTS, **stored} if isinstance(stored, dict) else dict(DEFAULTS)
    for key in ("automod_enabled", "anti_invite", "anti_mention", "anti_spam"):
        merged[key] = bool(merged.get(key))
    merged["mention_threshold"] = max(3, min(50, safe_int(merged.get("mention_threshold"), 5)))
    merged["spam_threshold"] = max(3, min(30, safe_int(merged.get("spam_threshold"), 5)))
    merged["spam_window"] = max(2, min(60, safe_int(merged.get("spam_window"), 3)))
    return merged


class Automod(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.flood = FloodTracker()
        self._last_notice: dict[tuple[int, int], float] = {}
        self._missing_permission_logged: dict[tuple[int, str], float] = {}

    def settings(self, guild_id: int) -> dict[str, Any]:
        data = load_json(MODCONFIG_FILE, {})
        stored = data.get(str(guild_id), {}) if isinstance(data, dict) else {}
        return normalise_settings(stored)

    # ------------------------------------------------------------------
    # Listener
    # ------------------------------------------------------------------
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        guild = message.guild
        if guild is None:
            return
        if not isinstance(message.author, discord.Member):
            return
        author = message.author
        if author.bot or message.webhook_id is not None:
            return

        stored = await aload_json(MODCONFIG_FILE, {})
        config = stored.get(str(guild.id), {}) if isinstance(stored, dict) else {}
        settings = normalise_settings(config)
        if not settings["automod_enabled"]:
            return

        if getattr(guild, "owner_id", None) == author.id:
            return
        permissions = author.guild_permissions
        if getattr(permissions, "administrator", False) or getattr(permissions, "manage_messages", False):
            return

        action: str | None = None
        if settings["anti_invite"] and contains_invite(message.content):
            action = "invite"
        elif settings["anti_mention"] and mention_count(
            list(message.raw_mentions), list(message.raw_role_mentions)
        ) >= settings["mention_threshold"]:
            action = "mention"
        elif settings["anti_spam"] and self.flood.hit(
            (guild.id, author.id),
            time.monotonic(),
            settings["spam_threshold"],
            float(settings["spam_window"]),
        ):
            action = "flood"
        if action is None:
            return

        timed_out = False
        if action == "flood":
            timed_out = await self._timeout(message)
        await self._delete(message)
        await self._notice(message, action, timed_out=timed_out)
        await self._log_action(message, action, timed_out=timed_out)

    async def _delete(self, message: discord.Message) -> None:
        try:
            await message.delete()
        except discord.NotFound:
            pass
        except discord.Forbidden:
            self._report_missing_permission(message.guild, "manage_messages")
        except discord.HTTPException as exc:
            log.warning("AutoMod could not delete a message in guild %s: %s", message.guild.id, exc)
        except Exception:
            log.exception("AutoMod message deletion failed in guild %s", message.guild.id)

    async def _timeout(self, message: discord.Message) -> bool:
        try:
            await message.author.timeout(
                datetime.timedelta(seconds=60),
                reason="[PermBot AutoMod] Message flood",
            )
            return True
        except discord.NotFound:
            return False
        except discord.Forbidden:
            self._report_missing_permission(message.guild, "moderate_members")
            return False
        except discord.HTTPException as exc:
            log.warning("AutoMod could not time out a member in guild %s: %s", message.guild.id, exc)
            return False
        except Exception:
            log.exception("AutoMod timeout failed in guild %s", message.guild.id)
            return False

    def _report_missing_permission(self, guild: discord.Guild, permission: str) -> None:
        key = (guild.id, permission)
        now = time.monotonic()
        if now - self._missing_permission_logged.get(key, 0.0) < 3_600:
            return
        self._missing_permission_logged[key] = now
        log.warning(
            "AutoMod is enabled in guild %s but the bot lacks %s; filtering is limited there.",
            guild.id,
            permission,
        )

    async def _notice(self, message: discord.Message, action: str, *, timed_out: bool = False) -> None:
        key = (message.guild.id, message.author.id)
        now = time.monotonic()
        if now - self._last_notice.get(key, 0.0) < 15:
            return
        self._last_notice[key] = now
        if len(self._last_notice) > 2_000:
            self._last_notice = {notice_key: stamp for notice_key, stamp in self._last_notice.items() if now - stamp < 60}
        notice = NOTICES[action]
        if action == "flood" and not timed_out:
            notice = NOTICES_UNTIMED["flood"]
        try:
            await message.channel.send(
                f"{message.author.mention}, {notice}.",
                allowed_mentions=discord.AllowedMentions(users=[message.author]),
                delete_after=8,
            )
        except discord.HTTPException as exc:
            log.debug("AutoMod notice could not be sent in guild %s: %s", message.guild.id, exc)

    async def _log_action(self, message: discord.Message, action: str, *, timed_out: bool = False) -> None:
        moderation = self.bot.get_cog("Moderation")
        if moderation is None:
            return
        embed = discord.Embed(
            title="🛡️ AutoMod Action",
            color=discord.Color.orange(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(
            name="Member",
            value=f"{discord.utils.escape_markdown(message.author.display_name)} (`{message.author.id}`)",
            inline=False,
        )
        embed.add_field(name="Channel", value=getattr(message.channel, "mention", str(message.channel)), inline=True)
        embed.add_field(name="Filter", value=action.capitalize(), inline=True)
        if action == "flood":
            action_text = "60-second timeout and message deleted" if timed_out else "Message deleted (timeout failed)"
        else:
            action_text = "Message deleted"
        embed.add_field(name="Action", value=action_text, inline=True)
        # The message text is deliberately omitted: Moderation.on_message_delete already logs it.
        try:
            await moderation.log_action(message.guild, embed)
        except Exception:
            log.exception("AutoMod could not write to the moderation log in guild %s", message.guild.id)

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    @commands.hybrid_group(
        name="automod",
        invoke_without_command=True,
        fallback="status",
        description="View or configure automatic message filters.",
    )
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def automod(self, ctx: commands.Context) -> None:
        settings = self.settings(ctx.guild.id)
        stored = await aload_json(MODCONFIG_FILE, {})
        guild_config = stored.get(str(ctx.guild.id), {}) if isinstance(stored, dict) else {}
        channel_id = None
        if isinstance(guild_config, dict):
            channel_id = guild_config.get("mod_logs") or guild_config.get("modlog_channel")
        channel = ctx.guild.get_channel(safe_int(channel_id)) if channel_id else None
        private_log = isinstance(channel, discord.TextChannel) and not channel.permissions_for(
            ctx.guild.default_role
        ).view_channel

        me = ctx.guild.me
        permissions = me.guild_permissions if me else None
        can_delete = bool(permissions and permissions.manage_messages)
        can_timeout = bool(permissions and permissions.moderate_members)

        embed = discord.Embed(title="🛡️ Automatic Message Filters", color=discord.Color.blurple())
        embed.add_field(name="Filtering", value="🔴 **ON**" if settings["automod_enabled"] else "⚪ **OFF**", inline=False)
        embed.add_field(name="Invite links", value="✅ on" if settings["anti_invite"] else "❌ off", inline=True)
        embed.add_field(name="Mass mentions", value="✅ on" if settings["anti_mention"] else "❌ off", inline=True)
        embed.add_field(name="Message floods", value="✅ on" if settings["anti_spam"] else "❌ off", inline=True)
        embed.add_field(
            name="Limits",
            value=(
                f"Flood: `{settings['spam_threshold']}` messages / `{settings['spam_window']}`s\n"
                f"Mass mention: `{settings['mention_threshold']}` distinct mentions"
            ),
            inline=False,
        )
        embed.add_field(name="Private moderation log", value="✅ configured" if private_log else "❌ not configured", inline=True)
        embed.add_field(
            name="Bot permissions",
            value=f"Manage Messages: {'✅' if can_delete else '❌'}\nModerate Members: {'✅' if can_timeout else '❌'}",
            inline=True,
        )
        embed.set_footer(text="Nothing is filtered until an administrator runs /automod on.")
        await ctx.send(embed=embed, ephemeral=ctx.interaction is not None)

    async def _save(self, guild_id: int, updates: dict[str, Any]) -> None:
        def store(data: dict) -> None:
            guild_config = data.get(str(guild_id))
            if not isinstance(guild_config, dict):
                data[str(guild_id)] = guild_config = {}
            guild_config.update(updates)

        await aupdate_json(MODCONFIG_FILE, store, {})

    @automod.command(name="on", description="Turn automatic filtering on in this server.")
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def automod_on(self, ctx: commands.Context) -> None:
        await self._save(ctx.guild.id, {"automod_enabled": True})
        await ctx.send("🛡️ Automatic filters are now **ON**. Run `!automod` to review the limits.")

    @automod.command(name="off", description="Turn automatic filtering off in this server.")
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def automod_off(self, ctx: commands.Context) -> None:
        await self._save(ctx.guild.id, {"automod_enabled": False})
        await ctx.send("⚪ Automatic filters are now **OFF**.")

    @automod.command(name="filter", description="Enable or disable one automatic filter.")
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    @app_commands.choices(name=[
        app_commands.Choice(name="Invite links", value="invite"),
        app_commands.Choice(name="Mass mentions", value="mention"),
        app_commands.Choice(name="Message floods", value="spam"),
    ])
    async def automod_filter(self, ctx: commands.Context, name: str, enabled: bool) -> None:
        key = FILTER_KEYS.get(name.strip().lower())
        if key is None:
            raise commands.BadArgument("Filter must be `invite`, `mention` or `spam`.")
        await self._save(ctx.guild.id, {key: enabled})
        await ctx.send(f"🛡️ The **{name.strip().lower()}** filter is now **{'ON' if enabled else 'OFF'}**.")

    @automod.command(name="limits", description="Set the flood and mass-mention limits.")
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def automod_limits(
        self,
        ctx: commands.Context,
        spam_messages: commands.Range[int, 3, 30],
        spam_seconds: commands.Range[int, 2, 60],
        mentions: commands.Range[int, 3, 50],
    ) -> None:
        await self._save(
            ctx.guild.id,
            {
                "spam_threshold": spam_messages,
                "spam_window": spam_seconds,
                "mention_threshold": mentions,
            },
        )
        await ctx.send(
            f"🛡️ Flood limit: **{spam_messages} messages / {spam_seconds}s**. "
            f"Mass mention limit: **{mentions} mentions**."
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Automod(bot))
