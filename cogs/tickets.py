"""Persistent private support tickets with authorized controls and transcripts."""

import asyncio
import io
import os
import re
import weakref
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from utils.helpers import delete_after_delay, load_json, safe_int, aload_json, aupdate_json, weak_lock

DATA_FILE = os.path.join("data", "tickets.json")
MODCONFIG_FILE = os.path.join("data", "modconfig.json")
DEFAULT_GUILD = {"ticket_counter": 1, "category_id": None, "panel_channel_id": None, "panel_message_id": None, "active_tickets": {}}


def default_guild() -> dict:
    return {"ticket_counter": 1, "category_id": None, "panel_channel_id": None, "panel_message_id": None, "active_tickets": {}}


def ticket_data() -> dict:
    data = load_json(DATA_FILE, {})
    return data if isinstance(data, dict) else {}


def guild_config_for_update(data: dict, guild_id: int) -> dict:
    """Return a writable guild config dict, repairing malformed entries."""
    config = data.get(str(guild_id))
    if not isinstance(config, dict):
        config = default_guild()
        data[str(guild_id)] = config
    if not isinstance(config.get("active_tickets"), dict):
        config["active_tickets"] = {}
    return config


def get_ticket_record(guild_id: int, channel_id: int) -> dict | None:
    config = ticket_data().get(str(guild_id), {})
    if not isinstance(config, dict):
        return None
    active = config.get("active_tickets", {})
    if not isinstance(active, dict):
        return None
    record = active.get(str(channel_id))
    return record if isinstance(record, dict) else None


def user_can_manage_ticket(interaction: discord.Interaction, *, staff_only: bool = False) -> bool:
    if not interaction.guild or not isinstance(interaction.user, discord.Member) or not interaction.channel_id:
        return False
    record = get_ticket_record(interaction.guild_id, interaction.channel_id)
    if not record:
        return False
    staff = interaction.user.guild_permissions.administrator or interaction.user.guild_permissions.manage_messages
    return bool(staff or (not staff_only and safe_int(record.get("user_id")) == interaction.user.id))


class CreateTicketModal(discord.ui.Modal, title="📩 Open Support Ticket"):
    subject = discord.ui.TextInput(label="Ticket Subject", placeholder="Brief description of the issue…", max_length=64)
    details = discord.ui.TextInput(
        label="Details / Message",
        placeholder="Explain what you need assistance with…",
        style=discord.TextStyle.paragraph,
        max_length=1000,
    )

    def __init__(self, cog: "Tickets"):
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.create_ticket_channel(interaction, self.subject.value, self.details.value)


class ManageTicketUserSelect(discord.ui.UserSelect):
    def __init__(self, mode: str, channel_id: int):
        super().__init__(
            placeholder="Select a user to add…" if mode == "add" else "Select a user to remove…",
            min_values=1,
            max_values=1,
        )
        self.mode = mode
        self.channel_id = channel_id

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.channel_id != self.channel_id or not user_can_manage_ticket(interaction, staff_only=True):
            await interaction.response.send_message("❌ Current ticket-staff permission is required.", ephemeral=True)
            return
        channel = interaction.channel
        target = interaction.guild.get_member(self.values[0].id)
        record = get_ticket_record(interaction.guild_id, self.channel_id)
        if not isinstance(channel, discord.TextChannel) or not target or not record:
            await interaction.response.send_message("❌ Ticket or member is no longer available.", ephemeral=True)
            return
        if self.mode == "remove" and target.id in {safe_int(record.get("user_id")), interaction.client.user.id}:
            await interaction.response.send_message("❌ The ticket creator and bot cannot be removed.", ephemeral=True)
            return
        try:
            if self.mode == "add":
                overwrite = channel.overwrites_for(target)
                overwrite.update(view_channel=True, send_messages=True, read_message_history=True, attach_files=True)
                await channel.set_permissions(target, overwrite=overwrite, reason=f"Added to ticket by {interaction.user}")
                verb = "Added"
            else:
                await channel.set_permissions(target, overwrite=None, reason=f"Removed from ticket by {interaction.user}")
                verb = "Removed"
        except discord.Forbidden:
            await interaction.response.send_message("❌ I cannot change that member's ticket access.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"✅ {verb} **{discord.utils.escape_markdown(target.display_name)}**.",
            allowed_mentions=discord.AllowedMentions.none(),
        )


class CloseConfirmView(discord.ui.View):
    def __init__(self, owner_id: int, channel_id: int):
        super().__init__(timeout=30)
        self.owner_id = owner_id
        self.channel_id = channel_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id and interaction.channel_id == self.channel_id and user_can_manage_ticket(interaction):
            return True
        await interaction.response.send_message("❌ You are no longer authorized to close this ticket.", ephemeral=True)
        return False

    @discord.ui.button(label="Confirm Close", style=discord.ButtonStyle.danger, emoji="✅")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message("💾 Generating transcript and closing ticket…")
        self.stop()
        cog = interaction.client.get_cog("Tickets")
        if cog:
            await cog.close_ticket_channel(interaction.channel, interaction.user)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, emoji="❌")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message("Ticket closure cancelled.", ephemeral=True)
        self.stop()


class TicketControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if user_can_manage_ticket(interaction):
            return True
        await interaction.response.send_message("❌ Only the ticket creator or current staff can use these controls.", ephemeral=True)
        return False

    @discord.ui.button(label="Close Ticket", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="ticket_btn_close")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            "⚠️ Close this ticket and save its transcript?",
            view=CloseConfirmView(interaction.user.id, interaction.channel_id),
            ephemeral=True,
        )

    @discord.ui.button(label="Transcript", style=discord.ButtonStyle.secondary, emoji="📜", custom_id="ticket_btn_transcript")
    async def transcript(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        if not user_can_manage_ticket(interaction):
            await interaction.followup.send("❌ Ticket access is no longer present.", ephemeral=True)
            return
        cog = interaction.client.get_cog("Tickets")
        if cog:
            try:
                data, filename = await cog.generate_transcript(interaction.channel)
                await interaction.followup.send(file=discord.File(data, filename=filename), ephemeral=True)
            except discord.DiscordException:
                await interaction.followup.send("❌ The transcript could not be generated right now.", ephemeral=True)

    @discord.ui.button(label="Add User", style=discord.ButtonStyle.primary, emoji="➕", custom_id="ticket_btn_adduser")
    async def add_user(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not user_can_manage_ticket(interaction, staff_only=True):
            await interaction.response.send_message("❌ Current staff permission is required.", ephemeral=True)
            return
        view = discord.ui.View(timeout=60)
        view.add_item(ManageTicketUserSelect("add", interaction.channel_id))
        await interaction.response.send_message("Select a member to add:", view=view, ephemeral=True)

    @discord.ui.button(label="Remove User", style=discord.ButtonStyle.secondary, emoji="➖", custom_id="ticket_btn_removeuser")
    async def remove_user(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not user_can_manage_ticket(interaction, staff_only=True):
            await interaction.response.send_message("❌ Current staff permission is required.", ephemeral=True)
            return
        view = discord.ui.View(timeout=60)
        view.add_item(ManageTicketUserSelect("remove", interaction.channel_id))
        await interaction.response.send_message("Select a member to remove:", view=view, ephemeral=True)


class TicketLauncherView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Open Ticket", style=discord.ButtonStyle.primary, emoji="📩", custom_id="ticket_launch_btn")
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Tickets must be opened in a server.", ephemeral=True)
            return
        cog = interaction.client.get_cog("Tickets")
        if not cog:
            await interaction.response.send_message("The ticket service is unavailable.", ephemeral=True)
            return
        await interaction.response.send_modal(CreateTicketModal(cog))


class Tickets(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.creation_locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
        self.closing_locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()

    async def cog_load(self) -> None:
        self.bot.add_view(TicketLauncherView())
        self.bot.add_view(TicketControlView())

        def recover_interrupted_closes(data: dict) -> None:
            for config in data.values():
                if not isinstance(config, dict):
                    continue
                active = config.get("active_tickets", {})
                if not isinstance(active, dict):
                    continue
                for record in active.values():
                    if isinstance(record, dict) and record.get("status") == "closing":
                        record["status"] = "open"

        await aupdate_json(DATA_FILE, recover_interrupted_closes, {})

    @commands.hybrid_command(name="setuptickets", aliases=["ticketsetup", "ticketpanel", "settickets"], description="Create or repair the private support ticket panel.")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @commands.bot_has_permissions(manage_channels=True)
    @app_commands.default_permissions(administrator=True)
    async def setup_tickets(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        status = await ctx.send("⚙️ Setting up the support ticket system…")
        raw_current = ticket_data().get(str(ctx.guild.id), {})
        current = raw_current if isinstance(raw_current, dict) else {}
        category = ctx.guild.get_channel(safe_int(current.get("category_id", 0))) if current.get("category_id") else None
        target = channel
        try:
            if not isinstance(category, discord.CategoryChannel):
                category = await ctx.guild.create_category(
                    "🎫 Support",
                    overwrites={
                        ctx.guild.default_role: discord.PermissionOverwrite(view_channel=False),
                        ctx.guild.me: discord.PermissionOverwrite(view_channel=True, manage_channels=True, manage_permissions=True),
                    },
                    reason=f"Ticket setup by {ctx.author}",
                )
            if target is None:
                existing_id = current.get("panel_channel_id")
                existing = ctx.guild.get_channel(safe_int(existing_id)) if existing_id else None
                target = existing if isinstance(existing, discord.TextChannel) else None
            if target is None:
                target = await ctx.guild.create_text_channel(
                    "🎫・support",
                    category=category,
                    overwrites={
                        ctx.guild.default_role: discord.PermissionOverwrite(view_channel=True, send_messages=False, read_message_history=True),
                        ctx.guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True, attach_files=True),
                    },
                    topic="Open a private support ticket with server staff.",
                    reason=f"Ticket setup by {ctx.author}",
                )

            def save_setup(data: dict) -> None:
                guild_data = guild_config_for_update(data, ctx.guild.id)
                guild_data["category_id"] = category.id
                guild_data["panel_channel_id"] = target.id
                guild_data.setdefault("panel_message_id", None)
                guild_data.setdefault("ticket_counter", 1)

            await aupdate_json(DATA_FILE, save_setup, {})
        except discord.Forbidden:
            await status.edit(content="❌ I cannot create or configure the ticket channels.")
            return
        embed = discord.Embed(
            title="🎫 Server Support & Help Desk",
            description="Click **Open Ticket** to create a private support room.",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Private", value="Only you and authorized server staff can view the ticket.")
        embed.add_field(name="Transcripts", value="A transcript is offered to the creator and moderation log when closed.")
        panel_message = None
        panel_message_id = safe_int(current.get("panel_message_id", 0))
        if panel_message_id and current.get("panel_channel_id") == target.id:
            try:
                panel_message = await target.fetch_message(panel_message_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                panel_message = None
        if panel_message is not None:
            await panel_message.edit(embed=embed, view=TicketLauncherView())
            panel_id = panel_message.id
        else:
            sent_panel = await target.send(embed=embed, view=TicketLauncherView(), allowed_mentions=discord.AllowedMentions.none())
            panel_id = sent_panel.id

        def save_panel(data: dict) -> None:
            guild_config_for_update(data, ctx.guild.id)["panel_message_id"] = panel_id

        await aupdate_json(DATA_FILE, save_panel, {})
        await status.edit(content=None, embed=discord.Embed(title="✅ Ticket System Ready", description=f"Panel: {target.mention}", color=discord.Color.green()))
        if ctx.interaction is None:
            asyncio.create_task(delete_after_delay(status, 15))

    async def create_ticket_channel(self, interaction: discord.Interaction, subject: str, details: str) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Tickets must be opened in a server.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        lock = weak_lock(self.creation_locks, interaction.guild_id)
        async with lock:
            snapshot = ticket_data()
            guild_data = snapshot.get(str(interaction.guild_id), {})
            if not isinstance(guild_data, dict):
                guild_data = {}
            active_tickets = guild_data.get("active_tickets", {})
            if not isinstance(active_tickets, dict):
                active_tickets = {}
            for channel_id, record in active_tickets.items():
                if (
                    isinstance(record, dict)
                    and safe_int(record.get("user_id")) == interaction.user.id
                    and interaction.guild.get_channel(safe_int(channel_id))
                ):
                    await interaction.followup.send(f"❌ You already have an open ticket: <#{channel_id}>", ephemeral=True)
                    return

            category_id = guild_data.get("category_id")
            category = interaction.guild.get_channel(safe_int(category_id)) if category_id else None
            bot_member = interaction.guild.me
            if not isinstance(category, discord.CategoryChannel) or not bot_member:
                await interaction.followup.send("❌ The ticket system is not configured; ask an administrator to run `/setuptickets`.", ephemeral=True)
                return

            def reserve(data: dict) -> int:
                config = guild_config_for_update(data, interaction.guild_id)
                number = max(1, min(999_999, safe_int(config.get("ticket_counter", 1), 1)))
                config["ticket_counter"] = number + 1
                return number

            number = await aupdate_json(DATA_FILE, reserve, {})
            overwrites = {
                interaction.guild.default_role: discord.PermissionOverwrite(view_channel=False),
                interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, attach_files=True),
                bot_member: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_channels=True, manage_permissions=True),
            }
            # Staff = anyone with Manage Messages (see user_can_manage_ticket); let those roles see the ticket.
            # Admins already bypass overwrites, so they're skipped.
            for role in interaction.guild.roles:
                perms = role.permissions
                if perms.manage_messages and not perms.administrator and not role.is_default() and role < bot_member.top_role:
                    overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, attach_files=True)
            try:
                channel = await interaction.guild.create_text_channel(
                    f"ticket-{number:04d}",
                    category=category,
                    overwrites=overwrites,
                    topic=f"Ticket #{number:04d} | Creator user ID {interaction.user.id}",
                    reason="PermBot support ticket opened",
                )
            except discord.DiscordException:
                await interaction.followup.send("❌ I cannot create a private ticket channel.", ephemeral=True)
                return
            record = {
                "user_id": interaction.user.id,
                "ticket_id": number,
                "subject": subject[:64],
                "opened_at": datetime.now(timezone.utc).isoformat(),
                "status": "open",
            }

            def register(data: dict) -> None:
                guild_config_for_update(data, interaction.guild_id)["active_tickets"][str(channel.id)] = record

            await aupdate_json(DATA_FILE, register, {})
            embed = discord.Embed(
                title=f"🎫 Ticket #{number:04d} — {subject}"[:256],
                description=f"Welcome {interaction.user.mention}. Support staff has been notified.",
                color=discord.Color.green(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.add_field(name="Issue Details", value=details[:1024], inline=False)
            try:
                await channel.send(
                    content=interaction.user.mention,
                    embed=embed,
                    view=TicketControlView(),
                    allowed_mentions=discord.AllowedMentions(users=[interaction.user], roles=False, everyone=False),
                )
            except discord.DiscordException:
                # Roll back: a registered ticket without controls would block this user from opening another.
                def unregister(data: dict) -> None:
                    config = data.get(str(interaction.guild_id))
                    if isinstance(config, dict) and isinstance(config.get("active_tickets"), dict):
                        config["active_tickets"].pop(str(channel.id), None)

                await aupdate_json(DATA_FILE, unregister, {})
                try:
                    await channel.delete(reason="Ticket setup failed")
                except discord.DiscordException:
                    pass
                await interaction.followup.send("❌ I couldn't set up your ticket; please try again or contact staff.", ephemeral=True)
                return
            await interaction.followup.send(f"✅ Ticket created: {channel.mention}", ephemeral=True)

    async def generate_transcript(self, channel: discord.TextChannel) -> tuple[io.BytesIO, str]:
        lines = []
        async for message in channel.history(limit=500, oldest_first=True):
            timestamp = message.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
            content = (message.clean_content or "[No text content]").replace("\x00", "")
            attachments = ", ".join(attachment.url for attachment in message.attachments)
            if attachments:
                content += f" [Attachments: {attachments}]"
            lines.append(f"[{timestamp}] {message.author} ({message.author.id}): {content}")
        transcript = (
            f"=== TICKET TRANSCRIPT: {channel.name} ===\n"
            f"Exported: {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S UTC}\n"
            f"Total Messages: {len(lines)}\n{'=' * 45}\n\n" + "\n".join(lines)
        )
        filename = f"transcript-{re.sub(r'[^A-Za-z0-9_-]', '_', channel.name)[:80]}.txt"
        return io.BytesIO(transcript.encode("utf-8", errors="replace")), filename

    async def close_ticket_channel(self, channel: discord.TextChannel, closed_by: discord.User | discord.Member) -> None:
        lock = weak_lock(self.closing_locks, channel.id)
        async with lock:
            record = get_ticket_record(channel.guild.id, channel.id)
            if not record or record.get("status") == "closing":
                return

            def mark_closing(data: dict) -> None:
                current = guild_config_for_update(data, channel.guild.id)["active_tickets"].get(str(channel.id))
                if isinstance(current, dict):
                    current["status"] = "closing"

            await aupdate_json(DATA_FILE, mark_closing, {})
            try:
                transcript, filename = await self.generate_transcript(channel)
            except discord.DiscordException:
                def reopen(data: dict) -> None:
                    current = guild_config_for_update(data, channel.guild.id)["active_tickets"].get(str(channel.id))
                    if isinstance(current, dict):
                        current["status"] = "open"

                await aupdate_json(DATA_FILE, reopen, {})
                try:
                    await channel.send("❌ The transcript could not be generated; the ticket remains open.")
                except discord.DiscordException:
                    pass
                return
            creator_id = record.get("user_id")
            creator = channel.guild.get_member(safe_int(creator_id)) if creator_id else None
            if creator is None and creator_id:
                try:
                    creator = await self.bot.fetch_user(safe_int(creator_id))
                except discord.DiscordException:
                    creator = None
            if creator:
                try:
                    transcript.seek(0)
                    await creator.send(
                        embed=discord.Embed(
                            title=f"🔒 Ticket Closed: #{safe_int(record.get('ticket_id', 0)):04d}",
                            description=f"Your ticket in **{channel.guild.name}** was closed.",
                            color=discord.Color.red(),
                        ),
                        file=discord.File(transcript, filename=filename),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.DiscordException:
                    pass
            modconfig = await aload_json(MODCONFIG_FILE, {})
            config = modconfig.get(str(channel.guild.id), {}) if isinstance(modconfig, dict) else {}
            if not isinstance(config, dict):
                config = {}
            log_id = config.get("mod_logs") or config.get("modlog_channel")
            log_channel = channel.guild.get_channel(safe_int(log_id)) if log_id else None
            if (
                isinstance(log_channel, discord.TextChannel)
                and not log_channel.permissions_for(channel.guild.default_role).view_channel
            ):
                transcript.seek(0)
                try:
                    await log_channel.send(
                        embed=discord.Embed(
                            title=f"🎫 Ticket #{safe_int(record.get('ticket_id', 0)):04d} Closed",
                            description=f"Closed by **{discord.utils.escape_markdown(closed_by.name)}** (`{closed_by.id}`)",
                            color=discord.Color.blurple(),
                        ),
                        file=discord.File(transcript, filename=filename),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.DiscordException:
                    pass

            def remove(data: dict) -> None:
                guild_config_for_update(data, channel.guild.id)["active_tickets"].pop(str(channel.id), None)

            await aupdate_json(DATA_FILE, remove, {})
            try:
                await channel.send("🛑 Ticket closed. This channel will be deleted in 5 seconds.")
            except discord.DiscordException:
                pass
            await asyncio.sleep(5)
            try:
                await channel.delete(reason=f"Ticket closed by {closed_by} ({closed_by.id})")
            except discord.DiscordException:
                pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Tickets(bot))
