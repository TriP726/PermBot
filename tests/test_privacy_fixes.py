"""Regression tests for the warning-count privacy fix and traceback path scrubbing."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from cogs.info import Info
from cogs.status_manager import PROJECT_ROOT, scrub_paths


def make_role(name: str) -> SimpleNamespace:
    return SimpleNamespace(name=name, mention=f"@{name}")


def make_member(member_id: int = 7) -> SimpleNamespace:
    return SimpleNamespace(
        roles=[make_role("@everyone"), make_role("Member")],
        guild_permissions=SimpleNamespace(
            administrator=False,
            manage_guild=False,
            manage_channels=False,
            ban_members=False,
            kick_members=False,
            mention_everyone=False,
            manage_messages=False,
        ),
        color=discord.Color.default(),
        display_avatar=SimpleNamespace(url="https://cdn.example/avatar.png"),
        display_name="Target",
        name="target",
        id=member_id,
        bot=False,
        created_at=discord.utils.utcnow(),
        joined_at=discord.utils.utcnow(),
        top_role=make_role("Member"),
        premium_since=None,
    )


def make_ctx(is_admin: bool, guild_id: int = 10) -> SimpleNamespace:
    # member=None makes the command describe ctx.author, so the author is the full target object.
    author = make_member()
    author.guild_permissions.administrator = is_admin
    author.display_name = "Requester"
    return SimpleNamespace(
        author=author,
        guild=SimpleNamespace(id=guild_id),
        send=AsyncMock(),
    )


def sent_embed(ctx: SimpleNamespace) -> discord.Embed:
    assert ctx.send.await_args is not None
    return ctx.send.await_args.kwargs["embed"]


@pytest.mark.parametrize("is_admin", [True, False])
def test_userinfo_warnings_field_is_admin_only(
    is_admin: bool, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    ctx = make_ctx(is_admin)
    cog = Info(None)

    asyncio.run(Info.userinfo.callback(cog, ctx, member=None))

    names = [field.name for field in sent_embed(ctx).fields]
    assert ("⚠️ Warnings on File" in names) is is_admin


def test_scrub_paths_removes_both_separator_styles_and_letter_case() -> None:
    backslash_root = str(PROJECT_ROOT)
    forward_root = backslash_root.replace("\\", "/")
    raw = (
        f'File "{backslash_root}\\cogs\\x.py", line 1\n'
        f'File "{forward_root}/cogs/x.py", line 2\n'
        f'File "{backslash_root.upper()}\\cogs\\x.py", line 3\n'
        f'File "{Path.home()}\\Documents\\secret.txt", line 4'
    )

    scrubbed = scrub_paths(raw)

    assert str(PROJECT_ROOT).casefold() not in scrubbed.casefold()
    assert str(PROJECT_ROOT).replace("\\", "/").casefold() not in scrubbed.casefold()
    assert str(Path.home()).casefold() not in scrubbed.casefold()
    assert "<bot>" in scrubbed
    assert "~" in scrubbed
