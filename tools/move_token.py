"""Move the Discord bot token out of the project folder into the per-user config location.

Run from the project root:

    .\\.venv\\Scripts\\python.exe tools\\move_token.py --dry-run
    .\\.venv\\Scripts\\python.exe tools\\move_token.py

The token is never printed. The destination is %LOCALAPPDATA%\\PermBot\\.env on Windows and
~/.config/PermBot/.env elsewhere, so it stays outside any cloud-synced copy of the project.
"""

from __future__ import annotations

import argparse
import os
# Only used below with a fixed argument list and shell disabled to run icacls.
import subprocess  # nosec B404
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils.helpers import (  # noqa: E402
    LEGACY_TOKEN_FILES,
    TOKEN_KEYS,
    _token_from_env_file,
    secure_env_path,
)


def _read_legacy_token(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        content = path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        return ""
    if not content or content.startswith("#"):
        return ""
    return content.splitlines()[0].strip().strip("'").strip('"')


def _project_token(root: Path) -> tuple[str, Path | None]:
    """Read the token from the project only (never from environment variables)."""
    project_env = root / ".env"
    token = _token_from_env_file(project_env, TOKEN_KEYS)
    if token:
        return token, project_env
    for name in LEGACY_TOKEN_FILES:
        path = root / name
        token = _read_legacy_token(path)
        if token:
            return token, path
    return "", None


def _write_token(destination: Path, token: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(f"DISCORD_TOKEN={token}\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, destination)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def _harden(path: Path) -> str:
    """Restrict the file to the current user and SYSTEM. Returns a note, or "" when not applicable."""
    if os.name != "nt":
        return ""
    domain = os.environ.get("USERDOMAIN", "")
    user = os.environ.get("USERNAME", "")
    owner = f"{domain}\\{user}" if domain else user
    if not owner:
        return "permissions were not changed (could not determine the current user)"
    try:
        result = subprocess.run(  # nosec B603 B607
            [
                "icacls",
                str(path),
                "/inheritance:r",
                "/grant:r",
                f"{owner}:F",
                "/grant:r",
                "*S-1-5-18:F",
            ],
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        return f"permissions could not be restricted ({exc})"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        return f"permissions could not be restricted ({detail[-1] if detail else result.returncode})"
    return "permissions restricted to the current user and SYSTEM"


def _strip_token_lines(env_file: Path) -> None:
    """Remove only token assignments from a .env; delete the file if nothing else is left."""
    if not env_file.is_file():
        return
    try:
        lines = env_file.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return
    kept: list[str] = []
    for line in lines:
        stripped = line.strip()
        key = stripped.split("=", 1)[0].strip() if "=" in stripped else ""
        if key and not stripped.startswith("#") and key in TOKEN_KEYS:
            continue
        kept.append(line)
    if not any(line.strip() for line in kept):
        env_file.unlink(missing_ok=True)
        return
    env_file.write_text("\n".join(kept).rstrip("\n") + "\n", encoding="utf-8")


def _remove_project_token(root: Path) -> None:
    for name in LEGACY_TOKEN_FILES:
        (root / name).unlink(missing_ok=True)
    _strip_token_lines(root / ".env")


def migrate(root: Path, destination: Path, *, harden: bool = True, dry_run: bool = False) -> str:
    """Move the token from the project folder to `destination`. Returns a one-line outcome.

    Never prints, logs or returns the token itself.
    """
    root = Path(root)
    destination = Path(destination)
    token, source = _project_token(root)
    if not token:
        if _token_from_env_file(destination, TOKEN_KEYS):
            return f"Nothing to move: {root} has no token, and {destination} already has one."
        return f"Nothing to move: no token was found in {root}."

    existing = _token_from_env_file(destination, TOKEN_KEYS)
    if existing and existing != token:
        return (
            f"{destination} already contains a different token; nothing was changed. "
            "Resolve the two tokens by hand before moving anything."
        )

    source_name = source.name if source is not None else ".env"
    if dry_run:
        permissions = " and restrict its permissions" if harden and os.name == "nt" else ""
        return f"Would move the token from {root / source_name} to {destination}{permissions}, then remove it from the project."

    _write_token(destination, token)
    notes: list[str] = []
    if harden:
        note = _harden(destination)
        if note:
            notes.append(note)

    if _token_from_env_file(destination, TOKEN_KEYS) != token:
        suffix = f" ({'; '.join(notes)})" if notes else ""
        return f"Wrote {destination} but verification failed; the project token was left in place{suffix}."

    _remove_project_token(root)
    suffix = f"; {'; '.join(notes)}" if notes else ""
    return f"Moved the token from {root / source_name} to {destination}{suffix}."


def main() -> None:
    parser = argparse.ArgumentParser(description="Move the PermBot token out of the project folder.")
    parser.add_argument("--dry-run", action="store_true", help="Report what would happen and change nothing.")
    args = parser.parse_args()
    print(migrate(ROOT, secure_env_path(), dry_run=args.dry_run))


if __name__ == "__main__":
    main()
