#!/usr/bin/env python3
"""Add or refresh YAML frontmatter on an Obsidian Weekly Cycle note.

Resolves linked vault properties for a Wed–Tue cycle (adjacent cycles, overlapping
long cycles / cooling periods, Weekly Map, Weekly Health Review, and daily
journals) even when those target notes do not exist yet.

Usage:
    python -m scripts.obsidian.workflows.file_updates.update_weekly_cycle_properties
    python -m scripts.obsidian.workflows.file_updates.update_weekly_cycle_properties --date 2026-12-30
    python -m scripts.obsidian.workflows.file_updates.update_weekly_cycle_properties --dry-run
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from datetime import date, datetime, timedelta

import dropbox
import pytz
import yaml
from dotenv import load_dotenv

from scripts.obsidian.workflows.file_creation.create_new_cycle_page import (
    _find_existing_cycle_filename,
    _resolve_weekly_cycles_folder,
    _stem,
    cycle_bounds_for_date,
    format_cycle_date_range,
)
from scripts.obsidian.workflows.file_updates.update_daily_journal_properties import (
    _format_journal_stem,
)
from services.dropbox.client import get_dropbox_client as _get_dropbox_client
from services.obsidian.utils.author_yaml import quote_yaml_scalar
from services.obsidian.utils.dropbox_rev_safe import update_with_retry

load_dotenv()

logger = logging.getLogger(__name__)

timezone_str = os.getenv("SYSTEM_TIMEZONE", "America/Los_Angeles")

# Exact managed-key order approved for Weekly Cycle notes.
MANAGED_PROPERTY_KEYS = (
    "Cycle Start Date",
    "Cycle End Date",
    "Previous Cycle",
    "Next Cycle",
    "_Long-Cycle",
    "Weekly Map",
    "Newsletter",
    "_Weekly Health Reviews",
    "Journals",
)

# Same ``(YYYY.MM.DD - YYYY.MM.DD)`` convention as
# ``update_daily_journal_properties._parse_date_range_from_filename``.
_LONG_CYCLE_RANGE_RE = re.compile(
    r"\((\d{4}\.\d{2}\.\d{2}) - (\d{4}\.\d{2}\.\d{2})\)"
)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LEGACY_DATE_HEADER_RE = re.compile(
    r"^Cycle Start Date:\s*\d{4}-\d{2}-\d{2}\s*\n"
    r"Cycle End Date:\s*\d{4}-\d{2}-\d{2}\s*\n"
    r"(?:\n)?",
)
_CYCLE_NUMBER_RE = re.compile(r"^Cycle\s+(\d+)\s+", re.IGNORECASE)


def _now() -> datetime:
    return datetime.now(pytz.timezone(timezone_str))


def _as_datetime(value: datetime | date) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.combine(value, datetime.min.time())


def _as_date(value: datetime | date) -> date:
    if isinstance(value, datetime):
        return value.date()
    return value


def _folder_path_display(entry: dropbox.files.FolderMetadata) -> str:
    return getattr(entry, "path_display", None) or entry.path_lower


def _file_path_display(entry: dropbox.files.FileMetadata) -> str:
    return getattr(entry, "path_display", None) or entry.path_lower


def _list_folder_entries_safe(dbx: dropbox.Dropbox, folder_path: str) -> list:
    """List folder entries; return [] and log on Dropbox errors."""
    if not folder_path:
        return []
    entries: list = []
    try:
        result = dbx.files_list_folder(folder_path)
        entries.extend(result.entries)
        while result.has_more:
            result = dbx.files_list_folder_continue(result.cursor)
            entries.extend(result.entries)
    except dropbox.exceptions.ApiError as e:
        logger.warning("Could not list Dropbox folder %s: %s", folder_path, e)
    except Exception as e:
        logger.warning("Could not list Dropbox folder %s: %s", folder_path, e)
    return entries


def _find_folder_ending_with(
    dbx: dropbox.Dropbox, parent_path: str, suffix: str
) -> str | None:
    for entry in _list_folder_entries_safe(dbx, parent_path):
        if isinstance(entry, dropbox.files.FolderMetadata) and entry.name.endswith(
            suffix
        ):
            return _folder_path_display(entry)
    return None


def _find_stem_containing(entries: list, needle: str) -> str | None:
    """Return the on-disk filename stem if ``needle`` appears in a file name."""
    if not needle:
        return None
    needle_l = needle.lower()
    for entry in entries:
        if not isinstance(entry, dropbox.files.FileMetadata):
            continue
        if needle_l in entry.name.lower():
            return _stem(entry.name)
    return None


def parse_cycle_number(filename: str) -> int | None:
    """Parse ``Cycle {N} ...`` from a weekly cycle filename."""
    match = _CYCLE_NUMBER_RE.match(filename.strip())
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _parse_long_cycle_bounds(filename: str) -> tuple[date, date] | None:
    """Parse ``(YYYY.MM.DD - YYYY.MM.DD)`` from 6-week cycle / cooling files."""
    match = _LONG_CYCLE_RANGE_RE.search(filename)
    if not match:
        return None
    try:
        start = datetime.strptime(match.group(1), "%Y.%m.%d").date()
        end = datetime.strptime(match.group(2), "%Y.%m.%d").date()
    except ValueError as e:
        logger.warning("Could not parse dates from filename '%s': %s", filename, e)
        return None
    return start, end


def _ranges_overlap(a_start: date, a_end: date, b_start: date, b_end: date) -> bool:
    return a_start <= b_end and b_start <= a_end


def _wikilink(stem: str) -> str:
    return f"[[{stem}]]"


def _last_health_review_number(entries: list) -> int:
    """Highest ``Weekly Health Review {N}`` number, matching create_weekly_health_review_page."""
    numbers: list[int] = []
    for entry in entries:
        if not isinstance(entry, dropbox.files.FileMetadata):
            continue
        if not entry.name.startswith("Weekly Health Review "):
            continue
        try:
            numbers.append(int(entry.name.split(" ")[3]))
        except (IndexError, ValueError):
            continue
    return max(numbers) if numbers else 0


def _resolve_long_cycle_stems(
    dbx: dropbox.Dropbox | None,
    vault_path: str | None,
    cycle_start: date,
    cycle_end: date,
) -> list[str]:
    """Every ``*_Cycles/_6-Week-Cycles`` file whose range overlaps this week.

    Includes both ``6-Week Cycle ...`` and ``Cooling Period ...`` files (the
    date-range regex does not filter on the prefix). Sorted by start date.
    Lookup failures log a warning and return no links.
    """
    if dbx is None or not vault_path:
        return []
    try:
        cycles_folder = _find_folder_ending_with(dbx, vault_path, "_Cycles")
        if not cycles_folder:
            logger.warning("Could not find _Cycles folder for _Long-Cycle lookup.")
            return []
        six_week_folder = _find_folder_ending_with(dbx, cycles_folder, "_6-Week-Cycles")
        if not six_week_folder:
            logger.warning("Could not find _6-Week-Cycles folder for _Long-Cycle lookup.")
            return []
        matches: list[tuple[date, date, str]] = []
        for entry in _list_folder_entries_safe(dbx, six_week_folder):
            if not isinstance(entry, dropbox.files.FileMetadata):
                continue
            bounds = _parse_long_cycle_bounds(entry.name)
            if bounds is None:
                continue
            file_start, file_end = bounds
            if _ranges_overlap(cycle_start, cycle_end, file_start, file_end):
                matches.append((file_start, file_end, _stem(entry.name)))
        matches.sort(key=lambda item: (item[0], item[1], item[2]))
        return [stem for _start, _end, stem in matches]
    except Exception as e:
        logger.warning("Could not resolve _Long-Cycle links: %s", e)
        return []


def _resolve_weekly_map_stem(
    dbx: dropbox.Dropbox | None,
    vault_path: str | None,
    deterministic_stem: str,
) -> str:
    """Prefer an existing Weekly Map filename; otherwise the deterministic stem."""
    if dbx is None or not vault_path:
        return deterministic_stem
    weekly_folder = _find_folder_ending_with(dbx, vault_path, "_Weekly")
    if not weekly_folder:
        return deterministic_stem
    maps_folder = _find_folder_ending_with(dbx, weekly_folder, "_Weekly-Maps")
    if not maps_folder:
        return deterministic_stem
    found = _find_stem_containing(
        _list_folder_entries_safe(dbx, maps_folder), deterministic_stem
    )
    return found or deterministic_stem


def _resolve_newsletter_stems(
    dbx: dropbox.Dropbox | None,
    vault_path: str | None,
    cycle_start: date,
    cycle_end: date,
) -> list[str]:
    """Newsletter whose Sunday falls in this Wed–Tue range.

    Prefers an on-disk (including legacy) filename; otherwise the standard
    ``Weekly Newsletter {Mon. DD, YYYY}`` stem from period_frontmatter.
    """
    from services.obsidian.utils.period_frontmatter import (
        VaultPeriodIndex,
        overlapping_newsletter_stems,
        parse_newsletter_filename,
    )

    notes = []
    if dbx is not None and vault_path:
        weekly_folder = _find_folder_ending_with(dbx, vault_path, "_Weekly")
        newsletters_folder = (
            _find_folder_ending_with(dbx, weekly_folder, "_Newsletters")
            if weekly_folder
            else None
        )
        if newsletters_folder:
            for entry in _list_folder_entries_safe(dbx, newsletters_folder):
                if not isinstance(entry, dropbox.files.FileMetadata):
                    continue
                parsed = parse_newsletter_filename(entry.name)
                if parsed is None:
                    continue
                notes.append(parsed)
    return overlapping_newsletter_stems(
        cycle_start, cycle_end, VaultPeriodIndex(newsletters=notes)
    )


def _resolve_health_review_stem(
    dbx: dropbox.Dropbox | None,
    vault_path: str | None,
    date_range: str,
    cycle_number: int,
) -> str:
    """Existing health-review stem for ``date_range``, else predicted ``max+1``."""
    predicted = f"Weekly Health Review {cycle_number} {date_range}"
    if dbx is None or not vault_path:
        return predicted
    weekly_folder = _find_folder_ending_with(dbx, vault_path, "_Weekly")
    if not weekly_folder:
        logger.warning(
            "Could not find _Weekly folder; predicting health review %s.", predicted
        )
        return predicted
    review_folder = _find_folder_ending_with(
        dbx, weekly_folder, "_Weekly-Health-Review"
    )
    if not review_folder:
        logger.warning(
            "Could not find _Weekly-Health-Review folder; predicting %s.", predicted
        )
        return predicted
    entries = _list_folder_entries_safe(dbx, review_folder)
    found = _find_stem_containing(entries, date_range)
    if found:
        return found
    next_number = _last_health_review_number(entries) + 1
    return f"Weekly Health Review {next_number} {date_range}"


def _load_weekly_cycle_entries(
    dbx: dropbox.Dropbox, vault_path: str
) -> list:
    weekly_folder = _resolve_weekly_cycles_folder(dbx, vault_path)
    return _list_folder_entries_safe(dbx, weekly_folder)


def resolve_weekly_cycle_properties(
    cycle_start: datetime | date,
    cycle_end: datetime | date,
    cycle_number: int,
    *,
    dbx: dropbox.Dropbox | None = None,
    vault_path: str | None = None,
    weekly_cycle_entries: list | None = None,
) -> dict:
    """Build managed Weekly Cycle YAML properties.

    Adjacent-cycle, Weekly Map, Newsletter, and health-review links are
    emitted even when those files do not exist yet. ``_Long-Cycle`` is
    omitted when lookup fails or no overlapping long-cycle / cooling-period
    files are found.
    """
    start_dt = _as_datetime(cycle_start)
    end_dt = _as_datetime(cycle_end)
    start_date = _as_date(cycle_start)
    end_date = _as_date(cycle_end)
    date_range = format_cycle_date_range(start_dt, end_dt)

    properties: dict = {
        "Cycle Start Date": start_date.isoformat(),
        "Cycle End Date": end_date.isoformat(),
    }

    entries = weekly_cycle_entries
    if entries is None and dbx is not None and vault_path:
        try:
            entries = _load_weekly_cycle_entries(dbx, vault_path)
        except FileNotFoundError as e:
            logger.warning("Could not list weekly cycle files: %s", e)
            entries = []
    entries = entries or []

    prev_range = format_cycle_date_range(
        start_dt - timedelta(days=7), end_dt - timedelta(days=7)
    )
    next_range = format_cycle_date_range(
        start_dt + timedelta(days=7), end_dt + timedelta(days=7)
    )

    prev_stem = _find_stem_containing(entries, prev_range)
    if prev_stem is None and cycle_number > 1:
        prev_stem = f"Cycle {cycle_number - 1} {prev_range}"
    if prev_stem:
        properties["Previous Cycle"] = [_wikilink(prev_stem)]

    next_stem = _find_stem_containing(entries, next_range)
    if next_stem is None:
        next_stem = f"Cycle {cycle_number + 1} {next_range}"
    properties["Next Cycle"] = [_wikilink(next_stem)]

    long_stems = _resolve_long_cycle_stems(dbx, vault_path, start_date, end_date)
    if long_stems:
        properties["_Long-Cycle"] = [_wikilink(stem) for stem in long_stems]

    sunday = start_dt + timedelta(days=4)
    map_stem = f"Weekly Map {sunday.strftime('%Y-%m-%d')}"
    properties["Weekly Map"] = [
        _wikilink(_resolve_weekly_map_stem(dbx, vault_path, map_stem))
    ]

    properties["Newsletter"] = [
        _wikilink(stem)
        for stem in _resolve_newsletter_stems(dbx, vault_path, start_date, end_date)
    ]

    properties["_Weekly Health Reviews"] = [
        _wikilink(
            _resolve_health_review_stem(dbx, vault_path, date_range, cycle_number)
        )
    ]

    properties["Journals"] = [
        _wikilink(_format_journal_stem(start_dt + timedelta(days=offset)))
        for offset in range(7)
    ]
    return properties


def _dump_yaml_scalar(value: object) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if value is None:
        return ""
    text = str(value)
    if _ISO_DATE_RE.fullmatch(text):
        return text
    if text.startswith("[[") or any(ch in text for ch in ':#{}[]&*!|>%@`'):
        return quote_yaml_scalar(text)
    return text


def _dump_yaml_field(key: str, value: object) -> list[str]:
    if value is None:
        return [f"{key}:"]
    if isinstance(value, list):
        if not value:
            return [f"{key}: []"]
        lines = [f"{key}:"]
        for item in value:
            if isinstance(item, str):
                lines.append(f"  - {quote_yaml_scalar(item)}")
            else:
                lines.append(f"  - {_dump_yaml_scalar(item)}")
        return lines
    if isinstance(value, dict):
        dumped = yaml.safe_dump({key: value}, default_flow_style=False, sort_keys=False)
        return dumped.strip().splitlines()
    return [f"{key}: {_dump_yaml_scalar(value)}"]


def dump_weekly_cycle_frontmatter(properties: dict) -> str:
    """Render YAML frontmatter with managed keys first, then extras.

    Ends with the closing fence and a single trailing newline (callers add
    the blank line before the body when creating a new note).
    """
    lines = ["---"]
    emitted: set[str] = set()
    for key in MANAGED_PROPERTY_KEYS:
        if key in properties:
            lines.extend(_dump_yaml_field(key, properties[key]))
            emitted.add(key)
    for key, value in properties.items():
        if key in emitted:
            continue
        lines.extend(_dump_yaml_field(key, value))
        emitted.add(key)
    lines.append("---")
    return "\n".join(lines) + "\n"


def _starts_with_frontmatter(content: str) -> bool:
    first = content.lstrip("\ufeff").splitlines()[:1]
    return bool(first) and first[0].strip() == "---"


def extract_yaml_frontmatter(file_content: str) -> tuple[dict | None, str]:
    """Return ``(metadata, remaining_body)``.

    ``metadata`` is ``{}`` when the note has no frontmatter. ``None`` means the
    opening fence was present but YAML could not be parsed.
    Remaining body is everything after the closing fence, including a leading
    newline when a blank line followed the fence.
    """
    content = file_content.lstrip("\ufeff")
    lines = content.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, file_content
    yaml_lines: list[str] = []
    content_start: int | None = None
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            content_start = i + 1
            break
        yaml_lines.append(line)
    if content_start is None:
        return {}, file_content
    yaml_str = "\n".join(yaml_lines)
    try:
        metadata = yaml.safe_load(yaml_str) or {}
        if not isinstance(metadata, dict):
            logger.error("YAML frontmatter is not a mapping")
            return None, file_content
        remaining = "\n".join(lines[content_start:])
        if file_content.endswith("\n") and not remaining.endswith("\n"):
            remaining += "\n"
        return metadata, remaining
    except yaml.YAMLError as e:
        logger.error("Error parsing YAML: %s", e)
        return None, file_content


def strip_legacy_cycle_date_lines(body: str) -> str:
    """Remove plain-text ``Cycle Start Date`` / ``Cycle End Date`` header lines."""
    return _LEGACY_DATE_HEADER_RE.sub("", body, count=1)


def merge_weekly_cycle_properties(existing: dict, managed: dict) -> dict:
    """Managed keys in approved order, then any extra keys from ``existing``."""
    merged: dict = {}
    for key in MANAGED_PROPERTY_KEYS:
        if key in managed:
            merged[key] = managed[key]
    for key, value in existing.items():
        if key not in MANAGED_PROPERTY_KEYS:
            merged[key] = value
    for key, value in managed.items():
        if key not in merged:
            merged[key] = value
    return merged


def apply_weekly_cycle_properties(content: str, properties: dict) -> str | None:
    """Insert or refresh YAML frontmatter; preserve extra keys and the body.

    Legacy notes whose first lines are plain-text cycle dates (no frontmatter)
    have those two lines stripped. Returns ``None`` if existing YAML is invalid.
    """
    had_frontmatter = _starts_with_frontmatter(content)
    metadata, remaining = extract_yaml_frontmatter(content)
    if metadata is None:
        return None
    if not had_frontmatter:
        remaining = strip_legacy_cycle_date_lines(remaining)
        if remaining and not remaining.startswith("\n"):
            remaining = "\n" + remaining
    merged = merge_weekly_cycle_properties(metadata, properties)
    return dump_weekly_cycle_frontmatter(merged) + remaining


def _find_cycle_file_for_range(
    dbx: dropbox.Dropbox, vault_path: str, date_range: str
) -> tuple[str, str] | None:
    """Return ``(path_display, filename)`` for the cycle note matching ``date_range``."""
    weekly_folder = _resolve_weekly_cycles_folder(dbx, vault_path)
    entries = _list_folder_entries_safe(dbx, weekly_folder)
    filename = _find_existing_cycle_filename(entries, date_range)
    if not filename:
        return None
    for entry in entries:
        if isinstance(entry, dropbox.files.FileMetadata) and entry.name == filename:
            return _file_path_display(entry), filename
    return f"{weekly_folder}/{filename}", filename


def update_weekly_cycle_properties(
    target_date: datetime | date | None = None,
    *,
    dry_run: bool = False,
) -> bool:
    """Refresh YAML frontmatter on the Weekly Cycle note containing ``target_date``.

    Uses ``update_with_retry`` / ``WriteMode.update(rev)`` and the downloaded
    ``path_display``. ``--dry-run`` prints the result and does not upload.
    """
    vault_path = os.getenv("DROPBOX_OBSIDIAN_VAULT_PATH")
    if not vault_path:
        logger.error("DROPBOX_OBSIDIAN_VAULT_PATH environment variable not set")
        return False

    target = _as_datetime(target_date) if target_date is not None else _now()
    cycle_start, cycle_end = cycle_bounds_for_date(target)
    date_range = format_cycle_date_range(cycle_start, cycle_end)

    try:
        dbx = _get_dropbox_client()
        found = _find_cycle_file_for_range(dbx, vault_path, date_range)
        if not found:
            logger.error("No weekly cycle file found for date range %s", date_range)
            return False
        upload_path, filename = found
        cycle_number = parse_cycle_number(filename)
        if cycle_number is None:
            logger.error("Could not parse cycle number from '%s'", filename)
            return False

        weekly_entries = _list_folder_entries_safe(
            dbx, str(os.path.dirname(upload_path))
        )
        properties = resolve_weekly_cycle_properties(
            cycle_start,
            cycle_end,
            cycle_number,
            dbx=dbx,
            vault_path=vault_path,
            weekly_cycle_entries=weekly_entries,
        )

        def apply_properties(content: str):
            updated = apply_weekly_cycle_properties(content, properties)
            if updated is None:
                return None, False
            return updated, True

        if dry_run:
            from services.obsidian.utils.dropbox_rev_safe import download_text_with_rev

            note = download_text_with_rev(dbx, upload_path)
            updated = apply_weekly_cycle_properties(note.content, properties)
            if updated is None:
                logger.error("No valid YAML metadata found in %s", upload_path)
                return False
            logger.info("Dry run for %s (no upload):\n%s", upload_path, updated)
            return True

        status, has_yaml, _updated = update_with_retry(
            dbx,
            upload_path,
            apply_properties,
            defer={
                "source": "weekly_cycle_properties",
                "kind": "weekly_cycle_properties",
                "payload_ref": filename,
                "target": upload_path,
                "payload": {"date": _as_date(target).isoformat()},
            },
        )
        if status == "error":
            logger.error("No Dropbox rev on download for %s; skipping overwrite.", upload_path)
            return False
        if status == "missing":
            logger.error("No weekly cycle file found at %s", upload_path)
            return False
        if has_yaml is False:
            logger.error("No valid YAML metadata found in weekly cycle file.")
            return False
        if status == "deferred":
            logger.warning(
                "Deferred weekly cycle properties for %s (rev conflict; no overwrite)",
                upload_path,
            )
            return True
        logger.info("Updated file uploaded successfully: %s", upload_path)
        return True
    except FileNotFoundError as e:
        logger.error("Error: %s", e)
        return False
    except Exception as e:
        logger.error("An unexpected error occurred: %s", e)
        return False


def main():
    parser = argparse.ArgumentParser(
        description="Add or refresh YAML frontmatter on a Weekly Cycle note"
    )
    parser.add_argument(
        "--date",
        help="Update the cycle containing this YYYY-MM-DD (default: today)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the updated note without uploading",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    target = None
    if args.date:
        target = datetime.strptime(args.date, "%Y-%m-%d")
    success = update_weekly_cycle_properties(target_date=target, dry_run=args.dry_run)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
