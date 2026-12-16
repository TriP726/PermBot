import time
import discord
from discord.ext import commands
from discord import app_commands
from discord.ui import View, Select
from typing import Optional, Dict, Any

# ==========================================
# CATEGORY DEFINITIONS & COMMAND METADATA
# ==========================================

HELP_CATEGORIES: Dict[str, Dict[str, Any]] = {
    "music": {
        "label": "Music & Playback",
        "emoji": "🎵",
        "description": "Voice playback, queue controls, seek & DSP audio filters",
        "admin_only": False,
        "cogs": {"Music"},
    },
    "library": {
        "label": "Library, Playlists & Lyrics",
        "emoji": "📂",
        "description": "Local library explorer, favorites, playlists, and LRCLIB lyrics",
        "admin_only": False,
        "cogs": {"Library", "Playlists", "Lyrics"},
    },
    "applications": {
        "label": "Rust Clan Applications",
        "emoji": "📋",
        "description": "Recruitment panel, resume modals & applicant review tickets",
        "admin_only": True,
        "cogs": {"Applications"},
    },
    "tickets": {
        "label": "Support Ticket System",
        "emoji": "🎫",
        "description": "General server support tickets and transcript management",
        "admin_only": True,
        "cogs": {"Tickets"},
    },
    "moderation": {
        "label": "Moderation & Voice Controls",
        "emoji": "🛡️",
        "description": "Server moderation, chat locks, timeouts, and voice control",
        "admin_only": True,
        "cogs": {"Moderation"},
    },
    "roles": {
        "label": "Roles & Panels",
        "emoji": "🎭",
        "description": "Interactive DM role panel builder and admin role assignment",
        "admin_only": True,
        "cogs": {"Roles"},
    },
    "tempvoice": {
        "label": "Temporary Voice Hub",
        "emoji": "🔊",
        "description": "Dynamic 'Join to Create' temporary voice channels",
        "admin_only": True,
        "cogs": {"TempVoice"},
    },
    "events": {
        "label": "Server Events",
        "emoji": "📅",
        "description": "Schedule events in US Eastern time with RSVP buttons",
        "admin_only": False,
        "cogs": {"Events"},
    },
    "rust": {
        "label": "Rust Console Tools",
        "emoji": "🦀",
        "description": "Rust Console calculators, wipe schedules, and raid alerts",
        "admin_only": False,
        "cogs": {"Rust"},
    },
    "utility": {
        "label": "Utility & Member Commands",
        "emoji": "⚙️",
        "description": "General tools, AFK responder, QR generator, polls, translation, privacy, and info",
        "admin_only": False,
        "cogs": {"General", "AFK", "Info", "Polls", "Privacy", "QRCode", "Translate", "Utility"},
    },
    "admin": {
        "label": "Admin, Security & System",
        "emoji": "🔧",
        "description": "Diagnostics, anti-raid security, AutoMod, backups, and bot-owner tools",
        "admin_only": True,
        "cogs": {"Admin", "AntiRaid", "Automod", "Backups", "Diagnostics", "StatusManager"},
    },
}


def _command_entry(cmd: commands.Command) -> Dict[str, Any]:
    return {
        "name": cmd.qualified_name,
        "aliases": list(getattr(cmd, "aliases", []) or []),
        "prefix": True,
        "slash": getattr(cmd, "app_command", None) is not None,
        "description": str(getattr(cmd, "description", "") or getattr(cmd, "short_doc", "") or "No description provided.")[:1024],
    }


def _walk_commands(cmd: commands.Command):
    yield _command_entry(cmd), cmd
    if isinstance(cmd, commands.Group):
        for subcommand in cmd.commands:
            yield from _walk_commands(subcommand)


def _command_requires_admin(command: commands.Command) -> bool:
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
        current = getattr(current, "parent", None)
    return False


def _category_for_cog(cog_name: str) -> str:
    for key, meta in HELP_CATEGORIES.items():
        if cog_name in meta["cogs"]:
            return key
    return "utility"


def build_help_categories(bot: commands.Bot) -> Dict[str, Dict[str, Any]]:
    """Build help entries from the loaded command tree so help cannot drift from reality."""
    by_category: Dict[str, list[Dict[str, Any]]] = {key: [] for key in HELP_CATEGORIES}
    for cmd in bot.commands:
        for entry, command in _walk_commands(cmd):
            cog_name = getattr(command, "cog_name", "") or getattr(cmd, "cog_name", "") or ""
            category_key = _category_for_cog(cog_name)
            if not HELP_CATEGORIES[category_key]["admin_only"] and _command_requires_admin(command):
                category_key = "admin"
            by_category[category_key].append(entry)

    categories: Dict[str, Dict[str, Any]] = {}
    for key, meta in HELP_CATEGORIES.items():
        entries = sorted(by_category[key], key=lambda entry: entry["name"])
        categories[key] = {**meta, "commands": entries}
    return categories


def command_syntax(entry: Dict[str, Any]) -> str:
    forms = []
    if entry.get("prefix", True):
        forms.append(f"!{entry['name']}")
    if entry.get("slash"):
        forms.append(f"/{entry['name']}")
    syntax = " / ".join(forms) or f"!{entry['name']}"
    aliases = entry.get("aliases") or []
    if aliases:
        syntax += f" (aliases: {', '.join('!' + alias for alias in aliases)})"
    return syntax[:256]


def _entry_names(entry: Dict[str, Any]) -> set[str]:
    names = {entry["name"].casefold()}
    parent = entry["name"].rsplit(" ", 1)[0] if " " in entry["name"] else ""
    for alias in entry.get("aliases", []):
        names.add((f"{parent} {alias}" if parent else alias).casefold())
    return names


# ==========================================
# HELP SELECT MENU VIEW
# ==========================================

def build_category_embed(cat_data: Dict[str, Any]) -> discord.Embed:
    embed = discord.Embed(
        title=f"{cat_data['emoji']} {cat_data['label']} Commands",
        description=f"*{cat_data['description']}*\n\n",
        color=discord.Color.purple(),
    )
    entries = cat_data["commands"]
    for entry in entries[:25]:
        embed.add_field(
            name=f"`{command_syntax(entry)}`",
            value=entry["description"],
            inline=False,
        )
    if not entries:
        embed.description += "*No commands are currently loaded in this category.*"
    return embed


class HelpCategorySelect(Select):
    def __init__(self, is_admin: bool, categories: Dict[str, Dict[str, Any]]):
        self.is_admin = is_admin
        self.categories = categories
        options = []

        for key, data in categories.items():
            if data["admin_only"] and not is_admin:
                continue
            options.append(
                discord.SelectOption(
                    label=data["label"],
                    value=key,
                    description=data["description"][:100],
                    emoji=data["emoji"]
                )
            )

        super().__init__(
            placeholder="📖 Select a category to view commands...",
            min_values=1,
            max_values=1,
            options=options
        )

    async def callback(self, interaction: discord.Interaction):
        chosen_key = self.values[0]
        cat_data = self.categories.get(chosen_key)

        if not cat_data:
            return await interaction.response.send_message("❌ Category not found.", ephemeral=True)

        embed = build_category_embed(cat_data)
        embed.set_footer(text="Tip: Commands support both !prefix and /slash syntax • PermBot")
        await interaction.response.edit_message(embed=embed)


class HelpView(View):
    def __init__(self, is_admin: bool, author_id: int, categories: Dict[str, Dict[str, Any]]):
        super().__init__(timeout=120)
        self.author_id = author_id
        self.message: Optional[discord.Message] = None
        self.add_item(HelpCategorySelect(is_admin=is_admin, categories=categories))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # The menu is built for the invoker's permission level; don't let others browse an admin's menu.
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ Run `/help` yourself to browse the command menu.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.DiscordException:
                pass


# ==========================================
# GENERAL COG & HELP COMMANDS
# ==========================================

class General(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    def is_user_admin(self, ctx_or_interaction) -> bool:
        if isinstance(ctx_or_interaction, commands.Context):
            return ctx_or_interaction.author.guild_permissions.administrator if ctx_or_interaction.guild else False
        elif isinstance(ctx_or_interaction, discord.Interaction):
            return ctx_or_interaction.user.guild_permissions.administrator if ctx_or_interaction.guild else False
        return False

    @commands.hybrid_command(name="help", description="View the PermBot command menu and documentation.")
    @app_commands.describe(command_name="Specific command or category to look up")
    async def help_command(self, ctx: commands.Context, command_name: Optional[str] = None):
        is_admin = self.is_user_admin(ctx)
        categories = build_help_categories(self.bot)

        # If specific command/category is queried
        if command_name:
            query = " ".join(command_name.lstrip("!/").strip().casefold().split())

            # Check if query matches a category
            for key, cat_data in categories.items():
                if query in {key.casefold(), cat_data["label"].casefold()}:
                    if cat_data["admin_only"] and not is_admin:
                        return await ctx.send("❌ You do not have permission to view administrator command categories.", ephemeral=True)
                    embed = build_category_embed(cat_data)
                    return await ctx.send(embed=embed)

            # Check if query matches an individual command name or alias
            for cat_data in categories.values():
                for entry in cat_data["commands"]:
                    if query not in _entry_names(entry):
                        continue
                    if cat_data["admin_only"] and not is_admin:
                        return await ctx.send("❌ You do not have permission to view administrator commands.", ephemeral=True)
                    embed = discord.Embed(
                        title=f"📖 Command Help: `{entry['name']}`",
                        description=entry["description"],
                        color=discord.Color.purple()
                    )
                    embed.add_field(name="Category", value=f"{cat_data['emoji']} {cat_data['label']}", inline=True)
                    embed.add_field(name="Syntax", value=f"`{command_syntax(entry)}`", inline=True)
                    return await ctx.send(embed=embed)

            return await ctx.send(f"❌ Command or category `{command_name}` was not found.", ephemeral=True)

        # Main Overview Embed
        embed = discord.Embed(
            title="🛡️ PermBot Command Central",
            description="Welcome to **PermBot**! Select a category from the dropdown menu below to view detailed command lists and syntax.\n\n"
                        "💡 **Quick Info:**\n"
                        "• All commands support both prefix (`!`) and slash (`/`) execution unless noted.\n"
                        "• Audio player includes a 4-row sticky control dashboard, DSP presets, and live seek dropdown.\n"
                        "• Upload any audio or video file up to 50MB directly with `!play`.",
            color=discord.Color.purple()
        )

        for cat_data in categories.values():
            if cat_data["admin_only"] and not is_admin:
                continue
            embed.add_field(
                name=f"{cat_data['emoji']} {cat_data['label']}",
                value=f"{cat_data['description']}\n*({len(cat_data['commands'])} commands)*",
                inline=True
            )

        embed.set_footer(text="Select a category below to explore • PermBot")
        view = HelpView(is_admin=is_admin, author_id=ctx.author.id, categories=categories)
        view.message = await ctx.send(embed=embed, view=view)

    @commands.hybrid_command(name="ping", description="Check bot latency and Discord API heartbeat.")
    async def ping(self, ctx: commands.Context):
        start = time.perf_counter()
        msg = await ctx.send("🏓 Pinging API...")
        end = time.perf_counter()

        ws_ping = round(self.bot.latency * 1000)
        round_trip = round((end - start) * 1000)

        embed = discord.Embed(
            title="🏓 Pong!",
            color=discord.Color.green() if ws_ping < 120 else discord.Color.gold()
        )
        embed.add_field(name="API Heartbeat", value=f"`{ws_ping}ms`", inline=True)
        embed.add_field(name="Roundtrip Latency", value=f"`{round_trip}ms`", inline=True)
        await msg.edit(content=None, embed=embed)


async def setup(bot: commands.Bot):
    # Remove default help command to prevent collisions
    bot.help_command = None
    await bot.add_cog(General(bot))
