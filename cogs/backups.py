"""Owner-only global runtime-data backups."""

import asyncio
import logging
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.helpers import delete_after_delay

logger = logging.getLogger("PermBot.Backups")
BACKUP_NAME = re.compile(
    r"backup_(?:manual|daily)_(?:\d{8}T\d{6}_\d{6}Z|\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})\.zip"
)


class Backups(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.root = Path(__file__).resolve().parent.parent
        self.backup_dir = self.root / "backups"
        self.data_dir = self.root / "data"
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.backup_lock = asyncio.Lock()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.auto_backup_loop.is_running():
            self.auto_backup_loop.start()

    def cog_unload(self) -> None:
        self.auto_backup_loop.cancel()

    def _create_zip(self, tag: str) -> tuple[Path, int, int]:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
        destination = self.backup_dir / f"backup_{tag}_{stamp}.zip"
        data_root = self.data_dir.resolve()
        file_count = 0
        try:
            with zipfile.ZipFile(destination, "x", zipfile.ZIP_DEFLATED) as archive:
                for path in sorted(self.data_dir.rglob("*.json")):
                    if path.is_symlink() or not path.is_file():
                        continue
                    resolved = path.resolve()
                    try:
                        relative = resolved.relative_to(data_root)
                    except ValueError:
                        logger.warning("Skipped backup path outside data directory: %s", path)
                        continue
                    archive.write(resolved, relative.as_posix())
                    file_count += 1
            return destination, file_count, destination.stat().st_size
        except Exception:
            destination.unlink(missing_ok=True)
            raise

    def _prune_old_backups(self, max_keep: int = 30) -> None:
        files = sorted(
            (path for path in self.backup_dir.iterdir() if path.is_file() and not path.is_symlink() and BACKUP_NAME.fullmatch(path.name)),
            key=lambda path: path.stat().st_mtime,
        )
        for path in files[:-max_keep]:
            try:
                path.unlink()
            except OSError:
                logger.exception("Could not prune backup %s", path)

    async def _make_backup(self, tag: str) -> tuple[Path, int, int]:
        async with self.backup_lock:
            result = await asyncio.to_thread(self._create_zip, tag)
            await asyncio.to_thread(self._prune_old_backups, 30)
            return result

    @tasks.loop(hours=24)
    async def auto_backup_loop(self) -> None:
        try:
            path, count, size = await self._make_backup("daily")
            logger.info("Created daily global backup %s (%s JSON files, %s bytes)", path.name, count, size)
        except (OSError, zipfile.BadZipFile):
            logger.exception("Automated backup failed")

    @auto_backup_loop.before_loop
    async def before_auto_backup(self) -> None:
        await self.bot.wait_until_ready()

    async def _send_catalog(self, ctx: commands.Context) -> None:
        files = sorted(
            (path for path in self.backup_dir.iterdir() if path.is_file() and not path.is_symlink() and BACKUP_NAME.fullmatch(path.name)),
            reverse=True,
        )
        if not files:
            await ctx.author.send("📂 No backup archives exist yet.")
            return
        embed = discord.Embed(
            title="💾 Global Runtime-Data Backups",
            description=f"Stored archives: `{len(files)}`. These contain data for every configured guild and are bot-owner-only.",
            color=discord.Color.blurple(),
            timestamp=datetime.now(timezone.utc),
        )
        for path in files[:15]:
            modified = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            embed.add_field(name=f"📦 {path.name}", value=f"`{path.stat().st_size / 1024:.2f} KB` • `{modified}`", inline=False)
        await ctx.author.send(embed=embed)

    @commands.hybrid_group(name="backup", invoke_without_command=True, fallback="create", description="Create a global runtime-data backup (bot owner only).")
    @commands.guild_only()
    @commands.is_owner()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def backup_group(self, ctx: commands.Context) -> None:
        await ctx.defer(ephemeral=ctx.interaction is not None)
        try:
            path, file_count, size_bytes = await self._make_backup("manual")
            embed = discord.Embed(
                title="💾 Global Runtime-Data Backup",
                description="This encrypted-transport DM attachment contains the bot's complete `data/` JSON state across all guilds. Store it securely.",
                color=discord.Color.green(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.add_field(name="Archive", value=f"`{path.name}`", inline=False)
            embed.add_field(name="JSON Files", value=str(file_count))
            embed.add_field(name="Size", value=f"{size_bytes / 1024:.2f} KB")
            await ctx.author.send(embed=embed, file=discord.File(path, filename=path.name))
        except discord.Forbidden:
            await ctx.send("❌ Enable direct messages so I can deliver the backup.", ephemeral=True)
            return
        except (OSError, zipfile.BadZipFile):
            logger.exception("Manual backup failed")
            await ctx.send("❌ The backup could not be created safely.", ephemeral=True)
            return
        confirmation = await ctx.send("📬 The global backup was sent to your DMs.", ephemeral=ctx.interaction is not None)
        if ctx.interaction is None:
            asyncio.create_task(delete_after_delay(confirmation, 8))

    @backup_group.command(name="list", aliases=["all"], description="List global backup archives (bot owner only).")
    @commands.is_owner()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def list_backups(self, ctx: commands.Context) -> None:
        try:
            await self._send_catalog(ctx)
        except discord.Forbidden:
            await ctx.send("❌ Enable direct messages so I can send the catalog.", ephemeral=True)
            return
        await ctx.send("📬 Sent the backup catalog to your DMs.", ephemeral=ctx.interaction is not None)

    @backup_group.command(name="download", aliases=["get"], description="Download one named global backup (bot owner only).")
    @commands.is_owner()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def download_backup(self, ctx: commands.Context, filename: str) -> None:
        candidate_name = filename if filename.endswith(".zip") else f"{filename}.zip"
        if not BACKUP_NAME.fullmatch(candidate_name):
            raise commands.BadArgument("Choose an exact filename shown by `backup list`.")
        path = (self.backup_dir / candidate_name).resolve()
        try:
            path.relative_to(self.backup_dir.resolve())
        except ValueError as exc:
            raise commands.BadArgument("Invalid backup filename.") from exc
        if not path.is_file() or path.is_symlink():
            raise commands.BadArgument("That backup was not found.")
        try:
            await ctx.author.send(content=f"📦 Requested global backup: `{path.name}`", file=discord.File(path, filename=path.name))
        except discord.Forbidden:
            await ctx.send("❌ Enable direct messages so I can deliver the backup.", ephemeral=True)
            return
        await ctx.send("📬 Sent the requested backup to your DMs.", ephemeral=ctx.interaction is not None)

    @commands.hybrid_command(name="backups", description="List global runtime-data backups (bot owner only).")
    @commands.guild_only()
    @commands.is_owner()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def backups_alias(self, ctx: commands.Context) -> None:
        try:
            await self._send_catalog(ctx)
        except discord.Forbidden:
            await ctx.send("❌ Enable direct messages so I can send the catalog.", ephemeral=True)
            return
        await ctx.send("📬 Sent the backup catalog to your DMs.", ephemeral=ctx.interaction is not None)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Backups(bot))
