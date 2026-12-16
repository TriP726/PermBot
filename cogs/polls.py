"""Persistent interactive button polls."""

import os
import shlex
import weakref
from typing import Any

import discord
from discord.ext import commands

from utils.helpers import create_progress_bar, load_json, safe_int, aupdate_json, weak_lock

POLLS_PATH = os.path.join("data", "polls.json")
MAX_ACTIVE_POLLS_PER_GUILD = 100
POLL_LOCKS: weakref.WeakValueDictionary = weakref.WeakValueDictionary()


def get_polls() -> dict[str, Any]:
    data = load_json(POLLS_PATH, {})
    return data if isinstance(data, dict) else {}


class PollButton(discord.ui.Button):
    def __init__(self, option_index: int, label: str, message_id: int, legacy: bool = False):
        custom_id = f"poll_opt_{option_index}_{message_id}" if legacy else f"permbot:poll:{message_id}:option:{option_index}"
        super().__init__(
            style=discord.ButtonStyle.secondary,
            label=label[:80],
            custom_id=custom_id,
            row=option_index // 5,
        )
        self.option_index = option_index

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.message:
            await interaction.response.send_message("❌ Poll message is unavailable.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        message_id = str(interaction.message.id)
        user_id = str(interaction.user.id)

        def vote(data: dict) -> tuple[dict[str, Any] | None, bool]:
            poll = data.get(message_id)
            if not isinstance(poll, dict):
                return None, False
            guild_id = poll.get("guild_id")
            if guild_id is not None and safe_int(guild_id) != interaction.guild_id:
                return None, False
            poll.setdefault("guild_id", interaction.guild_id)
            poll["view_version"] = 2
            options = poll.get("options", [])
            if not isinstance(options, list) or not 0 <= self.option_index < len(options):
                return None, False
            votes = poll.setdefault("votes", {})
            if not isinstance(votes, dict):
                poll["votes"] = votes = {}
            removed = votes.get(user_id) == self.option_index
            if removed:
                del votes[user_id]
            else:
                votes[user_id] = self.option_index
            return dict(poll), removed

        async with weak_lock(POLL_LOCKS, interaction.message.id):
            poll, removed = await aupdate_json(POLLS_PATH, vote, {})
            if poll is None:
                await interaction.followup.send("❌ This poll has expired or belongs to another server.", ephemeral=True)
                return
            cog = interaction.client.get_cog("Polls")
            if cog:
                await interaction.message.edit(
                    embed=cog.build_poll_embed(poll),
                    view=PollView(poll["options"], interaction.message.id),
                )
        option = discord.utils.escape_markdown(str(poll["options"][self.option_index]))
        response = "🗳️ Your vote was removed." if removed else f"✅ You voted for **{option}**."
        await interaction.followup.send(response, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class PollEndButton(discord.ui.Button):
    def __init__(self, message_id: int, legacy: bool = False):
        super().__init__(
            style=discord.ButtonStyle.danger,
            label="End Poll",
            emoji="🛑",
            custom_id="poll_end_btn" if legacy else f"permbot:poll:{message_id}:end",
            row=4,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.message or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("❌ This poll cannot be ended here.", ephemeral=True)
            return
        message_id = str(interaction.message.id)
        poll = get_polls().get(message_id)
        if not isinstance(poll, dict) or poll.get("guild_id") is not None and safe_int(poll.get("guild_id")) != interaction.guild_id:
            await interaction.response.send_message("❌ This poll has expired or belongs to another server.", ephemeral=True)
            return
        if interaction.user.id != safe_int(poll.get("author_id")) and not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ Only the poll creator or an administrator can end it.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)

        def end_poll(data: dict) -> dict[str, Any] | None:
            return data.pop(message_id, None)

        async with weak_lock(POLL_LOCKS, interaction.message.id):
            final_poll = await aupdate_json(POLLS_PATH, end_poll, {})
            if final_poll:
                cog = interaction.client.get_cog("Polls")
                if cog:
                    try:
                        await interaction.message.edit(embed=cog.build_poll_embed(final_poll, finished=True), view=None)
                    except discord.DiscordException:
                        pass
        await interaction.followup.send("🛑 Poll concluded.", ephemeral=True)


class PollView(discord.ui.View):
    def __init__(self, options: list[str], message_id: int, legacy: bool = False):
        super().__init__(timeout=None)
        for index, option in enumerate(options[:10]):
            self.add_item(PollButton(index, f"{index + 1}. {option}", message_id, legacy=legacy))
        self.add_item(PollEndButton(message_id, legacy=legacy))


class Polls(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self) -> None:
        for message_id, poll in get_polls().items():
            try:
                numeric_id = int(message_id)
                options = poll["options"] if isinstance(poll, dict) else None
            except (KeyError, TypeError, ValueError):
                continue
            if isinstance(options, list) and 2 <= len(options) <= 10:
                legacy = poll.get("view_version") != 2
                self.bot.add_view(PollView([str(option) for option in options], numeric_id, legacy=legacy), message_id=numeric_id)

    def build_poll_embed(self, poll: dict[str, Any], finished: bool = False) -> discord.Embed:
        question = str(poll.get("question", "Untitled poll"))[:220]
        options = [str(option)[:100] for option in poll.get("options", [])[:10]]
        votes = poll.get("votes", {})
        tally = [0] * len(options)
        if isinstance(votes, dict):
            for option_index in votes.values():
                if isinstance(option_index, int) and 0 <= option_index < len(tally):
                    tally[option_index] += 1
        total_votes = sum(tally)
        embed = discord.Embed(
            title=f"📊 {'[FINAL RESULTS] ' if finished else ''}{question}"[:256],
            color=discord.Color.green() if finished else discord.Color.blurple(),
        )
        lines = []
        for index, option in enumerate(options):
            count = tally[index]
            percentage = count / total_votes * 100 if total_votes else 0
            progress = create_progress_bar(count, max(1, total_votes))
            lines.append(f"**{index + 1}. {discord.utils.escape_markdown(option)}**\n`{progress}` **{percentage:.1f}%** ({count} votes)")
        embed.description = "\n\n".join(lines)[:4096]
        embed.set_footer(text=f"Total Votes: {total_votes} • Created by {str(poll.get('author_name', 'Unknown'))[:100]}")
        return embed

    @commands.hybrid_command(name="poll", description="Create a persistent poll from quoted or pipe-separated options.")
    @commands.guild_only()
    @commands.cooldown(3, 60, commands.BucketType.user)
    async def poll(self, ctx: commands.Context, *, content: str) -> None:
        if "|" in content:
            parts = [part.strip() for part in content.split("|") if part.strip()]
        else:
            try:
                parts = shlex.split(content)
            except ValueError as exc:
                raise commands.BadArgument("Quotes are not balanced.") from exc
        if len(parts) < 3:
            raise commands.BadArgument('Use `Question | Option 1 | Option 2` or quoted values.')
        question, options = parts[0], parts[1:]
        if len(options) > 10:
            raise commands.BadArgument("Polls support at most 10 options.")
        if len(question) > 220 or any(len(option) > 100 for option in options):
            raise commands.BadArgument("Questions are limited to 220 characters and options to 100.")
        poll_data = {
            "question": question,
            "options": options,
            "votes": {},
            "author_id": ctx.author.id,
            "author_name": ctx.author.display_name,
            "guild_id": ctx.guild.id,
            "channel_id": ctx.channel.id,
            "view_version": 2,
        }
        message = await ctx.send(embed=self.build_poll_embed(poll_data), allowed_mentions=discord.AllowedMentions.none())

        def save_poll(data: dict) -> bool:
            guild_count = sum(
                1 for existing in data.values()
                if isinstance(existing, dict) and safe_int(existing.get("guild_id")) == ctx.guild.id
            )
            if guild_count >= MAX_ACTIVE_POLLS_PER_GUILD:
                return False
            data[str(message.id)] = poll_data
            return True

        if not await aupdate_json(POLLS_PATH, save_poll, {}):
            try:
                await message.delete()
            except discord.DiscordException:
                pass
            raise commands.CommandError(
                f"This server already has {MAX_ACTIVE_POLLS_PER_GUILD} active polls. End old polls first."
            )
        view = PollView(options, message.id)
        await message.edit(view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Polls(bot))
