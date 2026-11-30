"""Dropbox helper for writing completed tasks to Weekly Cycle notes."""

import os
import re
from datetime import datetime, timedelta

import dropbox
import pytz
from dotenv import load_dotenv

from services.obsidian.utils.date_helpers import get_effective_date
from services.obsidian.utils.dedup_helpers import extract_task_contents_from_section, is_task_duplicate
from services.obsidian.utils.dropbox_rev_safe import update_with_retry
from services.dropbox.client import get_dropbox_client as _get_dropbox_client

load_dotenv()


# Timezone
timezone_str = os.getenv("SYSTEM_TIMEZONE", "US/Eastern")

# Day section pattern: ### Wednesday -
DAY_SECTION_PATTERN = re.compile(r'^### (Wednesday|Thursday|Friday|Saturday|Sunday|Monday|Tuesday) -', re.MULTILINE)
LOG_ENTRY_PATTERN = re.compile(r'^\[\d{2}:\d{2}')
COMPLETED_TASKS_HEADER = "##### Completed Tasks:"



def _find_cycles_folder(dbx: dropbox.Dropbox, vault_path: str) -> str:
    """Find folder ending with '_Cycles' in the vault."""
    result = dbx.files_list_folder(vault_path)

    while True:
        for entry in result.entries:
            if isinstance(entry, dropbox.files.FolderMetadata) and entry.name.endswith("_Cycles"):
                return entry.path_lower

        if not result.has_more:
            break
        result = dbx.files_list_folder_continue(result.cursor)

    raise FileNotFoundError("Could not find '_Cycles' folder in Dropbox")


def _get_current_week_bounds(tz, target_dt: datetime | None = None) -> tuple[datetime, datetime]:
    """Calculate the Wednesday-Tuesday bounds for a weekly cycle.

    Uses a 3-hour buffer: tasks between midnight and 3am count as the previous day.

    Args:
        tz: Timezone for date calculations
        target_dt: Optional timezone-aware datetime to use instead of now
    """
    if target_dt is not None:
        now = target_dt.astimezone(tz)
    else:
        now = datetime.now(tz)
    effective_now = get_effective_date(now)

    # Wednesday is weekday 2 (Monday=0, Tuesday=1, Wednesday=2, ...)
    # Calculate days since the most recent Wednesday (including today if it's Wednesday)
    days_since_wednesday = (effective_now.weekday() - 2) % 7

    cycle_start = effective_now - timedelta(days=days_since_wednesday)
    cycle_end = cycle_start + timedelta(days=6)  # Tuesday

    return cycle_start, cycle_end


def _format_date_range(cycle_start: datetime, cycle_end: datetime) -> str:
    """Format the date range string to match file naming convention.

    Format: (Jan. 07 - Jan. 13, 2026)
    """
    start_str = f"{cycle_start.strftime('%b')}. {cycle_start.strftime('%d')}"
    end_str = f"{cycle_end.strftime('%b')}. {cycle_end.strftime('%d')}, {cycle_end.strftime('%Y')}"

    return f"({start_str} - {end_str})"


def _find_weekly_cycle_file(dbx: dropbox.Dropbox, weekly_cycles_folder_path: str, date_range: str) -> tuple[str, str]:
    """Find the weekly cycle file matching the given date range."""
    result = dbx.files_list_folder(weekly_cycles_folder_path)

    while True:
        for entry in result.entries:
            if isinstance(entry, dropbox.files.FileMetadata) and date_range in entry.name:
                return entry.path_display, entry.name

        if not result.has_more:
            break
        result = dbx.files_list_folder_continue(result.cursor)

    raise FileNotFoundError(f"Could not find weekly cycle file for date range: {date_range}")


def _get_current_day_name(tz, target_dt: datetime | None = None) -> str:
    """Get the effective day of week name.

    Uses a 3-hour buffer: midnight-3am counts as the previous day.

    Args:
        tz: Timezone for date calculations
        target_dt: Optional timezone-aware datetime to use instead of now
    """
    if target_dt is not None:
        now = target_dt.astimezone(tz)
    else:
        now = datetime.now(tz)
    effective_now = get_effective_date(now)
    return effective_now.strftime('%A')  # Returns "Wednesday", "Thursday", etc.


def format_weekly_cycle_log_entry(task_content: str, logged_at: datetime) -> str:
    """Format a Weekly Cycle completed-task line. Keep ``%H:%M %p`` as today."""
    return f"[{logged_at.strftime('%H:%M %p')}] {task_content}"


def apply_weekly_cycle_entries(
    content: str,
    entries: list[tuple[str, str]],
    day_section_header: str,
) -> tuple[str | None, str]:
    """Insert timestamped completed-task lines into a Weekly Cycle day section.

    Dedup, ``##### Completed Tasks:`` placement, and day-section bounds match
    the single-task writer.

    Returns ``(updated_or_none, "inserted"|"skipped")``.
    """
    if not entries:
        return None, "skipped"

    lines = content.split('\n')
    day_section_start = None
    day_section_end = None
    completed_header_index = None

    for i, line in enumerate(lines):
        if line.strip() == day_section_header:
            day_section_start = i
            continue

        if day_section_start is not None and day_section_end is None:
            if line.strip() == COMPLETED_TASKS_HEADER:
                completed_header_index = i
            elif line.strip() == '---':
                day_section_end = i
                break

    if day_section_start is None:
        raise ValueError(f"Could not find day section '{day_section_header}' in weekly cycle file")

    if day_section_end is None:
        day_section_end = len(lines)

    day_section_content = '\n'.join(lines[day_section_start:day_section_end])
    existing_tasks = extract_task_contents_from_section(day_section_content, COMPLETED_TASKS_HEADER)
    to_insert: list[str] = []
    for task_content, log_entry in entries:
        if is_task_duplicate(task_content, existing_tasks):
            continue
        existing_tasks.add(task_content.strip())
        to_insert.append(log_entry)
    if not to_insert:
        return None, "skipped"

    if completed_header_index is not None:
        insert_index = completed_header_index + 1
        for i in range(completed_header_index + 1, day_section_end):
            line = lines[i]
            if LOG_ENTRY_PATTERN.match(line):
                insert_index = i + 1
            elif line.strip() == '':
                continue
            else:
                break
        for offset, log_entry in enumerate(to_insert):
            lines.insert(insert_index + offset, log_entry)
    else:
        last_content_index = day_section_start
        for i in range(day_section_start + 1, day_section_end):
            if lines[i].strip() and lines[i].strip() != '---':
                last_content_index = i

        insert_pos = last_content_index + 1
        while insert_pos < day_section_end and lines[insert_pos].strip() == '':
            insert_pos += 1

        new_lines = ['', COMPLETED_TASKS_HEADER, *to_insert, '']
        for j, new_line in enumerate(new_lines):
            lines.insert(insert_pos + j, new_line)

    return '\n'.join(lines), "inserted"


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


def append_weekly_cycle_completed_many(
    tasks: list[tuple[str, datetime | None]],
    target_dt: datetime | None = None,
) -> None:
    """Add completed tasks to the Weekly Cycle note in one rev-safe update."""
    if not tasks:
        return

    vault_path = os.getenv('DROPBOX_OBSIDIAN_VAULT_PATH')
    if not vault_path:
        raise EnvironmentError("DROPBOX_OBSIDIAN_VAULT_PATH not set")

    dbx = _get_dropbox_client()

    cycles_folder = _find_cycles_folder(dbx, vault_path)
    weekly_cycles_folder = f"{cycles_folder}/_Weekly-Cycles"

    try:
        dbx.files_get_metadata(weekly_cycles_folder)
    except dropbox.exceptions.ApiError as e:
        if isinstance(e.error, dropbox.files.GetMetadataError):
            raise FileNotFoundError("'_Weekly-Cycles' subfolder not found")
        raise

    system_tz = pytz.timezone(timezone_str)
    cycle_start, cycle_end = _get_current_week_bounds(system_tz, target_dt)
    date_range = _format_date_range(cycle_start, cycle_end)

    file_path, _ = _find_weekly_cycle_file(dbx, weekly_cycles_folder, date_range)
    day_name = _get_current_day_name(system_tz, target_dt)
    day_section_header = f"### {day_name} -"
    entries = [
        (
            task_content,
            format_weekly_cycle_log_entry(
                task_content,
                _logged_at_for_task(logged_at, target_dt, system_tz),
            ),
        )
        for task_content, logged_at in tasks
    ]

    def apply_weekly(content: str):
        return apply_weekly_cycle_entries(content, entries, day_section_header)

    defer = [
        {
            "source": "todoist",
            "kind": "weekly_completed",
            "payload_ref": task_content,
            "target": file_path,
            "payload": {"task_content": task_content},
        }
        for task_content, _logged_at in tasks
    ]
    status, _action, _updated = update_with_retry(
        dbx,
        file_path,
        apply_weekly,
        defer=defer,
    )
    if status == "missing":
        raise FileNotFoundError(f"Weekly cycle file not found: {file_path}")
    if status == "error":
        raise ValueError(f"No Dropbox rev on download for {file_path}")


def append_weekly_cycle_completed(task_content: str, target_dt: datetime | None = None) -> None:
    """Add a completed task to the correct day section in the Weekly Cycle note.

    Finds the appropriate week's cycle file, locates the correct day section
    (e.g., ### Wednesday -), and inserts the timestamped task entry.

    Args:
        task_content: The task text to add
        target_dt: Optional timezone-aware datetime for cycle/day routing and timestamp.
                   When None, uses datetime.now() (real-time webhook behavior).
    """
    append_weekly_cycle_completed_many([(task_content, target_dt)], target_dt)
