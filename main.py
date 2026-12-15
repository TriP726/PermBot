"""PermBot process entry point."""

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

import discord
from discord.ext import commands

from utils.helpers import find_token, log, path_is_cloud_synced, secure_env_path

ROOT = Path(__file__).resolve().parent
# Cogs use data/... paths relative to the working directory; anchor them to the bot folder
# so launching from another directory doesn't read/write a different, empty data set.
os.chdir(ROOT)
DEFAULT_CONFIG: dict[str, Any] = {
    "prefix": "!",
    "library_path": str(ROOT / "library"),
    "album_art_cache": str(ROOT / "data" / "album_art"),
}
SUPPORT_MODULES = {"__init__", "player_state"}

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logging.getLogger("discord.gateway").setLevel(logging.WARNING)
logging.getLogger("discord.http").setLevel(logging.WARNING)


def load_config() -> dict[str, Any]:
    config = dict(DEFAULT_CONFIG)
    path = ROOT / "config.json"
    if path.is_file():
        try:
            candidate = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Invalid config.json: {exc}") from exc
        if not isinstance(candidate, dict):
            raise RuntimeError("config.json must contain a JSON object.")
        config.update(candidate)
    # The supported prefix is intentionally fixed so every deployment retains !commands.
    config["prefix"] = "!"
    for key in ("library_path", "album_art_cache"):
        value = Path(str(config.get(key, DEFAULT_CONFIG[key])))
        config[key] = str(value if value.is_absolute() else (ROOT / value).resolve())
    return config


def extension_names() -> list[str]:
    return [
        f"cogs.{path.stem}"
        for path in sorted((ROOT / "cogs").glob("*.py"))
        if path.stem not in SUPPORT_MODULES
    ]


class PermBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(
            command_prefix="!",
            intents=intents,
            help_command=None,
            case_insensitive=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.config = load_config()
        self._tree_synced = False

    async def setup_hook(self) -> None:
        failures: list[tuple[str, BaseException]] = []
        for extension in extension_names():
            try:
                await self.load_extension(extension)
                log.info("Loaded extension: %s", extension)
            except commands.ExtensionError as exc:
                failures.append((extension, exc))
                log.exception("Failed to load required extension %s", extension)
        if failures:
            names = ", ".join(name for name, _ in failures)
            raise RuntimeError(f"Required extension loading failed: {names}")
        log.info("Required extension loading complete: %s/%s", len(self.extensions), len(extension_names()))

    async def on_ready(self) -> None:
        if not self.user:
            return
        total_members = sum(guild.member_count or len(guild.members) for guild in self.guilds)
        print(
            "\n".join(
                (
                    "=" * 60,
                    "              PERMBOT IS ONLINE & READY",
                    "=" * 60,
                    f" Bot Account : {self.user} (ID: {self.user.id})",
                    f" Discord.py  : v{discord.__version__} (Python {sys.version.split()[0]})",
                    " Prefix      : !  |  Slash: /",
                    f" Guilds      : {len(self.guilds)}",
                    f" Members     : {total_members:,}",
                    f" Loaded Cogs : {len(self.cogs)}",
                    "=" * 60,
                )
            )
        )
        await self.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name="!help | /help"))
        if not self._tree_synced:
            try:
                synced = await self.tree.sync()
            except discord.DiscordException:
                log.exception("Application-command synchronization failed")
            else:
                self._tree_synced = True
                log.info("Synchronized %s application commands", len(synced))


def create_bot() -> PermBot:
    return PermBot()


bot = create_bot()


async def main() -> None:
    token, source = find_token(filepath=str(ROOT / ".env"))
    if not token:
        raise RuntimeError(
            "No Discord token found. Set DISCORD_TOKEN in the environment, or add it to "
            f"{secure_env_path()} (run `python tools\\move_token.py` to move an existing token there)."
        )
    if source in ("project_env", "legacy_file"):
        log.warning(
            "The Discord token is stored inside the project folder (%s). "
            "Run `python tools\\move_token.py` to move it to %s.",
            source,
            secure_env_path(),
        )
        if path_is_cloud_synced(ROOT):
            log.warning(
                "This project folder is synced to cloud storage, so the token has already been uploaded. "
                "Reset the token in the Discord Developer Portal after moving it."
            )
    log.info("Discord token loaded from %s.", source)
    async with bot:
        await bot.start(token)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[INFO] Bot shutdown requested.")
    except Exception:
        log.exception("Fatal PermBot startup/runtime error")
        raise
