#!/usr/bin/env python3
"""Create weekly health review file in Obsidian vault via Dropbox.

Creates a numbered weekly health review file with a Wed–Tue date range
in the vault's ``*_Weekly/_Weekly-Health-Review`` folder. Auto-increments
the review number and skips creation if a file with the same date range
exists. New notes get structured YAML frontmatter with vault wikilinks
(dates live in YAML only — no plain-text ``Start Date:`` / ``End Date:``).

Scheduled Tuesday 02:00 ``SYSTEM_TZ`` creates next week's review (the
Wednesday after ``now``). ``--date YYYY-MM-DD`` creates the Wed–Tue note
containing that date.

Usage:
    python -m scripts.obsidian.workflows.file_creation.create_weekly_health_review_page
    python -m scripts.obsidian.workflows.file_creation.create_weekly_health_review_page --date 2026-12-30
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, datetime

import dropbox
import pytz
from dotenv import load_dotenv

from services.dropbox.client import get_dropbox_client as _get_dropbox_client
from services.obsidian.utils.dropbox_rev_safe import create_or_defer
from services.obsidian.utils.period_frontmatter import (
    VaultPeriodIndex,
    as_date,
    build_health_review_note,
    filename_stem,
    format_wed_tue_range,
    health_review_stem,
    list_folder_entries,
    load_vault_period_index,
    next_wednesday_after,
    parse_period_filename,
    resolve_weekly_subfolder,
    wed_tue_bounds,
)

load_dotenv()

logger = logging.getLogger(__name__)

timezone_str = os.getenv("SYSTEM_TIMEZONE", "America/Los_Angeles")


def _now() -> datetime:
    return datetime.now(pytz.timezone(timezone_str))


def _max_review_number(entries: list) -> int:
    numbers: list[int] = []
    for entry in entries:
        if not isinstance(entry, dropbox.files.FileMetadata):
            continue
        parsed = parse_period_filename(entry.name)
        if parsed is not None and parsed.kind == "Weekly Health Review" and parsed.number:
            numbers.append(parsed.number)
        elif entry.name.startswith("Weekly Health Review "):
            try:
                numbers.append(int(entry.name.split(" ")[3]))
            except (IndexError, ValueError):
                continue
    return max(numbers) if numbers else 0


def _find_existing_review_filename(entries: list, date_range: str) -> str | None:
    needle = date_range.lower()
    for entry in entries:
        if isinstance(entry, dropbox.files.FileMetadata) and needle in entry.name.lower():
            return entry.name
    return None


def ensure_weekly_health_review_file(
    dbx: dropbox.Dropbox,
    vault_path: str,
    target_date: datetime | date,
    *,
    index: VaultPeriodIndex | None = None,
) -> str | None:
    """Create the Wed–Tue health review containing ``target_date`` if missing.

    Create-only (``WriteMode.add``). Returns the wikilink stem, preserving
    existing casing when the file is already there. ``None`` on error.
    """
    start, end = wed_tue_bounds(target_date)
    date_range = format_wed_tue_range(start, end)

    try:
        folder_path = resolve_weekly_subfolder(dbx, vault_path, "_Weekly-Health-Review")
    except FileNotFoundError as exc:
        logger.error("Error: %s", exc)
        return None

    entries = list_folder_entries(dbx, folder_path)
    existing_name = _find_existing_review_filename(entries, date_range)
    if existing_name:
        logger.info(
            "A file with the date range '%s' already exists. Skipping creation.",
            date_range,
        )
        return filename_stem(existing_name)

    review_number = _max_review_number(entries) + 1
    file_name = f"{health_review_stem(review_number, start, end)}.md"
    upload_path = f"{folder_path}/{file_name}"
    vault_index = index if index is not None else load_vault_period_index(dbx, vault_path)
    file_content = build_health_review_note(
        start, end, vault_index, number=review_number
    )
    created = create_or_defer(
        dbx,
        upload_path,
        file_content,
        defer={
            "source": "create_weekly_health_review_page",
            "kind": "health_review",
            "payload_ref": file_name,
            "target": upload_path,
        },
    )
    if not created:
        existing_name = _find_existing_review_filename(
            list_folder_entries(dbx, folder_path),
            date_range,
        )
        if existing_name:
            return filename_stem(existing_name)
        logger.warning("Could not create or find weekly health review '%s'.", file_name)
        return None

    logger.info("Successfully created file '%s' in Dropbox.", file_name)
    return filename_stem(file_name)


def create_weekly_health_review_page(
    target_date: datetime | date | None = None,
) -> bool:
    """Create a weekly health review file in the Obsidian vault.

    When ``target_date`` is omitted, creates next week's review (Wednesday
    after ``now``), matching the Tuesday 02:00 scheduled job.

    Returns:
        True if the file was created or already exists, False on error.
    """
    dropbox_vault_path = os.getenv("DROPBOX_OBSIDIAN_VAULT_PATH")
    if not dropbox_vault_path:
        logger.error("DROPBOX_OBSIDIAN_VAULT_PATH environment variable not set")
        return False

    try:
        dbx = _get_dropbox_client()
        target = (
            as_date(target_date)
            if target_date is not None
            else next_wednesday_after(_now())
        )
        stem = ensure_weekly_health_review_file(dbx, dropbox_vault_path, target)
        return stem is not None
    except FileNotFoundError as exc:
        logger.error("Error: %s", exc)
        return False
    except Exception as exc:
        logger.error("An unexpected error occurred: %s", exc)
        return False


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Create weekly health review file in Obsidian vault"
    )
    parser.add_argument(
        "--date",
        help="Create the health review containing this YYYY-MM-DD instead of next Wednesday",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    target = datetime.strptime(args.date, "%Y-%m-%d") if args.date else None
    success = create_weekly_health_review_page(target_date=target)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
