"""Persistent join-to-create temporary voice rooms."""

import asyncio
import os
import weakref

import discord
from discord import app_commands
from discord.ext import commands

from utils.helpers import delete_after_delay, load_json, safe_int, aload_json, aupdate_json, weak_lock

DATA_FILE = os.path.join("data", "tempvoice.json")


def load_data() -> dict:
    data = load_json(DATA_FILE, {})
    return data if isinstance(data, dict) else {}


async def aload_data() -> dict:
    data = await aload_json(DATA_FILE, {})
    return data if isinstance(data, dict) else {}


async def room_record(guild_id: int, channel_id: int) -> dict | None:
    config = (await aload_data()).get(str(guild_id), {})
    if not isinstance(config, dict):
        return None
    active = config.get("active_channels", {})
    if not isinstance(active, dict):
        return None
    record = active.get(str(channel_id))
    return record if isinstance(record, dict) else None


async def current_room_owner(interaction: discord.Interaction, channel_id: int) -> bool:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return False
    record = await room_record(interaction.guild_id, channel_id)
    return bool(record and (safe_int(record.get("owner_id")) == interaction.user.id or interaction.user.guild_permissions.administrator))


class RenameRoomModal(discord.ui.Modal, title="Rename Voice Channel"):
    room_name = discord.ui.TextInput(label="New Channel Name", placeholder="e.g. Chill & Gaming", min_length=1, max_length=32)

    def __init__(self, channel_id: int):
        super().__init__()
        self.channel_id = channel_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await current_room_owner(interaction, self.channel_id):
            await interaction.response.send_message("❌ You no longer control this room.", ephemeral=True)
            return
        channel = interaction.guild.get_channel(self.channel_id)
        if not isinstance(channel, discord.VoiceChannel):
            await interaction.response.send_message("❌ This voice room no longer exists.", ephemeral=True)
            return
        try:
            await channel.edit(name=self.room_name.value.strip(), reason=f"Temporary room renamed by {interaction.user}")
        except discord.Forbidden:
            await interaction.response.send_message("❌ I cannot rename that room.", ephemeral=True)
            return
        await interaction.response.send_message(f"✅ Channel renamed to **{discord.utils.escape_markdown(channel.name)}**.", ephemeral=True)


class SetLimitModal(discord.ui.Modal, title="Set Member Limit"):
    limit = discord.ui.TextInput(label="Member Limit (0 for Unlimited)", placeholder="0-99", min_length=1, max_length=2)

    def __init__(self, channel_id: int):
        super().__init__()
        self.channel_id = channel_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await current_room_owner(interaction, self.channel_id):
            await interaction.response.send_message("❌ You no longer control this room.", ephemeral=True)
            return
        try:
            value = int(self.limit.value)
        except ValueError:
            await interaction.response.send_message("❌ Enter a whole number from 0 to 99.", ephemeral=True)
            return
        if not 0 <= value <= 99:
            await interaction.response.send_message("❌ Limit must be from 0 to 99.", ephemeral=True)
            return
        channel = interaction.guild.get_channel(self.channel_id)
        if not isinstance(channel, discord.VoiceChannel):
            await interaction.response.send_message("❌ This voice room no longer exists.", ephemeral=True)
            return
        try:
            await channel.edit(user_limit=value, reason=f"Temporary room limit changed by {interaction.user}")
        except discord.Forbidden:
            await interaction.response.send_message("❌ I cannot update that room.", ephemeral=True)
            return
        await interaction.response.send_message(f"✅ Member limit: **{'Unlimited' if value == 0 else value}**.", ephemeral=True)


class KickUserSelect(discord.ui.UserSelect):
    def __init__(self, channel_id: int):
        super().__init__(placeholder="Select member to kick…", min_values=1, max_values=1)
        self.channel_id = channel_id

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await current_room_owner(interaction, self.channel_id):
            await interaction.response.send_message("❌ You no longer control this room.", ephemeral=True)
            return
        channel = interaction.guild.get_channel(self.channel_id)
        record = await room_record(interaction.guild_id, self.channel_id)
        if not isinstance(channel, discord.VoiceChannel) or not record:
            await interaction.response.send_message("❌ This voice room no longer exists.", ephemeral=True)
            return
        target = interaction.guild.get_member(self.values[0].id)
        if not target or target not in channel.members:
            await interaction.response.send_message("❌ That member is not in this room.", ephemeral=True)
            return
        if target.id == safe_int(record.get("owner_id")):
            await interaction.response.send_message("❌ The room owner cannot be kicked.", ephemeral=True)
            return
        if target.guild_permissions.administrator and not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ Room owners cannot remove server administrators.", ephemeral=True)
            return
        try:
            await target.move_to(None, reason=f"Removed by temporary room controller {interaction.user}")
            overwrite = channel.overwrites_for(target)
            overwrite.connect = False
            await channel.set_permissions(target, overwrite=overwrite, reason="Temporary room kick")
        except discord.Forbidden:
            await interaction.response.send_message("❌ I cannot remove that member.", ephemeral=True)
            return
        await interaction.response.send_message(f"✅ Removed **{discord.utils.escape_markdown(target.display_name)}**.", ephemeral=True)


class TransferOwnerSelect(discord.ui.UserSelect):
    def __init__(self, channel_id: int):
        super().__init__(placeholder="Select new room owner…", min_values=1, max_values=1)
        self.channel_id = channel_id

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await current_room_owner(interaction, self.channel_id):
            await interaction.response.send_message("❌ You no longer control this room.", ephemeral=True)
            return
        channel = interaction.guild.get_channel(self.channel_id)
        new_owner = interaction.guild.get_member(self.values[0].id)
        record = await room_record(interaction.guild_id, self.channel_id)
        if (
            not isinstance(channel, discord.VoiceChannel)
            or not new_owner
            or new_owner.bot
            or new_owner not in channel.members
            or not record
        ):
            await interaction.response.send_message("❌ The new owner must be a non-bot member in this room.", ephemeral=True)
            return
        old_owner_id = safe_int(record.get("owner_id"))
        old_owner = interaction.guild.get_member(old_owner_id)
        try:
            new_overwrite = channel.overwrites_for(new_owner)
            new_overwrite.connect = True
            await channel.set_permissions(new_owner, overwrite=new_overwrite, reason="Temporary room ownership transfer")
            if old_owner and old_owner.id != new_owner.id:
                old_overwrite = channel.overwrites_for(old_owner)
                old_overwrite.connect = None
                await channel.set_permissions(old_owner, overwrite=old_overwrite, reason="Temporary room ownership transfer")
        except discord.Forbidden:
            await interaction.response.send_message("❌ I cannot update the new owner's room access.", ephemeral=True)
            return

        def transfer(data: dict) -> bool:
            config = data.get(str(interaction.guild_id), {})
            active = config.get("active_channels", {}) if isinstance(config, dict) else {}
            current = active.get(str(self.channel_id)) if isinstance(active, dict) else None
            if not isinstance(current, dict) or safe_int(current.get("owner_id")) != old_owner_id:
                return False
            current["owner_id"] = new_owner.id
            return True

        if not await aupdate_json(DATA_FILE, transfer, {}):
            await interaction.response.send_message("❌ This room changed while ownership was being transferred; try again.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"👑 Ownership transferred to **{discord.utils.escape_markdown(new_owner.display_name)}**.",
            allowed_mentions=discord.AllowedMentions.none(),
        )


class TempVoiceControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        channel_id = interaction.channel_id
        if channel_id and await current_room_owner(interaction, channel_id):
            return True
        await interaction.response.send_message("❌ Only the current room owner or an administrator can use these controls.", ephemeral=True)
        return False

    @discord.ui.button(label="Lock / Unlock", style=discord.ButtonStyle.secondary, emoji="🔒", custom_id="vc_btn_lock")
    async def lock_unlock(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        channel = interaction.channel
        if not isinstance(channel, discord.VoiceChannel):
            await interaction.response.send_message("❌ This is not a voice-room control panel.", ephemeral=True)
            return
        overwrite = channel.overwrites_for(interaction.guild.default_role)
        locked = overwrite.connect is False
        overwrite.connect = None if locked else False
        try:
            await channel.set_permissions(interaction.guild.default_role, overwrite=overwrite, reason=f"Temporary room toggled by {interaction.user}")
        except discord.Forbidden:
            await interaction.response.send_message("❌ I no longer have permission to change this room's settings.", ephemeral=True)
            return
        await interaction.response.send_message(f"🔒 Room is now **{'Public' if locked else 'Locked'}**.", ephemeral=True)

    @discord.ui.button(label="Rename", style=discord.ButtonStyle.secondary, emoji="✏️", custom_id="vc_btn_rename")
    async def rename(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(RenameRoomModal(interaction.channel_id))

    @discord.ui.button(label="Set Limit", style=discord.ButtonStyle.secondary, emoji="👥", custom_id="vc_btn_limit")
    async def limit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(SetLimitModal(interaction.channel_id))

    @discord.ui.button(label="Kick User", style=discord.ButtonStyle.danger, emoji="🚫", custom_id="vc_btn_kick")
    async def kick_user(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        view = discord.ui.View(timeout=60)
        view.add_item(KickUserSelect(interaction.channel_id))
        await interaction.response.send_message("Select a member to remove:", view=view, ephemeral=True)

    @discord.ui.button(label="Transfer", style=discord.ButtonStyle.primary, emoji="👑", custom_id="vc_btn_transfer")
    async def transfer(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        view = discord.ui.View(timeout=60)
        view.add_item(TransferOwnerSelect(interaction.channel_id))
        await interaction.response.send_message("Select the new owner (they must be in the room):", view=view, ephemeral=True)


class TempVoice(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.creation_locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
        self._reconciled = False

    async def cog_load(self) -> None:
        self.bot.add_view(TempVoiceControlView())

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # cog_load runs before Discord has populated the guild cache. Reconcile only
        # after ready so valid persisted rooms are never mistaken for stale data.
        if self._reconciled:
            return
        self._reconciled = True
        stale: list[tuple[str, str]] = []
        for guild_id, config in list((await aload_data()).items()):
            guild = self.bot.get_guild(safe_int(guild_id))
            # A guild that is missing or unavailable at ready (Discord outage) is skipped, not purged:
            # dropping its records would orphan rooms that still exist.
            if guild is None or guild.unavailable:
                continue
            active = config.get("active_channels", {}) if isinstance(config, dict) else {}
            if not isinstance(active, dict):
                continue
            for channel_id in list(active):
                channel = guild.get_channel(safe_int(channel_id))
                if channel is None:
                    stale.append((guild_id, channel_id))
                elif isinstance(channel, discord.VoiceChannel) and not any(not m.bot for m in channel.members):
                    # Emptied while the bot was offline: on_voice_state_update never saw it, so clean it up now.
                    try:
                        await channel.delete(reason="Temporary room emptied while the bot was offline")
                    except discord.NotFound:
                        pass
                    except discord.DiscordException:
                        continue  # keep the record so a later empty event can still remove it
                    stale.append((guild_id, channel_id))
        if stale:
            def drop_stale(current: dict) -> None:
                for guild_id, channel_id in stale:
                    config = current.get(guild_id)
                    active = config.get("active_channels") if isinstance(config, dict) else None
                    if isinstance(active, dict):
                        active.pop(channel_id, None)

            await aupdate_json(DATA_FILE, drop_stale, {})

    @commands.hybrid_command(name="setuptempvoice", aliases=["setupvoice", "voicehub"], description="Create or repair the join-to-create voice hub.")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @commands.bot_has_permissions(manage_channels=True, move_members=True)
    @app_commands.default_permissions(administrator=True)
    async def setup_temp_voice(self, ctx: commands.Context) -> None:
        status = await ctx.send("Setting up the dynamic voice hub…")
        config = (await aload_data()).get(str(ctx.guild.id), {})
        category = ctx.guild.get_channel(safe_int(config.get("category_id", 0))) if config.get("category_id") else None
        hub = ctx.guild.get_channel(safe_int(config.get("hub_id", 0))) if config.get("hub_id") else None
        try:
            if not isinstance(category, discord.CategoryChannel):
                category = await ctx.guild.create_category("Voice Rooms", reason=f"Temporary voice setup by {ctx.author}")
            if not isinstance(hub, discord.VoiceChannel):
                hub = await ctx.guild.create_voice_channel("➕ Join to Create", category=category, reason=f"Temporary voice setup by {ctx.author}")

            def save_config(data: dict) -> None:
                guild_config = data.setdefault(str(ctx.guild.id), {})
                guild_config.update(category_id=category.id, hub_id=hub.id)
                guild_config.setdefault("active_channels", {})

            await aupdate_json(DATA_FILE, save_config, {})
        except discord.Forbidden:
            await status.edit(content="❌ I cannot create or manage the voice hub.")
            return
        embed = discord.Embed(
            title="Join-to-Create Voice Setup Complete",
            description=f"• **Category:** `{category.name}`\n• **Master Hub:** {hub.mention}",
            color=discord.Color.green(),
        )
        await status.edit(content=None, embed=embed)
        if ctx.interaction is None:
            asyncio.create_task(delete_after_delay(status, 15))

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.bot:
            return
        guild = member.guild
        guild_id = str(guild.id)
        config = (await aload_data()).get(guild_id)
        if not isinstance(config, dict):
            return
        active = config.get("active_channels", {})
        if not isinstance(active, dict):
            active = {}
        if after.channel and after.channel.id == safe_int(config.get("hub_id")):
            lock = weak_lock(self.creation_locks, member.id)
            async with lock:
                category = guild.get_channel(safe_int(config.get("category_id", 0)))
                if not isinstance(category, discord.CategoryChannel):
                    return
                room = None
                try:
                    room = await guild.create_voice_channel(
                        f"🔊 {member.display_name}'s Room"[:100],
                        category=category,
                        overwrites={member: discord.PermissionOverwrite(view_channel=True, connect=True)},
                        reason="Join-to-create temporary room",
                    )
                    await member.move_to(room, reason="Join-to-create temporary room")
                except discord.DiscordException:
                    if room:
                        try:
                            await room.delete(reason="Temporary room creation failed")
                        except discord.DiscordException:
                            pass
                    return

                def add_room(data: dict) -> None:
                    guild_config = data.setdefault(guild_id, {})
                    guild_config.setdefault("active_channels", {})[str(room.id)] = {
                        "owner_id": member.id,
                        "created_at": discord.utils.utcnow().isoformat(),
                    }

                await aupdate_json(DATA_FILE, add_room, {})
                embed = discord.Embed(
                    title=f"🎮 {member.display_name}'s Room Controls",
                    description="Use the controls below to manage this temporary Rust Console team room.",
                    color=discord.Color.blurple(),
                )
                try:
                    await room.send(embed=embed, view=TempVoiceControlView(), allowed_mentions=discord.AllowedMentions.none())
                except discord.DiscordException:
                    pass

        if before.channel and str(before.channel.id) in active:
            room = before.channel
            if not any(not occupant.bot for occupant in room.members):
                def remove_room(data: dict) -> None:
                    data.get(guild_id, {}).get("active_channels", {}).pop(str(room.id), None)

                await aupdate_json(DATA_FILE, remove_room, {})
                try:
                    await room.delete(reason="Temporary voice room emptied")
                except discord.DiscordException:
                    pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TempVoice(bot))
