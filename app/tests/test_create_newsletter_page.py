"""Weekly newsletter creation writes YAML frontmatter, create-only."""

import os
import sys
from datetime import datetime
from unittest.mock import MagicMock, patch

import dropbox
import pytz
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SYSTEM_TIMEZONE", "America/Los_Angeles")
os.environ.setdefault("DROPBOX_OBSIDIAN_VAULT_PATH", "/obsidian/personal")
os.environ.setdefault("DROPBOX_ACCESS_KEY", "test-key")
os.environ.setdefault("DROPBOX_ACCESS_SECRET", "test-secret")
os.environ.setdefault("DROPBOX_REFRESH_TOKEN", "test-refresh")

from scripts.obsidian.workflows.file_creation import create_newsletter_page as mod

MODULE = "scripts.obsidian.workflows.file_creation.create_newsletter_page"
LA = pytz.timezone("America/Los_Angeles")
VAULT = "/obsidian/personal"
WEEKLY = f"{VAULT}/02_Weekly"
NEWSLETTERS = f"{WEEKLY}/_Newsletters"
MAPS = f"{WEEKLY}/_Weekly-Maps"
HEALTH = f"{WEEKLY}/_Weekly-Health-Review"
CYCLES = f"{VAULT}/04_Cycles"
WEEKLY_CYCLES = f"{CYCLES}/_Weekly-Cycles"
LONG = f"{CYCLES}/_6-Week-Cycles"


def _dt(year, month, day, hour=23, minute=30):
    return LA.localize(datetime(year, month, day, hour, minute))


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
        client_modified=datetime(2026, 12, 24, 23, 30),
        server_modified=datetime(2026, 12, 24, 23, 30),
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


def _listings(
    *,
    newsletter_files=None,
    map_files=None,
    cycle_files=None,
    health_files=None,
    long_files=None,
):
    newsletter_files = newsletter_files if newsletter_files is not None else []
    map_files = map_files if map_files is not None else []
    cycle_files = cycle_files if cycle_files is not None else []
    health_files = health_files if health_files is not None else []
    long_files = long_files if long_files is not None else []
    mapping = {
        VAULT: [_folder("02_Weekly", WEEKLY), _folder("04_Cycles", CYCLES)],
        WEEKLY: [
            _folder("_Newsletters", NEWSLETTERS),
            _folder("_Weekly-Maps", MAPS),
            _folder("_Weekly-Health-Review", HEALTH),
        ],
        CYCLES: [
            _folder("_Weekly-Cycles", WEEKLY_CYCLES),
            _folder("_6-Week-Cycles", LONG),
        ],
        NEWSLETTERS: newsletter_files,
        MAPS: map_files,
        WEEKLY_CYCLES: cycle_files,
        HEALTH: health_files,
        LONG: long_files,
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
    mock_dbx.files_upload.return_value = MagicMock(rev="bbbbbbbbbbbbbbbb")
    return mock_dbx


def test_create_newsletter_thursday_writes_yaml_frontmatter():
    cycles = [
        _file(
            "Cycle 159 (Dec. 23 - Dec. 29, 2026).md",
            f"{WEEKLY_CYCLES}/Cycle 159 (Dec. 23 - Dec. 29, 2026).md",
        ),
        _file(
            "Cycle 160 (Dec. 30 - Jan. 05, 2027).md",
            f"{WEEKLY_CYCLES}/Cycle 160 (Dec. 30 - Jan. 05, 2027).md",
        ),
    ]
    reviews = [
        _file(
            "Weekly Health Review 159 (Dec. 23 - Dec. 29, 2026).md",
            f"{HEALTH}/Weekly Health Review 159 (Dec. 23 - Dec. 29, 2026).md",
        ),
        _file(
            "Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027).md",
            f"{HEALTH}/Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027).md",
        ),
    ]
    long_cycle = _file(
        "6-Week Cycle 18 (2026.12.26 - 2027.02.05).md",
        f"{LONG}/6-Week Cycle 18 (2026.12.26 - 2027.02.05).md",
    )
    mock_dbx = _mock_dbx(
        _listings(
            cycle_files=cycles,
            health_files=reviews,
            long_files=[long_cycle],
            map_files=[
                _file("Weekly Map 2027-01-03.md", f"{MAPS}/Weekly Map 2027-01-03.md")
            ],
        )
    )

    with (
        patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{MODULE}._now", return_value=_dt(2026, 12, 24, 23, 30)),
    ):
        assert mod.create_newsletter_page() is True

    mock_dbx.files_upload.assert_called_once()
    args, kwargs = mock_dbx.files_upload.call_args
    assert args[1] == f"{NEWSLETTERS}/Weekly Newsletter Jan. 03, 2027.md"
    assert kwargs["mode"].is_add()
    assert not kwargs["mode"].is_overwrite()
    assert kwargs["autorename"] is False
    uploaded = args[0].decode("utf-8")
    assert uploaded.startswith("---\nWeek Start Date: 2026-12-28")
    loaded = yaml.safe_load(uploaded.split("---\n", 2)[1])
    assert loaded["Week End Date"] == datetime(2027, 1, 3).date()
    assert loaded["Weekly Map"] == "[[Weekly Map 2027-01-03]]"
    assert loaded["Week"] == ["[[Week-Ending-2027-01-03]]"]
    assert loaded["_Cycles"] == [
        "[[Cycle 159 (Dec. 23 - Dec. 29, 2026)]]",
        "[[Cycle 160 (Dec. 30 - Jan. 05, 2027)]]",
    ]
    assert loaded["Previous Newsletter"] == ["[[Weekly Newsletter Dec. 27, 2026]]"]
    body = uploaded.split("---\n", 2)[2]
    assert "Week Start Date:" not in body


def test_create_newsletter_skips_when_canonical_file_exists():
    existing = _file(
        "Weekly Newsletter Jan. 03, 2027.md",
        f"{NEWSLETTERS}/Weekly Newsletter Jan. 03, 2027.md",
    )
    mock_dbx = _mock_dbx(_listings(newsletter_files=[existing]))
    with (
        patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{MODULE}._now", return_value=_dt(2026, 12, 24, 23, 30)),
    ):
        assert mod.create_newsletter_page() is True
    mock_dbx.files_upload.assert_not_called()


def test_create_newsletter_skips_when_legacy_filename_covers_same_sunday():
    existing = _file(
        "Weekly Newsletter Jan 03, 2027.md",
        f"{NEWSLETTERS}/Weekly Newsletter Jan 03, 2027.md",
    )
    mock_dbx = _mock_dbx(_listings(newsletter_files=[existing]))
    with (
        patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{MODULE}._now", return_value=_dt(2026, 12, 24, 23, 30)),
    ):
        assert mod.create_newsletter_page() is True
    mock_dbx.files_upload.assert_not_called()
