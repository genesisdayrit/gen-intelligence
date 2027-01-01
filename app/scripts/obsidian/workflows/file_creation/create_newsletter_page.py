#!/usr/bin/env python3
"""Create weekly newsletter file in Obsidian vault via Dropbox.

Creates a newsletter file for the Sunday after next in the vault's
``*_Weekly/_Newsletters`` folder. Skips creation if a newsletter for that
Sunday already exists (canonical or legacy filename). New notes get
structured YAML frontmatter with deterministic vault wikilinks (dates live
in YAML only). Create-only (``WriteMode.add``, no autorename).

Usage:
    python -m scripts.obsidian.workflows.file_creation.create_newsletter_page
    python -m scripts.obsidian.workflows.file_creation.create_newsletter_page --date 2027-01-03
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
    build_newsletter_note,
    filename_stem,
    find_by_range,
    list_folder_entries,
    load_vault_period_index,
    mon_sun_bounds,
    newsletter_stem,
    resolve_weekly_subfolder,
    sunday_after_next,
)

load_dotenv()

logger = logging.getLogger(__name__)

timezone_str = os.getenv("SYSTEM_TIMEZONE", "America/Los_Angeles")


def _now() -> datetime:
    return datetime.now(pytz.timezone(timezone_str))


def _find_existing_newsletter_filename(entries: list, file_name: str) -> str | None:
    target = file_name.lower()
    for entry in entries:
        if isinstance(entry, dropbox.files.FileMetadata) and entry.name.lower() == target:
            return entry.name
    return None


def ensure_newsletter_file(
    dbx: dropbox.Dropbox,
    vault_path: str,
    sunday: datetime | date,
    *,
    index: VaultPeriodIndex | None = None,
) -> str | None:
    """Create ``Weekly Newsletter {Mon. DD, YYYY}.md`` for ``sunday`` if missing.

    Create-only (``WriteMode.add``). Returns the wikilink stem, preserving
    an existing legacy filename when that Sunday is already on disk.
    """
    week_start, week_end = mon_sun_bounds(sunday)
    file_name = f"{newsletter_stem(week_end)}.md"

    try:
        folder_path = resolve_weekly_subfolder(dbx, vault_path, "_Newsletters")
    except FileNotFoundError as exc:
        logger.error("Error: %s", exc)
        return None

    vault_index = index if index is not None else load_vault_period_index(dbx, vault_path)
    existing = find_by_range(vault_index.newsletters, week_start, week_end)
    if existing is not None:
        existing_name = existing.filename or f"{existing.stem}.md"
        logger.info(
            "File '%s' already exists in Dropbox. Skipping creation.",
            existing_name,
        )
        return existing.stem

    file_content = build_newsletter_note(week_start, week_end, vault_index)
    upload_path = f"{folder_path}/{file_name}"
    logger.info("File '%s' does not exist in Dropbox. Creating it now.", file_name)
    created = create_or_defer(
        dbx,
        upload_path,
        file_content,
        defer={
            "source": "create_newsletter_page",
            "kind": "newsletter",
            "payload_ref": file_name,
            "target": upload_path,
        },
    )
    if not created:
        existing_name = _find_existing_newsletter_filename(
            list_folder_entries(dbx, folder_path),
            file_name,
        )
        if existing_name:
            return filename_stem(existing_name)
        logger.warning("Could not create or find weekly newsletter '%s'.", file_name)
        return None

    logger.info("Successfully created newsletter file '%s' in Dropbox.", file_name)
    return filename_stem(file_name)


def create_newsletter_page(target_sunday: datetime | date | None = None) -> bool:
    """Create a weekly newsletter file in the Obsidian vault.

    When ``target_sunday`` is omitted, creates the Sunday-after-next
    newsletter, matching the Thursday 23:30 scheduled job.

    Returns:
        True if the file was created or already exists, False on error.
    """
    dropbox_vault_path = os.getenv("DROPBOX_OBSIDIAN_VAULT_PATH")
    if not dropbox_vault_path:
        logger.error("DROPBOX_OBSIDIAN_VAULT_PATH environment variable not set")
        return False

    try:
        dbx = _get_dropbox_client()
        sunday = (
            as_date(target_sunday)
            if target_sunday is not None
            else sunday_after_next(_now())
        )
        stem = ensure_newsletter_file(dbx, dropbox_vault_path, sunday)
        return stem is not None
    except FileNotFoundError as exc:
        logger.error("Error: %s", exc)
        return False
    except Exception as exc:
        logger.error("An unexpected error occurred: %s", exc)
        return False


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Create weekly newsletter file in Obsidian vault"
    )
    parser.add_argument(
        "--date",
        help="Create the newsletter for this Sunday YYYY-MM-DD (or the Sunday of that week)",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    target = None
    if args.date:
        parsed = datetime.strptime(args.date, "%Y-%m-%d")
        _monday, sunday = mon_sun_bounds(parsed)
        target = sunday
    success = create_newsletter_page(target_sunday=target)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
