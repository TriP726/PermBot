"""Reusable command and interaction authorization checks."""

from collections.abc import Callable
from typing import Any

import discord
from discord.ext import commands


def require_same_voice() -> Callable[[Any], Any]:
    """Require the caller to share the bot's active voice channel, when any."""

    async def predicate(ctx: commands.Context) -> bool:
        if not ctx.guild or not isinstance(ctx.author, discord.Member):
            raise commands.NoPrivateMessage("This command is only available in a server.")
        member_channel = getattr(ctx.author.voice, "channel", None)
        if member_channel is None:
            raise commands.CommandError("Join a voice channel first.")
        bot_channel = getattr(ctx.guild.voice_client, "channel", None)
        if bot_channel is not None and bot_channel.id != member_channel.id:
            raise commands.CommandError("Join the bot's voice channel first.")
        return True

    return commands.check(predicate)


def interaction_is_administrator(interaction: discord.Interaction) -> bool:
    return bool(
        interaction.guild
        and isinstance(interaction.user, discord.Member)
        and interaction.user.guild_permissions.administrator
    )


async def require_interaction_administrator(interaction: discord.Interaction) -> bool:
    """Revalidate admin permission when a persistent component is clicked."""
    if interaction_is_administrator(interaction):
        return True
    if interaction.response.is_done():
        await interaction.followup.send("Administrator permission is required.", ephemeral=True)
    else:
        await interaction.response.send_message("Administrator permission is required.", ephemeral=True)
    return False
