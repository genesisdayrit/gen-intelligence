#!/usr/bin/env python3
"""Rev-safe YAML frontmatter updater for period notes.

Rewrites structured vault-link frontmatter on an existing Weekly Health
Review, Weekly Map, Newsletter, or Long-Cycle note. Prefers on-disk
filenames and predicts deterministic wikilinks when targets are not
created yet. The body is never rewritten. ``--insert-only`` inserts just
Newsletter / ``_Newsletters`` (or missing newsletter keys) without
re-dumping existing YAML.

Usage:
    python -m scripts.obsidian.workflows.file_updates.update_period_note_properties \\
        --type health-review --date 2026-12-30 --insert-only --dry-run
    python -m scripts.obsidian.workflows.file_updates.update_period_note_properties \\
        --type newsletter --date 2027-01-03 --insert-only
    python -m scripts.obsidian.workflows.file_updates.update_period_note_properties \\
        --type long-cycle --path "6-Week Cycle 18 (2026.12.26 - 2027.02.05).md" --insert-only
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, datetime

from dotenv import load_dotenv

from services.dropbox.client import get_dropbox_client as _get_dropbox_client
from services.obsidian.utils.dropbox_rev_safe import (
    is_conflicted_copy_path,
    update_with_retry,
)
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


def _collection_for_type(note_type: str, index: VaultPeriodIndex) -> list[PeriodNote]:
    if note_type == TYPE_HEALTH_REVIEW:
        return index.health_reviews
    if note_type == TYPE_LONG_CYCLE:
        return index.long_cycles
    if note_type == TYPE_NEWSLETTER:
        return index.newsletters
    return index.weekly_maps


def resolve_target_note(
    note_type: str,
    target: date,
    index: VaultPeriodIndex,
) -> PeriodNote | None:
    """Find the on-disk period note covering ``target`` for ``note_type``.

    Long-cycles that share a boundary day prefer the period that *starts* on
    ``target``. Conflicted copies are never selected.
    """
    collection = [
        note
        for note in _collection_for_type(note_type, index)
        if not is_conflicted_copy_path(note.filename or note.stem)
        and not is_conflicted_copy_path(note.path_display)
    ]
    if note_type == TYPE_HEALTH_REVIEW:
        return note_containing(collection, target)
    if note_type == TYPE_LONG_CYCLE:
        return note_containing(collection, target)
    monday, sunday = mon_sun_bounds(target)
    for note in collection:
        if note.start == monday and note.end == sunday:
            return note
    return note_containing(collection, target)


def resolve_target_note_by_path(
    note_type: str,
    path: str,
    index: VaultPeriodIndex,
) -> PeriodNote | None:
    """Match ``--path`` against path_display or filename."""
    if is_conflicted_copy_path(path):
        return None
    needle = path.rstrip("/").rsplit("/", 1)[-1]
    for note in _collection_for_type(note_type, index):
        if is_conflicted_copy_path(note.filename or "") or is_conflicted_copy_path(
            note.path_display
        ):
            continue
        filename = note.filename or f"{note.stem}.md"
        display = note.path_display or ""
        if path in {filename, note.stem, display} or display.endswith("/" + needle):
            return note
        if filename == needle:
            return note
    return None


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
    target: date | None = None,
    *,
    dry_run: bool = False,
    insert_only: bool = False,
    path: str | None = None,
) -> bool:
    """Update YAML properties on the period note covering ``target``.

    Returns True on success, skip (missing file), dry-run, or deferred
    rev conflict. False on error. ``--insert-only`` writes only Newsletter
    / ``_Newsletters`` (or missing newsletter keys). ``--path`` targets a
    specific file, including unpadded legacy names.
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
        if path:
            note = resolve_target_note_by_path(note_type, path, index)
            if note is None:
                logger.warning("No %s note found for path %s — skipping.", note_type, path)
                return False
        else:
            if target is None:
                logger.error("Either --date or --path is required")
                return False
            note = resolve_target_note(note_type, target, index)
            if note is None or not note.path_display:
                logger.warning(
                    "No %s note found covering %s — skipping update.",
                    note_type,
                    target.isoformat(),
                )
                return False
        if not note.path_display:
            logger.warning("No path_display for %s; skipping.", note.stem)
            return False
        if is_conflicted_copy_path(note.path_display) or is_conflicted_copy_path(
            note.filename
        ):
            logger.warning("Skipping conflicted copy: %s", note.path_display)
            return False

        apply_fn = _apply_for_type(note_type)
        upload_path = note.path_display

        if dry_run:
            from services.obsidian.utils.dropbox_rev_safe import download_text_with_rev

            downloaded = download_text_with_rev(dbx, upload_path)
            updated = apply_fn(
                downloaded.content, index, note, insert_only=insert_only
            )
            logger.info("Dry run for %s (rev=%s). Would write:\n%s", upload_path, downloaded.rev, updated)
            print(updated)
            return True

        def apply_properties(content: str):
            updated = apply_fn(content, index, note, insert_only=insert_only)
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
                    "date": (target or note.start).isoformat(),
                    "insert_only": insert_only,
                },
            },
        )
        if status == "error":
            logger.error("No Dropbox rev on download for %s; skipping overwrite.", upload_path)
            return False
        if status == "missing":
            logger.warning("File missing during update: %s", upload_path)
            return True
        if status == "skipped_recent":
            logger.warning(
                "Skipped %s: Dropbox server_modified is under 120s old",
                upload_path,
            )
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
        help="YYYY-MM-DD contained in the target note (Wed–Tue, Mon–Sun newsletter/map, or long-cycle range)",
    )
    parser.add_argument(
        "--path",
        help="Exact Dropbox path or filename of the note to update",
    )
    parser.add_argument(
        "--insert-only",
        action="store_true",
        help="Insert only Newsletter / _Newsletters (or missing newsletter keys); leave other YAML and the body unchanged",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the rewritten note without uploading",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    if not args.date and not args.path:
        parser.error("either --date or --path is required")
    success = update_period_note_properties(
        args.type,
        _parse_iso_date(args.date) if args.date else None,
        dry_run=args.dry_run,
        insert_only=args.insert_only,
        path=args.path,
    )
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
