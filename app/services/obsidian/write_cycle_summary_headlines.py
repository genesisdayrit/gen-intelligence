"""Write cycle-summary headlines into the next Weekly Cycle Obsidian note.

The Wednesday 3:30 AM job summarizes the Wed–Tue cycle that just ended and
fills two sections on the **new** cycle note (the Wed–Tue week that starts
at ``cycle_end + 1 day``):

- ``##### Headlines from Last Cycle:``
- ``##### New Projected Headlines (anticipate how you're going to win this week):``

Each section is populated independently, and only when its body is empty or
still a template placeholder (``1.`` / ``-``). User-edited content is left
untouched. Missing notes or headings are skipped with a warning — never
raised as a hard failure, and never written with ``WriteMode.overwrite``.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from typing import Any

import dropbox
from dotenv import load_dotenv

from services.dropbox.client import get_dropbox_client as _get_dropbox_client
from services.obsidian.utils.dropbox_rev_safe import update_with_retry

load_dotenv()

logger = logging.getLogger(__name__)

LAST_CYCLE_HEADING = "##### Headlines from Last Cycle:"
PROJECTED_HEADING = (
    "##### New Projected Headlines (anticipate how you're going to win this week):"
)

# Template seeds these as the only body line under each heading.
_PLACEHOLDER_TOKENS = frozenset({"1.", "-"})

_HEADING_KEYS = (
    ("last_cycle", LAST_CYCLE_HEADING),
    ("projected", PROJECTED_HEADING),
)


def _folder_path_display(entry: dropbox.files.FolderMetadata) -> str:
    """Prefer Dropbox path_display so writes keep vault casing."""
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
        if isinstance(entry, dropbox.files.FolderMetadata) and entry.name.endswith(
            "_Cycles"
        ):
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


def _as_datetime(value: datetime) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.combine(value, datetime.min.time())


def cycle_bounds_for_date(target: datetime) -> tuple[datetime, datetime]:
    """Wed–Tue bounds of the weekly cycle that contains ``target``."""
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


def next_cycle_date_range(cycle_end: datetime) -> tuple[datetime, datetime, str]:
    """Bounds and filename date range for the cycle starting ``cycle_end + 1 day``.

    The summarized cycle ends on Tuesday; the new Weekly Cycle note is the
    Wed–Tue week that begins the following day.
    """
    target = _as_datetime(cycle_end) + timedelta(days=1)
    start, end = cycle_bounds_for_date(target)
    return start, end, format_cycle_date_range(start, end)


def _find_weekly_cycle_file(
    dbx: dropbox.Dropbox, weekly_cycles_folder_path: str, date_range: str
) -> tuple[str, str] | None:
    """Return ``(path_display, name)`` for the cycle note matching ``date_range``.

    Match is case-insensitive so vault casing does not hide the file. Uses
    ``path_display`` so the later rev-safe upload keeps that casing.
    """
    needle = date_range.lower()
    for entry in _list_folder_entries(dbx, weekly_cycles_folder_path):
        if (
            isinstance(entry, dropbox.files.FileMetadata)
            and needle in entry.name.lower()
        ):
            path_display = getattr(entry, "path_display", None) or entry.path_lower
            return path_display, entry.name
    return None


def is_placeholder_body(body: str) -> bool:
    """True when a section body is empty or only template placeholder lines.

    Placeholders are blank lines and the template seeds ``1.``, ``1. ``,
    ``-``, and ``- `` (compared after stripping whitespace).
    """
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped in _PLACEHOLDER_TOKENS:
            continue
        return False
    return True


def _is_section_end(line: str) -> bool:
    stripped = line.strip()
    return stripped == "---" or stripped.startswith("#")


def find_section_span(lines: list[str], heading: str) -> tuple[int, int] | None:
    """Return ``(heading_index, body_end)`` for ``heading``, or None if missing.

    Body runs from the line after the heading up to the next markdown heading
    or a ``---`` rule (exclusive).
    """
    start = None
    for i, line in enumerate(lines):
        if line.strip() == heading:
            start = i
            break
    if start is None:
        return None
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if _is_section_end(lines[i]):
            end = i
            break
    return start, end


def format_last_cycle_headline_markdown(last_cycle_headlines: dict) -> str:
    """Readable nested list of last-cycle headlines (no section heading)."""
    lines: list[str] = []
    idx = 1
    for item in last_cycle_headlines.get("initiative_headlines") or []:
        headlines = [h for h in (item.get("parsed_headlines") or []) if h]
        if not headlines:
            continue
        name = item.get("initiative_name") or "Unknown"
        lines.append(f"{idx}. {name}")
        for i, headline in enumerate(headlines, 1):
            lines.append(f"   {i}. {headline}")
        idx += 1

    other = [h for h in (last_cycle_headlines.get("other_headlines") or []) if h]
    if other:
        lines.append(f"{idx}. Other Headlines")
        for i, headline in enumerate(other, 1):
            lines.append(f"   {i}. {headline}")
    return "\n".join(lines)


def format_projected_headline_markdown(projected_headlines: list[dict]) -> str:
    """Readable numbered list of projected headlines (no section heading)."""
    lines: list[str] = []
    idx = 1
    for item in projected_headlines or []:
        headline = item.get("projected_headline")
        if not headline:
            continue
        name = item.get("initiative_name") or "Unknown"
        lines.append(f"{idx}. **{name}**: {headline}")
        idx += 1
    return "\n".join(lines)


def apply_headline_sections(
    content: str,
    last_cycle_markdown: str,
    projected_markdown: str,
) -> tuple[str | None, dict[str, str]]:
    """Fill placeholder headline sections. Returns ``(updated_or_none, meta)``.

    Each section is independent: an edited section is skipped while the other
    may still be filled. Missing headings are recorded as ``missing`` and
    never invented.
    """
    lines = content.split("\n")
    meta: dict[str, str] = {"last_cycle": "skipped", "projected": "skipped"}
    bodies = {
        "last_cycle": last_cycle_markdown,
        "projected": projected_markdown,
    }

    operations: list[tuple[str, int, int, str]] = []
    for key, heading in _HEADING_KEYS:
        span = find_section_span(lines, heading)
        if span is None:
            logger.warning(
                "Weekly Cycle note is missing heading %r; skipping that section",
                heading,
            )
            meta[key] = "missing"
            continue
        operations.append((key, span[0], span[1], bodies[key]))

    # Apply from the bottom so earlier spans keep valid indices.
    operations.sort(key=lambda op: op[1], reverse=True)
    changed = False

    for key, start, end, body_md in operations:
        current_body = "\n".join(lines[start + 1 : end])
        if not is_placeholder_body(current_body):
            logger.info(
                "Skipping %s headline section: already has user content",
                key,
            )
            meta[key] = "skipped"
            continue
        if not (body_md or "").strip():
            logger.info("Skipping %s headline section: no generated headlines", key)
            meta[key] = "skipped"
            continue
        replacement = body_md.split("\n")
        if replacement[-1] != "":
            replacement.append("")
        lines[start + 1 : end] = replacement
        meta[key] = "updated"
        changed = True

    if not changed:
        return None, meta
    return "\n".join(lines), meta


def write_cycle_summary_headlines(
    cycle_end: datetime,
    last_cycle_headlines: dict,
    projected_headlines: list[dict],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Write headline sections into the Weekly Cycle note starting after ``cycle_end``.

    Returns a result dict. Missing vault config, folders, files, or headings
    are skipped with warnings rather than raised. Unexpected Dropbox errors
    propagate so the caller can isolate them from email send.
    """
    start, end, date_range = next_cycle_date_range(cycle_end)
    result: dict[str, Any] = {
        "status": "skipped",
        "date_range": date_range,
        "cycle_start": start.date().isoformat(),
        "cycle_end": end.date().isoformat(),
        "path": None,
        "last_cycle": "skipped",
        "projected": "skipped",
    }

    if dry_run:
        logger.info(
            "Dry run: skipping Obsidian headline write for new cycle %s",
            date_range,
        )
        result["status"] = "dry_run"
        return result

    vault_path = os.getenv("DROPBOX_OBSIDIAN_VAULT_PATH")
    if not vault_path:
        logger.warning(
            "DROPBOX_OBSIDIAN_VAULT_PATH not set; skipping cycle headline write"
        )
        result["status"] = "skipped"
        return result

    last_md = format_last_cycle_headline_markdown(last_cycle_headlines)
    projected_md = format_projected_headline_markdown(projected_headlines)

    dbx = _get_dropbox_client()
    try:
        weekly_cycles_folder = _resolve_weekly_cycles_folder(dbx, vault_path)
    except FileNotFoundError as exc:
        logger.warning(
            "Could not resolve Weekly Cycles folder; skipping headline write: %s",
            exc,
        )
        result["status"] = "missing"
        return result

    found = _find_weekly_cycle_file(dbx, weekly_cycles_folder, date_range)
    if found is None:
        logger.warning(
            "Could not find Weekly Cycle note for date range %s; "
            "skipping headline write",
            date_range,
        )
        result["status"] = "missing"
        return result

    file_path, file_name = found
    result["path"] = file_path
    logger.info(
        "Writing cycle headlines into %s (new cycle %s, %s to %s)",
        file_name,
        date_range,
        start.date(),
        end.date(),
    )

    def apply_fn(content: str):
        return apply_headline_sections(content, last_md, projected_md)

    status, meta, _updated = update_with_retry(
        dbx,
        file_path,
        apply_fn,
        defer={
            "source": "cycle_summary",
            "kind": "weekly_cycle_headlines",
            "payload_ref": date_range,
            "target": file_path,
        },
    )
    if isinstance(meta, dict):
        result["last_cycle"] = meta.get("last_cycle", "skipped")
        result["projected"] = meta.get("projected", "skipped")

    if status == "missing":
        logger.warning(
            "Weekly Cycle note disappeared before download: %s; skipping",
            file_path,
        )
        result["status"] = "missing"
        return result
    if status == "error":
        logger.warning(
            "No Dropbox rev on download for %s; skipping headline write",
            file_path,
        )
        result["status"] = "error"
        return result

    result["status"] = status
    if status == "skipped":
        logger.info("No headline sections needed writing in %s", file_path)
    elif status == "deferred":
        logger.warning("Deferred headline write for %s after rev conflict", file_path)
    else:
        logger.info(
            "Updated Weekly Cycle headlines in %s (last_cycle=%s, projected=%s)",
            file_path,
            result["last_cycle"],
            result["projected"],
        )
    return result
