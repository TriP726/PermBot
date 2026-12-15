"""Member voice utility commands."""

import discord
from discord.ext import commands


class Utility(commands.Cog):
    """General member tools that do not require administration for self-use."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.hybrid_command(name="kys", description="Disconnect yourself from voice, or an admin-selected member.")
    @commands.guild_only()
    @commands.bot_has_permissions(move_members=True)
    async def kys(self, ctx: commands.Context, target: discord.Member | None = None) -> None:
        if target is not None and target.id != ctx.author.id and not ctx.author.guild_permissions.administrator:
            raise commands.MissingPermissions(["administrator"])
        member = target or ctx.author
        if not member.voice or not member.voice.channel:
            await ctx.send(f"❌ **{discord.utils.escape_markdown(member.display_name)}** is not in voice.", ephemeral=ctx.interaction is not None)
            return
        await member.move_to(None, reason=f"Voice disconnect requested by {ctx.author} ({ctx.author.id})"[:512])
        await ctx.send(
            f"🔌 Disconnected **{discord.utils.escape_markdown(member.display_name)}** from voice.",
            allowed_mentions=discord.AllowedMentions.none(),
        )



async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Utility(bot))
