"""Tests for writing cycle-summary headlines into the next Weekly Cycle note."""

import os
import sys
from datetime import datetime
from unittest.mock import MagicMock, patch

import dropbox
import pytest
import pytz

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SYSTEM_TIMEZONE", "America/Chicago")
os.environ.setdefault("DROPBOX_OBSIDIAN_VAULT_PATH", "/obsidian/personal")
os.environ.setdefault("DROPBOX_ACCESS_KEY", "test-key")
os.environ.setdefault("DROPBOX_ACCESS_SECRET", "test-secret")
os.environ.setdefault("DROPBOX_REFRESH_TOKEN", "test-refresh")

from services.obsidian.write_cycle_summary_headlines import (
    LAST_CYCLE_HEADING,
    PROJECTED_HEADING,
    apply_headline_sections,
    format_last_cycle_headline_markdown,
    format_projected_headline_markdown,
    is_placeholder_body,
    next_cycle_date_range,
    write_cycle_summary_headlines,
)

MODULE = "services.obsidian.write_cycle_summary_headlines"
LA = pytz.timezone("America/Chicago")
VAULT = "/obsidian/personal"
CYCLES = "/obsidian/personal/04_Cycles"
WEEKLY_CYCLES = "/obsidian/personal/04_Cycles/_Weekly-Cycles"
CYCLE_FILE = "Cycle 152 (Nov. 04 - Nov. 10, 2026).md"
CYCLE_PATH = f"{WEEKLY_CYCLES}/{CYCLE_FILE}"
REV = "aaaaaaaaaaaaaaaa"

LAST_CYCLE_DATA = {
    "initiative_headlines": [
        {
            "initiative_name": "Hub OS",
            "parsed_headlines": ["Shipped rev-safe writes", "Fixed the scheduler"],
        },
        {"initiative_name": "Empty", "parsed_headlines": []},
    ],
    "other_headlines": ["Filed taxes"],
}

PROJECTED_DATA = [
    {"initiative_name": "Hub OS", "projected_headline": "Land weekly cycle headlines"},
    {"initiative_name": "Skip me", "projected_headline": None},
]

PLACEHOLDER_NOTE = f"""# Weekly Cycle Review / Retro / Planning

{LAST_CYCLE_HEADING}
1. 

{PROJECTED_HEADING}
1. 

---

### Wednesday -
"""


@pytest.fixture(autouse=True)
def _pin_vault_path(monkeypatch):
    monkeypatch.setenv("DROPBOX_OBSIDIAN_VAULT_PATH", VAULT)


def test_next_cycle_date_range_is_cycle_end_plus_one_day():
    """Summarized Tuesday → new note is the Wed–Tue week starting the next day."""
    cycle_end = LA.localize(datetime(2026, 11, 3, 3, 30))  # Tuesday
    start, end, date_range = next_cycle_date_range(cycle_end)
    assert start.strftime("%Y-%m-%d") == "2026-11-04"
    assert end.strftime("%Y-%m-%d") == "2026-11-10"
    assert start.weekday() == 2
    assert end.weekday() == 1
    assert date_range == "(Nov. 04 - Nov. 10, 2026)"


def test_is_placeholder_body_accepts_template_seeds():
    assert is_placeholder_body("")
    assert is_placeholder_body("\n\n")
    assert is_placeholder_body("1.")
    assert is_placeholder_body("1. ")
    assert is_placeholder_body("-\n")
    assert is_placeholder_body("- ")
    assert is_placeholder_body("1. \n\n")
    assert not is_placeholder_body("1. I already wrote this")
    assert not is_placeholder_body("- shipped the thing")


def test_format_last_cycle_headlines_nests_initiative_names():
    markdown = format_last_cycle_headline_markdown(LAST_CYCLE_DATA)
    assert markdown == (
        "1. Hub OS\n"
        "   1. Shipped rev-safe writes\n"
        "   2. Fixed the scheduler\n"
        "2. Other Headlines\n"
        "   1. Filed taxes"
    )


def test_format_projected_headlines_uses_bold_initiative_names():
    markdown = format_projected_headline_markdown(PROJECTED_DATA)
    assert markdown == "1. **Hub OS**: Land weekly cycle headlines"


def test_apply_fills_both_placeholder_sections():
    updated, meta = apply_headline_sections(
        PLACEHOLDER_NOTE,
        format_last_cycle_headline_markdown(LAST_CYCLE_DATA),
        format_projected_headline_markdown(PROJECTED_DATA),
    )
    assert meta == {"last_cycle": "updated", "projected": "updated"}
    assert updated is not None
    assert "1. Hub OS" in updated
    assert "Shipped rev-safe writes" in updated
    assert "1. **Hub OS**: Land weekly cycle headlines" in updated
    assert "1. I already" not in updated
    # Headings preserved; day section after --- untouched.
    assert LAST_CYCLE_HEADING in updated
    assert PROJECTED_HEADING in updated
    assert "### Wednesday -" in updated
    # Placeholder seed is gone.
    body_after_last = updated.split(LAST_CYCLE_HEADING, 1)[1].split(PROJECTED_HEADING, 1)[0]
    assert "1. Hub OS" in body_after_last
    assert body_after_last.strip().splitlines()[0] != "1."


def test_apply_fills_placeholder_sections_under_yaml_frontmatter():
    """YAML --- fences sit above headings so find_section_span still works."""
    yaml_prefix = (
        "---\n"
        "Cycle Start Date: 2026-11-04\n"
        "Cycle End Date: 2026-11-10\n"
        "Previous Cycle:\n"
        '  - "[[Cycle 151 (Oct. 28 - Nov. 03, 2026)]]"\n'
        "Next Cycle:\n"
        '  - "[[Cycle 153 (Nov. 11 - Nov. 17, 2026)]]"\n'
        "---\n"
        "\n"
    )
    note = yaml_prefix + PLACEHOLDER_NOTE
    updated, meta = apply_headline_sections(
        note,
        format_last_cycle_headline_markdown(LAST_CYCLE_DATA),
        format_projected_headline_markdown(PROJECTED_DATA),
    )
    assert meta == {"last_cycle": "updated", "projected": "updated"}
    assert updated is not None
    assert updated.startswith("---\n")
    assert "Cycle Start Date: 2026-11-04" in updated.split(LAST_CYCLE_HEADING, 1)[0]
    assert "1. Hub OS" in updated
    assert "Shipped rev-safe writes" in updated
    assert "1. **Hub OS**: Land weekly cycle headlines" in updated
    assert "### Wednesday -" in updated


def test_apply_skips_edited_section_and_fills_the_other():
    note = f"""# Weekly Cycle Review

{LAST_CYCLE_HEADING}
1. I already wrote this

{PROJECTED_HEADING}
1. 

---
"""
    updated, meta = apply_headline_sections(
        note,
        format_last_cycle_headline_markdown(LAST_CYCLE_DATA),
        format_projected_headline_markdown(PROJECTED_DATA),
    )
    assert meta == {"last_cycle": "skipped", "projected": "updated"}
    assert updated is not None
    assert "1. I already wrote this" in updated
    assert "Shipped rev-safe writes" not in updated
    assert "1. **Hub OS**: Land weekly cycle headlines" in updated


def test_apply_skips_gracefully_when_heading_missing():
    note = f"""# Weekly Cycle Review

{LAST_CYCLE_HEADING}
1. 

---
"""
    updated, meta = apply_headline_sections(
        note,
        format_last_cycle_headline_markdown(LAST_CYCLE_DATA),
        format_projected_headline_markdown(PROJECTED_DATA),
    )
    assert meta["last_cycle"] == "updated"
    assert meta["projected"] == "missing"
    assert updated is not None
    assert "1. Hub OS" in updated
    assert PROJECTED_HEADING not in updated


def test_apply_returns_none_when_file_has_no_target_headings():
    updated, meta = apply_headline_sections(
        "### Wednesday -\n\njust a day section\n",
        format_last_cycle_headline_markdown(LAST_CYCLE_DATA),
        format_projected_headline_markdown(PROJECTED_DATA),
    )
    assert updated is None
    assert meta == {"last_cycle": "missing", "projected": "missing"}


def test_apply_returns_none_when_both_sections_already_edited():
    note = f"""{LAST_CYCLE_HEADING}
1. leftover from last week

{PROJECTED_HEADING}
1. already planned
"""
    updated, meta = apply_headline_sections(
        note,
        format_last_cycle_headline_markdown(LAST_CYCLE_DATA),
        format_projected_headline_markdown(PROJECTED_DATA),
    )
    assert updated is None
    assert meta == {"last_cycle": "skipped", "projected": "skipped"}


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
        client_modified=datetime(2026, 11, 3, 1, 30),
        server_modified=datetime(2026, 11, 3, 1, 30),
        rev=REV,
        size=16,
        path_lower=path_display.lower(),
        path_display=path_display,
    )


def _list_result(entries):
    result = MagicMock()
    result.entries = entries
    result.has_more = False
    return result


def _listings(*, cycle_files=None):
    cycle_files = cycle_files if cycle_files is not None else []
    mapping = {
        VAULT: [_folder("04_Cycles", CYCLES)],
        CYCLES: [_folder("_Weekly-Cycles", WEEKLY_CYCLES)],
        WEEKLY_CYCLES: cycle_files,
    }
    return {key.lower(): value for key, value in mapping.items()} | mapping


def _download(content: str, path: str):
    metadata = MagicMock()
    metadata.rev = REV
    metadata.path_display = path
    response = MagicMock()
    response.content = content.encode("utf-8")
    return metadata, response


def _mock_dbx(listings, content=PLACEHOLDER_NOTE, path=CYCLE_PATH):
    mock_dbx = MagicMock()

    def list_folder(folder_path):
        for key, entries in listings.items():
            if key.lower() == folder_path.lower():
                return _list_result(entries)
        return _list_result([])

    mock_dbx.files_list_folder.side_effect = list_folder
    mock_dbx.files_download.return_value = _download(content, path)
    mock_dbx.files_upload.return_value = MagicMock(rev="bbbbbbbbbbbbbbbb")
    return mock_dbx


def test_write_targets_next_cycle_file_for_cycle_end_plus_one():
    existing = _file(CYCLE_FILE, CYCLE_PATH)
    mock_dbx = _mock_dbx(_listings(cycle_files=[existing]))
    cycle_end = LA.localize(datetime(2026, 11, 3, 3, 30))

    with patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx):
        result = write_cycle_summary_headlines(
            cycle_end, LAST_CYCLE_DATA, PROJECTED_DATA
        )

    assert result["status"] == "updated"
    assert result["date_range"] == "(Nov. 04 - Nov. 10, 2026)"
    assert result["path"] == CYCLE_PATH
    mock_dbx.files_download.assert_called()
    download_path = mock_dbx.files_download.call_args.args[0]
    assert download_path == CYCLE_PATH


def test_write_is_rev_safe_and_uses_path_display():
    existing = _file(CYCLE_FILE, CYCLE_PATH)
    mock_dbx = _mock_dbx(_listings(cycle_files=[existing]))
    cycle_end = datetime(2026, 11, 3)

    with patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx):
        result = write_cycle_summary_headlines(
            cycle_end, LAST_CYCLE_DATA, PROJECTED_DATA
        )

    assert result["status"] == "updated"
    mock_dbx.files_upload.assert_called_once()
    args, kwargs = mock_dbx.files_upload.call_args
    assert args[1] == CYCLE_PATH
    assert kwargs["mode"].is_update()
    assert kwargs["mode"].get_update() == REV
    assert not kwargs["mode"].is_overwrite()
    assert kwargs["autorename"] is False
    uploaded = args[0].decode("utf-8")
    assert "1. Hub OS" in uploaded
    assert "1. **Hub OS**: Land weekly cycle headlines" in uploaded


def test_write_skips_gracefully_when_cycle_file_missing():
    mock_dbx = _mock_dbx(_listings(cycle_files=[]))
    cycle_end = datetime(2026, 11, 3)

    with patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx):
        result = write_cycle_summary_headlines(
            cycle_end, LAST_CYCLE_DATA, PROJECTED_DATA
        )

    assert result["status"] == "missing"
    mock_dbx.files_download.assert_not_called()
    mock_dbx.files_upload.assert_not_called()


def test_write_skips_upload_when_headings_missing():
    existing = _file(CYCLE_FILE, CYCLE_PATH)
    mock_dbx = _mock_dbx(
        _listings(cycle_files=[existing]),
        content="### Wednesday -\n\nno headline headings\n",
    )
    cycle_end = datetime(2026, 11, 3)

    with patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx):
        result = write_cycle_summary_headlines(
            cycle_end, LAST_CYCLE_DATA, PROJECTED_DATA
        )

    assert result["status"] == "skipped"
    assert result["last_cycle"] == "missing"
    assert result["projected"] == "missing"
    mock_dbx.files_upload.assert_not_called()


def test_write_dry_run_does_not_touch_dropbox():
    cycle_end = datetime(2026, 11, 3)
    with patch(f"{MODULE}._get_dropbox_client") as mock_client:
        result = write_cycle_summary_headlines(
            cycle_end, LAST_CYCLE_DATA, PROJECTED_DATA, dry_run=True
        )
    assert result["status"] == "dry_run"
    assert result["date_range"] == "(Nov. 04 - Nov. 10, 2026)"
    mock_client.assert_not_called()
