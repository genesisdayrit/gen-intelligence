"""YAML frontmatter + deterministic vault links for period notes.

Covers Weekly Health Reviews (Wed–Tue), Weekly Maps (Mon–Sun),
Weekly Newsletters (Mon–Sun, named by Sunday), and Long-Cycles
(6-Week Cycle / 2-Week Cooling Period). Creation scripts and the
rev-safe updater share these builders so pre-creation wikilinks stay
deterministic: prefer on-disk ``path_display`` stems, otherwise
predict from anchors and date math.

Does not touch weekly cycle *creation* (``create_new_cycle_page``).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Iterable

import dropbox
import yaml

logger = logging.getLogger(__name__)

KIND_CYCLE = "Cycle"
KIND_HEALTH_REVIEW = "Weekly Health Review"
KIND_WEEKLY_MAP = "Weekly Map"
KIND_NEWSLETTER = "Weekly Newsletter"
KIND_SIX_WEEK = "6-Week Cycle"
KIND_COOLING = "2-Week Cooling Period"

SIX_WEEK_LENGTH_DAYS = 42
COOLING_LENGTH_DAYS = 14

HEALTH_REVIEW_KEYS = (
    "Start Date",
    "End Date",
    "Previous Health Review",
    "Next Health Review",
    "_Cycles",
    "_Long-Cycle",
    "Weekly Map",
    "Newsletter",
    "Journals",
)

WEEKLY_MAP_KEYS = (
    "Week Start Date",
    "Week End Date",
    "Previous Weekly Map",
    "Next Weekly Map",
    "_Cycles",
    "_Long-Cycle",
    "_Weekly Health Reviews",
    "Newsletter",
    "Journals",
)

LONG_CYCLE_KEYS = (
    "Cycle Start Date",
    "Cycle End Date",
    "Previous Long Cycle",
    "Next Long Cycle",
    "_Cycles",
    "Weekly Map",
    "_Weekly Health Reviews",
    "_Newsletters",
)

NEWSLETTER_KEYS = (
    "Week Start Date",
    "Week End Date",
    "Previous Newsletter",
    "Next Newsletter",
    "Week",
    "Weekly Map",
    "_Cycles",
    "_Long-Cycle",
    "_Weekly Health Reviews",
    "Journals",
)

_WEEKLY_RANGE_RE = re.compile(
    r"^(Cycle|Weekly Health Review) (\d+) \("
    r"([A-Za-z]{3})\. (\d{1,2}) - ([A-Za-z]{3})\. (\d{1,2}), (\d{4})\)"
    r"(?:\.md)?$",
    re.IGNORECASE,
)
_WEEKLY_MAP_RE = re.compile(
    r"^Weekly Map (\d{4}-\d{2}-\d{2})(?:\.md)?$",
    re.IGNORECASE,
)
_LONG_CYCLE_RE = re.compile(
    r"^(6-Week Cycle|2-Week Cooling Period) (\d+) \("
    r"(\d{4}\.\d{2}\.\d{2}) - (\d{4}\.\d{2}\.\d{2})\)"
    r"(?:\.md)?$",
    re.IGNORECASE,
)
_NEWSLETTER_PREFIX_RE = re.compile(r"^weekly\s*newsletter", re.IGNORECASE)
_NEWSLETTER_DATE_RE = re.compile(
    r"^Weekly\s*Newsletter[- ]*"
    r"([A-Za-z]{3,9})\.?\s+"
    r"(\d{1,2})[,.]?\s+"
    r"(\d{4})$",
    re.IGNORECASE,
)
_NEWSLETTER_IGNORE_RE = re.compile(
    r"^(interchapter|weekly\s+business)\b|business\s+(newsletter|review)",
    re.IGNORECASE,
)
_LEGACY_DATE_LINE_RE = re.compile(
    r"^(Start Date|End Date):\s*\d{4}-\d{2}-\d{2}\s*$"
)
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)


class PeriodFrontmatterDumper(yaml.SafeDumper):
    """Keep list items indented and wikilinks double-quoted."""

    def increase_indent(self, flow=False, indentless=False):
        return super().increase_indent(flow, False)


def _represent_str(dumper: yaml.Dumper, data: str):
    style = '"' if data.startswith("[[") and data.endswith("]]") else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


def _represent_date(dumper: yaml.Dumper, data: date):
    return dumper.represent_scalar("tag:yaml.org,2002:timestamp", data.isoformat())


PeriodFrontmatterDumper.add_representer(str, _represent_str)
PeriodFrontmatterDumper.add_representer(date, _represent_date)


@dataclass(frozen=True)
class PeriodNote:
    """One vault period note, using the on-disk filename stem when known."""

    stem: str
    start: date
    end: date
    number: int | None = None
    kind: str = ""
    path_display: str | None = None
    filename: str | None = None


@dataclass
class VaultPeriodIndex:
    """On-disk period notes. Missing folders stay empty (graceful)."""

    weekly_cycles: list[PeriodNote] = field(default_factory=list)
    health_reviews: list[PeriodNote] = field(default_factory=list)
    weekly_maps: list[PeriodNote] = field(default_factory=list)
    long_cycles: list[PeriodNote] = field(default_factory=list)
    newsletters: list[PeriodNote] = field(default_factory=list)


# ===== Date helpers =====

def as_date(value: date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    return value


def wed_tue_bounds(target: date | datetime) -> tuple[date, date]:
    """Wed–Tue bounds of the weekly cycle / health review containing ``target``."""
    day = as_date(target)
    days_since_wednesday = (day.weekday() - 2) % 7
    start = day - timedelta(days=days_since_wednesday)
    return start, start + timedelta(days=6)


def mon_sun_bounds(target: date | datetime) -> tuple[date, date]:
    """Mon–Sun bounds of the weekly map week containing ``target``."""
    day = as_date(target)
    monday = day - timedelta(days=day.weekday())
    return monday, monday + timedelta(days=6)


def next_wednesday_after(now: date | datetime) -> date:
    """Next Wednesday after ``now`` (a Wednesday still targets next week)."""
    day = as_date(now)
    days = (2 - day.weekday()) % 7
    if days == 0:
        days = 7
    return day + timedelta(days=days)


def sunday_after_next(now: date | datetime) -> date:
    """Sunday after the upcoming Sunday (today-as-Sunday counts as upcoming)."""
    day = as_date(now)
    days_until_sunday = (6 - day.weekday()) % 7
    next_sunday = day + timedelta(days=days_until_sunday)
    return next_sunday + timedelta(days=7)


def format_journal_stem(day: date | datetime) -> str:
    """Journal filename stem (``Dec 30, 2026``), matching daily journal properties."""
    dt = day if isinstance(day, datetime) else datetime(day.year, day.month, day.day)
    try:
        return dt.strftime("%b %-d, %Y")
    except (ValueError, Exception):
        return dt.strftime("%b %#d, %Y")


def format_wed_tue_range(start: date, end: date) -> str:
    """``(Dec. 30 - Jan. 05, 2027)`` as used in Cycle / Health Review filenames."""
    return f"({start.strftime('%b. %d')} - {end.strftime('%b. %d, %Y')})"


def format_long_cycle_range(start: date, end: date) -> str:
    return f"({start.strftime('%Y.%m.%d')} - {end.strftime('%Y.%m.%d')})"


def cycle_stem(number: int, start: date, end: date) -> str:
    return f"Cycle {number} {format_wed_tue_range(start, end)}"


def health_review_stem(number: int, start: date, end: date) -> str:
    return f"Weekly Health Review {number} {format_wed_tue_range(start, end)}"


def weekly_map_stem(sunday: date) -> str:
    return f"Weekly Map {sunday.isoformat()}"


def newsletter_stem(sunday: date) -> str:
    """Standard newsletter filename stem (``Weekly Newsletter Jan. 03, 2027``)."""
    return f"Weekly Newsletter {sunday.strftime('%b. %d, %Y')}"


def week_ending_stem(sunday: date) -> str:
    return f"Week-Ending-{sunday.isoformat()}"


def long_cycle_stem(kind: str, number: int, start: date, end: date) -> str:
    return f"{kind} {number} {format_long_cycle_range(start, end)}"


def journal_stems(start: date, end: date) -> list[str]:
    days = (end - start).days + 1
    return [format_journal_stem(start + timedelta(days=offset)) for offset in range(days)]


def wikilink(stem: str) -> str:
    return f"[[{stem}]]"


def wikilink_list(stems: Iterable[str | None]) -> list[str]:
    return [wikilink(stem) for stem in stems if stem]


def ranges_overlap(start_a: date, end_a: date, start_b: date, end_b: date) -> bool:
    return start_a <= end_b and start_b <= end_a


def iter_wed_tue_ranges(start: date, end: date) -> list[tuple[date, date]]:
    cycle_start, _cycle_end = wed_tue_bounds(start)
    ranges: list[tuple[date, date]] = []
    while cycle_start <= end:
        ranges.append((cycle_start, cycle_start + timedelta(days=6)))
        cycle_start += timedelta(days=7)
    return ranges


def iter_mon_sun_ranges(start: date, end: date) -> list[tuple[date, date]]:
    monday, _sunday = mon_sun_bounds(start)
    ranges: list[tuple[date, date]] = []
    while monday <= end:
        ranges.append((monday, monday + timedelta(days=6)))
        monday += timedelta(days=7)
    return ranges


def filename_stem(name: str) -> str:
    if name.lower().endswith(".md"):
        return name[:-3]
    return name


# ===== Filename parsing =====

def _month_number(month_abbr: str) -> int:
    return datetime.strptime(month_abbr[:3].title(), "%b").month


def _parse_month_day(month_abbr: str, day: str, year: int) -> date:
    return datetime.strptime(f"{month_abbr[:3].title()} {int(day)} {year}", "%b %d %Y").date()


def _parse_month_token(token: str) -> int | None:
    cleaned = token.strip().rstrip(".")
    if not cleaned:
        return None
    titled = cleaned.title()
    for fmt in ("%b", "%B"):
        try:
            return datetime.strptime(titled, fmt).month
        except ValueError:
            continue
    return None


def _parse_newsletter_calendar_date(month_s: str, day_s: str, year_s: str) -> date | None:
    month = _parse_month_token(month_s)
    if month is None:
        return None
    try:
        return date(int(year_s), month, int(day_s))
    except ValueError:
        return None


def parse_newsletter_filename(name: str) -> PeriodNote | None:
    """Parse a Weekly Newsletter filename.

    Accepts legacy punctuation (missing period after the month, hyphen after
    Newsletter, missing comma, period after the day, no space after Newsletter).
    Skips Interchapter / Weekly Business files and names whose date cannot be
    parsed as a real Sunday — never guesses the week.
    """
    stem = filename_stem(name).strip()
    if _NEWSLETTER_IGNORE_RE.search(stem):
        return None
    if not _NEWSLETTER_PREFIX_RE.match(stem):
        return None
    match = _NEWSLETTER_DATE_RE.match(stem)
    if not match:
        logger.info("Skipping newsletter-like file with unparseable date: %s", name)
        return None
    parsed_date = _parse_newsletter_calendar_date(*match.groups())
    if parsed_date is None:
        logger.info("Skipping newsletter-like file with unparseable date: %s", name)
        return None
    if parsed_date.weekday() != 6:
        logger.info(
            "Skipping newsletter file whose date is not a Sunday: %s (%s)",
            name,
            parsed_date.isoformat(),
        )
        return None
    monday = parsed_date - timedelta(days=6)
    return PeriodNote(
        stem=stem,
        start=monday,
        end=parsed_date,
        kind=KIND_NEWSLETTER,
        filename=name,
    )


def parse_period_filename(name: str) -> PeriodNote | None:
    """Parse a Cycle / Health Review / Weekly Map / Newsletter / Long-Cycle filename."""
    stem = filename_stem(name)
    weekly = _WEEKLY_RANGE_RE.match(stem)
    if weekly:
        kind_raw, number_s, start_mon, start_day, end_mon, end_day, year_s = weekly.groups()
        end_year = int(year_s)
        start_month = _month_number(start_mon)
        end_month = _month_number(end_mon)
        start_year = end_year - 1 if start_month > end_month else end_year
        start = _parse_month_day(start_mon, start_day, start_year)
        end = _parse_month_day(end_mon, end_day, end_year)
        kind = KIND_CYCLE if kind_raw.lower() == "cycle" else KIND_HEALTH_REVIEW
        return PeriodNote(
            stem=stem,
            start=start,
            end=end,
            number=int(number_s),
            kind=kind,
            filename=name,
        )

    weekly_map = _WEEKLY_MAP_RE.match(stem)
    if weekly_map:
        sunday = date.fromisoformat(weekly_map.group(1))
        monday = sunday - timedelta(days=6)
        return PeriodNote(
            stem=stem,
            start=monday,
            end=sunday,
            kind=KIND_WEEKLY_MAP,
            filename=name,
        )

    long_cycle = _LONG_CYCLE_RE.match(stem)
    if long_cycle:
        kind_raw, number_s, start_s, end_s = long_cycle.groups()
        kind = KIND_SIX_WEEK if kind_raw.lower().startswith("6-week") else KIND_COOLING
        start = datetime.strptime(start_s, "%Y.%m.%d").date()
        end = datetime.strptime(end_s, "%Y.%m.%d").date()
        return PeriodNote(
            stem=stem,
            start=start,
            end=end,
            number=int(number_s),
            kind=kind,
            filename=name,
        )

    return parse_newsletter_filename(name)


def notes_from_filenames(names: Iterable[str]) -> list[PeriodNote]:
    notes: list[PeriodNote] = []
    for name in names:
        parsed = parse_period_filename(name)
        if parsed is not None:
            notes.append(parsed)
    return notes


def find_by_range(notes: Iterable[PeriodNote], start: date, end: date) -> PeriodNote | None:
    for note in notes:
        if note.start == start and note.end == end:
            return note
    return None


def overlapping_notes(notes: Iterable[PeriodNote], start: date, end: date) -> list[PeriodNote]:
    matched = [note for note in notes if ranges_overlap(note.start, note.end, start, end)]
    matched.sort(key=lambda note: (note.start, note.end, note.stem))
    return matched


def latest_numbered(notes: Iterable[PeriodNote]) -> PeriodNote | None:
    numbered = [note for note in notes if note.number is not None]
    if not numbered:
        return None
    return max(numbered, key=lambda note: (note.number or 0, note.start))


def note_containing(notes: Iterable[PeriodNote], target: date) -> PeriodNote | None:
    matches = [note for note in notes if note.start <= target <= note.end]
    if not matches:
        return None
    matches.sort(key=lambda note: (note.start, note.end))
    return matches[0]


# ===== Deterministic prediction =====

def _week_offset(anchor_start: date, target_start: date) -> int:
    delta_days = (target_start - anchor_start).days
    return delta_days // 7


def predict_numbered_stem(
    notes: Iterable[PeriodNote],
    *,
    kind_prefix: str,
    start: date,
    end: date,
    fallback_number: int | None = None,
) -> str | None:
    """Prefer an on-disk file for ``start``–``end``, else anchor + 7-day offset."""
    existing = find_by_range(notes, start, end)
    if existing is not None:
        return existing.stem
    anchor = latest_numbered(notes)
    number: int | None = None
    if anchor is not None and anchor.number is not None:
        number = anchor.number + _week_offset(anchor.start, start)
    elif fallback_number is not None:
        number = fallback_number
    if number is None or number < 1:
        return None
    if kind_prefix == KIND_CYCLE:
        return cycle_stem(number, start, end)
    return health_review_stem(number, start, end)


def predict_weekly_map_stem(notes: Iterable[PeriodNote], sunday: date) -> str:
    monday = sunday - timedelta(days=6)
    existing = find_by_range(notes, monday, sunday)
    if existing is not None:
        return existing.stem
    return weekly_map_stem(sunday)


def predict_newsletter_stem(notes: Iterable[PeriodNote], sunday: date) -> str:
    """Prefer an on-disk newsletter for ``sunday``, else the standard stem."""
    monday = sunday - timedelta(days=6)
    existing = find_by_range(notes, monday, sunday)
    if existing is not None:
        return existing.stem
    return newsletter_stem(sunday)


def overlapping_cycle_stems(
    start: date,
    end: date,
    index: VaultPeriodIndex,
    *,
    fallback_number: int | None = None,
) -> list[str]:
    stems: list[str] = []
    for cycle_start, cycle_end in iter_wed_tue_ranges(start, end):
        week_fallback = None
        if fallback_number is not None:
            week_fallback = fallback_number + _week_offset(start, cycle_start)
        stem = predict_numbered_stem(
            index.weekly_cycles,
            kind_prefix=KIND_CYCLE,
            start=cycle_start,
            end=cycle_end,
            fallback_number=week_fallback,
        )
        if stem:
            stems.append(stem)
    return stems


def overlapping_health_review_stems(
    start: date,
    end: date,
    index: VaultPeriodIndex,
    *,
    fallback_number: int | None = None,
) -> list[str]:
    stems: list[str] = []
    for review_start, review_end in iter_wed_tue_ranges(start, end):
        week_fallback = None
        if fallback_number is not None:
            week_fallback = fallback_number + _week_offset(start, review_start)
        stem = predict_numbered_stem(
            index.health_reviews,
            kind_prefix=KIND_HEALTH_REVIEW,
            start=review_start,
            end=review_end,
            fallback_number=week_fallback,
        )
        if stem:
            stems.append(stem)
    return stems


def overlapping_weekly_map_stems(start: date, end: date, index: VaultPeriodIndex) -> list[str]:
    return [
        predict_weekly_map_stem(index.weekly_maps, sunday)
        for _monday, sunday in iter_mon_sun_ranges(start, end)
    ]


def overlapping_long_cycle_stems(start: date, end: date, index: VaultPeriodIndex) -> list[str]:
    """On-disk long-cycle files whose range overlaps ``[start, end]``."""
    return [note.stem for note in overlapping_notes(index.long_cycles, start, end)]


def iter_sundays_in_range(start: date, end: date) -> list[date]:
    """Sundays with ``start <= sunday <= end`` (inclusive)."""
    days_until_sunday = (6 - start.weekday()) % 7
    sunday = start + timedelta(days=days_until_sunday)
    sundays: list[date] = []
    while sunday <= end:
        sundays.append(sunday)
        sunday += timedelta(days=7)
    return sundays


def overlapping_newsletter_stems(
    start: date, end: date, index: VaultPeriodIndex
) -> list[str]:
    """Newsletter stems whose Sunday falls in ``[start, end]``.

    Prefers an on-disk (including legacy) filename for that Sunday; otherwise
    the standard ``Weekly Newsletter {Mon. DD, YYYY}`` stem.
    """
    return [
        predict_newsletter_stem(index.newsletters, sunday)
        for sunday in iter_sundays_in_range(start, end)
    ]


def default_adjacent_long_cycle(
    kind: str,
    number: int,
    start: date,
    end: date,
    direction: str,
) -> tuple[str, int, date, date] | None:
    """6-Week Cycle N ↔ Cooling N-1 before / Cooling N after (42 / 14 day split)."""
    if kind == KIND_SIX_WEEK:
        adj_kind = KIND_COOLING
        adj_number = number - 1 if direction == "prev" else number
        adj_length = COOLING_LENGTH_DAYS
    elif kind == KIND_COOLING:
        adj_kind = KIND_SIX_WEEK
        adj_number = number if direction == "prev" else number + 1
        adj_length = SIX_WEEK_LENGTH_DAYS
    else:
        return None
    if adj_number < 1:
        return None
    if direction == "prev":
        adj_end = start - timedelta(days=1)
        adj_start = adj_end - timedelta(days=adj_length - 1)
    else:
        adj_start = end + timedelta(days=1)
        adj_end = adj_start + timedelta(days=adj_length - 1)
    return adj_kind, adj_number, adj_start, adj_end


def _infer_adjacent_number(
    kind: str,
    number: int,
    adj_kind: str,
    direction: str,
    index: VaultPeriodIndex,
) -> int | None:
    """Match an existing 6-week / cooling numbering pattern when present."""
    samples = [
        note
        for note in index.long_cycles
        if note.kind == kind and note.number is not None
    ]
    for sample in samples:
        if direction == "prev":
            neighbor = next(
                (
                    note
                    for note in index.long_cycles
                    if note.end == sample.start - timedelta(days=1)
                ),
                None,
            )
        else:
            neighbor = next(
                (
                    note
                    for note in index.long_cycles
                    if note.start == sample.end + timedelta(days=1)
                ),
                None,
            )
        if (
            neighbor is not None
            and neighbor.kind == adj_kind
            and neighbor.number is not None
            and sample.number is not None
        ):
            return number + (neighbor.number - sample.number)
    return None


def adjacent_long_cycle_stem(
    kind: str,
    number: int | None,
    start: date,
    end: date,
    direction: str,
    index: VaultPeriodIndex,
) -> str | None:
    """On-disk date-adjacent file, else predicted 6-week / 2-week neighbor."""
    if direction == "prev":
        match = next(
            (note for note in index.long_cycles if note.end == start - timedelta(days=1)),
            None,
        )
    else:
        match = next(
            (note for note in index.long_cycles if note.start == end + timedelta(days=1)),
            None,
        )
    if match is not None:
        return match.stem
    if number is None:
        return None
    predicted = default_adjacent_long_cycle(kind, number, start, end, direction)
    if predicted is None:
        return None
    adj_kind, adj_number, adj_start, adj_end = predicted
    inferred = _infer_adjacent_number(kind, number, adj_kind, direction, index)
    if inferred is not None:
        adj_number = inferred
    if adj_number < 1:
        return None
    return long_cycle_stem(adj_kind, adj_number, adj_start, adj_end)


def adjacent_health_review_stem(
    number: int | None,
    start: date,
    end: date,
    direction: str,
    index: VaultPeriodIndex,
) -> str | None:
    delta = -1 if direction == "prev" else 1
    adj_start = start + timedelta(days=7 * delta)
    adj_end = end + timedelta(days=7 * delta)
    existing = find_by_range(index.health_reviews, adj_start, adj_end)
    if existing is not None:
        return existing.stem
    if number is None:
        return predict_numbered_stem(
            index.health_reviews,
            kind_prefix=KIND_HEALTH_REVIEW,
            start=adj_start,
            end=adj_end,
        )
    adj_number = number + delta
    if adj_number < 1:
        return None
    return predict_numbered_stem(
        index.health_reviews,
        kind_prefix=KIND_HEALTH_REVIEW,
        start=adj_start,
        end=adj_end,
        fallback_number=adj_number,
    )


def adjacent_weekly_map_stem(
    sunday: date,
    direction: str,
    index: VaultPeriodIndex,
) -> str:
    delta = -7 if direction == "prev" else 7
    return predict_weekly_map_stem(index.weekly_maps, sunday + timedelta(days=delta))


def adjacent_newsletter_stem(
    sunday: date,
    direction: str,
    index: VaultPeriodIndex,
) -> str:
    delta = -7 if direction == "prev" else 7
    return predict_newsletter_stem(index.newsletters, sunday + timedelta(days=delta))


# ===== YAML dump / extract / merge =====

def dump_frontmatter(metadata: dict) -> str:
    """Dump YAML with insertion order, indented lists, quoted wikilinks."""
    return yaml.dump(
        metadata,
        Dumper=PeriodFrontmatterDumper,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
    )


def extract_frontmatter(content: str) -> tuple[dict | None, str]:
    """Split YAML frontmatter from body.

    Returns ``({}, original)`` when there is no frontmatter. Returns
    ``(None, original)`` when a ``---`` block exists but YAML is invalid.
    """
    if not content.startswith("---"):
        return {}, content
    match = _FRONTMATTER_RE.match(content)
    if not match:
        return {}, content
    try:
        metadata = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        logger.error("Error parsing YAML frontmatter: %s", exc)
        return None, content
    if not isinstance(metadata, dict):
        return None, content
    return metadata, content[match.end() :]


def strip_frontmatter_body(content: str) -> str:
    """Body only, stripping a leading YAML block if present (templates)."""
    if not content.startswith("---"):
        return content
    metadata, body = extract_frontmatter(content)
    if metadata is None:
        return content
    if metadata == {} and body == content:
        return content
    logger.info("Stripped YAML frontmatter from template/body before prepending generated keys.")
    return body.lstrip("\n")


def strip_legacy_health_review_dates(body: str) -> str:
    """Drop leading plain-text ``Start Date:`` / ``End Date:`` lines."""
    lines = body.splitlines()
    index = 0
    while index < len(lines) and not lines[index].strip():
        index += 1
    while index < len(lines) and _LEGACY_DATE_LINE_RE.match(lines[index].strip()):
        index += 1
    while index < len(lines) and not lines[index].strip():
        index += 1
    remaining = lines[index:]
    if not remaining:
        return ""
    text = "\n".join(remaining)
    if body.endswith("\n"):
        text += "\n"
    return text


def merge_frontmatter(existing: dict | None, canonical: dict) -> dict:
    """Canonical keys first (approved order), then extra user-added keys."""
    merged: dict = {}
    for key, value in canonical.items():
        merged[key] = value
    for key, value in (existing or {}).items():
        if key not in merged:
            merged[key] = value
    return merged


def render_note(metadata: dict, body: str = "") -> str:
    dumped = dump_frontmatter(metadata)
    cleaned = body.lstrip("\n")
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    return f"---\n{dumped}---\n{cleaned}"


def yaml_key_order(frontmatter_text: str) -> list[str]:
    """Top-level YAML keys in dump order (for tests)."""
    keys: list[str] = []
    for line in frontmatter_text.splitlines():
        if line.startswith("---"):
            continue
        if not line or line[:1] in {" ", "-", "#"}:
            continue
        if ":" in line:
            keys.append(line.split(":", 1)[0])
    return keys


# ===== Property builders =====

def build_health_review_properties(
    start: date,
    end: date,
    index: VaultPeriodIndex,
    *,
    number: int | None = None,
) -> dict:
    previous = adjacent_health_review_stem(number, start, end, "prev", index)
    nxt = adjacent_health_review_stem(number, start, end, "next", index)
    _monday, sunday = mon_sun_bounds(start)
    weekly_map = predict_weekly_map_stem(index.weekly_maps, sunday)
    cycle = predict_numbered_stem(
        index.weekly_cycles,
        kind_prefix=KIND_CYCLE,
        start=start,
        end=end,
        fallback_number=number,
    )
    return {
        "Start Date": start,
        "End Date": end,
        "Previous Health Review": wikilink_list([previous]),
        "Next Health Review": wikilink_list([nxt]),
        "_Cycles": wikilink_list([cycle]),
        "_Long-Cycle": wikilink_list(overlapping_long_cycle_stems(start, end, index)),
        "Weekly Map": wikilink_list([weekly_map]),
        "Newsletter": wikilink_list(overlapping_newsletter_stems(start, end, index)),
        "Journals": wikilink_list(journal_stems(start, end)),
    }


def build_weekly_map_properties(
    start: date,
    end: date,
    index: VaultPeriodIndex,
) -> dict:
    previous = adjacent_weekly_map_stem(end, "prev", index)
    nxt = adjacent_weekly_map_stem(end, "next", index)
    return {
        "Week Start Date": start,
        "Week End Date": end,
        "Previous Weekly Map": wikilink_list([previous]),
        "Next Weekly Map": wikilink_list([nxt]),
        "_Cycles": wikilink_list(overlapping_cycle_stems(start, end, index)),
        "_Long-Cycle": wikilink_list(overlapping_long_cycle_stems(start, end, index)),
        "_Weekly Health Reviews": wikilink_list(
            overlapping_health_review_stems(start, end, index)
        ),
        "Newsletter": wikilink_list(overlapping_newsletter_stems(start, end, index)),
        "Journals": wikilink_list(journal_stems(start, end)),
    }


def build_long_cycle_properties(
    start: date,
    end: date,
    index: VaultPeriodIndex,
    *,
    kind: str,
    number: int | None = None,
) -> dict:
    previous = adjacent_long_cycle_stem(kind, number, start, end, "prev", index)
    nxt = adjacent_long_cycle_stem(kind, number, start, end, "next", index)
    return {
        "Cycle Start Date": start,
        "Cycle End Date": end,
        "Previous Long Cycle": wikilink_list([previous]),
        "Next Long Cycle": wikilink_list([nxt]),
        "_Cycles": wikilink_list(overlapping_cycle_stems(start, end, index)),
        "Weekly Map": wikilink_list(overlapping_weekly_map_stems(start, end, index)),
        "_Weekly Health Reviews": wikilink_list(
            overlapping_health_review_stems(start, end, index)
        ),
        "_Newsletters": wikilink_list(overlapping_newsletter_stems(start, end, index)),
    }


def build_newsletter_properties(
    start: date,
    end: date,
    index: VaultPeriodIndex,
) -> dict:
    """Mon–Sun newsletter properties. ``Weekly Map`` is a scalar wikilink."""
    previous = adjacent_newsletter_stem(end, "prev", index)
    nxt = adjacent_newsletter_stem(end, "next", index)
    weekly_map = predict_weekly_map_stem(index.weekly_maps, end)
    return {
        "Week Start Date": start,
        "Week End Date": end,
        "Previous Newsletter": wikilink_list([previous]),
        "Next Newsletter": wikilink_list([nxt]),
        "Week": wikilink_list([week_ending_stem(end)]),
        "Weekly Map": wikilink(weekly_map),
        "_Cycles": wikilink_list(overlapping_cycle_stems(start, end, index)),
        "_Long-Cycle": wikilink_list(overlapping_long_cycle_stems(start, end, index)),
        "_Weekly Health Reviews": wikilink_list(
            overlapping_health_review_stems(start, end, index)
        ),
        "Journals": wikilink_list(journal_stems(start, end)),
    }


def build_health_review_note(
    start: date,
    end: date,
    index: VaultPeriodIndex,
    *,
    number: int | None = None,
    body: str = "",
    existing: dict | None = None,
) -> str:
    canonical = build_health_review_properties(start, end, index, number=number)
    return render_note(merge_frontmatter(existing, canonical), body)


def build_weekly_map_note(
    start: date,
    end: date,
    index: VaultPeriodIndex,
    *,
    body: str = "",
    existing: dict | None = None,
) -> str:
    canonical = build_weekly_map_properties(start, end, index)
    return render_note(merge_frontmatter(existing, canonical), body)


def build_long_cycle_note(
    start: date,
    end: date,
    index: VaultPeriodIndex,
    *,
    kind: str,
    number: int | None = None,
    body: str = "",
    existing: dict | None = None,
) -> str:
    canonical = build_long_cycle_properties(
        start, end, index, kind=kind, number=number
    )
    return render_note(merge_frontmatter(existing, canonical), body)


def build_newsletter_note(
    start: date,
    end: date,
    index: VaultPeriodIndex,
    *,
    body: str = "",
    existing: dict | None = None,
) -> str:
    canonical = build_newsletter_properties(start, end, index)
    return render_note(merge_frontmatter(existing, canonical), body)


def apply_health_review_update(content: str, index: VaultPeriodIndex, note: PeriodNote) -> str:
    metadata, body = extract_frontmatter(content)
    if metadata is None:
        metadata, body = {}, content
    body = strip_legacy_health_review_dates(body)
    return build_health_review_note(
        note.start,
        note.end,
        index,
        number=note.number,
        body=body,
        existing=metadata,
    )


def apply_weekly_map_update(content: str, index: VaultPeriodIndex, note: PeriodNote) -> str:
    metadata, body = extract_frontmatter(content)
    if metadata is None:
        metadata, body = {}, content
    return build_weekly_map_note(
        note.start,
        note.end,
        index,
        body=body,
        existing=metadata,
    )


def apply_long_cycle_update(content: str, index: VaultPeriodIndex, note: PeriodNote) -> str:
    metadata, body = extract_frontmatter(content)
    if metadata is None:
        metadata, body = {}, content
    return build_long_cycle_note(
        note.start,
        note.end,
        index,
        kind=note.kind,
        number=note.number,
        body=body,
        existing=metadata,
    )


def apply_newsletter_update(content: str, index: VaultPeriodIndex, note: PeriodNote) -> str:
    metadata, body = extract_frontmatter(content)
    if metadata is None:
        metadata, body = {}, content
    return build_newsletter_note(
        note.start,
        note.end,
        index,
        body=body,
        existing=metadata,
    )


# ===== Dropbox vault index =====

def _folder_path_display(entry: dropbox.files.FolderMetadata) -> str:
    return getattr(entry, "path_display", None) or entry.path_lower


def list_folder_entries(dbx: dropbox.Dropbox, folder_path: str) -> list:
    entries: list = []
    try:
        result = dbx.files_list_folder(folder_path)
        entries.extend(result.entries)
        while result.has_more:
            result = dbx.files_list_folder_continue(result.cursor)
            entries.extend(result.entries)
    except dropbox.exceptions.ApiError as exc:
        logger.warning("Could not list Dropbox folder %s: %s", folder_path, exc)
    return entries


def find_folder_ending_with(
    dbx: dropbox.Dropbox, parent_path: str, suffix: str
) -> str | None:
    needle = suffix.lower()
    for entry in list_folder_entries(dbx, parent_path):
        if isinstance(entry, dropbox.files.FolderMetadata) and entry.name.lower().endswith(
            needle
        ):
            return _folder_path_display(entry)
    return None


def _notes_from_folder(dbx: dropbox.Dropbox, folder_path: str | None) -> list[PeriodNote]:
    if not folder_path:
        return []
    notes: list[PeriodNote] = []
    for entry in list_folder_entries(dbx, folder_path):
        if not isinstance(entry, dropbox.files.FileMetadata):
            continue
        parsed = parse_period_filename(entry.name)
        if parsed is None:
            continue
        path_display = getattr(entry, "path_display", None) or f"{folder_path}/{entry.name}"
        notes.append(
            PeriodNote(
                stem=parsed.stem,
                start=parsed.start,
                end=parsed.end,
                number=parsed.number,
                kind=parsed.kind,
                path_display=path_display,
                filename=entry.name,
            )
        )
    return notes


def _newsletters_from_folder(dbx: dropbox.Dropbox, folder_path: str | None) -> list[PeriodNote]:
    """Newsletter notes only. Unparseable / non-Sunday / ignored names are skipped."""
    if not folder_path:
        return []
    notes: list[PeriodNote] = []
    for entry in list_folder_entries(dbx, folder_path):
        if not isinstance(entry, dropbox.files.FileMetadata):
            continue
        parsed = parse_newsletter_filename(entry.name)
        if parsed is None:
            continue
        path_display = getattr(entry, "path_display", None) or f"{folder_path}/{entry.name}"
        notes.append(
            PeriodNote(
                stem=parsed.stem,
                start=parsed.start,
                end=parsed.end,
                number=parsed.number,
                kind=parsed.kind,
                path_display=path_display,
                filename=entry.name,
            )
        )
    notes.sort(
        key=lambda note: (
            note.start,
            0 if note.stem == newsletter_stem(note.end) else 1,
            note.stem,
        )
    )
    return notes


def load_vault_period_index(dbx: dropbox.Dropbox, vault_path: str) -> VaultPeriodIndex:
    """List period notes. Missing optional folders yield empty collections."""
    weekly_root = find_folder_ending_with(dbx, vault_path, "_Weekly")
    cycles_root = find_folder_ending_with(dbx, vault_path, "_Cycles")

    health_folder = (
        find_folder_ending_with(dbx, weekly_root, "_Weekly-Health-Review")
        if weekly_root
        else None
    )
    maps_folder = (
        find_folder_ending_with(dbx, weekly_root, "_Weekly-Maps") if weekly_root else None
    )
    newsletters_folder = (
        find_folder_ending_with(dbx, weekly_root, "_Newsletters") if weekly_root else None
    )
    weekly_cycles_folder = (
        find_folder_ending_with(dbx, cycles_root, "_Weekly-Cycles") if cycles_root else None
    )
    long_cycles_folder = (
        find_folder_ending_with(dbx, cycles_root, "_6-Week-Cycles") if cycles_root else None
    )

    return VaultPeriodIndex(
        weekly_cycles=_notes_from_folder(dbx, weekly_cycles_folder),
        health_reviews=_notes_from_folder(dbx, health_folder),
        weekly_maps=_notes_from_folder(dbx, maps_folder),
        long_cycles=_notes_from_folder(dbx, long_cycles_folder),
        newsletters=_newsletters_from_folder(dbx, newsletters_folder),
    )


def resolve_weekly_subfolder(
    dbx: dropbox.Dropbox, vault_path: str, suffix: str
) -> str:
    weekly_root = find_folder_ending_with(dbx, vault_path, "_Weekly")
    if not weekly_root:
        raise FileNotFoundError("Could not find a folder ending with '_Weekly' in Dropbox")
    folder = find_folder_ending_with(dbx, weekly_root, suffix)
    if not folder:
        raise FileNotFoundError(f"'{suffix}' subfolder not found")
    return folder


def resolve_long_cycles_folder(dbx: dropbox.Dropbox, vault_path: str) -> str:
    cycles_root = find_folder_ending_with(dbx, vault_path, "_Cycles")
    if not cycles_root:
        raise FileNotFoundError("Could not find a folder containing '_Cycles' in Dropbox")
    folder = find_folder_ending_with(dbx, cycles_root, "_6-Week-Cycles")
    if not folder:
        raise FileNotFoundError("'_6-Week-Cycles' subfolder not found")
    return folder
