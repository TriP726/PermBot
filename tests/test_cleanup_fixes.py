"""Regression tests for the remaining bug-report items."""

from __future__ import annotations

import asyncio
import gc
import sys
import weakref
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from cogs.automod import Automod
from utils.helpers import weak_lock


def test_clean_music_accepts_all_player_formats() -> None:
    from tools.clean_music import VALID_EXTENSIONS

    assert {".wma", ".alac", ".aiff"} <= VALID_EXTENSIONS


def test_weak_lock_entries_disappear_after_use() -> None:
    registry: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
    lock = weak_lock(registry, "key")
    assert weak_lock(registry, "key") is lock
    del lock
    gc.collect()
    assert "key" not in registry


def test_automod_flood_notice_does_not_claim_timeout_when_it_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check() -> None:
        cog = Automod(SimpleNamespace(get_cog=lambda _name: None))
        author = Mock(spec=discord.Member)
        author.id = 5
        author.bot = False
        author.display_name = "Spammer"
        author.mention = "<@5>"
        author.timeout = AsyncMock(side_effect=discord.Forbidden(Mock(status=403), "missing permission"))
        channel = SimpleNamespace(mention="#general", send=AsyncMock())
        guild = SimpleNamespace(id=10, owner_id=999)
        message = Mock(spec=discord.Message)
        message.guild = guild
        message.author = author
        message.channel = channel

        assert await cog._timeout(message) is False
        await cog._notice(message, "flood", timed_out=False)
        notice = channel.send.await_args.args[0]
        assert "timed out" not in notice
        assert "slow down" in notice

        moderation = SimpleNamespace(log_action=AsyncMock())
        cog.bot.get_cog = lambda name: moderation if name == "Moderation" else None
        await cog._log_action(message, "flood", timed_out=False)
        embed = moderation.log_action.await_args.args[1]
        action_field = next(field for field in embed.fields if field.name == "Action")
        assert "timeout failed" in action_field.value
        assert "60-second timeout" not in action_field.value

    asyncio.run(check())


def test_help_menu_matches_live_commands(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cogs.general import build_help_categories, command_syntax
    from main import create_bot

    async def check() -> None:
        monkeypatch.chdir(tmp_path)
        # discord.py load_extension() replaces modules in sys.modules; snapshot them so later tests
        # keep referencing the already-imported module objects.
        saved_modules = {
            name: module
            for name, module in sys.modules.items()
            if name == "cogs" or name.startswith("cogs.")
        }
        try:
            bot = create_bot()
            async with bot:
                await bot.setup_hook()
                categories = build_help_categories(bot)
                listed = [entry["name"] for category in categories.values() for entry in category["commands"]]
                assert sorted(listed) == sorted({command.qualified_name for command in bot.walk_commands()})
                for dead in ("folders", "search", "library", "ticketclose", "tempvoicesetup", "qrcode", "247"):
                    assert dead not in listed
                play = next(
                    entry
                    for category in categories.values()
                    for entry in category["commands"]
                    if entry["name"] == "play"
                )
                syntax = command_syntax(play)
                assert "!play" in syntax and "/play" in syntax
                admin_entries = [entry["name"] for entry in categories["admin"]["commands"]]
                assert "rcesetup" in admin_entries
        finally:
            for name in [name for name in sys.modules if name == "cogs" or name.startswith("cogs.")]:
                if name not in saved_modules:
                    del sys.modules[name]
            for name, module in saved_modules.items():
                sys.modules[name] = module

    asyncio.run(check())
