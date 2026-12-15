"""Self-service data export and deletion commands."""

import asyncio
import io
import json
import os
from typing import Any

import discord
from discord.ext import commands

from utils.helpers import load_json, safe_int, update_json

# Each file is owned by the cog named in the comment; see that cog for the file's structure.
PLAYLISTS_FILE = os.path.join("data", "playlists.json")      # cogs/playlists.py
AFK_FILE = os.path.join("data", "afk.json")                  # cogs/afk.py
WARNINGS_FILE = os.path.join("data", "warnings.json")        # cogs/moderation.py
EVENTS_FILE = os.path.join("data", "events.json")            # cogs/events.py
POLLS_FILE = os.path.join("data", "polls.json")              # cogs/polls.py
TICKETS_FILE = os.path.join("data", "tickets.json")          # cogs/tickets.py
APPLICATIONS_FILE = os.path.join("data", "applications.json")  # cogs/applications.py
TEMPVOICE_FILE = os.path.join("data", "tempvoice.json")      # cogs/tempvoice.py

RSVP_STATUSES = ("going", "maybe", "declined")

CATEGORY_LABELS = {
    "playlists": "Playlists",
    "favorites": "Favorite tracks",
    "afk": "AFK entries",
    "warnings": "Warnings",
    "event_rsvps": "Event RSVPs",
    "events_created": "Events you created",
    "poll_votes": "Poll votes",
    "polls_created": "Polls you created",
    "open_tickets": "Open tickets",
    "open_applications": "Open applications",
    "temp_voice_rooms": "Temporary voice rooms",
}

DELETABLE_LABELS = {
    "playlists": "Playlists",
    "favorites": "Favorite tracks",
    "afk": "AFK entries",
    "poll_votes": "Poll votes",
    "event_rsvps": "Event RSVPs",
}

NOT_DELETED_TEXT = (
    "• **Warnings** — moderation records; ask your server's administrators to clear them with `!clearwarns`.\n"
    "• **Open tickets and applications** — removed when the ticket or application closes.\n"
    "• **Temporary voice rooms you own** — removed when the room is.\n"
    "• **Events and polls you created** — removed when you delete the event or end the poll.\n"
    "• **Older backups** — daily copies rotate out after about 30 days."
)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def collect_user_data(user_id: int) -> dict[str, Any]:
    """Everything stored under this user ID, grouped by feature. Reads only."""
    uid = str(user_id)
    result: dict[str, Any] = {}

    playlists_data = _as_dict(load_json(PLAYLISTS_FILE, {}))
    mine = _as_dict(playlists_data.get("users")).get(uid)
    if isinstance(mine, dict) and mine:
        result["playlists"] = {str(name): list(tracks) if isinstance(tracks, list) else [] for name, tracks in mine.items()}
    favorites = _as_dict(playlists_data.get("favorites")).get(uid)
    if isinstance(favorites, list) and favorites:
        result["favorites"] = favorites

    afk_entries: dict[str, Any] = {}
    for guild_id, guild in _as_dict(load_json(AFK_FILE, {})).items():
        entry = _as_dict(guild).get(uid)
        if isinstance(entry, dict):
            afk_entries[str(guild_id)] = entry
    if afk_entries:
        result["afk"] = afk_entries

    warnings: dict[str, list[dict[str, str]]] = {}
    for guild_id, guild in _as_dict(load_json(WARNINGS_FILE, {})).items():
        cleaned = []
        for warning in _as_list(_as_dict(guild).get(uid)):
            if isinstance(warning, dict):
                # A member is entitled to their own record, not to the identity of the staff member.
                cleaned.append({"reason": str(warning.get("reason", "")), "timestamp": str(warning.get("timestamp", ""))})
        if cleaned:
            warnings[str(guild_id)] = cleaned
    if warnings:
        result["warnings"] = warnings

    events = _as_dict(_as_dict(load_json(EVENTS_FILE, {})).get("events"))
    rsvps: list[dict[str, Any]] = []
    events_created: list[dict[str, Any]] = []
    for event_id, event in events.items():
        if not isinstance(event, dict):
            continue
        for status in RSVP_STATUSES:
            if any(safe_int(value) == user_id for value in _as_list(event.get(status))):
                rsvps.append({
                    "event_id": str(event.get("id", event_id)),
                    "title": str(event.get("title", "")),
                    "guild_id": event.get("guild_id"),
                    "answer": status,
                })
                break
        if safe_int(event.get("creator_id")) == user_id:
            events_created.append({
                "event_id": str(event.get("id", event_id)),
                "title": str(event.get("title", "")),
                "guild_id": event.get("guild_id"),
                "start_iso": str(event.get("start_iso", "")),
            })
    if rsvps:
        result["event_rsvps"] = rsvps
    if events_created:
        result["events_created"] = events_created

    poll_votes: list[dict[str, Any]] = []
    polls_created: list[dict[str, Any]] = []
    for message_id, poll in _as_dict(load_json(POLLS_FILE, {})).items():
        if not isinstance(poll, dict):
            continue
        votes = _as_dict(poll.get("votes"))
        if uid in votes:
            options = _as_list(poll.get("options"))
            option_index = safe_int(votes.get(uid), -1)
            poll_votes.append({
                "message_id": str(message_id),
                "question": str(poll.get("question", "")),
                "option": str(options[option_index]) if 0 <= option_index < len(options) else "",
                "guild_id": poll.get("guild_id"),
            })
        if safe_int(poll.get("author_id")) == user_id:
            polls_created.append({
                "message_id": str(message_id),
                "question": str(poll.get("question", "")),
                "guild_id": poll.get("guild_id"),
            })
    if poll_votes:
        result["poll_votes"] = poll_votes
    if polls_created:
        result["polls_created"] = polls_created

    open_tickets: list[dict[str, Any]] = []
    for guild_id, guild in _as_dict(load_json(TICKETS_FILE, {})).items():
        for channel_id, record in _as_dict(_as_dict(guild).get("active_tickets")).items():
            if isinstance(record, dict) and safe_int(record.get("user_id")) == user_id:
                open_tickets.append({
                    "guild_id": safe_int(guild_id),
                    "channel_id": str(channel_id),
                    "ticket_id": record.get("ticket_id"),
                    "subject": record.get("subject"),
                    "opened_at": record.get("opened_at"),
                    "status": record.get("status"),
                })
    if open_tickets:
        result["open_tickets"] = open_tickets

    open_applications: list[dict[str, Any]] = []
    for channel_id, record in _as_dict(_as_dict(load_json(APPLICATIONS_FILE, {})).get("open_apps")).items():
        if isinstance(record, dict) and safe_int(record.get("user_id")) == user_id:
            open_applications.append({
                "channel_id": str(channel_id),
                "guild_id": record.get("guild_id"),
                "app_num": record.get("app_num"),
                "status": record.get("status"),
            })
    if open_applications:
        result["open_applications"] = open_applications

    temp_voice_rooms: list[dict[str, Any]] = []
    for guild_id, guild in _as_dict(load_json(TEMPVOICE_FILE, {})).items():
        for channel_id, record in _as_dict(_as_dict(guild).get("active_channels")).items():
            if isinstance(record, dict) and safe_int(record.get("owner_id")) == user_id:
                temp_voice_rooms.append({
                    "guild_id": safe_int(guild_id),
                    "channel_id": str(channel_id),
                    "created_at": record.get("created_at"),
                })
    if temp_voice_rooms:
        result["temp_voice_rooms"] = temp_voice_rooms

    return result


def delete_user_data(user_id: int) -> dict[str, int]:
    """Remove the user's deletable data. Returns counts per category."""
    uid = str(user_id)
    counts = {"playlists": 0, "favorites": 0, "afk": 0, "poll_votes": 0, "event_rsvps": 0}

    def remove_playlists(data: Any) -> tuple[int, int]:
        users = data.get("users") if isinstance(data, dict) else None
        removed_playlists = 0
        if isinstance(users, dict):
            mine = users.pop(uid, None)
            if isinstance(mine, dict):
                removed_playlists = len(mine)
        favorites = data.get("favorites") if isinstance(data, dict) else None
        removed_favorites = 0
        if isinstance(favorites, dict):
            mine = favorites.pop(uid, None)
            if isinstance(mine, list):
                removed_favorites = len(mine)
        return removed_playlists, removed_favorites

    counts["playlists"], counts["favorites"] = update_json(PLAYLISTS_FILE, remove_playlists, {})

    def remove_afk(data: Any) -> int:
        removed = 0
        if isinstance(data, dict):
            for guild in data.values():
                if isinstance(guild, dict) and guild.pop(uid, None) is not None:
                    removed += 1
        return removed

    counts["afk"] = update_json(AFK_FILE, remove_afk, {})

    def remove_votes(data: Any) -> int:
        removed = 0
        if isinstance(data, dict):
            for poll in data.values():
                votes = poll.get("votes") if isinstance(poll, dict) else None
                if isinstance(votes, dict) and votes.pop(uid, None) is not None:
                    removed += 1
        return removed

    counts["poll_votes"] = update_json(POLLS_FILE, remove_votes, {})

    def remove_rsvps(data: Any) -> int:
        removed = 0
        events = data.get("events") if isinstance(data, dict) else None
        if isinstance(events, dict):
            for event in events.values():
                if not isinstance(event, dict):
                    continue
                for status in RSVP_STATUSES:
                    values = event.get(status)
                    if isinstance(values, list):
                        kept = [value for value in values if safe_int(value) != user_id]
                        removed += len(values) - len(kept)
                        event[status] = kept
        return removed

    counts["event_rsvps"] = update_json(EVENTS_FILE, remove_rsvps, {})

    # Warnings, open tickets/applications, temporary voice ownership and created events/polls are
    # deliberately kept: see NOT_DELETED_TEXT for the reasons shown to the user.
    return counts


def _counts_by_category(data: dict[str, Any]) -> list[tuple[str, int]]:
    lines: list[tuple[str, int]] = []
    for key, label in CATEGORY_LABELS.items():
        if key not in data:
            continue
        value = data[key]
        if key == "warnings" and isinstance(value, dict):
            count = sum(len(warnings) for warnings in value.values() if isinstance(warnings, list))
        elif isinstance(value, (list, dict)):
            count = len(value)
        else:
            count = 0
        if count:
            lines.append((label, count))
    return lines


class DeleteMyDataView(discord.ui.View):
    def __init__(self, bot: commands.Bot, author_id: int, afk_entries: dict[str, Any]):
        super().__init__(timeout=60)
        self.bot = bot
        self.author_id = author_id
        self.afk_entries = afk_entries
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ Run `!deletemydata` yourself to delete your own data.", ephemeral=True
            )
            return False
        return True

    async def _restore_nicknames(self) -> None:
        for guild_id, entry in self.afk_entries.items():
            if not isinstance(entry, dict):
                continue
            guild = self.bot.get_guild(safe_int(guild_id, -1))
            if guild is None:
                continue
            member = guild.get_member(self.author_id)
            if member is None:
                continue
            try:
                await member.edit(nick=entry.get("original_nick"), reason="Member deleted their PermBot data")
            except (discord.Forbidden, discord.HTTPException):
                pass

    @discord.ui.button(label="Delete my data", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        counts = await asyncio.to_thread(delete_user_data, self.author_id)
        await self._restore_nicknames()
        for child in self.children:
            child.disabled = True
        self.stop()

        embed = discord.Embed(title="✅ Your data was deleted", color=discord.Color.green())
        removed = [f"• **{DELETABLE_LABELS[key]}:** {count}" for key, count in counts.items() if count]
        embed.add_field(name="Removed", value="\n".join(removed) if removed else "Nothing was stored.", inline=False)
        embed.add_field(name="Kept", value=NOT_DELETED_TEXT, inline=False)
        embed.set_footer(text="Posted poll and event messages can show old tallies until someone next votes or RSVPs.")
        await interaction.edit_original_response(embed=embed, view=self)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        for child in self.children:
            child.disabled = True
        self.stop()
        embed = discord.Embed(
            title="Cancelled",
            description="Nothing was deleted.",
            color=discord.Color.blurple(),
        )
        await interaction.response.edit_message(embed=embed, view=None)

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        try:
            await self.message.edit(content="⌛ Timed out — nothing was deleted.", embed=None, view=None)
        except discord.HTTPException:
            pass


class Privacy(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.hybrid_command(name="mydata", description="Privately see everything the bot has stored about you.")
    @commands.cooldown(2, 60, commands.BucketType.user)
    async def mydata(self, ctx: commands.Context) -> None:
        if ctx.interaction is not None:
            await ctx.defer(ephemeral=True)

        data = await asyncio.to_thread(collect_user_data, ctx.author.id)
        embed = discord.Embed(title="🗂️ Your PermBot data", color=discord.Color.blurple())
        summary = _counts_by_category(data)
        attachment: discord.File | None = None
        if summary:
            embed.description = "\n".join(f"• **{label}:** {count}" for label, count in summary)
            payload = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
            attachment = discord.File(io.BytesIO(payload), filename="permbot-my-data.json")
        else:
            embed.description = "The bot stores nothing under your user ID."

        if ctx.interaction is not None:
            await ctx.send(embed=embed, file=attachment, ephemeral=True)
            return
        try:
            await ctx.author.send(embed=embed, file=attachment)
        except discord.Forbidden:
            await ctx.send("❌ I could not DM you. Enable direct messages from server members, or use `/mydata`.")
            return
        await ctx.send("📬 Sent your data to your DMs.")

    @commands.hybrid_command(
        name="deletemydata",
        description="Delete your playlists, favorites, AFK status, poll votes and event RSVPs.",
    )
    @commands.cooldown(2, 60, commands.BucketType.user)
    async def deletemydata(self, ctx: commands.Context) -> None:
        if ctx.interaction is not None:
            await ctx.defer(ephemeral=True)

        data = await asyncio.to_thread(collect_user_data, ctx.author.id)
        deletable = {
            "playlists": len(data["playlists"]) if isinstance(data.get("playlists"), dict) else 0,
            "favorites": len(data["favorites"]) if isinstance(data.get("favorites"), list) else 0,
            "afk": len(data["afk"]) if isinstance(data.get("afk"), dict) else 0,
            "poll_votes": len(data["poll_votes"]) if isinstance(data.get("poll_votes"), list) else 0,
            "event_rsvps": len(data["event_rsvps"]) if isinstance(data.get("event_rsvps"), list) else 0,
        }

        embed = discord.Embed(title="🗑️ Delete your data", color=discord.Color.red())
        if sum(deletable.values()):
            embed.description = "\n".join(
                f"• **{DELETABLE_LABELS[key]}:** {count}"
                for key, count in deletable.items()
                if count
            )
            embed.add_field(name="This will delete", value="Everything listed above, once you confirm.", inline=False)
            view: DeleteMyDataView | None = DeleteMyDataView(
                self.bot, ctx.author.id, data.get("afk") if isinstance(data.get("afk"), dict) else {}
            )
        else:
            embed.description = "There is nothing under your user ID that this command can delete."
            view = None
        embed.add_field(name="This will not delete", value=NOT_DELETED_TEXT, inline=False)
        embed.set_footer(text="If you have data the buttons cannot remove, contact the bot operator.")

        message = await ctx.send(embed=embed, view=view, ephemeral=ctx.interaction is not None)
        if view is not None:
            view.message = message


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Privacy(bot))
