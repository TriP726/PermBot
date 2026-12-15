# PermBot

PermBot is a modular Discord bot for Windows and Python 3.14. It combines local-first music playback, 48 kHz DSP audio, moderation, tickets, recruitment, Eastern Time event scheduling, and Rust Console Edition clan tooling.

## Repository layout

```text
PermBot/
├── main.py                  # Bot entry point and cog loader
├── requirements.txt         # Python dependencies
├── start.bat                # Windows launcher
├── cogs/                    # Discord command and event modules
├── utils/                   # Shared audio and persistence helpers
├── data/                    # Runtime JSON state (ignored by Git)
├── docs/                    # Operator documentation
└── tools/                   # apply_patch.py, move_token.py, clean_music.py
```

Generated folders such as `.backups/`, `backups/`, Python bytecode, and local music libraries are intentionally excluded from source control.

## Requirements

- Windows with **Python 3.14**
- **FFmpeg** and `ffprobe` available on `PATH`
- A Discord application with the **Message Content** and **Server Members** privileged intents enabled
- A bot token stored in an environment variable or in `%LOCALAPPDATA%\PermBot\.env` (outside the project folder)

## Setup

From PowerShell in the repository root:

```powershell
py -3.14 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
New-Item -ItemType Directory -Force "$env:LOCALAPPDATA\PermBot"
Copy-Item .env.example "$env:LOCALAPPDATA\PermBot\.env"
```

To reproduce the exact tested versions, run `python -m pip install -r requirements.lock.txt` instead of `requirements.txt`.

Open `%LOCALAPPDATA%\PermBot\.env` in Notepad and paste the token after `DISCORD_TOKEN=`. Keeping it outside the project folder means a cloud-synced copy of the project never receives it. Start the bot with:

```powershell
.\start.bat
```

or:

```powershell
python main.py
```

## Local music

Place audio under any supported local library directory:

- `music/`
- `songs/`
- `audio/`
- `library/`
- `local_music/`

PermBot searches these files before falling back to online extraction. Supported formats include MP3, FLAC, M4A, OGG, WAV, Opus, AAC, WMA, ALAC, and AIFF.

### Choosing between similar tracks

`!play` / `/play` and `!playnext` / `/playnext` (aliases `!pn`, `!playtop`) search the local library first, matching on each file's title, artist, file name, and folder (typos, punctuation, and apostrophes are tolerated). YouTube and SoundCloud are searched only when nothing local matches.

An exact title match, or a result that is clearly better than the rest, plays straight away. Otherwise the bot shows a numbered list and a dropdown with the title, artist/channel, duration, and source, and the requester picks the version they meant. Local result lists also offer a **Search YouTube/SoundCloud instead** button. Every menu has a Cancel button and expires after 60 seconds. Direct links and attached audio/video files (up to 50 MB) skip the menu.

To preview standardized filenames without changing anything:

```powershell
py -3.14 tools\clean_music.py "D:\Music"
```

Add `--apply` only after reviewing the dry-run output.

## Privacy and safety

- `!mydata` / `/mydata` privately sends you everything the bot has stored under your user ID.
- `!deletemydata` / `/deletemydata` deletes your playlists, favorites, AFK status, poll votes and event RSVPs after you confirm.
- `!automod` / `/automod` (administrators) switches on filters for invite links, mass mentions and message floods in a server. Filtering is off until an administrator runs `/automod on`.

What the bot stores, what it sends to other services, and what deletion cannot remove are described in [PRIVACY_POLICY.md](PRIVACY_POLICY.md). Permitted use is covered by [TERMS_OF_SERVICE.md](TERMS_OF_SERVICE.md).

## Runtime data and backups

Guild configuration and user state are written to `data/*.json`. Those files are deployment-specific and ignored by Git. The backup cog writes snapshots to `backups/`; see [docs/BACKUP_RESTORE.md](docs/BACKUP_RESTORE.md) before restoring one.

## Multi-file patches

All multi-file source updates use one `patch.json` object:

```json
{
  "files": {
    "path/to/file.py": "complete file contents"
  }
}
```

Apply it from the repository root:

```powershell
py -3.14 tools\apply_patch.py
```

The patcher validates repository-local paths, backs up replaced files under `.backups/`, writes files atomically, rolls back a failed application, and removes `patch.json` after success.
