# Backup and restore guide

PermBot stores ZIP snapshots of runtime JSON files from `data/` in `backups/`. Automatic backups retain the latest 30 recognized archives.

## Security and scope

Backups are **global bot snapshots**, not per-server exports. One archive can contain configuration and user state for every guild served by the same bot process. For that reason:

- `!backup`, `/backup create`, backup listing, and backup download are restricted to the configured Discord application owner **and** require Administrator permission in the invoking guild.
- A normal guild administrator cannot export global bot data.
- Archives are not encrypted at rest. Protect both local and downloaded copies as sensitive data.
- Backups include runtime `data/**/*.json`; they do **not** include source code, bot credentials, local audio, or cached artwork.

## Create and protect a backup

1. As the bot owner, run `!backup` or `/backup create` for a fresh snapshot.
2. Download the DM attachment and store it in a protected off-site location.
3. Keep archives separate from the bot token and music library.
4. Periodically test a restore with a stopped, non-production copy of PermBot.

## Full restore

1. **Stop PermBot completely.** Restoring while it runs can replace restored state with in-memory state.
2. Copy the current `data/` directory somewhere safe as a rollback point.
3. Choose an archive from `backups/` or an off-site copy.
4. Inspect the ZIP before extraction. It should contain relative `.json` paths only; reject unexpected executable or absolute paths.
5. Extract into a new temporary directory—not directly over the live bot.
6. Validate each JSON file, for example with `python -m json.tool path\to\file.json`.
7. Copy the validated files into PermBot's `data/` directory, preserving any files that are intentionally absent from the archive.
8. Start PermBot from the repository root with `start.bat`.
9. Verify moderation settings, tickets, playlists, polls, events, role panels, applications, and temporary voice configuration.

## Restore one data store

To recover only one subsystem, stop the bot and copy only its JSON file from the extracted archive into `data/`. For example, restore `events.json` without replacing `tickets.json`. Keep the current file as a rollback copy first.

## Troubleshooting

- **Bot starts with empty settings:** verify files are in `PermBot/data/`, not `PermBot/data/data/`.
- **A `.corrupt-*` file appears:** PermBot preserved malformed JSON rather than silently discarding it. Stop the bot, inspect that copy, and restore a valid archive.
- **Permission or file-in-use error:** stop every running PermBot/Python process, then retry.
- **Commands reference deleted Discord objects:** channel, role, and category IDs may need to be configured again after server changes.
