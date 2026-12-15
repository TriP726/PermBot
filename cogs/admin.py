"""Owner-controlled runtime administration and administrator messaging."""

import asyncio
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from utils.helpers import delete_after_delay


class Admin(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    def extension_names(self) -> list[str]:
        cogs_dir = Path(__file__).parent
        return sorted(
            path.stem
            for path in cogs_dir.glob("*.py")
            if not path.name.startswith("__") and path.stem != "player_state"
        )

    @commands.hybrid_command(name="reload", description="Reload one extension, or every extension (bot owner only).")
    @commands.guild_only()
    @commands.is_owner()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def reload_cog(self, ctx: commands.Context, cog_name: str | None = None) -> None:
        available = self.extension_names()
        if cog_name:
            target = cog_name.casefold().removeprefix("cogs.")
            if target not in available:
                raise commands.BadArgument(f"Unknown extension `{target}`.")
            targets = [target]
        else:
            # Reload this extension last so its running callback is not replaced mid-loop.
            targets = [name for name in available if name != "admin"] + ["admin"]

        reloaded: list[str] = []
        failed: list[tuple[str, str]] = []
        for name in targets:
            extension = f"cogs.{name}"
            try:
                if extension in self.bot.extensions:
                    await self.bot.reload_extension(extension)
                else:
                    await self.bot.load_extension(extension)
                reloaded.append(name)
            except commands.ExtensionError as exc:
                failed.append((name, f"{type(exc).__name__}: {exc}"[:300]))

        embed = discord.Embed(title="🔄 System Reload", color=discord.Color.blurple())
        if reloaded:
            embed.add_field(name="✅ Reloaded", value=", ".join(f"`{name}`" for name in reloaded)[:1024], inline=False)
        if failed:
            embed.add_field(
                name="❌ Failed",
                value="\n".join(f"`{name}`: {error}" for name, error in failed)[:1024],
                inline=False,
            )
        try:
            await ctx.author.send(embed=embed)
            confirmation = await ctx.send(f"🔄 Reloaded **{len(reloaded)}** module(s); the report is in your DMs.")
            asyncio.create_task(delete_after_delay(confirmation, 6))
        except discord.Forbidden:
            await ctx.send(embed=embed, ephemeral=ctx.interaction is not None)

    @commands.hybrid_command(name="dm", description="Send an official server message to a member.")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def dm_member(self, ctx: commands.Context, member: discord.Member, *, message: str) -> None:
        embed = discord.Embed(
            title=f"📨 Message from {ctx.guild.name} Staff",
            description=message[:4096],
            color=discord.Color.blurple(),
        )
        embed.set_footer(text="Official server communication")
        try:
            await member.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            await ctx.send("❌ That member is not accepting direct messages.", ephemeral=True)
            return
        confirmation = await ctx.send(
            f"✅ Sent the message to **{discord.utils.escape_markdown(member.display_name)}**.",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        asyncio.create_task(delete_after_delay(confirmation, 8))



async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Admin(bot))
