from __future__ import annotations

import asyncio
import threading
from datetime import timedelta
from pathlib import Path

import discord
import pytest
from discord import app_commands
from discord.ext import commands

import apply_patch
from cogs.applications import RustApplicationModal
from cogs.general import HELP_CATEGORIES
from cogs.library import get_local_music_files
from cogs.music import resolve_media_query, url_has_allowed_domain
from cogs.player_state import MAX_QUEUE_SIZE
from cogs.polls import Polls
from cogs.roles import PersistentRoleView
from main import create_bot, extension_names
from tools.clean_music import clean_song_name
from utils import audio, helpers


def command_is_admin(command: commands.Command) -> bool:
    """True if any check on the command (or its parents) requires Administrator or bot ownership.

    discord.py's has_permissions()/is_owner() checks are closures; read the required perms out of them.
    """
    current = command
    while current is not None:
        for check in current.checks:
            if "is_owner" in getattr(check, "__qualname__", ""):
                return True
            for cell in getattr(check, "__closure__", None) or ():
                try:
                    value = cell.cell_contents
                except ValueError:
                    continue
                if isinstance(value, dict) and value.get("administrator"):
                    return True
        current = current.parent
    return False


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("10m", 600),
        ("1h 30m", 5400),
        ("2 days and 3 hours", 183600),
        ("1.5h", 5400),
        ("45", 162000),
    ],
)
def test_parse_duration_accepts_complete_values(value: str, seconds: int) -> None:
    parsed = helpers.parse_duration(value)
    assert parsed is not None
    assert int(parsed.total_seconds()) == seconds


@pytest.mark.parametrize("value", ["", "ten minutes", "5m garbage", "-1h", "1h;rm", "999999999999h"])
def test_parse_duration_rejects_malformed_values(value: str) -> None:
    assert helpers.parse_duration(value) is None


def test_eastern_datetime_rejects_dst_gap() -> None:
    with pytest.raises(ValueError, match="does not exist"):
        helpers.parse_eastern_datetime("03/08/2026", "2:30 AM")


def test_eastern_datetime_and_calendar_link() -> None:
    start = helpers.parse_eastern_datetime("10/25/2026", "8:00 PM")
    assert start.tzinfo is not None
    link = helpers.generate_gcal_link("Clan raid", "Bring kits", start, start + timedelta(hours=2))
    assert link.startswith("https://calendar.google.com/calendar/render?")
    assert "Clan+raid" in link


def test_safe_int_never_raises() -> None:
    assert helpers.safe_int("42") == 42
    assert helpers.safe_int("not-an-id", 7) == 7
    assert helpers.safe_int(None) == 0


def test_atomic_json_round_trip_and_transaction(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "state.json"
    helpers.save_json(path, {"count": 1})
    result = helpers.update_json(path, lambda data: data.__setitem__("count", data["count"] + 1) or data["count"], {})
    assert result == 2
    assert helpers.load_json(path) == {"count": 2}
    assert not list(path.parent.glob("*.tmp"))


def test_corrupt_json_is_preserved(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{ definitely broken", encoding="utf-8")
    assert helpers.load_json(path, {"safe": True}) == {"safe": True}
    preserved = list(tmp_path.glob("state.json.corrupt-*"))
    assert len(preserved) == 1
    assert preserved[0].read_text(encoding="utf-8") == "{ definitely broken"


def test_schema_mismatch_is_preserved_before_update(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")
    helpers.update_json(path, lambda data: data.update(ok=True), {})
    assert helpers.load_json(path) == {"ok": True}
    assert len(list(tmp_path.glob("state.json.corrupt-*"))) == 1


def test_concurrent_json_transactions_do_not_lose_updates(tmp_path: Path) -> None:
    path = tmp_path / "counter.json"
    helpers.save_json(path, {"value": 0})

    def increment() -> None:
        for _ in range(50):
            helpers.update_json(path, lambda data: data.__setitem__("value", data["value"] + 1), {})

    threads = [threading.Thread(target=increment) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert helpers.load_json(path)["value"] == 200


def test_media_input_restricts_direct_urls() -> None:
    assert resolve_media_query("https://youtu.be/abc") == "https://youtu.be/abc"
    assert resolve_media_query("Juice WRLD lucid dreams") == "ytsearch1:Juice WRLD lucid dreams"
    with pytest.raises(commands.BadArgument):
        resolve_media_query("http://127.0.0.1/private")
    with pytest.raises(commands.BadArgument):
        resolve_media_query("https://youtube.com.evil.example/watch?v=x")


def test_domain_matching_uses_hostname_boundaries() -> None:
    assert url_has_allowed_domain("https://i.ytimg.com/vi/x/hq.jpg", ("ytimg.com",))
    assert not url_has_allowed_domain("https://ytimg.com.evil.example/x", ("ytimg.com",))
    assert not url_has_allowed_domain("https://user:pass@ytimg.com/x", ("ytimg.com",))


def test_audio_source_is_48khz_limited_and_remote_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class FakeSource:
        def __init__(self, source: str, **kwargs: object) -> None:
            captured.update(source=source, **kwargs)

    monkeypatch.setattr(discord, "FFmpegPCMAudio", FakeSource)
    source = audio.create_audio_source("https://cdn.example/audio", False, "heavybass", 99, 12.5)
    assert isinstance(source, FakeSource)
    assert "-reconnect 1" in str(captured["before_options"])
    assert "-ss 12.50" in str(captured["before_options"])
    options = str(captured["options"])
    assert "-ar 48000 -ac 2" in options
    assert "volume=2.00" in options
    assert "alimiter=limit=0.98" in options
    assert "level=0" in options
    assert "dither_method=triangular" in options


def test_every_eq_preset_uses_quality_resampling_and_limiting() -> None:
    assert audio.EQ_PRESETS
    for chain in audio.EQ_PRESETS.values():
        assert "aresample=48000" in chain
        assert "alimiter=limit=0.98" in chain
        assert "level=0" in chain
    assert audio.EQ_PRESETS["nightcore"].startswith(audio.HQ_RESAMPLE)
    assert audio.EQ_PRESETS["vaporwave"].startswith(audio.HQ_RESAMPLE)


def test_application_modal_has_exact_five_combined_fields() -> None:
    modal = RustApplicationModal(object())
    assert [child.label for child in modal.children] == [
        "Age & Timezone",
        "Console & Hours",
        "Role(s)",
        "Activity Level & Wipe Availability",
        "Rust Experience & Clan Background",
    ]


def test_malformed_role_configuration_creates_no_empty_registered_controls() -> None:
    view = PersistentRoleView([{"role_id": "bad"}, "not-a-record", {}])
    assert view.children == []


def test_poll_embed_ignores_malformed_votes() -> None:
    cog = Polls(object())
    embed = cog.build_poll_embed(
        {"question": "Pick one", "options": ["A", "B"], "votes": {"1": 0, "2": 999, "3": "bad"}}
    )
    assert "1 votes" in (embed.description or "")
    assert embed.footer.text and "Total Votes: 1" in embed.footer.text


def test_music_filename_cleaner_removes_watermarks_codes_and_small_caps() -> None:
    assert clean_song_name("[RIPPER] ᴀrtist - Song (320kbps) [NM 123]") == "Artist - Song"
    assert clean_song_name("Juice WRLD - Test (ft. Future) [320kbps]") == "Juice WRLD - Test (feat. Future)"


def test_library_filter_requires_every_word(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import cogs.library as library

    music = tmp_path / "music"
    music.mkdir()
    (music / "Artist - Alpha Beta.mp3").write_bytes(b"")
    (music / "Artist - Alpha Gamma.mp3").write_bytes(b"")
    monkeypatch.setattr(library, "ROOT", tmp_path)
    found = get_local_music_files("alpha beta")
    assert [track["title"] for track in found] == ["Artist - Alpha Beta"]


def _walk_app_commands(items: list[app_commands.Command | app_commands.Group]):
    for item in items:
        if isinstance(item, app_commands.ContextMenu):
            continue  # right-click menus have no prefix twin
        if isinstance(item, app_commands.Group):
            yield from _walk_app_commands(item.commands)
        else:
            yield item


def test_all_extensions_load_and_command_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def check() -> None:
        monkeypatch.chdir(tmp_path)
        bot = create_bot()
        async with bot:
            await bot.setup_hook()
            assert len(bot.extensions) == len(extension_names())
            assert len(bot.cogs) == len(extension_names())
            prefix_commands = list(bot.walk_commands())
            slash_commands = list(_walk_app_commands(bot.tree.get_commands()))
            assert len(prefix_commands) == len(slash_commands)
            fallback = {
                "automod": "automod status",
                "backup": "backup create",
                "event": "event help",
                "playlist": "playlist help",
                "raidshield": "raidshield status",
            }
            prefix_names = {fallback.get(command.qualified_name, command.qualified_name) for command in prefix_commands}
            assert prefix_names == {command.qualified_name for command in slash_commands}
            assert bot.get_command("pn") is bot.get_command("playnext")
            assert MAX_QUEUE_SIZE == 2_000

    asyncio.run(check())


def test_admin_commands_are_hidden_and_slash_permissioned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def check() -> None:
        monkeypatch.chdir(tmp_path)
        bot = create_bot()
        async with bot:
            await bot.setup_hook()
            # The help menu is a static table: no admin-only command may be listed in a public category.
            leaked = []
            for category in HELP_CATEGORIES.values():
                if category["admin_only"]:
                    continue
                for syntax, _ in category["commands"]:
                    name = syntax.split()[0].lstrip("!/")
                    prefix_command = bot.get_command(name)
                    if prefix_command and command_is_admin(prefix_command):
                        leaked.append(name)
            assert not leaked, f"admin commands listed in public help: {leaked}"
            assert any(command_is_admin(command) for command in bot.walk_commands())
            for command in _walk_app_commands(bot.tree.get_commands()):
                prefix_command = bot.get_command(command.qualified_name)
                if prefix_command and command_is_admin(prefix_command):
                    assert command.default_permissions is not None
                    assert command.default_permissions.administrator

    asyncio.run(check())


def test_global_mentions_and_prefix_are_safe() -> None:
    bot = create_bot()
    assert bot.command_prefix == "!"
    assert bot.allowed_mentions is not None
    assert bot.allowed_mentions.everyone is False
    assert bot.allowed_mentions.roles is False
    assert bot.allowed_mentions.users is False
    asyncio.run(bot.close())


def test_user_trigger_deletion_is_absent() -> None:
    root = Path(__file__).resolve().parents[1]
    combined = "\n".join(path.read_text(encoding="utf-8") for path in (root / "cogs").glob("*.py"))
    assert "ctx.message.delete(" not in combined


def test_raid_alert_validates_before_claiming_cooldown() -> None:
    source = (Path(__file__).resolve().parents[1] / "cogs" / "rust.py").read_text(encoding="utf-8")
    submit = source[source.index("class RaidAlertModal") : source.index("class AddTargetModal")]
    assert submit.index("re.fullmatch") < submit.index("claim_raid_alert")


def test_patch_runner_rejects_traversal_and_protected_paths() -> None:
    with pytest.raises(ValueError):
        apply_patch._target_path("../outside.py")
    with pytest.raises(ValueError):
        apply_patch._target_path(".git/config")
    with pytest.raises(ValueError):
        apply_patch._target_path("patch.json")


def test_requirements_are_auditable_and_voice_pin_is_fixed() -> None:
    requirements = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text(encoding="utf-8")
    assert "discord.py[voice]" not in requirements
    assert "PyNaCl>=1.6.2" in requirements
    assert "qrcode" in requirements
    assert "tzdata" in requirements
