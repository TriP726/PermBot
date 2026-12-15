"""Persistent self-role panels and administrator role management."""

import asyncio
import os
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from utils.helpers import delete_after_delay, load_json, log, safe_int, aupdate_json

ROLEPANELS_FILE = os.path.join("data", "rolepanels.json")
DEFAULT_ROLE_DATA = {"panels": {}}
DANGEROUS_ROLE_PERMISSIONS = (
    "administrator",
    "manage_guild",
    "manage_roles",
    "manage_channels",
    "manage_webhooks",
    "ban_members",
    "kick_members",
    "moderate_members",
    "mention_everyone",
    "manage_messages",
    "manage_threads",
    "manage_nicknames",
    "manage_events",
    "manage_expressions",
    "mute_members",
    "deafen_members",
    "move_members",
    "view_audit_log",
    "view_guild_insights",
    "view_creator_monetization_analytics",
)


def role_is_safe_for_self_assignment(role: discord.Role) -> bool:
    # Permissions.elevated() covers every permission Discord itself treats as moderator-level (2FA-gated),
    # so newly added moderator permissions are blocked even if this list falls behind.
    if role.is_default() or role.managed:
        return False
    if role.permissions.value & discord.Permissions.elevated().value:
        return False
    return not any(getattr(role.permissions, name, False) for name in DANGEROUS_ROLE_PERMISSIONS)


def author_outranks_role(member: discord.Member, role: discord.Role) -> bool:
    """Mirror Discord's rule: you can only hand out roles below your own top role (owner exempt)."""
    return member.guild.owner_id == member.id or role < member.top_role


def role_panel_data() -> dict[str, Any]:
    data = load_json(ROLEPANELS_FILE, DEFAULT_ROLE_DATA)
    if not isinstance(data, dict) or not isinstance(data.get("panels"), dict):
        return {"panels": {}}
    return data


def panel_record(message_id: int) -> dict[str, Any] | None:
    record = role_panel_data()["panels"].get(str(message_id))
    return record if isinstance(record, dict) else None


class PersistentRoleButton(discord.ui.Button):
    def __init__(
        self,
        role_id: int,
        label: str,
        style: discord.ButtonStyle = discord.ButtonStyle.primary,
        emoji: str | None = None,
    ):
        super().__init__(label=label[:80], style=style, emoji=emoji, custom_id=f"permbot_role_{role_id}")
        self.role_id = role_id

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if not interaction.guild or not interaction.message:
            await interaction.followup.send("❌ This self-role control is only valid in its server panel.", ephemeral=True)
            return
        record = panel_record(interaction.message.id)
        stored_configs = (record or {}).get("roles", [])
        configured_ids = {
            safe_int(config.get("role_id"))
            for config in stored_configs
            if isinstance(config, dict)
        } if isinstance(stored_configs, list) else set()
        if not record or safe_int(record.get("guild_id")) != interaction.guild_id or self.role_id not in configured_ids:
            await interaction.followup.send("❌ This role panel is stale or no longer authorized.", ephemeral=True)
            return
        role = interaction.guild.get_role(self.role_id)
        bot_member = interaction.guild.me
        if not role or not bot_member:
            await interaction.followup.send("❌ That role or the bot member record no longer exists.", ephemeral=True)
            return
        if not role_is_safe_for_self_assignment(role):
            await interaction.followup.send("❌ This role now has elevated permissions and cannot be self-assigned.", ephemeral=True)
            return
        if not bot_member.guild_permissions.manage_roles or role >= bot_member.top_role:
            await interaction.followup.send("❌ I cannot manage that role; check my permission and role position.", ephemeral=True)
            return
        member = interaction.user
        if not isinstance(member, discord.Member):
            try:
                member = await interaction.guild.fetch_member(interaction.user.id)
            except discord.DiscordException:
                await interaction.followup.send("❌ Your server membership could not be verified.", ephemeral=True)
                return
        try:
            if role in member.roles:
                await member.remove_roles(role, reason="PermBot self-role toggle")
                message = f"🗑️ Removed **{discord.utils.escape_markdown(role.name)}**."
            else:
                await member.add_roles(role, reason="PermBot self-role toggle")
                message = f"✅ Added **{discord.utils.escape_markdown(role.name)}**."
            await interaction.followup.send(message, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            await interaction.followup.send("❌ Discord denied the role update.", ephemeral=True)


class PersistentRoleView(discord.ui.View):
    def __init__(self, role_configs: list[dict[str, Any]]):
        super().__init__(timeout=None)
        for config in role_configs[:25]:
            if not isinstance(config, dict):
                continue
            try:
                style = discord.ButtonStyle(safe_int(config.get("style", 1), 1))
                role_id = safe_int(config.get("role_id"))
                if role_id <= 0:
                    continue
                button = PersistentRoleButton(
                    role_id,
                    str(config.get("label", "Role")).strip() or "Role",
                    style,
                    str(config["emoji"]) if config.get("emoji") else None,
                )
            except (TypeError, ValueError):
                continue
            self.add_item(button)


class PanelTextModal(discord.ui.Modal, title="Customize Role Panel"):
    def __init__(self, wizard: "RolePanelWizardView"):
        super().__init__()
        self.wizard = wizard
        self.title_input = discord.ui.TextInput(label="Panel Title", default=wizard.title, max_length=100)
        self.description_input = discord.ui.TextInput(
            label="Panel Description",
            style=discord.TextStyle.paragraph,
            default=wizard.description,
            max_length=1000,
        )
        self.add_item(self.title_input)
        self.add_item(self.description_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.wizard.authorized(interaction, respond=True):
            return
        self.wizard.title = self.title_input.value.strip()
        self.wizard.description = self.description_input.value.strip()
        await self.wizard.refresh_ui(interaction)


class ChannelSelectDropdown(discord.ui.Select):
    def __init__(self, channels: list[discord.TextChannel], current: discord.TextChannel):
        options = [
            discord.SelectOption(
                label=f"#{channel.name}"[:100],
                value=str(channel.id),
                description=f"Category: {channel.category.name if channel.category else 'None'}"[:100],
                default=channel.id == current.id,
            )
            for channel in channels[:25]
        ]
        super().__init__(placeholder="Select target channel…", options=options, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        wizard: RolePanelWizardView = self.view
        channel_id = int(self.values[0])
        channel = wizard.guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message("❌ That channel is no longer available.", ephemeral=True)
            return
        wizard.target_channel = channel
        await wizard.refresh_ui(interaction)


class RoleSelectDropdown(discord.ui.Select):
    def __init__(self, roles: list[discord.Role]):
        options = [
            discord.SelectOption(label=role.name[:100], value=str(role.id), description=f"Members: {len(role.members)}")
            for role in roles[:25]
        ]
        super().__init__(placeholder="Select safe self-assignable roles…", min_values=1, max_values=len(options), options=options, row=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        wizard: RolePanelWizardView = self.view
        wizard.selected_roles = [
            role
            for role_id in map(int, self.values)
            if (role := wizard.guild.get_role(role_id)) and role_is_safe_for_self_assignment(role)
        ]
        await wizard.refresh_ui(interaction)


class RolePanelWizardView(discord.ui.View):
    def __init__(self, cog: "Roles", guild: discord.Guild, author: discord.Member, initial_channel: discord.TextChannel):
        super().__init__(timeout=600)
        self.cog = cog
        self.guild = guild
        self.author_id = author.id
        self.target_channel = initial_channel
        self.title = "Self-Service Roles"
        self.description = "Click a button below to add or remove a role."
        self.selected_roles: list[discord.Role] = []
        bot_member = guild.me
        available_channels = [channel for channel in guild.text_channels if bot_member and channel.permissions_for(bot_member).send_messages]
        available_roles = [
            role
            for role in reversed(guild.roles)
            if bot_member and role < bot_member.top_role and role_is_safe_for_self_assignment(role)
            and author_outranks_role(author, role)
        ]
        if available_channels:
            self.add_item(ChannelSelectDropdown(available_channels, initial_channel))
        if available_roles:
            self.add_item(RoleSelectDropdown(available_roles))

    async def authorized(self, interaction: discord.Interaction, respond: bool = False) -> bool:
        member = self.guild.get_member(interaction.user.id)
        allowed = bool(member and member.id == self.author_id and member.guild_permissions.administrator)
        if not allowed and respond:
            if interaction.response.is_done():
                await interaction.followup.send("❌ The original administrator must still have Administrator permission.", ephemeral=True)
            else:
                await interaction.response.send_message("❌ The original administrator must still have Administrator permission.", ephemeral=True)
        return allowed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.authorized(interaction, respond=True)

    def build_preview_embed(self) -> discord.Embed:
        embed = discord.Embed(title="🛠️ Role Panel Designer", color=discord.Color.blurple())
        embed.add_field(name="Server", value=self.guild.name[:1024])
        embed.add_field(name="Target", value=self.target_channel.mention)
        embed.add_field(name="Title", value=self.title[:1024], inline=False)
        embed.add_field(name="Description", value=self.description[:1024], inline=False)
        roles = "\n".join(f"• {discord.utils.escape_markdown(role.name)}" for role in self.selected_roles) or "No roles selected."
        embed.add_field(name=f"Selected Roles ({len(self.selected_roles)})", value=roles[:1024], inline=False)
        return embed

    async def refresh_ui(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(embed=self.build_preview_embed(), view=self)

    @discord.ui.button(label="Edit Title & Description", style=discord.ButtonStyle.secondary, emoji="📝", row=2)
    async def edit_text(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(PanelTextModal(self))

    @discord.ui.button(label="Deploy Panel", style=discord.ButtonStyle.success, emoji="🚀", row=2)
    async def deploy(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self.selected_roles:
            await interaction.response.send_message("❌ Select at least one safe role.", ephemeral=True)
            return
        bot_member = self.guild.me
        author = self.guild.get_member(self.author_id)
        roles = [
            role
            for role in self.selected_roles
            if role_is_safe_for_self_assignment(role) and bot_member and role < bot_member.top_role
            and author is not None and author_outranks_role(author, role)
        ]
        if not roles or not self.target_channel.permissions_for(bot_member).send_messages:
            await interaction.response.send_message("❌ Selected roles or target channel are no longer manageable.", ephemeral=True)
            return
        await interaction.response.defer()
        styles = (discord.ButtonStyle.primary, discord.ButtonStyle.secondary, discord.ButtonStyle.success)
        configs = [
            {"role_id": role.id, "label": role.name[:80], "style": styles[index % len(styles)].value, "emoji": None}
            for index, role in enumerate(roles)
        ]
        description = self.description + "\n\n" + "\n".join(f"• {role.mention}" for role in roles)
        embed = discord.Embed(title=f"🎭 {self.title}"[:256], description=description[:4096], color=discord.Color.blue())
        embed.set_footer(text="PermBot Self-Service Roles • Click to add/remove")
        try:
            message = await self.target_channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            await interaction.followup.send("❌ I cannot send a panel in that channel.", ephemeral=True)
            return
        record = {
            "channel_id": self.target_channel.id,
            "guild_id": self.guild.id,
            "title": self.title,
            "roles": configs,
        }

        def save_panel(data: dict) -> None:
            panels = data.setdefault("panels", {})
            if not isinstance(panels, dict):
                data["panels"] = panels = {}
            panels[str(message.id)] = record

        await aupdate_json(ROLEPANELS_FILE, save_panel, DEFAULT_ROLE_DATA)
        view = PersistentRoleView(configs)
        try:
            await message.edit(view=view)
        except discord.DiscordException:
            def remove_panel(data: dict) -> None:
                panels = data.get("panels", {})
                if isinstance(panels, dict):
                    panels.pop(str(message.id), None)

            await aupdate_json(ROLEPANELS_FILE, remove_panel, DEFAULT_ROLE_DATA)
            await interaction.followup.send("❌ The panel message was sent but its controls could not be attached.", ephemeral=True)
            return
        for child in self.children:
            child.disabled = True
        success = discord.Embed(
            title="🎉 Role Panel Deployed",
            description=f"The panel is live in {self.target_channel.mention}.\n[Jump to panel]({message.jump_url})",
            color=discord.Color.green(),
        )
        await interaction.edit_original_response(embed=success, view=self)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger, emoji="❌", row=2)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(
            embed=discord.Embed(title="❌ Setup Cancelled", description="No panel was deployed.", color=discord.Color.red()),
            view=self,
        )
        self.stop()


class Roles(commands.Cog):
    """Self-role panel design and manual administrator role management."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self) -> None:
        registered = 0
        malformed: list[str] = []
        for message_id, record in role_panel_data()["panels"].items():
            if registered >= 1_000:
                log.warning("Role-panel registration capped at 1,000 persisted messages.")
                break
            configs = record.get("roles", []) if isinstance(record, dict) else []
            numeric_id = safe_int(message_id)
            if numeric_id <= 0 or not isinstance(configs, list):
                malformed.append(str(message_id))
                continue
            view = PersistentRoleView(configs)
            if not view.children:
                malformed.append(str(message_id))
                continue
            self.bot.add_view(view, message_id=numeric_id)
            registered += 1
        if malformed:
            log.warning(
                "Skipped %s malformed persisted role-panel record(s) without deleting their stored data.",
                len(malformed),
            )
        if registered:
            log.info("Registered %s persistent role panels", registered)

    @commands.hybrid_command(name="rolepanel", aliases=["selfroles", "rolespanel"], description="Open the administrator role-panel designer in DMs.")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @commands.bot_has_permissions(manage_roles=True)
    @app_commands.default_permissions(administrator=True)
    async def rolepanel_cmd(self, ctx: commands.Context) -> None:
        if not isinstance(ctx.channel, discord.TextChannel):
            raise commands.CommandError("Start the role-panel designer from a standard text channel.")
        wizard = RolePanelWizardView(self, ctx.guild, ctx.author, ctx.channel)
        try:
            dm = await ctx.author.create_dm()
            await dm.send(embed=wizard.build_preview_embed(), view=wizard)
        except discord.Forbidden:
            await ctx.send("❌ Enable direct messages so I can open the designer.", ephemeral=True)
            return
        confirmation = await ctx.send("📬 The role-panel designer is in your DMs.", ephemeral=ctx.interaction is not None)
        if ctx.interaction is None:
            asyncio.create_task(delete_after_delay(confirmation, 5))

    @commands.hybrid_command(name="role", aliases=["giverole", "setrole", "togglerole"], description="Toggle a role on a member.")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @commands.bot_has_permissions(manage_roles=True)
    @app_commands.default_permissions(administrator=True)
    async def manual_role(
        self,
        ctx: commands.Context,
        member: discord.Member | None = None,
        *,
        role: discord.Role | None = None,
    ) -> None:
        if member is None or role is None:
            raise commands.BadArgument("Usage: `!role @member @role` or `/role`.")
        bot_member = ctx.guild.me
        if role.is_default() or role.managed:
            raise commands.CommandError("The @everyone role and managed integration roles cannot be changed manually.")
        if member.id == ctx.guild.owner_id:
            raise commands.CommandError("The server owner's roles cannot be changed.")
        if ctx.author.id != ctx.guild.owner_id and member.id != ctx.author.id and member.top_role >= ctx.author.top_role:
            raise commands.CommandError("You can only manage members below your highest role.")
        if not bot_member or member.top_role >= bot_member.top_role or role >= bot_member.top_role:
            raise commands.CommandError("That role is at or above my highest role.")
        if ctx.author.id != ctx.guild.owner_id and role >= ctx.author.top_role:
            raise commands.CommandError("That role is at or above your highest role.")
        try:
            if role in member.roles:
                await member.remove_roles(role, reason=f"Manual role removal by {ctx.author} ({ctx.author.id})")
                action = "Removed"
            else:
                await member.add_roles(role, reason=f"Manual role assignment by {ctx.author} ({ctx.author.id})")
                action = "Added"
        except discord.Forbidden as exc:
            raise commands.CommandError("Discord denied the role update.") from exc
        await ctx.send(
            f"✅ {action} **{discord.utils.escape_markdown(role.name)}** {'from' if action == 'Removed' else 'to'} **{discord.utils.escape_markdown(member.display_name)}**.",
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Roles(bot))
