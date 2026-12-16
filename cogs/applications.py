"""Persistent Rust Console recruitment applications and review tickets."""

import asyncio
import os
import re
import weakref
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands
from discord.ui import Button, Modal, TextInput, View

from utils.helpers import load_json, safe_int, update_json, aupdate_json, weak_lock

APPLICATIONS_FILE = os.path.join("data", "applications.json")
DEFAULT_DATA = {"guilds": {}, "open_apps": {}}
SUBMISSION_LOCKS: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
ACTION_LOCKS: weakref.WeakValueDictionary = weakref.WeakValueDictionary()


def get_app_data() -> dict[str, Any]:
    data = load_json(APPLICATIONS_FILE, DEFAULT_DATA)
    if not isinstance(data, dict):
        return {"guilds": {}, "open_apps": {}}
    if not isinstance(data.get("guilds"), dict):
        data["guilds"] = {}
    if not isinstance(data.get("open_apps"), dict):
        data["open_apps"] = {}
    return data


def guild_defaults() -> dict[str, Any]:
    return {"staff_role_id": None, "recruit_role_id": None, "category_id": None, "counter": 0}


def mutable_guild_config(data: dict[str, Any], guild_id: int) -> dict[str, Any]:
    guilds = data.setdefault("guilds", {})
    if not isinstance(guilds, dict):
        data["guilds"] = guilds = {}
    config = guilds.setdefault(str(guild_id), guild_defaults())
    if not isinstance(config, dict):
        guilds[str(guild_id)] = config = guild_defaults()
    return config


def mutable_open_apps(data: dict[str, Any]) -> dict[str, Any]:
    open_apps = data.setdefault("open_apps", {})
    if not isinstance(open_apps, dict):
        data["open_apps"] = open_apps = {}
    return open_apps


def is_current_reviewer(interaction: discord.Interaction) -> bool:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return False
    if interaction.user.guild_permissions.administrator:
        return True
    role_id = get_app_data()["guilds"].get(str(interaction.guild_id), {}).get("staff_role_id")
    return bool(role_id and interaction.user.get_role(safe_int(role_id)))


def application_record(interaction: discord.Interaction) -> dict[str, Any] | None:
    record = get_app_data()["open_apps"].get(str(interaction.channel_id))
    if not isinstance(record, dict) or safe_int(record.get("guild_id")) != interaction.guild_id:
        return None
    if safe_int(record.get("user_id")) <= 0:
        return None
    return record


def remove_application(channel_id: int | str) -> dict[str, Any] | None:
    def remove(data: dict) -> dict[str, Any] | None:
        return mutable_open_apps(data).pop(str(channel_id), None)

    return update_json(APPLICATIONS_FILE, remove, DEFAULT_DATA)


class RustApplicationModal(Modal, title="Rust Console Team Application"):
    age_tz = TextInput(
        label="Age & Timezone",
        placeholder="e.g. 20 | US Eastern",
        min_length=2,
        max_length=60,
    )
    console_hours = TextInput(
        label="Console & Hours",
        placeholder="e.g. Xbox Series X | 3,200 Rust Console hours",
        min_length=2,
        max_length=80,
    )
    desired_role = TextInput(
        label="Role(s)",
        placeholder="e.g. PVPer, builder, farmer, electrician",
        min_length=2,
        max_length=100,
    )
    activity_level = TextInput(
        label="Activity Level & Wipe Availability",
        style=discord.TextStyle.paragraph,
        placeholder="Daily activity and Thursday wipe availability",
        min_length=10,
        max_length=300,
    )
    rust_experience = TextInput(
        label="Rust Experience & Clan Background",
        style=discord.TextStyle.paragraph,
        placeholder="Rust Console experience, prior clans, monuments, raids, and defenses",
        min_length=15,
        max_length=1000,
    )

    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("This form must be submitted in a server.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with weak_lock(SUBMISSION_LOCKS, guild.id):
            data = get_app_data()
            for channel_id, app_info in data["open_apps"].items():
                if (
                    isinstance(app_info, dict)
                    and safe_int(app_info.get("user_id")) == interaction.user.id
                    and safe_int(app_info.get("guild_id")) == guild.id
                ):
                    existing = guild.get_channel(safe_int(channel_id))
                    if existing:
                        await interaction.followup.send(f"❌ You already have an open application: {existing.mention}", ephemeral=True)
                        return
                    remove_application(channel_id)

            stored_config = get_app_data()["guilds"].get(str(guild.id), {})
            config = stored_config if isinstance(stored_config, dict) else guild_defaults()
            category = guild.get_channel(safe_int(config["category_id"])) if config.get("category_id") else None
            if not isinstance(category, discord.CategoryChannel):
                category = discord.utils.get(guild.categories, name="📋・APPLICATIONS")
                if category is None:
                    try:
                        category = await guild.create_category("📋・APPLICATIONS", reason="PermBot recruitment applications")
                    except discord.DiscordException:
                        await interaction.followup.send("❌ I couldn't create the applications category; ask an administrator to check my Manage Channels permission.", ephemeral=True)
                        return

                def save_category(current: dict) -> None:
                    mutable_guild_config(current, guild.id)["category_id"] = category.id

                await aupdate_json(APPLICATIONS_FILE, save_category, DEFAULT_DATA)

            staff_role_id = config.get("staff_role_id")
            staff_role = guild.get_role(safe_int(staff_role_id)) if staff_role_id else None
            bot_member = guild.me
            if bot_member is None:
                await interaction.followup.send("❌ The bot member record is unavailable.", ephemeral=True)
                return

            def reserve_number(current: dict) -> int:
                guild_config = mutable_guild_config(current, guild.id)
                guild_config["counter"] = min(999_999, max(0, safe_int(guild_config.get("counter", 0))) + 1)
                return guild_config["counter"]

            app_num = await aupdate_json(APPLICATIONS_FILE, reserve_number, DEFAULT_DATA)
            overwrites: dict[discord.abc.Snowflake, discord.PermissionOverwrite] = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
                interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True, embed_links=True),
                bot_member: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, manage_messages=True),
            }
            if staff_role and not staff_role.is_default():
                overwrites[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True, embed_links=True)
            clean_name = re.sub(r"[^a-z0-9_-]", "", interaction.user.name.casefold())[:15] or str(interaction.user.id)
            try:
                app_channel = await guild.create_text_channel(
                    f"app-{app_num:03d}-{clean_name}"[:100],
                    category=category,
                    overwrites=overwrites,
                    topic=f"Rust Console application for user {interaction.user.id}"[:1024],
                    reason="PermBot recruitment application",
                )
            except discord.DiscordException:
                await interaction.followup.send("❌ I cannot create private application channels.", ephemeral=True)
                return

            record = {"user_id": interaction.user.id, "guild_id": guild.id, "app_num": app_num, "status": "pending"}

            def save_record(current: dict) -> None:
                mutable_open_apps(current)[str(app_channel.id)] = record

            await aupdate_json(APPLICATIONS_FILE, save_record, DEFAULT_DATA)

            embed = discord.Embed(
                title=f"📋 Application #{app_num:03d} • {interaction.user.display_name}",
                description=(
                    f"**Applicant:** {interaction.user.mention} (`{interaction.user.id}`)\n"
                    f"**Account Created:** {discord.utils.format_dt(interaction.user.created_at, 'R')}\n"
                    f"**Joined Server:** {discord.utils.format_dt(interaction.user.joined_at, 'R') if interaction.user.joined_at else 'Unknown'}"
                ),
                color=discord.Color.gold(),
            )
            embed.add_field(name="Age & Timezone", value=self.age_tz.value, inline=True)
            embed.add_field(name="Console & Hours", value=self.console_hours.value, inline=True)
            embed.add_field(name="Role(s)", value=self.desired_role.value, inline=False)
            embed.add_field(name="Activity Level & Wipe Availability", value=self.activity_level.value, inline=False)
            embed.add_field(name="Rust Experience & Clan Background", value=self.rust_experience.value, inline=False)
            embed.set_thumbnail(url=interaction.user.display_avatar.url)
            content = interaction.user.mention
            allowed = discord.AllowedMentions(users=[interaction.user], roles=False, everyone=False)
            if staff_role and not staff_role.is_default():
                content += f" {staff_role.mention}"
                allowed = discord.AllowedMentions(users=[interaction.user], roles=[staff_role], everyone=False)
            try:
                await app_channel.send(content=content, embed=embed, view=AppControlView(), allowed_mentions=allowed)
            except discord.DiscordException:
                # Roll back: a recorded channel without review controls would block this user from re-applying.
                remove_application(app_channel.id)
                try:
                    await app_channel.delete(reason="Application setup failed")
                except discord.DiscordException:
                    pass
                await interaction.followup.send("❌ I couldn't post your application; please try again or contact staff.", ephemeral=True)
                return
            await interaction.followup.send(f"✅ Application submitted: {app_channel.mention}", ephemeral=True)


class DenyReasonModal(Modal, title="Application Denial Reason"):
    reason = TextInput(
        label="Reason for Denial",
        style=discord.TextStyle.paragraph,
        default="Thank you for applying, but we have decided to move forward with other applicants at this time.",
        max_length=500,
    )

    def __init__(self, applicant_id: int, channel_id: int):
        super().__init__()
        self.applicant_id = applicant_id
        self.channel_id = channel_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not is_current_reviewer(interaction) or interaction.channel_id != self.channel_id:
            await interaction.response.send_message("❌ You are no longer authorized to review this application.", ephemeral=True)
            return
        record = application_record(interaction)
        if not record or safe_int(record.get("user_id")) != self.applicant_id:
            await interaction.response.send_message("❌ This application is no longer active.", ephemeral=True)
            return
        await interaction.response.defer()
        async with weak_lock(ACTION_LOCKS, self.channel_id):
            record = application_record(interaction)
            if not record or safe_int(record.get("user_id")) != self.applicant_id:
                await interaction.followup.send("❌ This application was already processed.", ephemeral=True)
                return
            remove_application(self.channel_id)
        applicant = interaction.guild.get_member(self.applicant_id)
        if applicant is None:
            try:
                applicant = await interaction.client.fetch_user(self.applicant_id)
            except discord.DiscordException:
                applicant = None
        if applicant:
            embed = discord.Embed(
                title="❌ Application Update",
                description=f"Your application for **{interaction.guild.name}** was not accepted.",
                color=discord.Color.red(),
            )
            embed.add_field(name="Reason", value=self.reason.value, inline=False)
            try:
                await applicant.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            except discord.Forbidden:
                pass
        await interaction.channel.send(
            embed=discord.Embed(
                title="🚫 Application Declined",
                description=f"Declined by **{discord.utils.escape_markdown(interaction.user.display_name)}**.\n**Reason:** {self.reason.value}\n\nClosing in 10 seconds.",
                color=discord.Color.red(),
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await asyncio.sleep(10)
        try:
            await interaction.channel.delete(reason=f"Application denied by {interaction.user} ({interaction.user.id})")
        except discord.DiscordException:
            pass


class AppControlView(View):
    def __init__(self):
        super().__init__(timeout=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not is_current_reviewer(interaction):
            await interaction.response.send_message("❌ Only current application reviewers can use these controls.", ephemeral=True)
            return False
        record = application_record(interaction)
        if not record:
            await interaction.response.send_message("❌ This application is no longer active.", ephemeral=True)
            return False
        if safe_int(record.get("user_id")) == interaction.user.id and not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ You can't review your own application.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.success, emoji="✅", custom_id="permbot:app_accept")
    async def accept_button(self, interaction: discord.Interaction, button: Button) -> None:
        await interaction.response.defer()
        applicant = None
        role_message = ""
        async with weak_lock(ACTION_LOCKS, interaction.channel_id):
            if not is_current_reviewer(interaction):
                await interaction.followup.send("❌ Reviewer permission is no longer present.", ephemeral=True)
                return
            record = application_record(interaction)
            if not record:
                await interaction.followup.send("❌ This application was already processed.", ephemeral=True)
                return
            applicant = interaction.guild.get_member(safe_int(record["user_id"]))
            config = get_app_data()["guilds"].get(str(interaction.guild_id), {})
            if not isinstance(config, dict):
                config = guild_defaults()
            role_id = config.get("recruit_role_id")
            recruit_role = interaction.guild.get_role(safe_int(role_id)) if role_id else None
            role_is_assignable = bool(
                recruit_role
                and not recruit_role.is_default()
                and not recruit_role.managed
                and interaction.guild.me
                and interaction.guild.me.top_role > recruit_role
            )
            if applicant and role_is_assignable:
                try:
                    await applicant.add_roles(recruit_role, reason=f"Application #{record['app_num']} accepted by {interaction.user}")
                    role_message = f"\nGranted **{discord.utils.escape_markdown(recruit_role.name)}**."
                except discord.Forbidden:
                    role_message = "\n⚠️ Recruit role assignment failed; check role hierarchy."
            elif applicant and recruit_role:
                role_message = "\n⚠️ The configured recruit role is no longer safe or assignable."
            remove_application(interaction.channel_id)
        if applicant:
            try:
                await applicant.send(
                    embed=discord.Embed(
                        title="🎉 Application Accepted!",
                        description=f"Your application for **{interaction.guild.name}** was accepted.",
                        color=discord.Color.green(),
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.Forbidden:
                pass
        applicant_name = discord.utils.escape_markdown(applicant.display_name) if applicant else "Unknown applicant"
        await interaction.followup.send(
            embed=discord.Embed(
                title="✅ Application Accepted",
                description=f"**{applicant_name}** was accepted by **{discord.utils.escape_markdown(interaction.user.display_name)}**.{role_message}\n\nClosing in 10 seconds.",
                color=discord.Color.green(),
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await asyncio.sleep(10)
        try:
            await interaction.channel.delete(reason=f"Application accepted by {interaction.user} ({interaction.user.id})")
        except discord.DiscordException:
            pass

    @discord.ui.button(label="Deny", style=discord.ButtonStyle.danger, emoji="❌", custom_id="permbot:app_deny")
    async def deny_button(self, interaction: discord.Interaction, button: Button) -> None:
        record = application_record(interaction)
        await interaction.response.send_modal(DenyReasonModal(safe_int(record["user_id"]), interaction.channel_id))

    @discord.ui.button(label="Interview", style=discord.ButtonStyle.primary, emoji="🎙️", custom_id="permbot:app_interview")
    async def interview_button(self, interaction: discord.Interaction, button: Button) -> None:
        record = application_record(interaction)
        applicant_id = safe_int(record["user_id"])
        await interaction.response.send_message(
            content=f"<@{applicant_id}>",
            embed=discord.Embed(
                title="🎙️ Voice Interview Requested",
                description="The recruitment team would like a voice interview. Reply here with your availability.",
                color=discord.Color.blurple(),
            ),
            allowed_mentions=discord.AllowedMentions(
                users=[discord.Object(id=applicant_id)], roles=False, everyone=False
            ),
        )

    @discord.ui.button(label="Close Ticket", style=discord.ButtonStyle.secondary, emoji="🔒", custom_id="permbot:app_close")
    async def close_button(self, interaction: discord.Interaction, button: Button) -> None:
        await interaction.response.defer()
        async with weak_lock(ACTION_LOCKS, interaction.channel_id):
            if not application_record(interaction):
                await interaction.followup.send("❌ This application was already processed.", ephemeral=True)
                return
            remove_application(interaction.channel_id)
        await interaction.followup.send("🔒 Closing application ticket in 5 seconds...")
        await asyncio.sleep(5)
        try:
            await interaction.channel.delete(reason=f"Application closed by {interaction.user} ({interaction.user.id})")
        except discord.DiscordException:
            pass


class AppLaunchView(View):
    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="Apply / Resume", style=discord.ButtonStyle.success, emoji="📝", custom_id="permbot:apply_launch_btn")
    async def apply_button(self, interaction: discord.Interaction, button: Button) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Applications must be opened in a server.", ephemeral=True)
            return
        await interaction.response.send_modal(RustApplicationModal(self.bot))


class Applications(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(AppLaunchView(self.bot))
        self.bot.add_view(AppControlView())

    @commands.hybrid_command(name="apppanel", description="Deploy the Rust Console recruitment application panel.")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def apppanel(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | None = None,
        title: str = "⚔️ Rust Console Clan Recruitment & Application",
        description: str = "Click **Apply / Resume** below to submit your Rust Console application.",
    ) -> None:
        target = channel or ctx.channel
        embed = discord.Embed(title=title[:256], description=description[:4096], color=discord.Color.purple())
        embed.add_field(
            name="Application Fields",
            value=(
                "1. Age & Timezone\n2. Console & Hours\n3. Role(s)\n"
                "4. Activity Level & Wipe Availability\n5. Rust Experience & Clan Background"
            ),
            inline=False,
        )
        await target.send(embed=embed, view=AppLaunchView(self.bot), allowed_mentions=discord.AllowedMentions.none())
        await ctx.send(f"✅ Recruitment panel deployed to {target.mention}.", ephemeral=ctx.interaction is not None)

    @commands.hybrid_command(name="appsetstaff", description="Set the application reviewer role.")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def appsetstaff(self, ctx: commands.Context, role: discord.Role) -> None:
        if role.is_default():
            raise commands.BadArgument("Choose a private reviewer role, not @everyone.")

        def set_role(data: dict) -> None:
            mutable_guild_config(data, ctx.guild.id)["staff_role_id"] = role.id

        await aupdate_json(APPLICATIONS_FILE, set_role, DEFAULT_DATA)
        await ctx.send(f"✅ Reviewer role set to {role.mention}.", allowed_mentions=discord.AllowedMentions.none())

    @commands.hybrid_command(name="appsetrole", description="Set the role granted to accepted applicants.")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def appsetrole(self, ctx: commands.Context, role: discord.Role) -> None:
        if role.is_default() or role.managed or not ctx.guild.me or ctx.guild.me.top_role <= role:
            raise commands.BadArgument("Choose a non-managed role below the bot's highest role.")

        def set_role(data: dict) -> None:
            mutable_guild_config(data, ctx.guild.id)["recruit_role_id"] = role.id

        await aupdate_json(APPLICATIONS_FILE, set_role, DEFAULT_DATA)
        await ctx.send(f"✅ Accepted-applicant role set to {role.mention}.", allowed_mentions=discord.AllowedMentions.none())

    @commands.hybrid_command(name="appclose", description="Close the active application channel.")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def appclose(self, ctx: commands.Context) -> None:
        async with weak_lock(ACTION_LOCKS, ctx.channel.id):
            active = application_record(ctx.interaction) is not None if ctx.interaction else str(ctx.channel.id) in get_app_data()["open_apps"]
            if not active:
                await ctx.send("❌ This is not an active application ticket.", ephemeral=True)
                return
            remove_application(ctx.channel.id)
        await ctx.send("🔒 Closing application ticket in 5 seconds...")
        await asyncio.sleep(5)
        try:
            await ctx.channel.delete(reason=f"Application closed by {ctx.author} ({ctx.author.id})")
        except discord.DiscordException:
            pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Applications(bot))
