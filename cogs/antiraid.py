"""Persistent per-guild anti-raid monitoring and lockdown controls."""

import asyncio
import logging
import os
import time
from collections import deque

import discord
from discord import app_commands
from discord.ext import commands

from utils.helpers import delete_after_delay, load_json, safe_int, update_json, aload_json

logger = logging.getLogger("PermBot.AntiRaid")
ANTIRAID_PATH = os.path.join("data", "antiraid.json")
MODCONFIG_PATH = os.path.join("data", "modconfig.json")
DEFAULT_CONFIG = {
    "enabled": False,
    "join_threshold": 5,
    "window_seconds": 10,
    "action": "kick",
    "shield_active": False,
    "min_account_age_days": 3,
}


class AntiRaid(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.join_trackers: dict[int, deque[float]] = {}

    def get_config(self, guild_id: int) -> dict:
        data = load_json(ANTIRAID_PATH, {})
        stored = data.get(str(guild_id), {}) if isinstance(data, dict) else {}
        return {**DEFAULT_CONFIG, **stored} if isinstance(stored, dict) else dict(DEFAULT_CONFIG)

    def save_config(self, guild_id: int, config: dict) -> None:
        clean = {**DEFAULT_CONFIG, **config}

        def store(data: dict) -> None:
            data[str(guild_id)] = clean

        update_json(ANTIRAID_PATH, store, {})

    async def _send_mod_alert(self, guild: discord.Guild, embed: discord.Embed, *, urgent: bool = False) -> None:
        mod_data = await aload_json(MODCONFIG_PATH, {})
        config = mod_data.get(str(guild.id), {}) if isinstance(mod_data, dict) else {}
        if not isinstance(config, dict):
            config = {}
        channel_id = config.get("mod_logs") or config.get("modlog_channel")
        channel = guild.get_channel(safe_int(channel_id)) if channel_id else None
        if (
            not isinstance(channel, discord.TextChannel)
            or channel.permissions_for(guild.default_role).view_channel
        ):
            logger.warning("Anti-raid alert suppressed in guild %s because no private moderation log is configured.", guild.id)
            return
        try:
            await channel.send(
                content="🚨 **@here URGENT: ANTI-RAID SECURITY ALERT**" if urgent else None,
                embed=embed,
                allowed_mentions=(
                    discord.AllowedMentions(everyone=True, users=False, roles=False)
                    if urgent else discord.AllowedMentions.none()
                ),
            )
        except discord.DiscordException:
            logger.exception("Failed to send anti-raid alert in guild %s", guild.id)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        guild = member.guild
        config = self.get_config(guild.id)
        if config.get("enabled") is not True:
            return
        now = time.time()
        min_age_days = max(0, min(3650, safe_int(config.get("min_account_age_days", 0))))
        account_age_days = (now - member.created_at.timestamp()) / 86_400
        if min_age_days and account_age_days < min_age_days:
            alert = discord.Embed(
                title="⚠️ Suspicious New Account Joined",
                description=(
                    f"**{discord.utils.escape_markdown(member.name)}** (`{member.id}`) joined with an account "
                    f"younger than `{min_age_days}` days."
                ),
                color=discord.Color.gold(),
            )
            alert.add_field(name="Account Age", value=f"**{account_age_days:.1f} days**")
            alert.add_field(name="Created", value=discord.utils.format_dt(member.created_at, "R"))
            asyncio.create_task(self._send_mod_alert(guild, alert))

        tracker = self.join_trackers.setdefault(guild.id, deque())
        tracker.append(now)
        window = max(3, min(3600, safe_int(config.get("window_seconds", 10), 10)))
        threshold = max(2, min(1000, safe_int(config.get("join_threshold", 5), 5)))
        while tracker and tracker[0] < now - window:
            tracker.popleft()

        if len(tracker) >= threshold and not config.get("shield_active", False):
            config["shield_active"] = True
            self.save_config(guild.id, config)
            embed = discord.Embed(
                title="🛡️ RAID SHIELD ENGAGED — LOCKDOWN ACTIVE",
                description=(
                    f"`{len(tracker)}` members joined within `{window}` seconds. Incoming joins are now handled "
                    f"with `{config.get('action', 'kick').upper()}` until an administrator uses `!raidshield off` or `/raidshield off`."
                ),
                color=discord.Color.red(),
            )
            asyncio.create_task(self._send_mod_alert(guild, embed, urgent=True))

        if config.get("shield_active") and config.get("action") == "kick":
            try:
                await member.kick(reason="[PermBot Anti-Raid] Active raid lockdown")
            except discord.DiscordException:
                logger.exception("Could not auto-kick member %s in guild %s", member.id, guild.id)

    @commands.hybrid_group(name="raidshield", invoke_without_command=True, fallback="status", description="View or configure anti-raid protection.")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def raidshield(self, ctx: commands.Context) -> None:
        config = self.get_config(ctx.guild.id)
        status = "🔴 ACTIVE" if config["shield_active"] else ("🟢 MONITORING" if config["enabled"] else "⚪ DISABLED")
        embed = discord.Embed(title="🛡️ Anti-Raid Shield", color=discord.Color.blurple())
        embed.add_field(name="Status", value=status, inline=False)
        embed.add_field(name="Trigger", value=f"`{config['join_threshold']}` joins / `{config['window_seconds']}` seconds")
        embed.add_field(name="Action", value=f"`{str(config['action']).upper()}`")
        embed.add_field(name="Account Age Alert", value=f"`{config['min_account_age_days']}` days")
        embed.add_field(
            name="Controls",
            value="`!raidshield on|monitor|off|disable` • `!raidshield age <days>` • `!raidshield config <joins> <seconds> <kick|alert>`",
            inline=False,
        )
        try:
            await ctx.author.send(embed=embed)
            confirmation = await ctx.send("🛡️ Sent anti-raid configuration to your DMs.")
            asyncio.create_task(delete_after_delay(confirmation, 8))
        except discord.Forbidden:
            await ctx.send(embed=embed, ephemeral=ctx.interaction is not None)

    @raidshield.command(name="on", description="Manually enable raid lockdown.")
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def raidshield_on(self, ctx: commands.Context) -> None:
        config = self.get_config(ctx.guild.id)
        config.update(enabled=True, shield_active=True)
        self.save_config(ctx.guild.id, config)
        await ctx.send("🛡️ Raid Shield lockdown is now **ON**.")

    @raidshield.command(name="monitor", description="Enable monitoring without placing the server in lockdown.")
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def raidshield_monitor(self, ctx: commands.Context) -> None:
        config = self.get_config(ctx.guild.id)
        config.update(enabled=True, shield_active=False)
        self.save_config(ctx.guild.id, config)
        self.join_trackers.setdefault(ctx.guild.id, deque()).clear()
        await ctx.send("🛡️ Raid Shield monitoring is now **ON**; lockdown remains off.")

    @raidshield.command(name="off", description="Disable active raid lockdown while retaining monitoring.")
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def raidshield_off(self, ctx: commands.Context) -> None:
        config = self.get_config(ctx.guild.id)
        config["shield_active"] = False
        self.save_config(ctx.guild.id, config)
        self.join_trackers.setdefault(ctx.guild.id, deque()).clear()
        await ctx.send("✅ Raid Shield lockdown is off; normal monitoring remains active.")

    @raidshield.command(name="disable", description="Disable both monitoring and active lockdown.")
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def raidshield_disable(self, ctx: commands.Context) -> None:
        config = self.get_config(ctx.guild.id)
        config.update(enabled=False, shield_active=False)
        self.save_config(ctx.guild.id, config)
        self.join_trackers.setdefault(ctx.guild.id, deque()).clear()
        await ctx.send("⚪ Raid Shield monitoring and lockdown are now **DISABLED**.")

    @raidshield.command(name="age", description="Set the minimum account age alert threshold.")
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def raidshield_age(self, ctx: commands.Context, days: commands.Range[int, 0, 3650]) -> None:
        config = self.get_config(ctx.guild.id)
        config["min_account_age_days"] = days
        self.save_config(ctx.guild.id, config)
        await ctx.send(f"🛡️ Account-age alert set to **{days} days**.")

    @raidshield.command(name="config", description="Configure flood limits and action.")
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    @app_commands.choices(action=[app_commands.Choice(name="Kick", value="kick"), app_commands.Choice(name="Alert only", value="alert")])
    async def raidshield_config(
        self,
        ctx: commands.Context,
        joins: commands.Range[int, 2, 100],
        seconds: commands.Range[int, 3, 3600],
        action: str = "kick",
    ) -> None:
        if action not in {"kick", "alert"}:
            raise commands.BadArgument("Action must be `kick` or `alert`.")
        config = self.get_config(ctx.guild.id)
        config.update(join_threshold=joins, window_seconds=seconds, action=action)
        self.save_config(ctx.guild.id, config)
        await ctx.send(f"🛡️ Trigger: **{joins} joins / {seconds}s** → **{action.upper()}**.")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AntiRaid(bot))
