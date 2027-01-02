"""Long-cycle / cooling-period creation writes YAML, create-only."""

import os
import sys
from datetime import datetime
from unittest.mock import MagicMock, patch

import dropbox
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SYSTEM_TIMEZONE", "America/Los_Angeles")
os.environ.setdefault("DROPBOX_OBSIDIAN_VAULT_PATH", "/obsidian/personal")
os.environ.setdefault("DROPBOX_ACCESS_KEY", "test-key")
os.environ.setdefault("DROPBOX_ACCESS_SECRET", "test-secret")
os.environ.setdefault("DROPBOX_REFRESH_TOKEN", "test-refresh")

from scripts.obsidian.workflows.file_creation import (
    create_cycle_and_cooling_period_pages as mod,
)

MODULE = "scripts.obsidian.workflows.file_creation.create_cycle_and_cooling_period_pages"
VAULT = "/obsidian/personal"
CYCLES = f"{VAULT}/04_Cycles"
LONG = f"{CYCLES}/_6-Week-Cycles"
WEEKLY = f"{VAULT}/02_Weekly"
WEEKLY_CYCLES = f"{CYCLES}/_Weekly-Cycles"
HEALTH = f"{WEEKLY}/_Weekly-Health-Review"
MAPS = f"{WEEKLY}/_Weekly-Maps"


def _folder(name: str, path_display: str):
    return dropbox.files.FolderMetadata(
        name=name,
        id=f"id:{name}",
        path_lower=path_display.lower(),
        path_display=path_display,
    )


def _file(name: str, path_display: str):
    return dropbox.files.FileMetadata(
        name=name,
        id=f"id:{name}",
        client_modified=datetime(2026, 12, 26, 4, 0),
        server_modified=datetime(2026, 12, 26, 4, 0),
        rev="aaaaaaaaaaaaaaaa",
        size=16,
        path_lower=path_display.lower(),
        path_display=path_display,
    )


def _list_result(entries):
    result = MagicMock()
    result.entries = entries
    result.has_more = False
    return result


def _metadata_missing() -> dropbox.exceptions.ApiError:
    error = dropbox.files.GetMetadataError.path(dropbox.files.LookupError.not_found)
    return dropbox.exceptions.ApiError("req", error, "", "")


def _listings(*, long_files=None, cycle_files=None):
    long_files = long_files if long_files is not None else []
    cycle_files = cycle_files if cycle_files is not None else []
    mapping = {
        VAULT: [_folder("04_Cycles", CYCLES), _folder("02_Weekly", WEEKLY)],
        CYCLES: [
            _folder("_6-Week-Cycles", LONG),
            _folder("_Weekly-Cycles", WEEKLY_CYCLES),
        ],
        WEEKLY: [
            _folder("_Weekly-Health-Review", HEALTH),
            _folder("_Weekly-Maps", MAPS),
        ],
        LONG: long_files,
        WEEKLY_CYCLES: cycle_files,
        HEALTH: [],
        MAPS: [],
    }
    return {key.lower(): value for key, value in mapping.items()} | mapping


def _mock_dbx(listings):
    mock_dbx = MagicMock()

    def list_folder(path):
        for key, entries in listings.items():
            if key.lower() == path.lower():
                return _list_result(entries)
        return _list_result([])

    mock_dbx.files_list_folder.side_effect = list_folder
    mock_dbx.files_get_metadata.side_effect = _metadata_missing()
    mock_dbx.files_upload.return_value = MagicMock(rev="bbbbbbbbbbbbbbbb")
    return mock_dbx


def _next_number(_dbx, _folder, cycle_type):
    if "6-Week" in cycle_type:
        return 18
    return 17


def _redis_get(key):
    values = {
        "two_week_cooling_period_start_date": "2026-12-12",
        "two_week_cooling_period_end_date": "2026-12-25",
        "next_two_week_cooling_period_start_date": "2027-02-06",
        "next_two_week_cooling_period_end_date": "2027-02-19",
        "6_week_cycle_start_date": "2026-12-26",
        "6_week_cycle_end_date": "2027-02-05",
        "next_6_week_cycle_start_date": "2027-02-20",
        "next_6_week_cycle_end_date": "2027-04-02",
    }
    return values.get(key)


def test_create_long_cycle_files_write_yaml_and_use_add_mode():
    existing_cycle = _file(
        "Cycle 159 (Dec. 23 - Dec. 29, 2026).md",
        f"{WEEKLY_CYCLES}/Cycle 159 (Dec. 23 - Dec. 29, 2026).md",
    )
    existing_cooling = _file(
        "2-Week Cooling Period 17 (2026.12.12 - 2026.12.25).md",
        f"{LONG}/2-Week Cooling Period 17 (2026.12.12 - 2026.12.25).md",
    )
    mock_dbx = _mock_dbx(
        _listings(long_files=[existing_cooling], cycle_files=[existing_cycle])
    )
    redis_client = MagicMock()
    redis_client.get.side_effect = _redis_get

    with (
        patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{MODULE}.redis_client", redis_client),
        patch(f"{MODULE}._has_future_coverage", return_value=(False, None, None)),
        patch(f"{MODULE}._get_next_cycle_number", side_effect=_next_number),
        patch(f"{MODULE}._resolve_cycle_dates", return_value=False),
        patch(f"{MODULE}._display_cycle_variables"),
    ):
        assert mod.create_cycle_and_cooling_period_pages() is True

    assert mock_dbx.files_upload.call_count >= 1
    names = []
    for call in mock_dbx.files_upload.call_args_list:
        kwargs = call.kwargs
        assert kwargs["mode"].is_add()
        assert not kwargs["mode"].is_overwrite()
        assert kwargs["autorename"] is False
        uploaded = call.args[0].decode("utf-8")
        path = call.args[1]
        names.append(os.path.basename(path))
        assert uploaded.startswith("---\n")
        loaded = yaml.safe_load(uploaded.split("---\n", 2)[1])
        assert "Journals" not in loaded
        if "6-Week Cycle 18" in path:
            assert loaded["Cycle Start Date"] == datetime(2026, 12, 26).date()
            assert loaded["Cycle End Date"] == datetime(2027, 2, 5).date()
            assert loaded["Previous Long Cycle"] == [
                "[[2-Week Cooling Period 17 (2026.12.12 - 2026.12.25)]]"
            ]
            assert loaded["Next Long Cycle"] == [
                "[[2-Week Cooling Period 18 (2027.02.06 - 2027.02.19)]]"
            ]
            assert loaded["_Cycles"][0] == "[[Cycle 159 (Dec. 23 - Dec. 29, 2026)]]"
            assert "[[Cycle 165 (Feb. 03 - Feb. 09, 2027)]]" in loaded["_Cycles"]
            assert loaded["_Newsletters"][0] == "[[Weekly Newsletter Dec. 27, 2026]]"
            assert loaded["_Newsletters"][-1] == "[[Weekly Newsletter Jan. 31, 2027]]"
            assert len(loaded["_Newsletters"]) == 6

    assert any("6-Week Cycle 18" in name for name in names)


def test_create_long_cycle_skips_existing_file():
    existing = _file(
        "6-Week Cycle 18 (2026.12.26 - 2027.02.05).md",
        f"{LONG}/6-Week Cycle 18 (2026.12.26 - 2027.02.05).md",
    )
    mock_dbx = _mock_dbx(_listings(long_files=[existing]))

    def get_metadata(path):
        if path.lower().endswith("6-week cycle 18 (2026.12.26 - 2027.02.05).md"):
            return existing
        raise _metadata_missing()

    mock_dbx.files_get_metadata.side_effect = get_metadata
    redis_client = MagicMock()
    redis_client.get.side_effect = _redis_get

    with (
        patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{MODULE}.redis_client", redis_client),
        patch(f"{MODULE}._has_future_coverage", return_value=(False, None, None)),
        patch(f"{MODULE}._get_next_cycle_number", side_effect=_next_number),
        patch(f"{MODULE}._resolve_cycle_dates", return_value=False),
        patch(f"{MODULE}._display_cycle_variables"),
    ):
        assert mod.create_cycle_and_cooling_period_pages() is True

    uploaded_paths = [call.args[1] for call in mock_dbx.files_upload.call_args_list]
    assert not any("6-Week Cycle 18" in path for path in uploaded_paths)
