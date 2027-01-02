"""Tests for Weekly Cycle YAML frontmatter resolution and rev-safe updates."""

import os
import sys
from datetime import datetime
from unittest.mock import MagicMock, patch

import dropbox
import pytest
import pytz
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SYSTEM_TIMEZONE", "America/Los_Angeles")
os.environ.setdefault("DROPBOX_OBSIDIAN_VAULT_PATH", "/obsidian/personal")
os.environ.setdefault("DROPBOX_ACCESS_KEY", "test-key")
os.environ.setdefault("DROPBOX_ACCESS_SECRET", "test-secret")
os.environ.setdefault("DROPBOX_REFRESH_TOKEN", "test-refresh")

from scripts.obsidian.workflows.file_creation import create_new_cycle_page as cycle_mod
from scripts.obsidian.workflows.file_updates import update_weekly_cycle_properties as mod
from scripts.obsidian.workflows.file_updates.update_daily_journal_properties import (
    _format_journal_stem,
)
from services.obsidian.add_weekly_cycle_completed import (
    COMPLETED_TASKS_HEADER,
    DAY_SECTION_PATTERN,
    apply_weekly_cycle_entries,
)
from services.obsidian.add_weekly_cycle_issues_touched import (
    ISSUES_TOUCHED_HEADER,
    upsert_weekly_cycle_issue_touched,
)
from services.obsidian.add_weekly_cycle_updates import (
    DAY_SECTION_PATTERN as UPDATES_DAY_SECTION_PATTERN,
    upsert_weekly_cycle_update,
)

MODULE = "scripts.obsidian.workflows.file_updates.update_weekly_cycle_properties"
CYCLE_MODULE = "scripts.obsidian.workflows.file_creation.create_new_cycle_page"
LA = pytz.timezone("America/Los_Angeles")
VAULT = "/obsidian/personal"
CYCLES = "/obsidian/personal/04_Cycles"
WEEKLY_CYCLES = "/obsidian/personal/04_Cycles/_Weekly-Cycles"
SIX_WEEK = "/obsidian/personal/04_Cycles/_6-Week-Cycles"
WEEKLY = "/obsidian/personal/02_Weekly"
WEEKLY_MAPS = "/obsidian/personal/02_Weekly/_Weekly-Maps"
HEALTH = "/obsidian/personal/02_Weekly/_Weekly-Health-Review"
NEWSLETTERS = "/obsidian/personal/02_Weekly/_Newsletters"

CYCLE_160 = "Cycle 160 (Dec. 30 - Jan. 05, 2027).md"
CYCLE_160_PATH = f"{WEEKLY_CYCLES}/{CYCLE_160}"
CYCLE_159 = "Cycle 159 (Dec. 23 - Dec. 29, 2026).md"
CYCLE_158 = "Cycle 158 (Dec. 16 - Dec. 22, 2026).md"
LONG_CYCLE_18 = "6-Week Cycle 18 (2026.12.26 - 2027.02.05).md"
COOLING_5 = "2-Week Cooling Period 5 (2026.12.18 - 2026.12.31).md"
LONG_CYCLE_19 = "6-Week Cycle 19 (2027.01.01 - 2027.02.11).md"
LONG_CYCLE_17 = "6-Week Cycle 17 (2026.11.06 - 2026.12.17).md"
HEALTH_159 = "Weekly Health Review 159 (Dec. 23 - Dec. 29, 2026).md"
HEALTH_160 = "Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027).md"
WEEKLY_MAP = "Weekly Map 2027-01-03.md"

APPROVED_FRONTMATTER = """\
---
Cycle Start Date: 2026-12-30
Cycle End Date: 2027-01-05
Previous Cycle:
  - "[[Cycle 159 (Dec. 23 - Dec. 29, 2026)]]"
Next Cycle:
  - "[[Cycle 161 (Jan. 06 - Jan. 12, 2027)]]"
_Long-Cycle:
  - "[[6-Week Cycle 18 (2026.12.26 - 2027.02.05)]]"
Weekly Map:
  - "[[Weekly Map 2027-01-03]]"
Newsletter:
  - "[[Weekly Newsletter Jan. 03, 2027]]"
_Weekly Health Reviews:
  - "[[Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027)]]"
Journals:
  - "[[Dec 30, 2026]]"
  - "[[Dec 31, 2026]]"
  - "[[Jan 1, 2027]]"
  - "[[Jan 2, 2027]]"
  - "[[Jan 3, 2027]]"
  - "[[Jan 4, 2027]]"
  - "[[Jan 5, 2027]]"
---
"""

LEGACY_BODY = """\
### Wednesday -

---

### Thursday -

---

### Friday -

---

### Saturday -

---

### Sunday -

---

### Monday -

---

### Tuesday -
"""


@pytest.fixture(autouse=True)
def _pin_vault_path(monkeypatch):
    monkeypatch.setenv("DROPBOX_OBSIDIAN_VAULT_PATH", VAULT)


def _dt(year, month, day, hour=1, minute=30):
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
        client_modified=datetime(2026, 12, 29, 1, 30),
        server_modified=datetime(2026, 12, 29, 1, 30),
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
    cycle_files=None,
    long_cycle_files=None,
    map_files=None,
    health_files=None,
    newsletter_files=None,
    include_weekly=True,
    include_six_week=True,
):
    cycle_files = cycle_files if cycle_files is not None else [
        _file(CYCLE_158, f"{WEEKLY_CYCLES}/{CYCLE_158}"),
        _file(CYCLE_159, f"{WEEKLY_CYCLES}/{CYCLE_159}"),
    ]
    long_cycle_files = long_cycle_files if long_cycle_files is not None else [
        _file(LONG_CYCLE_18, f"{SIX_WEEK}/{LONG_CYCLE_18}"),
    ]
    map_files = map_files if map_files is not None else []
    newsletter_files = newsletter_files if newsletter_files is not None else []
    health_files = health_files if health_files is not None else [
        _file(HEALTH_159, f"{HEALTH}/{HEALTH_159}"),
    ]
    vault_folders = [_folder("04_Cycles", CYCLES)]
    if include_weekly:
        vault_folders.append(_folder("02_Weekly", WEEKLY))
    cycles_folders = [_folder("_Weekly-Cycles", WEEKLY_CYCLES)]
    if include_six_week:
        cycles_folders.append(_folder("_6-Week-Cycles", SIX_WEEK))
    weekly_folders = [
        _folder("_Weekly-Maps", WEEKLY_MAPS),
        _folder("_Weekly-Health-Review", HEALTH),
        _folder("_Newsletters", NEWSLETTERS),
    ]
    mapping = {
        VAULT: vault_folders,
        CYCLES: cycles_folders,
        WEEKLY_CYCLES: cycle_files,
        SIX_WEEK: long_cycle_files,
        WEEKLY: weekly_folders,
        WEEKLY_MAPS: map_files,
        HEALTH: health_files,
        NEWSLETTERS: newsletter_files,
    }
    return {key.lower(): value for key, value in mapping.items()} | mapping


def _mock_dbx(listings, *, download_content=None, download_path=CYCLE_160_PATH):
    mock_dbx = MagicMock()

    def list_folder(path):
        for key, entries in listings.items():
            if key.lower() == path.lower():
                return _list_result(entries)
        return _list_result([])

    mock_dbx.files_list_folder.side_effect = list_folder
    mock_dbx.files_upload.return_value = MagicMock(rev="bbbbbbbbbbbbbbbb")
    if download_content is not None:
        metadata = MagicMock()
        metadata.rev = "aaaaaaaaaaaaaaaa"
        metadata.path_display = download_path
        response = MagicMock()
        response.content = download_content.encode("utf-8")
        mock_dbx.files_download.return_value = (metadata, response)
    return mock_dbx


def _key_order(frontmatter: str) -> list[str]:
    keys = []
    for line in frontmatter.splitlines():
        if not line or line.startswith(" ") or line.startswith("-") or line == "---":
            continue
        if ":" in line:
            keys.append(line.split(":", 1)[0])
    return keys


def _cycle_160_bounds():
    return cycle_mod.cycle_bounds_for_date(datetime(2026, 12, 30))


def test_format_journal_stem_matches_daily_journal_helper():
    day = datetime(2027, 1, 1)
    assert mod._format_journal_stem(day) == _format_journal_stem(day) == "Jan 1, 2027"


def test_yaml_key_order_matches_approved_block():
    start, end = _cycle_160_bounds()
    mock_dbx = _mock_dbx(_listings())
    properties = mod.resolve_weekly_cycle_properties(
        start, end, 160, dbx=mock_dbx, vault_path=VAULT,
        weekly_cycle_entries=_listings()[WEEKLY_CYCLES],
    )
    dumped = mod.dump_weekly_cycle_frontmatter(properties)
    assert dumped == APPROVED_FRONTMATTER
    assert _key_order(dumped) == list(mod.MANAGED_PROPERTY_KEYS)


def test_deterministic_links_when_targets_do_not_exist():
    start, end = _cycle_160_bounds()
    properties = mod.resolve_weekly_cycle_properties(start, end, 160)
    dumped = mod.dump_weekly_cycle_frontmatter(properties)
    assert 'Previous Cycle:\n  - "[[Cycle 159 (Dec. 23 - Dec. 29, 2026)]]"' in dumped
    assert 'Next Cycle:\n  - "[[Cycle 161 (Jan. 06 - Jan. 12, 2027)]]"' in dumped
    assert 'Weekly Map:\n  - "[[Weekly Map 2027-01-03]]"' in dumped
    assert 'Newsletter:\n  - "[[Weekly Newsletter Jan. 03, 2027]]"' in dumped
    assert (
        '_Weekly Health Reviews:\n  - "[[Weekly Health Review 160 '
        '(Dec. 30 - Jan. 05, 2027)]]"'
    ) in dumped
    assert "_Long-Cycle:" not in dumped
    assert "[[Dec 30, 2026]]" in dumped
    assert properties["Newsletter"] == ["[[Weekly Newsletter Jan. 03, 2027]]"]
    assert "[[Jan 5, 2027]]" in dumped


def test_omits_previous_cycle_when_cycle_number_is_one():
    start, end = _cycle_160_bounds()
    properties = mod.resolve_weekly_cycle_properties(start, end, 1)
    assert "Previous Cycle" not in properties
    assert properties["Next Cycle"] == [
        "[[Cycle 2 (Jan. 06 - Jan. 12, 2027)]]"
    ]


def test_prefers_existing_filenames_over_deterministic_stems():
    listings = _listings(
        cycle_files=[
            _file(
                "cycle 159 (dec. 23 - dec. 29, 2026).md",
                f"{WEEKLY_CYCLES}/cycle 159 (dec. 23 - dec. 29, 2026).md",
            ),
            _file(
                "CYCLE 161 (Jan. 06 - Jan. 12, 2027).md",
                f"{WEEKLY_CYCLES}/CYCLE 161 (Jan. 06 - Jan. 12, 2027).md",
            ),
        ],
        map_files=[
            _file(
                "weekly map 2027-01-03.md",
                f"{WEEKLY_MAPS}/weekly map 2027-01-03.md",
            )
        ],
        health_files=[
            _file(
                "weekly health review 160 (dec. 30 - jan. 05, 2027).md",
                f"{HEALTH}/weekly health review 160 (dec. 30 - jan. 05, 2027).md",
            )
        ],
    )
    mock_dbx = _mock_dbx(listings)
    start, end = _cycle_160_bounds()
    properties = mod.resolve_weekly_cycle_properties(
        start, end, 160, dbx=mock_dbx, vault_path=VAULT,
        weekly_cycle_entries=listings[WEEKLY_CYCLES],
    )
    assert properties["Previous Cycle"] == [
        "[[cycle 159 (dec. 23 - dec. 29, 2026)]]"
    ]
    assert properties["Next Cycle"] == [
        "[[CYCLE 161 (Jan. 06 - Jan. 12, 2027)]]"
    ]
    assert properties["Weekly Map"] == ["[[weekly map 2027-01-03]]"]
    assert properties["Newsletter"] == ["[[Weekly Newsletter Jan. 03, 2027]]"]
    assert properties["_Weekly Health Reviews"] == [
        "[[weekly health review 160 (dec. 30 - jan. 05, 2027)]]"
    ]


def test_prefers_existing_legacy_newsletter_filename():
    listings = _listings(
        newsletter_files=[
            _file(
                "Weekly Newsletter Jan 03, 2027.md",
                f"{NEWSLETTERS}/Weekly Newsletter Jan 03, 2027.md",
            )
        ]
    )
    mock_dbx = _mock_dbx(listings)
    start, end = _cycle_160_bounds()
    properties = mod.resolve_weekly_cycle_properties(
        start, end, 160, dbx=mock_dbx, vault_path=VAULT,
        weekly_cycle_entries=listings[WEEKLY_CYCLES],
    )
    assert properties["Newsletter"] == ["[[Weekly Newsletter Jan 03, 2027]]"]


def test_health_review_predicts_max_plus_one_when_missing():
    listings = _listings(health_files=[
        _file(HEALTH_159, f"{HEALTH}/{HEALTH_159}"),
        _file(
            "Weekly Health Review 157 (Dec. 09 - Dec. 15, 2026).md",
            f"{HEALTH}/Weekly Health Review 157 (Dec. 09 - Dec. 15, 2026).md",
        ),
    ])
    mock_dbx = _mock_dbx(listings)
    start, end = _cycle_160_bounds()
    properties = mod.resolve_weekly_cycle_properties(
        start, end, 160, dbx=mock_dbx, vault_path=VAULT,
        weekly_cycle_entries=listings[WEEKLY_CYCLES],
    )
    assert properties["_Weekly Health Reviews"] == [
        "[[Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027)]]"
    ]


def test_long_cycle_includes_every_overlapping_file_sorted():
    listings = _listings(long_cycle_files=[
        _file(LONG_CYCLE_17, f"{SIX_WEEK}/{LONG_CYCLE_17}"),
        _file(LONG_CYCLE_19, f"{SIX_WEEK}/{LONG_CYCLE_19}"),
        _file(COOLING_5, f"{SIX_WEEK}/{COOLING_5}"),
    ])
    mock_dbx = _mock_dbx(listings)
    start, end = _cycle_160_bounds()
    properties = mod.resolve_weekly_cycle_properties(
        start, end, 160, dbx=mock_dbx, vault_path=VAULT,
        weekly_cycle_entries=listings[WEEKLY_CYCLES],
    )
    assert properties["_Long-Cycle"] == [
        "[[2-Week Cooling Period 5 (2026.12.18 - 2026.12.31)]]",
        "[[6-Week Cycle 19 (2027.01.01 - 2027.02.11)]]",
    ]


def test_parse_date_range_handles_cooling_period_and_six_week_names():
    assert mod._parse_long_cycle_bounds(COOLING_5) == (
        datetime(2026, 12, 18).date(),
        datetime(2026, 12, 31).date(),
    )
    assert mod._parse_long_cycle_bounds(LONG_CYCLE_18) == (
        datetime(2026, 12, 26).date(),
        datetime(2027, 2, 5).date(),
    )
    assert mod._parse_long_cycle_bounds("Cycle 160 (Dec. 30 - Jan. 05, 2027).md") is None


def test_long_cycle_lookup_failure_does_not_raise():
    start, end = _cycle_160_bounds()
    mock_dbx = MagicMock()
    mock_dbx.files_list_folder.side_effect = RuntimeError("dropbox down")
    properties = mod.resolve_weekly_cycle_properties(
        start, end, 160, dbx=mock_dbx, vault_path=VAULT, weekly_cycle_entries=[]
    )
    assert "_Long-Cycle" not in properties
    assert properties["Weekly Map"] == ["[[Weekly Map 2027-01-03]]"]
    assert properties["Newsletter"] == ["[[Weekly Newsletter Jan. 03, 2027]]"]
    assert properties["Journals"][0] == "[[Dec 30, 2026]]"


def test_missing_optional_folders_still_emit_deterministic_links():
    listings = _listings(include_weekly=False, include_six_week=False)
    mock_dbx = _mock_dbx(listings)
    start, end = _cycle_160_bounds()
    properties = mod.resolve_weekly_cycle_properties(
        start, end, 160, dbx=mock_dbx, vault_path=VAULT,
        weekly_cycle_entries=listings[WEEKLY_CYCLES],
    )
    assert "_Long-Cycle" not in properties
    assert properties["Weekly Map"] == ["[[Weekly Map 2027-01-03]]"]
    assert properties["Newsletter"] == ["[[Weekly Newsletter Jan. 03, 2027]]"]
    assert properties["_Weekly Health Reviews"] == [
        "[[Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027)]]"
    ]
    assert properties["Previous Cycle"] == [
        "[[Cycle 159 (Dec. 23 - Dec. 29, 2026)]]"
    ]


def test_create_new_cycle_page_end_to_end_yaml_and_body():
    listings = _listings()
    mock_dbx = _mock_dbx(listings)
    with (
        patch(f"{CYCLE_MODULE}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{CYCLE_MODULE}._now", return_value=_dt(2026, 12, 29, 1, 30)),
    ):
        assert cycle_mod.create_new_cycle_page() is True

    mock_dbx.files_upload.assert_called_once()
    args, kwargs = mock_dbx.files_upload.call_args
    assert args[1] == CYCLE_160_PATH
    assert kwargs["mode"].is_add()
    assert not kwargs["mode"].is_overwrite()
    assert kwargs["autorename"] is False
    uploaded = args[0].decode("utf-8")
    assert uploaded.startswith(APPROVED_FRONTMATTER)
    body = uploaded[len(APPROVED_FRONTMATTER):]
    assert body.lstrip("\n").startswith("### Wednesday -")
    assert "Cycle Start Date:" not in body
    for heading in cycle_mod.WEEKLY_CYCLE_DAY_HEADINGS:
        assert heading in body.splitlines()
        assert DAY_SECTION_PATTERN.match(heading)
        assert UPDATES_DAY_SECTION_PATTERN.match(heading)


def test_yaml_frontmatter_does_not_break_weekly_cycle_completed_writer():
    start, end = _cycle_160_bounds()
    content = cycle_mod.build_cycle_content(start, end, 160)
    updated, action = apply_weekly_cycle_entries(
        content,
        [("Ship YAML frontmatter", "[14:30 PM] Ship YAML frontmatter")],
        "### Wednesday -",
    )
    assert action == "inserted"
    assert updated is not None
    assert updated.startswith("---\n")
    wednesday = updated.split("### Wednesday -", 1)[1].split("### Thursday -", 1)[0]
    assert COMPLETED_TASKS_HEADER in wednesday
    assert "Ship YAML frontmatter" in wednesday
    assert "Cycle Start Date: 2026-12-30" in updated.split("### Wednesday -", 1)[0]


def test_yaml_frontmatter_does_not_break_issues_touched_or_updates_writers():
    start, end = _cycle_160_bounds()
    content = cycle_mod.build_cycle_content(start, end, 160)
    uploaded = {}

    def capture_upload(data, path, mode=None):
        uploaded["content"] = data.decode("utf-8")
        uploaded["path"] = path

    mock_dbx = MagicMock()
    mock_dbx.files_get_metadata.return_value = MagicMock()
    mock_dbx.files_upload.side_effect = capture_upload
    response = MagicMock()
    response.content = content.encode("utf-8")
    mock_dbx.files_download.return_value = (None, response)

    issues_mod = "services.obsidian.add_weekly_cycle_issues_touched"
    with (
        patch(f"{issues_mod}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{issues_mod}._find_cycles_folder", return_value=CYCLES),
        patch(f"{issues_mod}._get_current_week_bounds", return_value=(start, end)),
        patch(
            f"{issues_mod}._format_date_range",
            return_value="(Dec. 30 - Jan. 05, 2027)",
        ),
        patch(
            f"{issues_mod}._find_weekly_cycle_file",
            return_value=(CYCLE_160_PATH, CYCLE_160),
        ),
        patch(f"{issues_mod}._get_weekly_cycle_content", return_value=content),
        patch(f"{issues_mod}._get_current_day_name", return_value="Wednesday"),
    ):
        result = upsert_weekly_cycle_issue_touched(
            issue_identifier="GD-1",
            project_name="OS",
            issue_title="YAML",
            status_name="In Progress",
            issue_url="https://linear.app/chapters/issue/gd-1/yaml",
            status_changed=False,
        )
    assert result["success"] is True
    issues_content = uploaded["content"]
    wednesday = issues_content.split("### Wednesday -", 1)[1].split("### Thursday -", 1)[0]
    assert ISSUES_TOUCHED_HEADER in wednesday
    assert "[GD-1]" in wednesday
    assert issues_content.startswith("---\n")

    uploaded.clear()
    updates_mod = "services.obsidian.add_weekly_cycle_updates"
    with (
        patch(f"{updates_mod}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{updates_mod}._find_cycles_folder", return_value=CYCLES),
        patch(f"{updates_mod}._get_current_week_bounds", return_value=(start, end)),
        patch(
            f"{updates_mod}._format_date_range",
            return_value="(Dec. 30 - Jan. 05, 2027)",
        ),
        patch(
            f"{updates_mod}._find_weekly_cycle_file",
            return_value=(CYCLE_160_PATH, CYCLE_160),
        ),
        patch(f"{updates_mod}._get_weekly_cycle_content", return_value=content),
        patch(f"{updates_mod}._get_current_day_name", return_value="Friday"),
    ):
        result = upsert_weekly_cycle_update(
            section_type="initiative",
            url="https://linear.app/chapters/initiative/abc/update",
            parent_name="Centralizing OS",
            content="Shipped the YAML properties",
        )
    assert result["success"] is True
    friday = uploaded["content"].split("### Friday -", 1)[1].split("### Saturday -", 1)[0]
    assert "##### Initiative Updates:" in friday
    assert "Centralizing OS" in friday
    assert uploaded["content"].startswith("---\n")


def test_apply_strips_legacy_plain_text_dates_and_preserves_body():
    legacy = (
        "Cycle Start Date: 2026-12-30\n"
        "Cycle End Date: 2027-01-05\n"
        "\n"
        f"{LEGACY_BODY}"
    )
    start, end = _cycle_160_bounds()
    properties = mod.resolve_weekly_cycle_properties(start, end, 160)
    updated = mod.apply_weekly_cycle_properties(legacy, properties)
    assert updated is not None
    assert updated.startswith(APPROVED_FRONTMATTER[: len("---\nCycle Start Date")])
    assert "Cycle Start Date: 2026-12-30" in updated.split("\n---\n", 1)[0]
    body = updated.split("\n---\n", 1)[1]
    assert "Cycle Start Date:" not in body
    assert "Cycle End Date:" not in body
    assert body.lstrip("\n") == LEGACY_BODY
    assert "### Wednesday -" in body
    assert "### Tuesday -" in body


def test_apply_preserves_extra_yaml_keys_after_managed_order():
    existing = """\
---
Custom Tag: keep-me
Cycle Start Date: 2026-01-01
Notes:
  - leftover
---

### Wednesday -

existing body stays
"""
    start, end = _cycle_160_bounds()
    listings = _listings()
    mock_dbx = _mock_dbx(listings)
    properties = mod.resolve_weekly_cycle_properties(
        start, end, 160, dbx=mock_dbx, vault_path=VAULT,
        weekly_cycle_entries=listings[WEEKLY_CYCLES],
    )
    updated = mod.apply_weekly_cycle_properties(existing, properties)
    assert updated is not None
    yaml_block = updated.split("---\n", 2)[1]
    reloaded = yaml.safe_load(yaml_block)
    assert reloaded["Custom Tag"] == "keep-me"
    assert reloaded["Notes"] == ["leftover"]
    assert reloaded["Cycle Start Date"] == datetime(2026, 12, 30).date()
    keys = _key_order("---\n" + yaml_block)
    managed_present = [key for key in mod.MANAGED_PROPERTY_KEYS if key in properties]
    assert keys[: len(managed_present)] == managed_present
    assert keys[len(managed_present):] == ["Custom Tag", "Notes"]
    assert "existing body stays" in updated.split("\n---\n", 1)[1]


def test_update_weekly_cycle_properties_uses_update_mode_not_overwrite():
    listings = _listings(cycle_files=[
        _file(CYCLE_159, f"{WEEKLY_CYCLES}/{CYCLE_159}"),
        _file(CYCLE_160, CYCLE_160_PATH),
    ])
    legacy = (
        "Cycle Start Date: 2026-12-30\n"
        "Cycle End Date: 2027-01-05\n\n"
        f"{LEGACY_BODY}"
    )
    mock_dbx = _mock_dbx(listings, download_content=legacy)
    with patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx):
        assert mod.update_weekly_cycle_properties(
            target_date=datetime(2026, 12, 30)
        ) is True

    mock_dbx.files_upload.assert_called_once()
    args, kwargs = mock_dbx.files_upload.call_args
    assert args[1] == CYCLE_160_PATH
    assert kwargs["mode"].is_update()
    assert kwargs["mode"].get_update() == "aaaaaaaaaaaaaaaa"
    assert not kwargs["mode"].is_overwrite()
    assert kwargs["autorename"] is False
    uploaded = args[0].decode("utf-8")
    assert uploaded.startswith("---\n")
    assert "Cycle Start Date: 2026-12-30" in uploaded
    assert uploaded.split("\n---\n", 1)[1].lstrip("\n").startswith("### Wednesday -")


def test_update_weekly_cycle_properties_dry_run_does_not_upload():
    listings = _listings(cycle_files=[
        _file(CYCLE_159, f"{WEEKLY_CYCLES}/{CYCLE_159}"),
        _file(CYCLE_160, CYCLE_160_PATH),
    ])
    mock_dbx = _mock_dbx(
        listings,
        download_content=f"---\nCustom: yes\n---\n\n{LEGACY_BODY}",
    )
    with patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx):
        assert mod.update_weekly_cycle_properties(
            target_date=datetime(2026, 12, 31),
            dry_run=True,
        ) is True
    mock_dbx.files_upload.assert_not_called()
    mock_dbx.files_download.assert_called()
