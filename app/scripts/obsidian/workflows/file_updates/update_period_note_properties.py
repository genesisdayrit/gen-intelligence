#!/usr/bin/env python3
"""Rev-safe YAML frontmatter updater for period notes.

Rewrites structured vault-link frontmatter on an existing Weekly Health
Review, Weekly Map, Newsletter, or Long-Cycle note. Prefers on-disk
filenames and predicts deterministic wikilinks when targets are not
created yet. Preserves extra user-added YAML keys and body content.
Health reviews also strip legacy plain-text ``Start Date:`` / ``End Date:``
lines. Newsletters with no frontmatter (including empty files) get a
block prepended; the body is left alone.

Usage:
    python -m scripts.obsidian.workflows.file_updates.update_period_note_properties \\
        --type health-review --date 2026-12-30
    python -m scripts.obsidian.workflows.file_updates.update_period_note_properties \\
        --type weekly-map --date 2027-01-03 --dry-run
    python -m scripts.obsidian.workflows.file_updates.update_period_note_properties \\
        --type long-cycle --date 2026-12-26
    python -m scripts.obsidian.workflows.file_updates.update_period_note_properties \\
        --type newsletter --date 2027-01-03 --dry-run
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, datetime

from dotenv import load_dotenv

from services.dropbox.client import get_dropbox_client as _get_dropbox_client
from services.obsidian.utils.dropbox_rev_safe import update_with_retry
from services.obsidian.utils.period_frontmatter import (
    PeriodNote,
    VaultPeriodIndex,
    apply_health_review_update,
    apply_long_cycle_update,
    apply_newsletter_update,
    apply_weekly_map_update,
    load_vault_period_index,
    mon_sun_bounds,
    note_containing,
)

load_dotenv()

logger = logging.getLogger(__name__)

TYPE_HEALTH_REVIEW = "health-review"
TYPE_WEEKLY_MAP = "weekly-map"
TYPE_LONG_CYCLE = "long-cycle"
TYPE_NEWSLETTER = "newsletter"
NOTE_TYPES = (
    TYPE_HEALTH_REVIEW,
    TYPE_WEEKLY_MAP,
    TYPE_LONG_CYCLE,
    TYPE_NEWSLETTER,
)


def _parse_iso_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def resolve_target_note(
    note_type: str,
    target: date,
    index: VaultPeriodIndex,
) -> PeriodNote | None:
    """Find the on-disk period note covering ``target`` for ``note_type``."""
    if note_type == TYPE_HEALTH_REVIEW:
        return note_containing(index.health_reviews, target)
    if note_type == TYPE_LONG_CYCLE:
        return note_containing(index.long_cycles, target)
    monday, sunday = mon_sun_bounds(target)
    collection = (
        index.newsletters if note_type == TYPE_NEWSLETTER else index.weekly_maps
    )
    for note in collection:
        if note.start == monday and note.end == sunday:
            return note
    return note_containing(collection, target)


def _apply_for_type(note_type: str):
    if note_type == TYPE_HEALTH_REVIEW:
        return apply_health_review_update
    if note_type == TYPE_WEEKLY_MAP:
        return apply_weekly_map_update
    if note_type == TYPE_NEWSLETTER:
        return apply_newsletter_update
    return apply_long_cycle_update


def update_period_note_properties(
    note_type: str,
    target: date,
    *,
    dry_run: bool = False,
) -> bool:
    """Update YAML properties on the period note covering ``target``.

    Returns True on success, skip (missing file), dry-run, or deferred
    rev conflict. False on error.
    """
    if note_type not in NOTE_TYPES:
        logger.error("Unsupported note type %s", note_type)
        return False

    vault_path = os.getenv("DROPBOX_OBSIDIAN_VAULT_PATH")
    if not vault_path:
        logger.error("DROPBOX_OBSIDIAN_VAULT_PATH environment variable not set")
        return False

    try:
        dbx = _get_dropbox_client()
        index = load_vault_period_index(dbx, vault_path)
        note = resolve_target_note(note_type, target, index)
        if note is None or not note.path_display:
            logger.warning(
                "No %s note found covering %s — skipping update.",
                note_type,
                target.isoformat(),
            )
            return False

        apply_fn = _apply_for_type(note_type)
        upload_path = note.path_display

        if dry_run:
            from services.obsidian.utils.dropbox_rev_safe import download_text_with_rev

            downloaded = download_text_with_rev(dbx, upload_path)
            updated = apply_fn(downloaded.content, index, note)
            logger.info("Dry run for %s (rev=%s). Would write:\n%s", upload_path, downloaded.rev, updated)
            print(updated)
            return True

        def apply_properties(content: str):
            updated = apply_fn(content, index, note)
            return updated, True

        status, _meta, _updated = update_with_retry(
            dbx,
            upload_path,
            apply_properties,
            defer={
                "source": "period_note_properties",
                "kind": f"{note_type}_properties",
                "payload_ref": note.filename or note.stem,
                "target": upload_path,
                "payload": {
                    "type": note_type,
                    "date": target.isoformat(),
                },
            },
        )
        if status == "error":
            logger.error("No Dropbox rev on download for %s; skipping overwrite.", upload_path)
            return False
        if status == "missing":
            logger.warning("File missing during update: %s", upload_path)
            return True
        if status == "deferred":
            logger.warning(
                "Deferred %s properties for %s (rev conflict; no overwrite)",
                note_type,
                upload_path,
            )
            return True
        logger.info("Updated file uploaded successfully: %s", upload_path)
        return True
    except FileNotFoundError as exc:
        logger.warning("Skipping %s update: %s", note_type, exc)
        return False
    except Exception as exc:
        logger.error("An unexpected error occurred: %s", exc)
        return False


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Update YAML frontmatter on a Weekly Health Review, Weekly Map, Newsletter, or Long-Cycle note"
    )
    parser.add_argument(
        "--type",
        required=True,
        choices=NOTE_TYPES,
        help="Period note type to update",
    )
    parser.add_argument(
        "--date",
        required=True,
        help="YYYY-MM-DD contained in the target note (Wed–Tue, Mon–Sun newsletter/map, or long-cycle range)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the rewritten note without uploading",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    success = update_period_note_properties(
        args.type,
        _parse_iso_date(args.date),
        dry_run=args.dry_run,
    )
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
