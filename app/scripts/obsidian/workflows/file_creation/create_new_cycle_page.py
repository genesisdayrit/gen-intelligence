#!/usr/bin/env python3
"""Create new weekly cycle file in Obsidian vault via Dropbox.

Creates a numbered weekly cycle file with a Wed-Tue date range in the
vault's _Cycles/_Weekly-Cycles folder. Auto-increments the cycle number
and skips creation if a file with the same date range exists.

YAML frontmatter (cycle dates and linked vault properties) is written
first. The note body is the vault template
``*_Templates/cycle-templates/weekly-cycle-review-retro-planning-template.md``
(sibling of ``weekly_cycle_template.md``; lookup uses that exact stem so
the sibling is never chosen). The ``_Templates`` folder is resolved by
suffix, so a numbered prefix like ``15_Templates`` matches. The template
body is appended verbatim underneath the YAML. If a template ever includes
YAML frontmatter, that block is stripped and ignored (logged) so generated
properties are not duplicated or overridden.

The live template already includes Review / Retrospective / Cycle
Planning plus ``### Wednesday -`` … ``### Tuesday -`` day headings (with
``---`` dividers) and ``### Other Notes and Follow-Up:``. When the
template loads, those headings are not duplicated from the hardcoded
fallback. If the templates folder, ``cycle-templates`` subfolder, or
template file is missing or cannot be downloaded/decoded, logs a warning
and falls back to the hardcoded Wed–Tue day-heading layout so the note
is still created.

Scheduled Tuesday 01:30 ``SYSTEM_TZ`` creates next week's cycle (the
Wednesday after ``now``). ``ensure_weekly_cycle_file`` can also create
the Wed-Tue note containing a target date when
``update_daily_journal_properties`` self-heals a missing ``_Cycles`` link.

Usage:
    python -m scripts.obsidian.workflows.file_creation.create_new_cycle_page
"""

import argparse
import logging
import os
import sys
from datetime import date, datetime, timedelta

import dropbox
import pytz
import yaml
from dotenv import load_dotenv

from services.dropbox.client import get_dropbox_client as _get_dropbox_client
from services.obsidian.utils.dropbox_rev_safe import create_or_defer

load_dotenv()

logger = logging.getLogger(__name__)

timezone_str = os.getenv("SYSTEM_TIMEZONE", "America/Los_Angeles")

# Exact headings Weekly Cycle writers look up (`line.strip() == "### Wednesday -"`).
WEEKLY_CYCLE_DAY_NAMES = (
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
    "Monday",
    "Tuesday",
)
WEEKLY_CYCLE_DAY_HEADINGS = tuple(
    f"### {name} -" for name in WEEKLY_CYCLE_DAY_NAMES
)

# Vault path pieces — resolved through folder helpers, never concatenated
# onto DROPBOX_OBSIDIAN_VAULT_PATH. STEM is the exact filename stem so the
# sibling ``weekly_cycle_template.md`` in the same folder cannot match.
WEEKLY_CYCLE_TEMPLATES_SUFFIX = "_Templates"
WEEKLY_CYCLE_TEMPLATE_SUBFOLDER = "cycle-templates"
WEEKLY_CYCLE_TEMPLATE_STEM = "weekly-cycle-review-retro-planning-template"


def _folder_path_display(entry: dropbox.files.FolderMetadata) -> str:
    """Prefer Dropbox path_display so creates keep vault casing."""
    return getattr(entry, "path_display", None) or entry.path_lower


def _list_folder_entries(dbx: dropbox.Dropbox, folder_path: str) -> list:
    """List all entries in a Dropbox folder, handling pagination."""
    entries = []
    result = dbx.files_list_folder(folder_path)
    entries.extend(result.entries)
    while result.has_more:
        result = dbx.files_list_folder_continue(result.cursor)
        entries.extend(result.entries)
    return entries


def _find_cycles_folder(dbx: dropbox.Dropbox, vault_path: str) -> str:
    """Find folder ending with '_Cycles' in the vault (path_display)."""
    for entry in _list_folder_entries(dbx, vault_path):
        if isinstance(entry, dropbox.files.FolderMetadata) and entry.name.endswith("_Cycles"):
            return _folder_path_display(entry)
    raise FileNotFoundError("Could not find a folder ending with '_Cycles' in Dropbox")


def _resolve_weekly_cycles_folder(dbx: dropbox.Dropbox, vault_path: str) -> str:
    """Return the ``_Weekly-Cycles`` folder path_display under ``*_Cycles``."""
    cycles_folder_path = _find_cycles_folder(dbx, vault_path)
    for entry in _list_folder_entries(dbx, cycles_folder_path):
        if isinstance(entry, dropbox.files.FolderMetadata) and entry.name.endswith(
            "_Weekly-Cycles"
        ):
            return _folder_path_display(entry)
    raise FileNotFoundError("'_Weekly-Cycles' subfolder not found")


def _as_datetime(value: datetime | date) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.combine(value, datetime.min.time())


def _stem(filename: str) -> str:
    if filename.lower().endswith(".md"):
        return filename[:-3]
    return filename


def _now() -> datetime:
    return datetime.now(pytz.timezone(timezone_str))


def next_cycle_wednesday(now: datetime) -> datetime:
    """Wednesday that starts the next weekly cycle.

    A Wednesday run still targets the following week, matching the
    Tuesday 01:30 scheduled job (next Wednesday after ``now``).
    """
    days_until_next_wednesday = (2 - now.weekday()) % 7
    if days_until_next_wednesday == 0:
        days_until_next_wednesday = 7
    return now + timedelta(days=days_until_next_wednesday)


def cycle_bounds_for_date(target: datetime | date) -> tuple[datetime, datetime]:
    """Wed-Tue bounds of the weekly cycle that contains ``target``."""
    day = _as_datetime(target)
    days_since_wednesday = (day.weekday() - 2) % 7
    cycle_start = day - timedelta(days=days_since_wednesday)
    cycle_end = cycle_start + timedelta(days=6)
    return cycle_start, cycle_end


def format_cycle_date_range(cycle_start: datetime, cycle_end: datetime) -> str:
    """Format ``(Oct. 28 - Nov. 03, 2026)`` for the cycle filename."""
    formatted_wednesday = cycle_start.strftime("%b. %d")
    formatted_tuesday = cycle_end.strftime("%b. %d, %Y")
    return f"({formatted_wednesday} - {formatted_tuesday})"


def cycle_filename(cycle_number: int, date_range: str) -> str:
    return f"Cycle {cycle_number} {date_range}.md"


def _fetch_last_cycle_number(entries: list) -> int:
    """Get the highest cycle number from existing files."""
    from services.obsidian.utils.dropbox_rev_safe import is_conflicted_copy_path

    cycle_numbers = []
    for entry in entries:
        if not isinstance(entry, dropbox.files.FileMetadata):
            continue
        if not entry.name.startswith("Cycle "):
            continue
        if is_conflicted_copy_path(entry.name):
            continue
        try:
            cycle_numbers.append(int(entry.name.split(" ")[1]))
        except (IndexError, ValueError):
            continue
    return max(cycle_numbers) if cycle_numbers else 0


def _find_existing_cycle_filename(entries: list, date_range: str) -> str | None:
    """Return the on-disk filename if a cycle note for ``date_range`` exists."""
    from services.obsidian.utils.dropbox_rev_safe import is_conflicted_copy_path

    needle = date_range.lower()
    for entry in entries:
        if not isinstance(entry, dropbox.files.FileMetadata):
            continue
        if is_conflicted_copy_path(entry.name):
            continue
        if needle in entry.name.lower():
            return entry.name
    return None


def _safe_list_folder_entries(dbx: dropbox.Dropbox, folder_path: str) -> list:
    """List folder entries, returning [] (and logging) on Dropbox errors."""
    try:
        return _list_folder_entries(dbx, folder_path)
    except dropbox.exceptions.ApiError as e:
        logger.warning("Error fetching folder list from %s: %s", folder_path, e)
        return []


def _folder_lookup_path(entry: dropbox.files.FolderMetadata) -> str:
    """Prefer path_lower for template lookups (matches daily-action helpers)."""
    return entry.path_lower or _folder_path_display(entry)


def _find_folder_ending_with(
    dbx: dropbox.Dropbox, base_path: str, suffix: str
) -> str | None:
    """Search for a folder whose name ends with suffix (e.g. ``_Templates``)."""
    for entry in _safe_list_folder_entries(dbx, base_path):
        if isinstance(entry, dropbox.files.FolderMetadata) and entry.name.endswith(suffix):
            return _folder_lookup_path(entry)
    logger.warning("No folder ending with '%s' found in '%s'.", suffix, base_path)
    return None


def _find_folder_in_path(
    dbx: dropbox.Dropbox, base_path: str, search_term: str
) -> str | None:
    """Search for a folder whose name contains search_term (case-insensitive)."""
    needle = search_term.lower()
    for entry in _safe_list_folder_entries(dbx, base_path):
        if isinstance(entry, dropbox.files.FolderMetadata) and needle in entry.name.lower():
            return _folder_lookup_path(entry)
    logger.warning("No folder containing '%s' found in '%s'.", search_term, base_path)
    return None


def _lookup_file_stem_in_folder(
    dbx: dropbox.Dropbox, folder_path: str, file_stem: str
) -> tuple[str | None, str | None]:
    """Find a file whose stem equals ``file_stem`` (case-insensitive).

    Exact stem match only — a contains check on ``weekly`` / ``cycle`` /
    ``template`` would also hit sibling ``weekly_cycle_template.md``.
    """
    target = _stem(file_stem).lower()
    for entry in _safe_list_folder_entries(dbx, folder_path):
        if not isinstance(entry, dropbox.files.FileMetadata):
            continue
        if _stem(entry.name).lower() == target:
            return entry.path_lower, entry.name
    logger.warning(
        "No file with stem '%s' found in '%s'.",
        file_stem,
        folder_path,
    )
    return None, None


def _find_weekly_cycle_template_path(dbx: dropbox.Dropbox, vault_path: str) -> str | None:
    """Resolve ``*_Templates/cycle-templates/weekly-cycle-review-retro-planning-template.md``."""
    templates_folder = _find_folder_ending_with(
        dbx, vault_path, WEEKLY_CYCLE_TEMPLATES_SUFFIX
    )
    if not templates_folder:
        logger.warning(
            "Weekly Cycle template folder (*%s) not found; using hardcoded fallback body.",
            WEEKLY_CYCLE_TEMPLATES_SUFFIX,
        )
        return None

    cycle_templates_folder = _find_folder_in_path(
        dbx, templates_folder, WEEKLY_CYCLE_TEMPLATE_SUBFOLDER
    )
    if not cycle_templates_folder:
        logger.warning(
            "Weekly Cycle template subfolder '%s' not found under %s; "
            "using hardcoded fallback body.",
            WEEKLY_CYCLE_TEMPLATE_SUBFOLDER,
            templates_folder,
        )
        return None

    template_path, _name = _lookup_file_stem_in_folder(
        dbx, cycle_templates_folder, WEEKLY_CYCLE_TEMPLATE_STEM
    )
    if not template_path:
        logger.warning(
            "Weekly Cycle template '%s' not found in %s; using hardcoded fallback body.",
            WEEKLY_CYCLE_TEMPLATE_STEM,
            cycle_templates_folder,
        )
        return None
    return template_path


def _load_weekly_cycle_template(dbx: dropbox.Dropbox, vault_path: str) -> str | None:
    """Download the vault Weekly Cycle template, or None on failure."""
    template_path = _find_weekly_cycle_template_path(dbx, vault_path)
    if not template_path:
        return None
    try:
        _, response = dbx.files_download(template_path)
        raw = response.content.decode("utf-8")
    except (dropbox.exceptions.ApiError, dropbox.exceptions.HttpError) as e:
        logger.warning(
            "Could not download Weekly Cycle template from %s; "
            "using hardcoded fallback body: %s",
            template_path,
            e,
        )
        return None
    except UnicodeDecodeError as e:
        logger.warning(
            "Could not decode Weekly Cycle template from %s; "
            "using hardcoded fallback body: %s",
            template_path,
            e,
        )
        return None
    except Exception as e:
        logger.warning(
            "Failed reading Weekly Cycle template from %s; "
            "using hardcoded fallback body: %s",
            template_path,
            e,
        )
        return None

    logger.info("Using Weekly Cycle template from %s", template_path)
    return raw


def _strip_template_frontmatter(content: str) -> str:
    """Return the template body, ignoring YAML frontmatter if present.

    The live template is body-only. If frontmatter reappears, strip it and
    log so generated YAML properties are never duplicated or overridden.
    A later ``---`` divider in the body is left intact.
    """
    if not content.startswith("---"):
        return content

    lines = content.split("\n")
    if not lines or lines[0].strip() != "---":
        return content

    yaml_end_index = -1
    for i, line in enumerate(lines[1:], 1):
        if line.strip() == "---":
            yaml_end_index = i
            break

    if yaml_end_index == -1:
        return content

    yaml_block = "\n".join(lines[1:yaml_end_index])
    try:
        parsed = yaml.safe_load(yaml_block) if yaml_block.strip() else {}
    except yaml.YAMLError:
        return content

    if parsed is None:
        parsed = {}
    if not isinstance(parsed, dict):
        return content

    keys = list(parsed.keys())
    logger.warning(
        "Ignoring YAML frontmatter on Weekly Cycle template (%s); "
        "using generated cycle properties only.",
        keys,
    )
    return "\n".join(lines[yaml_end_index + 1:]).lstrip("\n")


def _resolve_weekly_cycle_template_body(template_content: str | None) -> str | None:
    """Stripped template body, or None so ``build_cycle_content`` uses fallback headings."""
    if template_content is None:
        return None
    return _strip_template_frontmatter(template_content)


def _hardcoded_day_heading_body() -> str:
    """Wed–Tue day headings with ``---`` dividers (writer-compatible fallback)."""
    lines: list[str] = []
    for index, heading in enumerate(WEEKLY_CYCLE_DAY_HEADINGS):
        lines.append(heading)
        lines.append("")
        if index < len(WEEKLY_CYCLE_DAY_HEADINGS) - 1:
            lines.append("---")
            lines.append("")
    return "\n".join(lines)


def build_cycle_content(
    cycle_start: datetime,
    cycle_end: datetime,
    cycle_number: int,
    *,
    dbx: dropbox.Dropbox | None = None,
    vault_path: str | None = None,
    weekly_cycle_entries: list | None = None,
    template_body: str | None = None,
) -> str:
    """Build create-only cycle note: YAML frontmatter, then template or fallback.

    Cycle start/end live only in YAML. Linked properties are resolved even
    when target notes do not exist yet. When ``template_body`` is set it is
    used verbatim under the frontmatter (the live vault template already
    includes day headings). Otherwise the hardcoded day-heading layout is
    used. Writers look up exact lines ``### Wednesday -`` … ``### Tuesday -``.
    """
    from scripts.obsidian.workflows.file_updates.update_weekly_cycle_properties import (
        dump_weekly_cycle_frontmatter,
        resolve_weekly_cycle_properties,
    )

    properties = resolve_weekly_cycle_properties(
        cycle_start,
        cycle_end,
        cycle_number,
        dbx=dbx,
        vault_path=vault_path,
        weekly_cycle_entries=weekly_cycle_entries,
    )
    body = template_body if template_body is not None else _hardcoded_day_heading_body()
    return dump_weekly_cycle_frontmatter(properties) + "\n" + body


def ensure_weekly_cycle_file(
    dbx: dropbox.Dropbox,
    vault_path: str,
    target_date: datetime | date,
) -> str | None:
    """Create the Wed-Tue cycle note containing ``target_date`` if missing.

    Uses the on-disk ``path_display`` of ``*_Cycles/_Weekly-Cycles`` so the
    upload path keeps vault casing. Cycle number is previous max + 1.
    Create-only (``WriteMode.add``); never overwrites an existing date
    range. Returns the wikilink stem, preserving existing casing when the
    file is already there. ``None`` on error.
    """
    cycle_start, cycle_end = cycle_bounds_for_date(target_date)
    date_range = format_cycle_date_range(cycle_start, cycle_end)

    try:
        weekly_cycles_folder_path = _resolve_weekly_cycles_folder(dbx, vault_path)
    except FileNotFoundError as e:
        logger.error("Error: %s", e)
        return None

    entries = _list_folder_entries(dbx, weekly_cycles_folder_path)
    existing_name = _find_existing_cycle_filename(entries, date_range)
    if existing_name:
        logger.info(
            "A file with the date range '%s' already exists. Skipping creation.",
            date_range,
        )
        return _stem(existing_name)

    new_cycle_number = _fetch_last_cycle_number(entries) + 1
    file_name = cycle_filename(new_cycle_number, date_range)
    upload_path = f"{weekly_cycles_folder_path}/{file_name}"
    template_body = _resolve_weekly_cycle_template_body(
        _load_weekly_cycle_template(dbx, vault_path)
    )
    file_content = build_cycle_content(
        cycle_start,
        cycle_end,
        new_cycle_number,
        dbx=dbx,
        vault_path=vault_path,
        weekly_cycle_entries=entries,
        template_body=template_body,
    )
    created = create_or_defer(
        dbx,
        upload_path,
        file_content,
        defer={
            "source": "create_new_cycle_page",
            "kind": "weekly_cycle",
            "payload_ref": file_name,
            "target": upload_path,
        },
    )
    if not created:
        existing_name = _find_existing_cycle_filename(
            _list_folder_entries(dbx, weekly_cycles_folder_path),
            date_range,
        )
        if existing_name:
            return _stem(existing_name)
        logger.warning("Could not create or find weekly cycle file '%s'.", file_name)
        return None

    logger.info("Successfully created file '%s' in Dropbox.", file_name)
    return _stem(file_name)


def create_new_cycle_page(target_date: datetime | date | None = None) -> bool:
    """Create a weekly cycle file in the Obsidian vault.

    When ``target_date`` is omitted, creates next week's cycle (Wednesday
    after ``now``), matching the Tuesday 01:30 scheduled job. When a date
    is given, creates the Wed-Tue cycle that contains that date.

    Returns:
        True if the file was created or already exists, False on error.
    """
    dropbox_vault_path = os.getenv("DROPBOX_OBSIDIAN_VAULT_PATH")
    if not dropbox_vault_path:
        logger.error("DROPBOX_OBSIDIAN_VAULT_PATH environment variable not set")
        return False

    try:
        dbx = _get_dropbox_client()
        target = target_date if target_date is not None else next_cycle_wednesday(_now())
        stem = ensure_weekly_cycle_file(dbx, dropbox_vault_path, target)
        return stem is not None
    except FileNotFoundError as e:
        logger.error(f"Error: {e}")
        return False
    except Exception as e:
        logger.error(f"An unexpected error occurred: {e}")
        return False


def main():
    parser = argparse.ArgumentParser(description="Create new weekly cycle file in Obsidian vault")
    parser.add_argument(
        "--date",
        help="Create the cycle containing this YYYY-MM-DD instead of next Wednesday",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    target = None
    if args.date:
        target = datetime.strptime(args.date, "%Y-%m-%d")
    success = create_new_cycle_page(target_date=target)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
