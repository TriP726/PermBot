"""Token lookup precedence and the migration script that moves the token out of the project."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.move_token import migrate
from utils import helpers


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    for key in helpers.TOKEN_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    return tmp_path


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_environment_beats_every_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "project"
    write(helpers.secure_env_path(), "DISCORD_TOKEN=from-secure\n")
    write(project / ".env", "DISCORD_TOKEN=from-project\n")
    write(project / "token.txt", "from-legacy\n")
    monkeypatch.setenv("DISCORD_TOKEN", "from-environment")
    assert helpers.find_token(filepath=str(project / ".env")) == ("from-environment", "environment")


def test_precedence_between_files(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(project / "token.txt", "from-legacy\n")
    write(project / ".env", "DISCORD_TOKEN=from-project\n")
    assert helpers.find_token(filepath=str(project / ".env")) == ("from-project", "project_env")

    write(helpers.secure_env_path(), "DISCORD_TOKEN=from-secure\n")
    assert helpers.find_token(filepath=str(project / ".env")) == ("from-secure", "secure_file")

    write(project / "bot.token.txt", "from-legacy\n")
    (project / ".env").unlink()
    (helpers.secure_env_path()).unlink()
    assert helpers.find_token(filepath=str(project / ".env")) == ("from-legacy", "legacy_file")


def test_nothing_present_returns_empty(tmp_path: Path) -> None:
    assert helpers.find_token(filepath=str(tmp_path / "project" / ".env")) == ("", "")


def test_load_token_returns_only_the_string(tmp_path: Path) -> None:
    write(helpers.secure_env_path(), "DISCORD_TOKEN=secure-value\n")
    assert helpers.load_token(filepath=str(tmp_path / ".env")) == "secure-value"


def test_env_parsing_strips_quotes_ignores_comments_and_tolerates_bom(tmp_path: Path) -> None:
    env_file = write(
        tmp_path / ".env",
        '﻿# a comment\nOTHER=1\nDISCORD_TOKEN = "quoted-token"\n',
    )
    assert helpers.find_token(filepath=str(env_file)) == ("quoted-token", "project_env")


def test_migrate_moves_token_and_removes_project_file(tmp_path: Path) -> None:
    root = tmp_path / "project"
    write(root / "token.txt", "legacy-token\n")
    destination = tmp_path / "appdata" / "PermBot" / ".env"

    outcome = migrate(root, destination, harden=False)

    assert "Moved" in outcome
    assert "legacy-token" not in outcome
    assert "DISCORD_TOKEN=legacy-token" in destination.read_text(encoding="utf-8")
    assert not (root / "token.txt").exists()


def test_migrate_dry_run_changes_nothing(tmp_path: Path) -> None:
    root = tmp_path / "project"
    write(root / "token.txt", "legacy-token\n")
    destination = tmp_path / "appdata" / "PermBot" / ".env"

    outcome = migrate(root, destination, harden=False, dry_run=True)

    assert outcome.startswith("Would move")
    assert (root / "token.txt").exists()
    assert not destination.exists()


def test_migrate_refuses_to_overwrite_a_different_token(tmp_path: Path) -> None:
    root = tmp_path / "project"
    write(root / "token.txt", "legacy-token\n")
    destination = write(tmp_path / "appdata" / "PermBot" / ".env", "DISCORD_TOKEN=other-token\n")

    outcome = migrate(root, destination, harden=False)

    assert "different token" in outcome
    assert (root / "token.txt").exists()
    assert "other-token" in destination.read_text(encoding="utf-8")


def test_migrate_keeps_unrelated_lines_in_project_env(tmp_path: Path) -> None:
    root = tmp_path / "project"
    write(root / ".env", "DISCORD_TOKEN=project-token\nOTHER=1\n")
    destination = tmp_path / "appdata" / "PermBot" / ".env"

    migrate(root, destination, harden=False)

    remaining = (root / ".env").read_text(encoding="utf-8")
    assert "DISCORD_TOKEN" not in remaining
    assert "OTHER=1" in remaining
    assert "DISCORD_TOKEN=project-token" in destination.read_text(encoding="utf-8")
