"""Per-guild music state and interactive player dashboard controls."""

import asyncio
import random
import time
from typing import Any

import discord
from discord.ext import commands

MAX_QUEUE_SIZE = 2_000


def _bounded_string(value: Any, default: str, limit: int) -> str:
    text = str(value).strip() if value is not None else ""
    text = " ".join(text.splitlines())
    return (text or default)[:limit]


class Song:
    def __init__(self, data: dict[str, Any], requester: discord.Member):
        self.title = _bounded_string(data.get("title"), "Unknown Title", 200)
        self.url = _bounded_string(data.get("url"), "", 2000)
        self.webpage_url = _bounded_string(data.get("webpage_url", self.url), "", 1000)
        try:
            self.duration = max(0, int(float(data.get("duration", 0) or 0)))
        except (TypeError, ValueError, OverflowError):
            self.duration = 0
        thumbnail = data.get("thumbnail")
        self.thumbnail = str(thumbnail)[:1000] if thumbnail else None
        self.artist = _bounded_string(data.get("artist", data.get("uploader")), "Unknown Artist", 200)
        self.is_local = data.get("is_local") is True
        try:
            self.resolved_at = float(data.get("resolved_at", time.monotonic() if not self.is_local else 0.0))
        except (TypeError, ValueError):
            self.resolved_at = 0.0
        local_path = data.get("local_path")
        self.local_path = str(local_path) if local_path else None
        self.requester = requester


class GuildPlayer:
    def __init__(self, bot: commands.Bot, guild_id: int):
        self.bot = bot
        self.guild_id = guild_id
        self.queue: list[Song] = []
        self.current: Song | None = None
        self.loop_mode = "off"
        self.volume = 1.0
        self.eq_preset = "studio"
        self.paused = False
        self.skip_requested = False
        self.is_reloading = False
        self.reload_pending = False
        # play_id of a track that play_next popped but has not handed to the voice client yet (it may be
        # re-resolving an expired stream URL). While set, nothing else may start playback.
        self.starting_id: int | None = None
        self.play_id = 0
        self.start_timestamp = 0.0
        self.pause_timestamp = 0.0
        self.total_paused_duration = 0.0
        self.text_channel: discord.TextChannel | None = None
        self.dashboard_message: discord.Message | None = None
        self.dashboard_view: discord.ui.View | None = None
        self._lock = asyncio.Lock()
        self._sticky_lock = asyncio.Lock()
        self._sticky_task: asyncio.Task | None = None

    def get_position(self) -> float:
        if not self.current or self.start_timestamp == 0.0:
            return 0.0
        now = self.pause_timestamp if self.paused else time.monotonic()
        position = now - self.start_timestamp - self.total_paused_duration
        if self.current.duration > 0:
            return min(float(self.current.duration), max(0.0, position))
        return max(0.0, position)

    def reset_track_timing(self, offset: float = 0.0) -> None:
        self.start_timestamp = time.monotonic() - max(0.0, offset)
        self.pause_timestamp = 0.0
        self.total_paused_duration = 0.0
        self.paused = False

    def mark_paused(self) -> None:
        if not self.paused:
            self.pause_timestamp = time.monotonic()
            self.paused = True

    def mark_resumed(self) -> None:
        if self.paused:
            if self.pause_timestamp > 0:
                self.total_paused_duration += max(0.0, time.monotonic() - self.pause_timestamp)
            self.pause_timestamp = 0.0
            self.paused = False


# Keep active state when this support extension is reloaded.
if "guild_players" not in globals():
    guild_players: dict[int, GuildPlayer] = {}


def get_guild_player(bot: commands.Bot, guild_id: int) -> GuildPlayer:
    if guild_id not in guild_players:
        guild_players[guild_id] = GuildPlayer(bot, guild_id)
    player = guild_players[guild_id]
    migrations = {
        "play_id": 0,
        "is_reloading": False,
        "reload_pending": False,
        "starting_id": None,
        "eq_preset": "studio",
        "volume": 1.0,
        "loop_mode": "off",
        "skip_requested": False,
        "dashboard_view": None,
        "_sticky_task": None,
    }
    for name, default in migrations.items():
        if not hasattr(player, name):
            setattr(player, name, default)
    if not hasattr(player, "_lock"):
        player._lock = asyncio.Lock()
    if not hasattr(player, "_sticky_lock"):
        player._sticky_lock = asyncio.Lock()
    return player


def player_can_start(player: GuildPlayer, voice: Any) -> bool:
    """True when adding to the queue should kick off playback (call while holding player._lock).

    player.current alone is not trusted: after an external disconnect it can be stale while nothing plays.
    A module function rather than a method so players created before a hot reload keep working.
    """
    return (
        not getattr(player, "is_reloading", False)
        and getattr(player, "starting_id", None) is None
        and not voice.is_playing()
        and not voice.is_paused()
    )


def member_shares_bot_voice(member: discord.Member, voice_client: discord.VoiceClient | None) -> bool:
    member_channel = getattr(getattr(member, "voice", None), "channel", None)
    bot_channel = getattr(voice_client, "channel", None)
    return bool(member_channel and bot_channel and member_channel.id == bot_channel.id)


class EQDropdown(discord.ui.Select):
    def __init__(self, current_eq: str = "studio"):
        options = [
            discord.SelectOption(label="Studio Master (Hi-Fi)", value="studio", description="Balanced spectrum and clarity.", emoji="🎧", default=current_eq == "studio"),
            discord.SelectOption(label="Punchy Bass Boost", value="bass", description="Clean low-end with limiting.", emoji="🔊", default=current_eq == "bass"),
            discord.SelectOption(label="Sub-Bass Drive", value="heavybass", description="Subwoofer power without clipping.", emoji="💣", default=current_eq == "heavybass"),
            discord.SelectOption(label="Vocal & Acoustic", value="vocal", description="Speech and acoustic clarity.", emoji="🎙️", default=current_eq == "vocal"),
            discord.SelectOption(label="Electronic / EDM", value="electronic", description="Punchy transients and synth clarity.", emoji="⚡", default=current_eq == "electronic"),
            discord.SelectOption(label="Rock / Metal", value="rock", description="Warm rhythm and driving guitars.", emoji="🎸", default=current_eq == "rock"),
            discord.SelectOption(label="Airy Treble", value="treble", description="Open high-frequency profile.", emoji="✨", default=current_eq == "treble"),
            discord.SelectOption(label="8D Surround", value="8d", description="Rotating binaural profile.", emoji="🌀", default=current_eq == "8d"),
            discord.SelectOption(label="Nightcore", value="nightcore", description="Faster pitch and tempo.", emoji="🌙", default=current_eq == "nightcore"),
            discord.SelectOption(label="Vaporwave", value="vaporwave", description="Slowed reverberant profile.", emoji="📼", default=current_eq == "vaporwave"),
            discord.SelectOption(label="Auto-Leveler", value="normalized", description="Dynamic volume balancing.", emoji="📊", default=current_eq == "normalized"),
            discord.SelectOption(label="Flat / Off", value="off", description="Flat response with final limiter.", emoji="❌", default=current_eq in ("off", "flat")),
        ]
        super().__init__(placeholder="🎚️ Select Audio Profile / EQ...", options=options, row=2, custom_id="player_eq")

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        player = get_guild_player(interaction.client, interaction.guild_id)
        async with player._lock:
            player.eq_preset = self.values[0]
        music = interaction.client.get_cog("Music")
        if music:
            await music.reload_current_stream(interaction.guild)


class SeekDropdown(discord.ui.Select):
    def __init__(self, duration: int):
        if duration <= 0:
            options = [discord.SelectOption(label="Live Stream (Restart)", value="0", emoji="🔴")]
        else:
            options = []
            for percentage in (0.10, 0.25, 0.50, 0.75, 0.90):
                seconds = int(duration * percentage)
                minutes, seconds_part = divmod(seconds, 60)
                hours, minutes = divmod(minutes, 60)
                time_value = f"{hours}:{minutes:02d}:{seconds_part:02d}" if hours else f"{minutes:02d}:{seconds_part:02d}"
                options.append(discord.SelectOption(label=f"Jump to {int(percentage * 100)}% ({time_value})", value=str(seconds), emoji="⏩"))
        super().__init__(placeholder="⏩ Seek Timeline...", options=options, row=3, custom_id="player_seek")

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        music = interaction.client.get_cog("Music")
        if music:
            await music.reload_current_stream(interaction.guild, seek_seconds=float(self.values[0]))


class PlayerView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild_id: int | None = None):
        """guild_id=None builds the persistent copy registered at startup; it serves dashboards in every guild."""
        super().__init__(timeout=None)
        self.bot = bot
        self.guild_id = guild_id
        if guild_id is None:
            self.add_item(EQDropdown("off"))
            self.add_item(SeekDropdown(0))
            return
        player = get_guild_player(bot, guild_id)
        self.add_item(EQDropdown(player.eq_preset))
        self.add_item(SeekDropdown(player.current.duration if player.current else 0))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.guild or (self.guild_id is not None and interaction.guild_id != self.guild_id):
            await interaction.response.send_message("❌ This player belongs to another server.", ephemeral=True)
            return False
        if not member_shares_bot_voice(interaction.user, interaction.guild.voice_client):
            await interaction.response.send_message("❌ Join the bot's voice channel before using player controls.", ephemeral=True)
            return False
        return True

    async def _refresh(self, interaction: discord.Interaction) -> None:
        music = self.bot.get_cog("Music")
        if music:
            await music.update_dashboard(interaction.guild)

    @discord.ui.button(emoji="⏮️", style=discord.ButtonStyle.secondary, row=0, custom_id="player_prev")
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        music = self.bot.get_cog("Music")
        if music:
            await music.reload_current_stream(interaction.guild, seek_seconds=0.0)

    @discord.ui.button(emoji="⏯️", style=discord.ButtonStyle.primary, row=0, custom_id="player_playpause")
    async def playpause_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        player = get_guild_player(self.bot, interaction.guild_id)
        voice = interaction.guild.voice_client
        async with player._lock:
            if voice and voice.is_playing():
                voice.pause()
                player.mark_paused()
            elif voice and voice.is_paused():
                voice.resume()
                player.mark_resumed()
        await self._refresh(interaction)

    @discord.ui.button(emoji="⏭️", style=discord.ButtonStyle.secondary, row=0, custom_id="player_skip")
    async def skip_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        player = get_guild_player(self.bot, interaction.guild_id)
        voice = interaction.guild.voice_client
        if voice and (voice.is_playing() or voice.is_paused()):
            async with player._lock:
                player.skip_requested = True
            voice.stop()

    @discord.ui.button(emoji="⏹️", style=discord.ButtonStyle.danger, row=0, custom_id="player_stop")
    async def stop_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        music = self.bot.get_cog("Music")
        if music:
            await music.stop_guild_player(interaction.guild)
            await music.update_dashboard(interaction.guild)
            await music.update_presence(None)
        else:
            player = get_guild_player(self.bot, interaction.guild_id)
            async with player._lock:
                player.queue.clear()
                player.current = None
                player.play_id += 1

    @discord.ui.button(emoji="🔁", style=discord.ButtonStyle.secondary, row=1, custom_id="player_loop")
    async def loop_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        player = get_guild_player(self.bot, interaction.guild_id)
        modes = ["off", "song", "queue"]
        async with player._lock:
            player.loop_mode = modes[(modes.index(player.loop_mode) + 1) % len(modes)]
        await self._refresh(interaction)

    @discord.ui.button(emoji="🔀", style=discord.ButtonStyle.secondary, row=1, custom_id="player_shuffle")
    async def shuffle_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        player = get_guild_player(self.bot, interaction.guild_id)
        async with player._lock:
            random.shuffle(player.queue)
        await self._refresh(interaction)

    @discord.ui.button(emoji="🔉", style=discord.ButtonStyle.secondary, row=1, custom_id="player_voldown")
    async def voldown_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        player = get_guild_player(self.bot, interaction.guild_id)
        async with player._lock:
            player.volume = max(0.1, round(player.volume - 0.1, 2))
        music = self.bot.get_cog("Music")
        if music:
            await music.reload_current_stream(interaction.guild)

    @discord.ui.button(emoji="🔊", style=discord.ButtonStyle.secondary, row=1, custom_id="player_volup")
    async def volup_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        player = get_guild_player(self.bot, interaction.guild_id)
        async with player._lock:
            player.volume = min(2.0, round(player.volume + 0.1, 2))
        music = self.bot.get_cog("Music")
        if music:
            await music.reload_current_stream(interaction.guild)


async def setup(bot: commands.Bot) -> None:
    pass
