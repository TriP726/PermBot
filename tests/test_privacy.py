"""Tests for the self-service data export and deletion helpers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cogs.privacy import collect_user_data, delete_user_data
from utils import helpers

UID = 111
OTHER = 222

TRACK = {"title": "Song", "url": "https://example/song", "duration": 200, "artist": "Artist", "is_local": False}
OTHER_TRACK = dict(TRACK, title="Other song")


def data_path(tmp_path: Path, name: str) -> Path:
    return tmp_path / "data" / name


def write_sample_data(tmp_path: Path) -> None:
    def write(name: str, value: object) -> None:
        helpers.save_json(data_path(tmp_path, name), value)

    write("playlists.json", {
        "users": {str(UID): {"chill": [TRACK]}, str(OTHER): {"other": [OTHER_TRACK]}},
        "favorites": {str(UID): [TRACK], str(OTHER): [OTHER_TRACK]},
    })
    write("afk.json", {
        "10": {str(UID): {"reason": "lunch", "timestamp": "2026-01-01T00:00:00+00:00",
                          "display_name": "Them", "original_nick": "Name"},
               str(OTHER): {"reason": "brb", "timestamp": "2026-01-01T00:00:00+00:00"}},
        "20": {str(UID): {"reason": "afk", "timestamp": "2026-01-02T00:00:00+00:00"}},
    })
    write("warnings.json", {
        "10": {
            str(UID): [{"admin": "Mod", "admin_id": 9, "reason": "spam", "timestamp": "2026-01-03T00:00:00+00:00"}],
            str(OTHER): [{"admin": "Mod", "admin_id": 9, "reason": "noise", "timestamp": "2026-01-03T00:00:00+00:00"}],
        }
    })
    write("events.json", {
        "events": {
            "evt1": {"id": "evt1", "guild_id": 10, "creator_id": UID, "title": "Raid",
                     "going": [str(UID), str(OTHER)], "maybe": [], "declined": []},
            "evt2": {"id": "evt2", "guild_id": 10, "creator_id": OTHER, "title": "Other raid",
                     "going": [str(OTHER)], "maybe": [], "declined": []},
        }
    })
    write("polls.json", {
        "msg1": {"question": "Pick", "options": ["A", "B"], "votes": {str(UID): 1, str(OTHER): 0},
                 "author_id": UID, "author_name": "Them", "guild_id": 10, "channel_id": 5},
        "msg2": {"question": "Other", "options": ["X", "Y"], "votes": {str(OTHER): 1},
                 "author_id": OTHER, "author_name": "Other", "guild_id": 10, "channel_id": 5},
    })
    write("tickets.json", {
        "10": {"active_tickets": {"chan1": {"user_id": UID, "ticket_id": 1, "subject": "Help",
                                            "opened_at": "2026-01-04T00:00:00+00:00", "status": "open"}}}
    })
    write("applications.json", {
        "guilds": {},
        "open_apps": {"chan2": {"user_id": str(UID), "guild_id": 10, "app_num": 3, "status": "pending"}},
    })
    write("tempvoice.json", {
        "10": {"active_channels": {"chan3": {"owner_id": UID, "created_at": "2026-01-05T00:00:00+00:00"}}}
    })


def test_collect_finds_every_category_with_mixed_id_types(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    write_sample_data(tmp_path)

    data = collect_user_data(UID)

    assert set(data) == {
        "playlists", "favorites", "afk", "warnings", "event_rsvps", "events_created",
        "poll_votes", "polls_created", "open_tickets", "open_applications", "temp_voice_rooms",
    }
    assert data["playlists"] == {"chill": [TRACK]}
    assert data["favorites"] == [TRACK]
    assert data["afk"]["10"]["reason"] == "lunch" and data["afk"]["20"]["reason"] == "afk"
    assert data["event_rsvps"] == [{"event_id": "evt1", "title": "Raid", "guild_id": 10, "answer": "going"}]
    assert data["events_created"][0]["event_id"] == "evt1"
    assert data["poll_votes"] == [{"message_id": "msg1", "question": "Pick", "option": "B", "guild_id": 10}]
    assert data["polls_created"][0]["message_id"] == "msg1"
    assert data["open_tickets"][0]["ticket_id"] == 1
    assert data["open_applications"][0]["app_num"] == 3
    assert data["temp_voice_rooms"][0]["channel_id"] == "chan3"
    # Everything returned must be plain JSON so it can be attached as a file.
    json.dumps(data)


def test_collect_warnings_omit_staff_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    write_sample_data(tmp_path)

    warnings = collect_user_data(UID)["warnings"]["10"]

    assert warnings == [{"reason": "spam", "timestamp": "2026-01-03T00:00:00+00:00"}]
    assert "admin" not in warnings[0] and "admin_id" not in warnings[0]


def test_collect_returns_empty_for_unknown_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    write_sample_data(tmp_path)
    assert collect_user_data(999) == {}


def test_collect_returns_empty_when_no_files_exist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    assert collect_user_data(UID) == {}


def test_collect_survives_malformed_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    malformed = {
        "playlists.json": [],
        "afk.json": {"10": {"111": None}},
        "warnings.json": {"10": [1, 2, 3]},
        "events.json": {"events": {"bad": None, "also": {"going": "not-a-list"}}},
        "polls.json": {"m": {"votes": []}},
        "tickets.json": {"10": {"active_tickets": []}},
        "applications.json": {"open_apps": []},
        "tempvoice.json": {"10": {"active_channels": []}},
    }
    for name, value in malformed.items():
        helpers.save_json(data_path(tmp_path, name), value)

    assert collect_user_data(UID) == {}


def test_delete_removes_deletable_data_and_keeps_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    write_sample_data(tmp_path)

    counts = delete_user_data(UID)

    assert counts == {"playlists": 1, "favorites": 1, "afk": 2, "poll_votes": 1, "event_rsvps": 1}

    playlists = helpers.load_json(data_path(tmp_path, "playlists.json"))
    assert str(UID) not in playlists["users"]
    assert str(UID) not in playlists["favorites"]
    assert str(OTHER) in playlists["users"] and str(OTHER) in playlists["favorites"]

    afk = helpers.load_json(data_path(tmp_path, "afk.json"))
    assert str(UID) not in afk["10"] and str(UID) not in afk["20"]
    assert str(OTHER) in afk["10"]

    events = helpers.load_json(data_path(tmp_path, "events.json"))["events"]
    assert events["evt1"]["going"] == [str(OTHER)]
    assert events["evt1"]["creator_id"] == UID
    assert events["evt2"]["going"] == [str(OTHER)]

    polls = helpers.load_json(data_path(tmp_path, "polls.json"))
    assert str(UID) not in polls["msg1"]["votes"]
    assert polls["msg1"]["author_id"] == UID
    assert polls["msg2"]["votes"] == {str(OTHER): 1}

    assert collect_user_data(UID) == {
        "warnings": {"10": [{"reason": "spam", "timestamp": "2026-01-03T00:00:00+00:00"}]},
        "events_created": [{"event_id": "evt1", "title": "Raid", "guild_id": 10, "start_iso": ""}],
        "polls_created": [{"message_id": "msg1", "question": "Pick", "guild_id": 10}],
        "open_tickets": [{"guild_id": 10, "channel_id": "chan1", "ticket_id": 1, "subject": "Help",
                          "opened_at": "2026-01-04T00:00:00+00:00", "status": "open"}],
        "open_applications": [{"channel_id": "chan2", "guild_id": 10, "app_num": 3, "status": "pending"}],
        "temp_voice_rooms": [{"guild_id": 10, "channel_id": "chan3", "created_at": "2026-01-05T00:00:00+00:00"}],
    }


def test_delete_twice_returns_zero_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    write_sample_data(tmp_path)

    delete_user_data(UID)
    assert delete_user_data(UID) == {"playlists": 0, "favorites": 0, "afk": 0, "poll_votes": 0, "event_rsvps": 0}
