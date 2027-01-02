"""Weekly map creation prepends YAML above the vault template body."""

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

from scripts.obsidian.workflows.file_creation import create_weekly_map as mod

MODULE = "scripts.obsidian.workflows.file_creation.create_weekly_map"
LA = pytz.timezone("America/Los_Angeles")
VAULT = "/obsidian/personal"
WEEKLY = f"{VAULT}/02_Weekly"
MAPS = f"{WEEKLY}/_Weekly-Maps"
CYCLES = f"{VAULT}/04_Cycles"
WEEKLY_CYCLES = f"{CYCLES}/_Weekly-Cycles"
LONG = f"{CYCLES}/_6-Week-Cycles"
HEALTH = f"{WEEKLY}/_Weekly-Health-Review"
TEMPLATES = f"{VAULT}/15_Templates"
WEEKLY_TEMPLATES = f"{TEMPLATES}/weekly-templates"
TEMPLATE_PATH = f"{WEEKLY_TEMPLATES}/weekly_map_template_w_placeholder.md"


def _dt(year, month, day, hour=23, minute=0):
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
        client_modified=datetime(2026, 12, 23, 23, 0),
        server_modified=datetime(2026, 12, 23, 23, 0),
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


def _listings(*, map_files=None, cycle_files=None, health_files=None, long_files=None):
    map_files = map_files if map_files is not None else []
    cycle_files = cycle_files if cycle_files is not None else []
    health_files = health_files if health_files is not None else []
    long_files = long_files if long_files is not None else []
    mapping = {
        VAULT: [
            _folder("02_Weekly", WEEKLY),
            _folder("04_Cycles", CYCLES),
            _folder("15_Templates", TEMPLATES),
        ],
        WEEKLY: [
            _folder("_Weekly-Maps", MAPS),
            _folder("_Weekly-Health-Review", HEALTH),
        ],
        CYCLES: [
            _folder("_Weekly-Cycles", WEEKLY_CYCLES),
            _folder("_6-Week-Cycles", LONG),
        ],
        TEMPLATES: [_folder("weekly-templates", WEEKLY_TEMPLATES)],
        WEEKLY_TEMPLATES: [
            _file("weekly_map_template_w_placeholder.md", TEMPLATE_PATH)
        ],
        MAPS: map_files,
        WEEKLY_CYCLES: cycle_files,
        HEALTH: health_files,
        LONG: long_files,
    }
    return {key.lower(): value for key, value in mapping.items()} | mapping


def _mock_dbx(listings, template="---\ntemplate: old\n---\n\n# Weekly Map\n- [ ] plan\n"):
    mock_dbx = MagicMock()

    def list_folder(path):
        for key, entries in listings.items():
            if key.lower() == path.lower():
                return _list_result(entries)
        return _list_result([])

    mock_dbx.files_list_folder.side_effect = list_folder
    response = MagicMock()
    response.content = template.encode("utf-8")
    mock_dbx.files_download.return_value = (MagicMock(), response)
    mock_dbx.files_upload.return_value = MagicMock(rev="bbbbbbbbbbbbbbbb")
    return mock_dbx


def test_create_weekly_map_prepends_yaml_and_strips_template_frontmatter():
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
        )
    )

    with (
        patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{MODULE}._now", return_value=_dt(2026, 12, 23, 23, 0)),
    ):
        assert mod.create_weekly_map() is True

    mock_dbx.files_upload.assert_called_once()
    args, kwargs = mock_dbx.files_upload.call_args
    assert args[1] == f"{MAPS}/Weekly Map 2027-01-03.md"
    assert kwargs["mode"].is_add()
    assert not kwargs["mode"].is_overwrite()
    uploaded = args[0].decode("utf-8")
    assert uploaded.startswith("---\nWeek Start Date: 2026-12-28")
    assert "template: old" not in uploaded
    assert "# Weekly Map" in uploaded
    assert "- [ ] plan" in uploaded
    loaded = yaml.safe_load(uploaded.split("---\n", 2)[1])
    assert loaded["_Cycles"] == [
        "[[Cycle 159 (Dec. 23 - Dec. 29, 2026)]]",
        "[[Cycle 160 (Dec. 30 - Jan. 05, 2027)]]",
    ]
    assert loaded["Newsletter"] == ["[[Weekly Newsletter Jan. 03, 2027]]"]


def test_create_weekly_map_skips_when_file_exists_case_insensitive():
    existing = _file("weekly map 2027-01-03.md", f"{MAPS}/weekly map 2027-01-03.md")
    mock_dbx = _mock_dbx(_listings(map_files=[existing]))
    with (
        patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{MODULE}._now", return_value=_dt(2026, 12, 23, 23, 0)),
    ):
        assert mod.create_weekly_map() is True
    mock_dbx.files_upload.assert_not_called()
