"""Daily Action hub-section walks must ignore `##` / `###` inside update bodies.

Linear Initiative/Project Update bodies now contain markdown headings
(`## Previous Day's Wins`, `### Zeitgeist`, etc.). Treating any `#` line as
the end of `### Initiative Updates:` used to wedge Todoist / Issues Touched
into the middle of the entry. A later webhook re-upsert then deleted only
down to that wedged header and left the old body orphaned below it.
"""

import os
import sys
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytz

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DROPBOX_OBSIDIAN_VAULT_PATH", "/test/vault")
os.environ.setdefault("DROPBOX_ACCESS_KEY", "test-key")
os.environ.setdefault("DROPBOX_ACCESS_SECRET", "test-secret")
os.environ.setdefault("DROPBOX_REFRESH_TOKEN", "test-refresh")
os.environ.setdefault("SYSTEM_TIMEZONE", "US/Eastern")

from services.obsidian.add_daily_action_issues_touched import (
    ISSUES_TOUCHED_HEADER,
    _find_issues_touched_insert_position,
    upsert_daily_action_issue_touched,
)
from services.obsidian.add_daily_action_updates import (
    INITIATIVE_UPDATES_HEADER,
    PROJECT_UPDATES_HEADER,
    upsert_daily_action_update,
)
from services.obsidian.add_manus_task import DAILY_ACTION_HEADER, _upsert_daily_action_manus
from services.obsidian.add_todoist_completed import (
    TODOIST_COMPLETED_HEADER,
    _find_daily_review_end_line,
    _find_todoist_insert_position,
    _parse_yaml_frontmatter,
    apply_todoist_entries,
    format_todoist_log_entry,
)
from services.obsidian.utils.template_boundary import (
    HUB_UPDATES_SLOT,
    is_daily_action_hub_section_header,
    is_daily_action_section_boundary,
)

DA_PATH = "/test/vault/_Daily/_Daily-Action/DA 2026-12-20.md"
UPDATE_URL = "https://linear.app/chapters/initiativeUpdate/upd-heading-body"
PROJECT_UPDATE_URL = "https://linear.app/chapters/projectUpdate/upd-project-headings"
TZ = pytz.timezone("US/Eastern")
LOGGED_AT = TZ.localize(datetime(2026, 12, 20, 14, 30))

BODY_HEADINGS = [
    "## Previous Day's Wins",
    "## In-progress",
    "## Follow-ups",
    "## Summary",
    "## By initiative",
    "### Zeitgeist",
]

UPDATE_BODY = """## Previous Day's Wins
- Shipped the scanner fix

## In-progress
- Daily Action layout

## Follow-ups
- Review the PR

## Summary
Wrapped the day.

## By initiative
- Hub OS

### Zeitgeist
- Signal from the field
"""

NOTE_WITH_HEADING_UPDATE = f"""---
date: 2026-12-20
---

Daily Review:
- ok
---

{INITIATIVE_UPDATES_HEADER}
[09:00] - [[Hub OS]] ([link]({UPDATE_URL})):
## Previous Day's Wins
- Shipped the scanner fix
## In-progress
- Daily Action layout
## Follow-ups
- Review the PR
## Summary
Wrapped the day.
## By initiative
- Hub OS
### Zeitgeist
- Signal from the field

{HUB_UPDATES_SLOT}
"""

NOTE_WITH_HEADING_UPDATE_AND_PROJECT = f"""---
date: 2026-12-20
---

Daily Review:
- ok
---

{INITIATIVE_UPDATES_HEADER}
[09:00] - [[Hub OS]] ([link]({UPDATE_URL})):
## Previous Day's Wins
- Shipped the scanner fix
## In-progress
- Daily Action layout
### Zeitgeist
- Signal from the field

{PROJECT_UPDATES_HEADER}
[10:00] - [[Centralizing OS]] ([link]({PROJECT_UPDATE_URL})):
## Previous Day's Wins
- Project win
## Follow-ups
- Ping design

{HUB_UPDATES_SLOT}
"""


def _todoist_entries(*contents: str):
    return [
        (content, format_todoist_log_entry(content, LOGGED_AT))
        for content in contents
    ]


def _mock_writer(file_content: str):
    uploaded = {}
    mock_dbx = MagicMock()
    metadata = MagicMock()
    metadata.rev = "aaaaaaaaaaaaaaaa"
    metadata.path_display = DA_PATH
    response = MagicMock()
    response.content = file_content.encode("utf-8")
    mock_dbx.files_download.return_value = (metadata, response)

    def capture_upload(data, path, mode=None, autorename=None):
        uploaded["content"] = data.decode("utf-8")
        uploaded["mode"] = mode

    mock_dbx.files_upload.side_effect = capture_upload
    return mock_dbx, uploaded


def _patch_module(module: str, mock_dbx):
    return (
        patch(f"{module}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{module}._find_daily_folder", return_value="/test/vault/_Daily"),
        patch(
            f"{module}._find_daily_action_folder",
            return_value="/test/vault/_Daily/_Daily-Action",
        ),
        patch(f"{module}._get_today_daily_action_path", return_value=DA_PATH),
    )


def _run_linear_update(file_content: str, **kwargs):
    mock_dbx, uploaded = _mock_writer(file_content)
    patches = _patch_module("services.obsidian.add_daily_action_updates", mock_dbx)
    with patches[0], patches[1], patches[2], patches[3]:
        result = upsert_daily_action_update(**kwargs)
    return result, uploaded


def _run_issues_touched(file_content: str, **kwargs):
    mock_dbx, uploaded = _mock_writer(file_content)
    patches = _patch_module(
        "services.obsidian.add_daily_action_issues_touched", mock_dbx
    )
    with patches[0], patches[1], patches[2], patches[3]:
        result = upsert_daily_action_issue_touched(**kwargs)
    return result, uploaded


def _run_manus(file_content: str):
    mock_dbx, uploaded = _mock_writer(file_content)
    patches = _patch_module("services.obsidian.add_manus_task", mock_dbx)
    with patches[0], patches[1], patches[2], patches[3]:
        result = _upsert_daily_action_manus(
            "abc123", "Heading boundary task", "https://manus.im/app/abc123"
        )
    return result, uploaded


def _hub_area(content: str) -> str:
    """Webhook region above the hub-slot (or Main Thread if no slot)."""
    if HUB_UPDATES_SLOT in content:
        return content.split(HUB_UPDATES_SLOT, 1)[0]
    if "#### Main Thread" in content:
        return content.split("#### Main Thread", 1)[0]
    return content


def _assert_body_stays_in_initiative(content: str) -> None:
    hub = _hub_area(content)
    initiative_at = hub.index(INITIATIVE_UPDATES_HEADER)
    later_headers = [
        h
        for h in (
            PROJECT_UPDATES_HEADER,
            TODOIST_COMPLETED_HEADER,
            ISSUES_TOUCHED_HEADER,
            DAILY_ACTION_HEADER,
        )
        if h in hub[initiative_at + len(INITIATIVE_UPDATES_HEADER) :]
    ]
    section_end = len(hub)
    for header in later_headers:
        section_end = min(hub.index(header), section_end)
    initiative_section = hub[initiative_at:section_end]
    after_initiative = hub[section_end:]
    for heading in BODY_HEADINGS:
        assert heading in initiative_section, f"{heading} missing from Initiative Updates"
        assert heading not in after_initiative, f"{heading} leaked out of Initiative Updates"
    assert UPDATE_URL in initiative_section
    assert hub.count(UPDATE_URL) == 1
    for heading in BODY_HEADINGS:
        assert hub.count(heading) == 1, f"orphaned/duplicate {heading} in hub area"


def _assert_order(*headers_in_content_and_name):
    content = headers_in_content_and_name[0]
    names = headers_in_content_and_name[1:]
    positions = [content.index(name) for name in names]
    assert positions == sorted(positions), f"expected order {names}, got indexes {positions}"


# --- Helper unit tests ---


def test_hub_section_header_matches_known_headers_only():
    assert is_daily_action_hub_section_header("### Initiative Updates:")
    assert is_daily_action_hub_section_header("  ### Project Updates:  ")
    assert is_daily_action_hub_section_header("### Completed Tasks on Todoist:")
    assert is_daily_action_hub_section_header("### Linear Issues Touched:")
    assert is_daily_action_hub_section_header("### Manus Tasks:")
    assert is_daily_action_hub_section_header("Daily Review:")
    assert is_daily_action_hub_section_header("## Daily Review")
    assert is_daily_action_hub_section_header("## Daily Review:")
    assert not is_daily_action_hub_section_header("## Previous Day's Wins")
    assert not is_daily_action_hub_section_header("## In-progress")
    assert not is_daily_action_hub_section_header("## Follow-ups")
    assert not is_daily_action_hub_section_header("## Summary")
    assert not is_daily_action_hub_section_header("## By initiative")
    assert not is_daily_action_hub_section_header("### Zeitgeist")
    assert not is_daily_action_hub_section_header("#### Main Thread (Oct 14, 2026 4:00 PM PT)")
    assert not is_daily_action_hub_section_header("##### Hub OS")
    assert not is_daily_action_hub_section_header("- ## not a heading")


def test_section_boundary_includes_hub_headers_divider_and_slots():
    assert is_daily_action_section_boundary("### Initiative Updates:")
    assert is_daily_action_section_boundary("---")
    assert is_daily_action_section_boundary(HUB_UPDATES_SLOT)
    assert is_daily_action_section_boundary("#### Main Thread (Oct 14, 2026 4:00 PM PT)")
    assert is_daily_action_section_boundary("Vision Objective 1:")
    assert not is_daily_action_section_boundary("## Previous Day's Wins")
    assert not is_daily_action_section_boundary("### Zeitgeist")
    assert not is_daily_action_section_boundary("[09:00] - [[Hub OS]] ([link](https://linear.app/x)):")


def _body_lines(note: str) -> tuple[list[str], int]:
    _yaml, main = _parse_yaml_frontmatter(note)
    lines = main.split("\n")
    daily_review_end = _find_daily_review_end_line(main) or 0
    return lines, daily_review_end


def test_todoist_insert_position_skips_body_headings():
    body, daily_review_end = _body_lines(NOTE_WITH_HEADING_UPDATE)
    pos = _find_todoist_insert_position(body, daily_review_end)
    wins = next(i for i, line in enumerate(body) if line.strip() == "## Previous Day's Wins")
    zeitgeist = next(i for i, line in enumerate(body) if line.strip() == "### Zeitgeist")
    hub = next(i for i, line in enumerate(body) if line.strip() == HUB_UPDATES_SLOT)
    assert pos > wins
    assert pos > zeitgeist
    assert pos == hub


def test_issues_touched_insert_position_skips_body_headings_without_todoist():
    body, daily_review_end = _body_lines(NOTE_WITH_HEADING_UPDATE)
    pos = _find_issues_touched_insert_position(body, daily_review_end)
    zeitgeist = next(i for i, line in enumerate(body) if line.strip() == "### Zeitgeist")
    hub = next(i for i, line in enumerate(body) if line.strip() == HUB_UPDATES_SLOT)
    assert pos > zeitgeist
    assert pos == hub


def test_issues_touched_insert_position_after_todoist_when_body_has_headings():
    note, _action = apply_todoist_entries(
        NOTE_WITH_HEADING_UPDATE, _todoist_entries("Ship the heading fix")
    )
    assert note is not None
    body, daily_review_end = _body_lines(note)
    pos = _find_issues_touched_insert_position(body, daily_review_end)
    todoist = next(i for i, line in enumerate(body) if line.strip() == TODOIST_COMPLETED_HEADER)
    hub = next(i for i, line in enumerate(body) if line.strip() == HUB_UPDATES_SLOT)
    assert pos > todoist
    assert pos == hub


# --- Writer integration ---


def test_todoist_inserts_after_full_initiative_body_with_headings():
    updated, action = apply_todoist_entries(
        NOTE_WITH_HEADING_UPDATE, _todoist_entries("Ship the heading fix")
    )
    assert action == "inserted"
    assert updated is not None
    _assert_body_stays_in_initiative(updated)
    _assert_order(
        updated,
        INITIATIVE_UPDATES_HEADER,
        "## Previous Day's Wins",
        "### Zeitgeist",
        TODOIST_COMPLETED_HEADER,
        HUB_UPDATES_SLOT,
    )
    todoist_block = updated.split(TODOIST_COMPLETED_HEADER, 1)[1].split(HUB_UPDATES_SLOT, 1)[0]
    assert "Ship the heading fix" in todoist_block
    for heading in BODY_HEADINGS:
        assert heading not in todoist_block


def test_todoist_inserts_after_project_body_with_headings():
    updated, action = apply_todoist_entries(
        NOTE_WITH_HEADING_UPDATE_AND_PROJECT, _todoist_entries("After project")
    )
    assert action == "inserted"
    _assert_order(
        updated,
        INITIATIVE_UPDATES_HEADER,
        PROJECT_UPDATES_HEADER,
        "## Follow-ups",
        TODOIST_COMPLETED_HEADER,
        HUB_UPDATES_SLOT,
    )
    project_to_todoist = updated.split(PROJECT_UPDATES_HEADER, 1)[1].split(
        TODOIST_COMPLETED_HEADER, 1
    )[0]
    assert "## Previous Day's Wins" in project_to_todoist
    assert "## Follow-ups" in project_to_todoist
    assert "After project" not in project_to_todoist


def test_issues_touched_inserts_after_heading_body_without_todoist():
    result, uploaded = _run_issues_touched(
        NOTE_WITH_HEADING_UPDATE,
        issue_identifier="GD-328",
        project_name="Centralizing OS",
        issue_title="Heading boundary",
        status_name="In Progress",
        issue_url="https://linear.app/chapters/issue/gd-328/heading-boundary",
        status_changed=False,
    )
    assert result["success"] is True
    content = uploaded["content"]
    _assert_body_stays_in_initiative(content)
    _assert_order(
        content,
        INITIATIVE_UPDATES_HEADER,
        "### Zeitgeist",
        ISSUES_TOUCHED_HEADER,
        HUB_UPDATES_SLOT,
    )
    assert "[GD-328]" in content.split(ISSUES_TOUCHED_HEADER, 1)[1]


def test_issues_touched_inserts_after_todoist_when_body_has_headings():
    with_todoist, action = apply_todoist_entries(
        NOTE_WITH_HEADING_UPDATE, _todoist_entries("Ship the heading fix")
    )
    assert action == "inserted"
    result, uploaded = _run_issues_touched(
        with_todoist,
        issue_identifier="GD-328",
        project_name="Centralizing OS",
        issue_title="Heading boundary",
        status_name="In Progress",
        issue_url="https://linear.app/chapters/issue/gd-328/heading-boundary",
        status_changed=False,
    )
    assert result["success"] is True
    content = uploaded["content"]
    _assert_body_stays_in_initiative(content)
    _assert_order(
        content,
        INITIATIVE_UPDATES_HEADER,
        "### Zeitgeist",
        TODOIST_COMPLETED_HEADER,
        ISSUES_TOUCHED_HEADER,
        HUB_UPDATES_SLOT,
    )


def test_manus_lands_after_full_heading_body():
    result, uploaded = _run_manus(NOTE_WITH_HEADING_UPDATE)
    assert result["success"] is True
    content = uploaded["content"]
    _assert_body_stays_in_initiative(content)
    _assert_order(
        content,
        INITIATIVE_UPDATES_HEADER,
        "### Zeitgeist",
        DAILY_ACTION_HEADER,
        HUB_UPDATES_SLOT,
    )


def test_reupsert_same_url_after_todoist_and_issues_leaves_no_orphans():
    with_todoist, action = apply_todoist_entries(
        NOTE_WITH_HEADING_UPDATE, _todoist_entries("Ship the heading fix")
    )
    assert action == "inserted"
    issues_result, uploaded = _run_issues_touched(
        with_todoist,
        issue_identifier="GD-328",
        project_name="Centralizing OS",
        issue_title="Heading boundary",
        status_name="In Progress",
        issue_url="https://linear.app/chapters/issue/gd-328/heading-boundary",
        status_changed=False,
    )
    assert issues_result["success"] is True
    note = uploaded["content"]

    result, uploaded = _run_linear_update(
        note,
        section_type="initiative",
        url=UPDATE_URL,
        parent_name="Hub OS",
        content=UPDATE_BODY,
    )
    assert result["success"] is True
    assert result["action"] == "updated"
    content = uploaded["content"]

    _assert_body_stays_in_initiative(content)
    _assert_order(
        content,
        INITIATIVE_UPDATES_HEADER,
        "## Previous Day's Wins",
        "### Zeitgeist",
        TODOIST_COMPLETED_HEADER,
        ISSUES_TOUCHED_HEADER,
        HUB_UPDATES_SLOT,
    )
    assert content.count(INITIATIVE_UPDATES_HEADER) == 1
    assert content.count(TODOIST_COMPLETED_HEADER) == 1
    assert content.count(ISSUES_TOUCHED_HEADER) == 1
    assert content.count("[09:00] - [[Hub OS]]") == 0  # old timestamped header replaced
    assert content.count(UPDATE_URL) == 1
    assert "[[Hub OS]] ([link](" + UPDATE_URL + ")):" in content
    todoist_block = content.split(TODOIST_COMPLETED_HEADER, 1)[1]
    for heading in BODY_HEADINGS:
        assert heading not in todoist_block, f"orphaned {heading} below Todoist"


def test_append_second_initiative_update_keeps_heading_body_intact():
    second_url = "https://linear.app/chapters/initiativeUpdate/upd-second"
    result, uploaded = _run_linear_update(
        NOTE_WITH_HEADING_UPDATE,
        section_type="initiative",
        url=second_url,
        parent_name="Zeitgeist",
        content="## By initiative\n- Another thread\n### Zeitgeist\n- More signal",
    )
    assert result["success"] is True
    assert result["action"] == "inserted"
    content = uploaded["content"]
    _assert_order(
        content,
        INITIATIVE_UPDATES_HEADER,
        UPDATE_URL,
        second_url,
        HUB_UPDATES_SLOT,
    )
    assert content.count("### Zeitgeist") == 2
    assert content.count(UPDATE_URL) == 1
    assert content.count(second_url) == 1
    assert TODOIST_COMPLETED_HEADER not in content


def test_linear_update_does_not_stop_entry_on_body_headings_when_replacing():
    """Replacing an entry whose body has `##` / `###` must delete the whole block."""
    result, uploaded = _run_linear_update(
        NOTE_WITH_HEADING_UPDATE,
        section_type="initiative",
        url=UPDATE_URL,
        parent_name="Hub OS",
        content="## Previous Day's Wins\n- Revised win\n### Zeitgeist\n- Revised signal",
    )
    assert result["action"] == "updated"
    content = uploaded["content"]
    assert "Shipped the scanner fix" not in content
    assert "Signal from the field" not in content
    assert "Revised win" in content
    assert "Revised signal" in content
    _assert_order(
        content,
        INITIATIVE_UPDATES_HEADER,
        "## Previous Day's Wins",
        "### Zeitgeist",
        HUB_UPDATES_SLOT,
    )
    assert content.count("## Previous Day's Wins") == 1
    assert content.count("### Zeitgeist") == 1
