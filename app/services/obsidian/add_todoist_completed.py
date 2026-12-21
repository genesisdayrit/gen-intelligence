"""Dropbox helper for writing completed Todoist tasks to Daily Action notes."""

import os
import re
from datetime import datetime

import dropbox
import pytz
from dotenv import load_dotenv

from services.obsidian.utils.date_helpers import get_effective_date
from services.obsidian.utils.dedup_helpers import extract_task_contents_from_section, is_task_duplicate
from services.obsidian.utils.dropbox_rev_safe import update_with_retry
from services.dropbox.client import get_dropbox_client as _get_dropbox_client
from services.obsidian.utils.template_boundary import (
    fallback_webhook_insert_index,
    is_daily_action_section_boundary,
    is_mindfold_appended_marker,
    is_template_boundary,
)

load_dotenv()


# Timezone
timezone_str = os.getenv("SYSTEM_TIMEZONE", "US/Eastern")

TODOIST_COMPLETED_HEADER = "### Completed Tasks on Todoist:"
LOG_ENTRY_PATTERN = re.compile(r'^\[\d{2}:\d{2}')

# Related section headers that should come before Todoist
INITIATIVE_UPDATES_HEADER = "### Initiative Updates:"
PROJECT_UPDATES_HEADER = "### Project Updates:"
ISSUES_TOUCHED_HEADER = "### Linear Issues Touched:"

# Template boundary detection lives in
# `services.obsidian.utils.template_boundary`.



def _find_daily_folder(dbx: dropbox.Dropbox, vault_path: str) -> str:
    """Find folder ending with '_Daily' in the vault."""
    result = dbx.files_list_folder(vault_path)

    while True:
        for entry in result.entries:
            if isinstance(entry, dropbox.files.FolderMetadata) and entry.name.endswith("_Daily"):
                return entry.path_lower

        if not result.has_more:
            break
        result = dbx.files_list_folder_continue(result.cursor)

    raise FileNotFoundError("Could not find '_Daily' folder in Dropbox")


def _find_daily_action_folder(dbx: dropbox.Dropbox, daily_folder_path: str) -> str:
    """Find folder ending with '_Daily-Action' in the daily folder."""
    result = dbx.files_list_folder(daily_folder_path)

    while True:
        for entry in result.entries:
            if isinstance(entry, dropbox.files.FolderMetadata) and entry.name.endswith("_Daily-Action"):
                return entry.path_lower

        if not result.has_more:
            break
        result = dbx.files_list_folder_continue(result.cursor)

    raise FileNotFoundError("Could not find '_Daily-Action' folder in Dropbox")


def _get_today_daily_action_path(daily_action_folder_path: str, target_dt: datetime | None = None) -> str:
    """Get file path for the target date's Daily Action.

    Uses a 3-hour buffer: tasks completed between midnight and 3am
    are logged to the previous day's file.

    Args:
        daily_action_folder_path: Dropbox path to the Daily Action folder
        target_dt: Optional timezone-aware datetime to use instead of now
    """
    system_tz = pytz.timezone(timezone_str)
    if target_dt is not None:
        now = target_dt.astimezone(system_tz)
    else:
        now = datetime.now(system_tz)
    effective_date = get_effective_date(now)
    formatted_date = effective_date.strftime('%Y-%m-%d')
    return f"{daily_action_folder_path}/DA {formatted_date}.md"


def _get_daily_action_content(dbx: dropbox.Dropbox, file_path: str) -> str:
    """Fetch Daily Action content from Dropbox."""
    try:
        _, response = dbx.files_download(file_path)
        return response.content.decode('utf-8')
    except dropbox.exceptions.ApiError as e:
        if isinstance(e.error, dropbox.files.DownloadError):
            raise FileNotFoundError(f"Daily Action not found: {file_path}")
        raise


def _parse_yaml_frontmatter(content: str) -> tuple[str, str]:
    """Parse YAML frontmatter from markdown content.

    Returns a tuple of (yaml_section, main_content).
    """
    if not content.startswith('---\n'):
        return "", content

    lines = content.split('\n')
    yaml_end_index = -1

    for i, line in enumerate(lines[1:], 1):
        if line.strip() == '---':
            yaml_end_index = i
            break

    if yaml_end_index == -1:
        return "", content

    yaml_lines = lines[:yaml_end_index + 1]
    yaml_section = '\n'.join(yaml_lines) + '\n\n'

    main_content_lines = lines[yaml_end_index + 1:]
    main_content = '\n'.join(main_content_lines)
    main_content = main_content.lstrip('\n')

    return yaml_section, main_content


def _find_daily_review_end_line(content: str) -> int | None:
    """Find the line index after Daily Review's ending '---'.

    Returns the line index right after the '---' line, or None if not found.
    """
    lines = content.split('\n')
    in_daily_review = False

    for i, line in enumerate(lines):
        if 'Daily Review:' in line:
            in_daily_review = True

        if in_daily_review and line.strip() == '---':
            # Found the ending separator, return the next line index
            return i + 1

    return None


def _find_todoist_insert_position(lines: list[str], daily_review_end_line: int) -> int:
    """Find the correct line index to insert the Todoist section.

    The Todoist section should be inserted:
    1. After Project Updates section (if exists)
    2. After Initiative Updates section (if exists)
    3. Before Linear Issues Touched section (if exists)
    4. Before Template Boundary (Vision Objective 1:, legacy notes)
    5. After Daily Review if present and no other sections exist
    6. After the template's trailing `---` / EOF (current notes)

    Returns the line index where Todoist section should be inserted.
    """
    # Find positions of relevant sections
    initiative_end = None
    project_end = None
    issues_touched_line = None
    template_boundary_line = None

    in_initiative = False
    in_project = False

    for i, line in enumerate(lines):
        if i < daily_review_end_line:
            continue
        if is_mindfold_appended_marker(line):
            break

        stripped = line.strip()

        # Check for section headers
        if stripped == INITIATIVE_UPDATES_HEADER:
            in_initiative = True
            in_project = False
            continue
        elif stripped == PROJECT_UPDATES_HEADER:
            in_project = True
            in_initiative = False
            # Mark end of initiative section
            if initiative_end is None and any(INITIATIVE_UPDATES_HEADER in lines[j] for j in range(daily_review_end_line, i)):
                initiative_end = i
            continue
        elif stripped == ISSUES_TOUCHED_HEADER:
            if in_initiative:
                initiative_end = i
                in_initiative = False
            if in_project:
                project_end = i
                in_project = False
            issues_touched_line = i
            continue
        elif is_daily_action_section_boundary(line):
            # Next hub section, hub-slot, Main Thread, `---`, or template —
            # not arbitrary `##` / `###` headings inside an update body.
            if in_initiative:
                initiative_end = i
                in_initiative = False
            if in_project:
                project_end = i
                in_project = False

        # Check for template boundary
        if is_template_boundary(line):
            template_boundary_line = i
            if in_initiative:
                initiative_end = i
            if in_project:
                project_end = i
            break

    # If we're still in a section at end of file
    if in_initiative and initiative_end is None:
        initiative_end = len(lines)
    if in_project and project_end is None:
        project_end = len(lines)

    # Priority: after Project > after Initiative > before Issues Touched >
    # before Vision Objective (legacy) > after Daily Review (legacy) >
    # after template `---` / EOF (current notes).
    if project_end is not None:
        return project_end
    elif initiative_end is not None:
        return initiative_end
    elif issues_touched_line is not None:
        return issues_touched_line
    else:
        return fallback_webhook_insert_index(
            lines, daily_review_end_line, template_boundary_line
        )


def format_todoist_log_entry(task_content: str, logged_at: datetime) -> str:
    """Format a Daily Action Todoist line. Keep ``%H:%M %p`` as today."""
    return f"[{logged_at.strftime('%H:%M %p')}] {task_content}"


def apply_todoist_entries(
    content: str,
    entries: list[tuple[str, str]],
) -> tuple[str | None, str]:
    """Insert timestamped Todoist lines into Daily Action content.

    ``entries`` is ``(task_content, log_entry)`` in enqueue order. Dedup and
    section placement match the single-task writer: append after existing
    log lines in ``### Completed Tasks on Todoist:``, or create that section
    with the same insert-position rules as today.

    Returns ``(updated_or_none, "inserted"|"skipped")``.
    """
    if not entries:
        return None, "skipped"

    existing_tasks = extract_task_contents_from_section(content, TODOIST_COMPLETED_HEADER)
    to_insert: list[str] = []
    for task_content, log_entry in entries:
        if is_task_duplicate(task_content, existing_tasks):
            continue
        existing_tasks.add(task_content.strip())
        to_insert.append(log_entry)
    if not to_insert:
        return None, "skipped"

    yaml_section, main_content = _parse_yaml_frontmatter(content)
    lines = main_content.split('\n')

    daily_review_end_line = _find_daily_review_end_line(main_content)
    if daily_review_end_line is None:
        daily_review_end_line = 0

    if TODOIST_COMPLETED_HEADER in main_content:
        section_found = False
        insert_index = None

        for i, line in enumerate(lines):
            if line.strip() == TODOIST_COMPLETED_HEADER:
                section_found = True
                insert_index = i + 1
                continue

            if section_found:
                if LOG_ENTRY_PATTERN.match(line):
                    insert_index = i + 1
                elif line.strip() == '':
                    continue
                else:
                    break

        if insert_index is not None:
            for offset, log_entry in enumerate(to_insert):
                lines.insert(insert_index + offset, log_entry)
    else:
        insert_pos = _find_todoist_insert_position(lines, daily_review_end_line)

        new_lines = []
        if insert_pos > 0 and lines[insert_pos - 1].strip() != '':
            new_lines.append('')
        new_lines.append(TODOIST_COMPLETED_HEADER)
        new_lines.extend(to_insert)
        if insert_pos < len(lines) and lines[insert_pos].strip() != '':
            new_lines.append('')

        for j, new_line in enumerate(new_lines):
            lines.insert(insert_pos + j, new_line)

    return yaml_section + '\n'.join(lines), "inserted"


def _logged_at_for_task(
    logged_at: datetime | None,
    target_dt: datetime | None,
    system_tz,
) -> datetime:
    if logged_at is not None:
        return logged_at.astimezone(system_tz) if logged_at.tzinfo else system_tz.localize(logged_at)
    if target_dt is not None:
        return target_dt.astimezone(system_tz)
    return datetime.now(system_tz)


def append_todoist_completed_many(
    tasks: list[tuple[str, datetime | None]],
    target_dt: datetime | None = None,
) -> None:
    """Add completed tasks to Daily Action in one rev-safe Dropbox update.

    Args:
        tasks: ``(task_content, logged_at)`` pairs. ``logged_at`` None uses
               ``target_dt`` or now for the ``[HH:MM AM/PM]`` stamp.
        target_dt: Optional timezone-aware datetime for file routing.
                   When None, uses datetime.now() (real-time webhook behavior).
    """
    if not tasks:
        return

    vault_path = os.getenv('DROPBOX_OBSIDIAN_VAULT_PATH')
    if not vault_path:
        raise EnvironmentError("DROPBOX_OBSIDIAN_VAULT_PATH not set")

    dbx = _get_dropbox_client()
    daily_folder = _find_daily_folder(dbx, vault_path)
    daily_action_folder = _find_daily_action_folder(dbx, daily_folder)
    file_path = _get_today_daily_action_path(daily_action_folder, target_dt)

    system_tz = pytz.timezone(timezone_str)
    entries = [
        (
            task_content,
            format_todoist_log_entry(
                task_content,
                _logged_at_for_task(logged_at, target_dt, system_tz),
            ),
        )
        for task_content, logged_at in tasks
    ]

    def apply_todoist(content: str):
        return apply_todoist_entries(content, entries)

    defer = [
        {
            "source": "todoist",
            "kind": "completed",
            "payload_ref": task_content,
            "target": file_path,
            "payload": {"task_content": task_content},
        }
        for task_content, _logged_at in tasks
    ]
    status, _action, _updated = update_with_retry(
        dbx,
        file_path,
        apply_todoist,
        defer=defer,
    )
    if status == "missing":
        raise FileNotFoundError(f"Daily Action not found: {file_path}")
    if status == "error":
        raise ValueError(f"No Dropbox rev on download for {file_path}")


def append_todoist_completed(task_content: str, target_dt: datetime | None = None) -> None:
    """Add a completed task to the Todoist section in Daily Action.

    Creates the section if it doesn't exist.
    Positions section after Initiative/Project Updates if present,
    before Vision Objectives (legacy), otherwise after Daily Review
    (legacy) or after the template's trailing `---` / EOF.

    Args:
        task_content: The task text to add
        target_dt: Optional timezone-aware datetime for file routing and timestamp.
                   When None, uses datetime.now() (real-time webhook behavior).
    """
    append_todoist_completed_many([(task_content, target_dt)], target_dt)
