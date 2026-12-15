"""Pure-helper and listener tests for automatic message filters."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from cogs.automod import Automod, FloodTracker, contains_invite, mention_count
from utils import helpers


@pytest.mark.parametrize(
    "text",
    [
        "discord.gg/abc123",
        "https://discord.com/invite/abc",
        "DISCORDAPP.COM/invite/x1",
        "come join us at discord.gg/xyz-9 thanks",
    ],
)
def test_contains_invite_matches_links(text: str) -> None:
    assert contains_invite(text)


@pytest.mark.parametrize(
    "text",
    [
        "ordinary text with no link",
        "https://discord.com/channels/1/2/3",
        "discord.gg",
    ],
)
def test_contains_invite_ignores_non_invites(text: str) -> None:
    assert not contains_invite(text)


def test_mention_count_counts_distinct_ids() -> None:
    assert mention_count([1, 1, 1, 1, 1], []) == 1
    assert mention_count([1, 2, 2], [3, 3]) == 3
    assert mention_count([], []) == 0


def test_flood_tracker_triggers_at_threshold_and_clears_the_key() -> None:
    tracker = FloodTracker()
    assert not tracker.hit((1, 2), now=0.0, threshold=3, window=10.0)
    assert not tracker.hit((1, 2), now=1.0, threshold=3, window=10.0)
    assert tracker.hit((1, 2), now=2.0, threshold=3, window=10.0)
    assert not tracker.hit((1, 2), now=2.5, threshold=3, window=10.0)


def test_flood_tracker_ignores_messages_spread_beyond_the_window() -> None:
    tracker = FloodTracker()
    assert not tracker.hit((1, 2), now=0.0, threshold=3, window=10.0)
    assert not tracker.hit((1, 2), now=11.0, threshold=3, window=10.0)
    assert not tracker.hit((1, 2), now=22.0, threshold=3, window=10.0)


def test_flood_tracker_keys_are_independent() -> None:
    tracker = FloodTracker()
    tracker.hit((1, 2), now=0.0, threshold=3, window=10.0)
    tracker.hit((1, 2), now=1.0, threshold=3, window=10.0)
    assert not tracker.hit((1, 3), now=2.0, threshold=3, window=10.0)
    assert tracker.hit((1, 2), now=3.0, threshold=3, window=10.0)


def test_flood_tracker_prune_removes_stale_keys() -> None:
    tracker = FloodTracker()
    tracker.hit((1, 2), now=0.0, threshold=3, window=10.0)
    tracker.hit((1, 3), now=500.0, threshold=3, window=10.0)
    tracker.prune(now=600.0, max_age=120.0)
    assert set(tracker._hits) == {(1, 3)}


def make_message(content: str, *, bot: bool = False, manage_messages: bool = False) -> SimpleNamespace:
    author = Mock(spec=discord.Member)
    author.id = 5
    author.bot = bot
    author.display_name = "Spammer"
    author.mention = "<@5>"
    author.guild_permissions = SimpleNamespace(administrator=False, manage_messages=manage_messages)
    author.timeout = AsyncMock()

    channel = SimpleNamespace(mention="#general", send=AsyncMock())
    guild = SimpleNamespace(
        id=10,
        owner_id=999,
        get_channel=lambda _channel_id: None,
        me=SimpleNamespace(guild_permissions=SimpleNamespace(manage_messages=True, moderate_members=True)),
    )
    message = Mock(spec=discord.Message)
    message.guild = guild
    message.author = author
    message.webhook_id = None
    message.content = content
    message.raw_mentions = []
    message.raw_role_mentions = []
    message.channel = channel
    message.delete = AsyncMock()
    return message


def write_config(tmp_path, guild_id: int = 10, **overrides) -> None:
    config = {"anti_invite": True, "anti_mention": True, "anti_spam": True}
    config.update(overrides)
    helpers.save_json(tmp_path / "data" / "modconfig.json", {str(guild_id): config})


def run_listener(message: SimpleNamespace) -> None:
    bot = SimpleNamespace(get_cog=lambda _name: None)
    asyncio.run(Automod(bot).on_message(message))


def test_disabled_filtering_never_deletes(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    write_config(tmp_path, automod_enabled=False)
    message = make_message("join discord.gg/abc123")

    run_listener(message)

    message.delete.assert_not_awaited()
    message.author.timeout.assert_not_awaited()


def test_enabled_filter_deletes_invite_message(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    write_config(tmp_path, automod_enabled=True)
    message = make_message("join discord.gg/abc123")

    run_listener(message)

    message.delete.assert_awaited_once()
    message.channel.send.assert_awaited()


def test_manage_messages_author_is_exempt(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    write_config(tmp_path, automod_enabled=True)
    message = make_message("join discord.gg/abc123", manage_messages=True)

    run_listener(message)

    message.delete.assert_not_awaited()


def test_bot_authors_are_exempt(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    write_config(tmp_path, automod_enabled=True)
    message = make_message("join discord.gg/abc123", bot=True)

    run_listener(message)

    message.delete.assert_not_awaited()
