#!/usr/bin/env python3
"""Folder-scoped dry-run report for the insert-only period-note backfill.

Lists ``_Weekly-Cycles``, ``_Weekly-Health-Review``, ``_Weekly-Maps``,
``_Newsletters``, and ``_6-Week-Cycles`` only. Downloads one note at a time
and never uploads. Prints per-type counts and, for each note, whether the
change is insert-only. Asserts that the body stays byte-identical.

Usage:
    python -m scripts.obsidian.workflows.file_updates.report_period_note_backfill
    python -m scripts.obsidian.workflows.file_updates.report_period_note_backfill --type newsletter
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections import Counter
from dataclasses import dataclass

from dotenv import load_dotenv

from services.dropbox.client import get_dropbox_client as _get_dropbox_client
from services.obsidian.utils.dropbox_rev_safe import (
    download_text_with_rev,
    is_conflicted_copy_path,
    is_recently_modified,
)
from services.obsidian.utils.period_frontmatter import (
    PeriodNote,
    VaultPeriodIndex,
    load_vault_period_index,
    note_body,
    overlapping_newsletter_stems,
    plan_insert_only,
)
from scripts.obsidian.workflows.file_updates.update_weekly_cycle_properties import (
    apply_weekly_cycle_properties,
)

load_dotenv()

logger = logging.getLogger(__name__)

ALL_TYPES = (
    "weekly-cycle",
    "health-review",
    "weekly-map",
    "newsletter",
    "long-cycle",
)


@dataclass(frozen=True)
class NoteReport:
    note_type: str
    path: str
    status: str
    inserted_keys: tuple[str, ...]
    body_identical: bool
    skipped_recent: bool = False
    error: str | None = None


def _wikilink_list(stems: list[str]) -> list[str]:
    return [f"[[{stem}]]" for stem in stems]


def _cycle_insert_only(content: str, note: PeriodNote, index: VaultPeriodIndex) -> tuple[str, str, list[str]]:
    newsletter = _wikilink_list(overlapping_newsletter_stems(note.start, note.end, index))
    updated = apply_weekly_cycle_properties(
        content,
        {"Newsletter": newsletter},
        insert_only=True,
    )
    if updated is None:
        return content, "invalid-yaml", []
    if updated == content:
        return content, "noop", []
    return updated, "insert", ["Newsletter"]


def _plan_for_type(
    note_type: str,
    content: str,
    note: PeriodNote,
    index: VaultPeriodIndex,
) -> tuple[str, str, list[str]]:
    if note_type == "weekly-cycle":
        return _cycle_insert_only(content, note, index)
    return plan_insert_only(content, index, note)


def _notes_for_type(note_type: str, index: VaultPeriodIndex) -> list[PeriodNote]:
    mapping = {
        "weekly-cycle": index.weekly_cycles,
        "health-review": index.health_reviews,
        "weekly-map": index.weekly_maps,
        "newsletter": index.newsletters,
        "long-cycle": index.long_cycles,
    }
    notes = []
    for note in mapping[note_type]:
        if is_conflicted_copy_path(note.filename or note.stem) or is_conflicted_copy_path(
            note.path_display
        ):
            continue
        notes.append(note)
    return notes


def report_period_note_backfill(
    *,
    note_types: tuple[str, ...] = ALL_TYPES,
    dbx=None,
    index: VaultPeriodIndex | None = None,
    contents: dict[str, str] | None = None,
) -> list[NoteReport]:
    """Build insert-only plans. ``contents`` maps path_display → text for tests."""
    vault_path = os.getenv("DROPBOX_OBSIDIAN_VAULT_PATH")
    if index is None:
        if not vault_path:
            raise RuntimeError("DROPBOX_OBSIDIAN_VAULT_PATH environment variable not set")
        if dbx is None:
            dbx = _get_dropbox_client()
        index = load_vault_period_index(dbx, vault_path)

    reports: list[NoteReport] = []
    for note_type in note_types:
        for note in _notes_for_type(note_type, index):
            path = note.path_display or note.filename or note.stem
            if contents is not None:
                if path not in contents and (note.filename or "") not in contents:
                    continue
                content = contents.get(path) or contents.get(note.filename or "", "")
                skipped_recent = False
            else:
                if dbx is None or not note.path_display:
                    reports.append(
                        NoteReport(
                            note_type=note_type,
                            path=path,
                            status="error",
                            inserted_keys=(),
                            body_identical=True,
                            error="missing path",
                        )
                    )
                    continue
                downloaded = download_text_with_rev(dbx, note.path_display)
                content = downloaded.content
                skipped_recent = is_recently_modified(downloaded.server_modified)
            try:
                updated, status, inserted = _plan_for_type(
                    note_type, content, note, index
                )
            except Exception as exc:
                reports.append(
                    NoteReport(
                        note_type=note_type,
                        path=path,
                        status="error",
                        inserted_keys=(),
                        body_identical=False,
                        error=str(exc),
                    )
                )
                continue
            body_identical = note_body(content) == note_body(updated)
            reports.append(
                NoteReport(
                    note_type=note_type,
                    path=path,
                    status=status,
                    inserted_keys=tuple(inserted),
                    body_identical=body_identical,
                    skipped_recent=skipped_recent,
                )
            )
    return reports


def format_report(reports: list[NoteReport]) -> str:
    counts: dict[str, Counter] = {}
    lines = ["Period-note insert-only backfill dry-run", ""]
    body_failures = 0
    for report in reports:
        counts.setdefault(report.note_type, Counter())[report.status] += 1
        if not report.body_identical:
            body_failures += 1
            counts[report.note_type]["body-changed"] += 1
        recent = " skipped-recent" if report.skipped_recent else ""
        keys = f" keys={list(report.inserted_keys)}" if report.inserted_keys else ""
        body = " body=identical" if report.body_identical else " BODY-CHANGED"
        lines.append(
            f"  [{report.note_type}] {report.path}: {report.status}{keys}{body}{recent}"
        )
    lines.append("")
    lines.append("Counts")
    for note_type in ALL_TYPES:
        if note_type not in counts:
            continue
        tally = counts[note_type]
        parts = ", ".join(f"{key}={value}" for key, value in sorted(tally.items()))
        lines.append(f"  {note_type}: {sum(tally.values())} notes ({parts})")
    lines.append(f"  body-identical failures: {body_failures}")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Dry-run insert-only backfill report for period notes (no uploads)"
    )
    parser.add_argument(
        "--type",
        choices=ALL_TYPES,
        help="Limit the report to one note type",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    types = (args.type,) if args.type else ALL_TYPES
    reports = report_period_note_backfill(note_types=types)
    text = format_report(reports)
    print(text)
    if any(not report.body_identical for report in reports):
        logger.error("Body was not byte-identical for one or more notes")
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()
