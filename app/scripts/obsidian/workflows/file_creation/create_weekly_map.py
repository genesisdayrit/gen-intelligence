#!/usr/bin/env python3
"""Create weekly map file in Obsidian vault via Dropbox.

Creates a Weekly Map file for the Sunday after next using a template from
the vault's ``*_Templates/weekly-templates/`` folder. Skips if the file
already exists. Generated YAML frontmatter is prepended above the template
body (any template frontmatter is stripped so it cannot override keys).

Usage:
    python -m scripts.obsidian.workflows.file_creation.create_weekly_map
    python -m scripts.obsidian.workflows.file_creation.create_weekly_map --date 2027-01-03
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
    build_weekly_map_note,
    filename_stem,
    find_folder_ending_with,
    list_folder_entries,
    load_vault_period_index,
    mon_sun_bounds,
    resolve_weekly_subfolder,
    strip_frontmatter_body,
    sunday_after_next,
    weekly_map_stem,
)

load_dotenv()

logger = logging.getLogger(__name__)

timezone_str = os.getenv("SYSTEM_TIMEZONE", "America/Los_Angeles")

WEEKLY_MAP_TEMPLATE_SUBFOLDER = "weekly-templates"
WEEKLY_MAP_TEMPLATE_STEM = "weekly_map_template_w_placeholder"


def _now() -> datetime:
    return datetime.now(pytz.timezone(timezone_str))


def _find_existing_map_filename(entries: list, file_name: str) -> str | None:
    target = file_name.lower()
    for entry in entries:
        if isinstance(entry, dropbox.files.FileMetadata) and entry.name.lower() == target:
            return entry.name
    return None


def _load_weekly_map_template(dbx: dropbox.Dropbox, vault_path: str) -> str:
    """Download the weekly map template body, or empty string on failure."""
    templates_root = find_folder_ending_with(dbx, vault_path, "_Templates")
    if not templates_root:
        logger.warning(
            "Could not find a folder ending with '_Templates'; creating Weekly Map with YAML only."
        )
        return ""
    weekly_templates = find_folder_ending_with(
        dbx, templates_root, WEEKLY_MAP_TEMPLATE_SUBFOLDER
    )
    if not weekly_templates:
        weekly_templates = f"{templates_root}/{WEEKLY_MAP_TEMPLATE_SUBFOLDER}"
    template_path = f"{weekly_templates}/{WEEKLY_MAP_TEMPLATE_STEM}.md"
    try:
        _, response = dbx.files_download(template_path)
        raw = response.content.decode("utf-8")
    except (dropbox.exceptions.ApiError, dropbox.exceptions.HttpError, UnicodeDecodeError) as exc:
        logger.warning(
            "Could not download weekly map template from %s: %s. Creating with YAML only.",
            template_path,
            exc,
        )
        return ""
    return strip_frontmatter_body(raw)


def ensure_weekly_map_file(
    dbx: dropbox.Dropbox,
    vault_path: str,
    sunday: datetime | date,
    *,
    index: VaultPeriodIndex | None = None,
) -> str | None:
    """Create ``Weekly Map YYYY-MM-DD.md`` for the Sunday week-ending if missing.

    Create-only (``WriteMode.add``). Returns the wikilink stem.
    """
    _monday, week_end = mon_sun_bounds(sunday)
    week_start, week_end = mon_sun_bounds(week_end)
    file_name = f"{weekly_map_stem(week_end)}.md"

    try:
        folder_path = resolve_weekly_subfolder(dbx, vault_path, "_Weekly-Maps")
    except FileNotFoundError as exc:
        logger.error("Error: %s", exc)
        return None

    entries = list_folder_entries(dbx, folder_path)
    existing_name = _find_existing_map_filename(entries, file_name)
    if existing_name:
        logger.info(
            "Weekly map file for '%s' already exists. No new file created.",
            week_end.isoformat(),
        )
        return filename_stem(existing_name)

    vault_index = index if index is not None else load_vault_period_index(dbx, vault_path)
    template_body = _load_weekly_map_template(dbx, vault_path)
    file_content = build_weekly_map_note(
        week_start, week_end, vault_index, body=template_body
    )
    upload_path = f"{folder_path}/{file_name}"
    logger.info("File '%s' does not exist in Dropbox. Creating it now.", file_name)
    created = create_or_defer(
        dbx,
        upload_path,
        file_content,
        defer={
            "source": "create_weekly_map",
            "kind": "weekly_map",
            "payload_ref": file_name,
            "target": upload_path,
        },
    )
    if not created:
        existing_name = _find_existing_map_filename(
            list_folder_entries(dbx, folder_path),
            file_name,
        )
        if existing_name:
            return filename_stem(existing_name)
        logger.warning("Could not create or find weekly map '%s'.", file_name)
        return None

    logger.info("Successfully created weekly map file '%s' in Dropbox.", file_name)
    return filename_stem(file_name)


def create_weekly_map(target_sunday: datetime | date | None = None) -> bool:
    """Create a weekly map file in the Obsidian vault.

    When ``target_sunday`` is omitted, creates the Sunday-after-next map,
    matching the Wednesday 23:00 scheduled job.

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
        stem = ensure_weekly_map_file(dbx, dropbox_vault_path, sunday)
        return stem is not None
    except FileNotFoundError as exc:
        logger.error("Error: %s", exc)
        return False
    except Exception as exc:
        logger.error("An unexpected error occurred: %s", exc)
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Create weekly map file in Obsidian vault")
    parser.add_argument(
        "--date",
        help="Create the Weekly Map for this Sunday YYYY-MM-DD (or the Sunday of that week)",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    target = None
    if args.date:
        parsed = datetime.strptime(args.date, "%Y-%m-%d")
        _monday, sunday = mon_sun_bounds(parsed)
        target = sunday
    success = create_weekly_map(target_sunday=target)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
