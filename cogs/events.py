"""Persistent server events in the America/New_York timezone."""

import re
import uuid
import weakref
from datetime import timedelta
from typing import Any

import discord
from discord.ext import commands

from utils.helpers import (
    EASTERN_TZ,
    generate_gcal_link,
    aupdate_json,
    load_json,
    parse_dt_flexible,
    parse_duration,
    parse_eastern_datetime,
    safe_int,
    weak_lock,
)

EVENTS_FILE = "data/events.json"
DEFAULT_EVENTS = {"events": {}}
RSVP_STATUSES = ("going", "maybe", "declined")
MAX_EVENTS_PER_GUILD = 200
EVENT_LOCKS: weakref.WeakValueDictionary = weakref.WeakValueDictionary()


def get_events_data() -> dict[str, Any]:
    data = load_json(EVENTS_FILE, DEFAULT_EVENTS)
    if not isinstance(data, dict) or not isinstance(data.get("events"), dict):
        return {"events": {}}
    return data


def attendee_text(values: list[str]) -> str:
    shown = values[:20]
    result = ", ".join(f"<@{user_id}>" for user_id in shown) or "None"
    if len(values) > len(shown):
        result += f"\n…and {len(values) - len(shown)} more"
    return result[:1024]


class EventRSVPView(discord.ui.View):
    def __init__(self, event_id: str):
        super().__init__(timeout=None)
        self.event_id = event_id
        styles = {
            "going": ("Going", "✅", discord.ButtonStyle.success),
            "maybe": ("Maybe", "❔", discord.ButtonStyle.secondary),
            "declined": ("Decline", "❌", discord.ButtonStyle.danger),
        }
        for status, (label, emoji, style) in styles.items():
            button = discord.ui.Button(
                label=label,
                emoji=emoji,
                style=style,
                custom_id=f"permbot:event:{event_id}:{status}",
            )

            async def callback(interaction: discord.Interaction, selected: str = status) -> None:
                await self.handle_rsvp(interaction, selected)

            button.callback = callback
            self.add_item(button)

    async def handle_rsvp(self, interaction: discord.Interaction, status: str) -> None:
        if status not in RSVP_STATUSES or not interaction.guild:
            await interaction.response.send_message("❌ Invalid RSVP action.", ephemeral=True)
            return

        def set_rsvp(data: dict) -> dict[str, Any] | None:
            events = data.setdefault("events", {})
            if not isinstance(events, dict):
                return None
            event = events.get(self.event_id)
            if not isinstance(event, dict) or safe_int(event.get("guild_id")) != interaction.guild_id:
                return None
            user_id = str(interaction.user.id)
            for key in RSVP_STATUSES:
                values = event.setdefault(key, [])
                if not isinstance(values, list):
                    event[key] = values = []
                while user_id in values:
                    values.remove(user_id)
            event[status].append(user_id)
            return {key: list(event[key]) for key in RSVP_STATUSES}

        async with weak_lock(EVENT_LOCKS, self.event_id):
            attendees = await aupdate_json(EVENTS_FILE, set_rsvp, DEFAULT_EVENTS)
            if attendees is None:
                await interaction.response.send_message("❌ This event no longer exists in this server.", ephemeral=True)
                return
            if not interaction.message.embeds:
                await interaction.response.send_message("✅ RSVP saved, but the original event embed is unavailable.", ephemeral=True)
                return
            embed = interaction.message.embeds[0]
            labels = {"going": "✅ Going", "maybe": "❔ Maybe", "declined": "❌ Declined"}
            for index, field in enumerate(embed.fields):
                for key, label in labels.items():
                    if field.name.startswith(label):
                        embed.set_field_at(
                            index,
                            name=f"{label} ({len(attendees[key])})",
                            value=attendee_text(attendees[key]),
                            inline=True,
                        )
                        break
            await interaction.response.edit_message(embed=embed, view=self)


class EventDetailsModal(discord.ui.Modal, title="Create Server Event (US Eastern)"):
    title_input = discord.ui.TextInput(label="Event Title", placeholder="Clan raid / Oil Rig / Game night", max_length=100)
    desc_input = discord.ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        placeholder="Details, kits needed, voice channel…",
        max_length=1000,
        required=False,
    )
    date_input = discord.ui.TextInput(
        label="Date",
        placeholder="Today, Tomorrow, Friday, or MM/DD/YYYY",
        default="Today",
        max_length=20,
    )
    time_input = discord.ui.TextInput(
        label="Time (US Eastern: EST/EDT)",
        placeholder="8:00 PM, 7:30pm, or 19:00",
        default="8:00 PM",
        max_length=15,
    )
    duration_input = discord.ui.TextInput(
        label="Duration",
        placeholder="2 hours, 90 mins, or 1.5h",
        default="2 hours",
        max_length=15,
        required=False,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Events must be created in a server.", ephemeral=True)
            return
        try:
            start_et = parse_eastern_datetime(self.date_input.value, self.time_input.value)
        except ValueError as exc:
            await interaction.response.send_message(
                f"❌ **Invalid date/time:** {exc}\nExamples: `Tomorrow` at `8:00 PM`, or `10/25/2026` at `19:00`.",
                ephemeral=True,
            )
            return
        duration_text = self.duration_input.value.strip()
        duration = parse_duration(duration_text) if duration_text else timedelta(hours=2)
        if duration is None or duration.total_seconds() <= 0:
            await interaction.response.send_message("❌ Invalid duration. Try `90m`, `2 hours`, or `1.5h`.", ephemeral=True)
            return
        if duration > timedelta(days=30):
            await interaction.response.send_message("❌ Events cannot exceed 30 days.", ephemeral=True)
            return

        event_id = uuid.uuid4().hex[:12]
        title = self.title_input.value.strip()
        if not title:
            await interaction.response.send_message("❌ Event title cannot be blank.", ephemeral=True)
            return
        description = self.desc_input.value.strip() or "No description provided."
        end_et = start_et + duration
        event = {
            "id": event_id,
            "guild_id": interaction.guild_id,
            "creator_id": interaction.user.id,
            "title": title,
            "description": description,
            "start_iso": start_et.isoformat(),
            "end_iso": end_et.isoformat(),
            "going": [str(interaction.user.id)],
            "maybe": [],
            "declined": [],
        }

        def add_event(data: dict) -> bool:
            events = data.setdefault("events", {})
            if not isinstance(events, dict):
                data["events"] = events = {}
            guild_count = sum(
                1 for existing in events.values()
                if isinstance(existing, dict) and safe_int(existing.get("guild_id")) == interaction.guild_id
            )
            if guild_count >= MAX_EVENTS_PER_GUILD:
                return False
            events[event_id] = event
            return True

        if not await aupdate_json(EVENTS_FILE, add_event, DEFAULT_EVENTS):
            await interaction.response.send_message(
                f"❌ This server already has {MAX_EVENTS_PER_GUILD} saved events. Delete old events first.",
                ephemeral=True,
            )
            return
        timestamp = int(start_et.timestamp())
        hours, remainder = divmod(int(duration.total_seconds()), 3600)
        minutes = remainder // 60
        duration_display = " ".join(part for part in (f"{hours}h" if hours else "", f"{minutes}m" if minutes else "") if part) or "<1m"
        calendar_url = generate_gcal_link(title, description, start_et, end_et)
        embed = discord.Embed(title=f"📅 {title}", description=description, color=discord.Color.blurple())
        embed.add_field(name="⏰ Start Time", value=f"<t:{timestamp}:F> (<t:{timestamp}:R>)", inline=False)
        embed.add_field(name="🇺🇸 US Eastern", value=f"`{start_et.strftime('%a, %b %d @ %I:%M %p %Z')}`")
        embed.add_field(name="⏳ Duration", value=f"`{duration_display}`")
        embed.add_field(name="✅ Going (1)", value=f"<@{interaction.user.id}>")
        embed.add_field(name="❔ Maybe (0)", value="None")
        embed.add_field(name="❌ Declined (0)", value="None")
        embed.add_field(name="🔗 Calendar", value=f"[Add to Google Calendar]({calendar_url})", inline=False)
        embed.set_footer(text=f"Event ID: {event_id} • Created by {interaction.user.display_name}")
        view = EventRSVPView(event_id)
        cog = interaction.client.get_cog("Events")
        if cog is not None:
            cog.track_view(event_id, view)
        await interaction.response.send_message(
            embed=embed,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class EventsCog(commands.Cog, name="Events"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._views: dict[str, EventRSVPView] = {}

    def track_view(self, event_id: str, view: EventRSVPView) -> None:
        self._views[event_id] = view

    async def cog_load(self) -> None:
        for event_id in get_events_data()["events"]:
            event_id = str(event_id)
            if re.fullmatch(r"[0-9a-f]{12}", event_id):
                view = EventRSVPView(event_id)
                self.bot.add_view(view)
                self._views[event_id] = view

    def cog_unload(self) -> None:
        self._views.clear()

    @commands.hybrid_group(name="event", description="Manage server events in US Eastern Time.", fallback="help")
    @commands.guild_only()
    async def event_group(self, ctx: commands.Context) -> None:
        embed = discord.Embed(title="📅 US Eastern Event Manager", color=discord.Color.blurple())
        embed.add_field(name="Create", value="`!event create` / `/event create`", inline=False)
        embed.add_field(name="List", value="`!event list` / `/event list`", inline=False)
        embed.add_field(name="Delete", value="`!event delete <id>` / `/event delete <id>`", inline=False)
        await ctx.send(embed=embed, ephemeral=ctx.interaction is not None)

    @event_group.command(name="create", description="Create a server event in US Eastern time.")
    @commands.guild_only()
    async def event_create(self, ctx: commands.Context) -> None:
        if ctx.interaction:
            await ctx.interaction.response.send_modal(EventDetailsModal())
            return
        view = discord.ui.View(timeout=180)
        button = discord.ui.Button(label="Open Event Form (US Eastern)", style=discord.ButtonStyle.primary, emoji="📝")

        async def button_callback(interaction: discord.Interaction) -> None:
            if not interaction.guild or not ctx.guild or interaction.user.id != ctx.author.id or interaction.guild_id != ctx.guild.id:
                await interaction.response.send_message("❌ This event form belongs to another user.", ephemeral=True)
                return
            await interaction.response.send_modal(EventDetailsModal())

        button.callback = button_callback
        view.add_item(button)
        await ctx.send("Click below to schedule your event in **US Eastern Time**:", view=view)

    @event_group.command(name="list", description="List scheduled events in this server.")
    @commands.guild_only()
    async def event_list(self, ctx: commands.Context) -> None:
        events = get_events_data()["events"]
        guild_events = [event for event in events.values() if isinstance(event, dict) and safe_int(event.get("guild_id")) == ctx.guild.id]
        if not guild_events:
            await ctx.send("📅 No events are currently scheduled.", ephemeral=ctx.interaction is not None)
            return
        valid_events = []
        for event in guild_events:
            try:
                start = parse_dt_flexible(event.get("start_iso")).astimezone(EASTERN_TZ)
            except ValueError:
                continue
            valid_events.append((start, event))
        valid_events.sort(key=lambda item: item[0])
        if not valid_events:
            await ctx.send("📅 No valid scheduled events were found.", ephemeral=ctx.interaction is not None)
            return
        embed = discord.Embed(title=f"📅 Scheduled Events ({len(valid_events)})", color=discord.Color.blurple())
        for start, event in valid_events[:10]:
            timestamp = int(start.timestamp())
            title = str(event.get("title", "Untitled"))[:100]
            description = str(event.get("description", ""))[:100]
            event_id = str(event.get("id", "?"))[:20]
            embed.add_field(
                name=f"{title} (ID: `{event_id}`)"[:256],
                value=(
                    f"⏰ <t:{timestamp}:F> (<t:{timestamp}:R>)\n"
                    f"🇺🇸 **Eastern:** `{start.strftime('%b %d @ %I:%M %p %Z')}`\n"
                    f"👥 **Going:** {len(event.get('going', [])) if isinstance(event.get('going'), list) else 0}\n📝 {description}"
                ),
                inline=False,
            )
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @event_group.command(name="delete", description="Delete an event you created; administrators can delete any local event.")
    @commands.guild_only()
    async def event_delete(self, ctx: commands.Context, event_id: str) -> None:
        clean_id = event_id.strip().casefold()
        if not re.fullmatch(r"[0-9a-f]{12}", clean_id):
            await ctx.send("❌ No event with that ID exists in this server.", ephemeral=True)
            return

        def delete_event(data: dict) -> str:
            events = data.setdefault("events", {})
            if not isinstance(events, dict):
                return "missing"
            event = events.get(clean_id)
            if not isinstance(event, dict) or safe_int(event.get("guild_id")) != ctx.guild.id:
                return "missing"
            if safe_int(event.get("creator_id")) != ctx.author.id and not ctx.author.guild_permissions.administrator:
                return "forbidden"
            del events[clean_id]
            return "deleted"

        async with weak_lock(EVENT_LOCKS, clean_id):
            outcome = await aupdate_json(EVENTS_FILE, delete_event, DEFAULT_EVENTS)
        if outcome == "deleted":
            view = self._views.pop(clean_id, None)
            if view is not None:
                view.stop()
        if outcome == "missing":
            await ctx.send("❌ No event with that ID exists in this server.", ephemeral=True)
        elif outcome == "forbidden":
            await ctx.send("❌ Only the creator or an administrator can delete that event.", ephemeral=True)
        else:
            await ctx.send(f"✅ Deleted event `{clean_id}`.")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EventsCog(bot))
