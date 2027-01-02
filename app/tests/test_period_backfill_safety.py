"""Insert-only backfill safety: bodies, legacy names, conflicted copies."""

import os
import sys
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import dropbox

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SYSTEM_TIMEZONE", "America/Los_Angeles")
os.environ.setdefault("DROPBOX_OBSIDIAN_VAULT_PATH", "/obsidian/personal")
os.environ.setdefault("DROPBOX_ACCESS_KEY", "test-key")
os.environ.setdefault("DROPBOX_ACCESS_SECRET", "test-secret")
os.environ.setdefault("DROPBOX_REFRESH_TOKEN", "test-refresh")

from scripts.obsidian.workflows.file_updates import update_weekly_cycle_properties as cycle_upd
from scripts.obsidian.workflows.file_updates.report_period_note_backfill import (
    format_report,
    report_period_note_backfill,
)
from services.obsidian.utils import period_frontmatter as mod
from services.obsidian.utils.dropbox_rev_safe import (
    is_recently_modified,
    update_with_retry,
)

HR_START = date(2026, 12, 30)
HR_END = date(2027, 1, 5)
CYCLE4_START = date(2024, 1, 3)
CYCLE4_END = date(2024, 1, 9)
HR39 = "Weekly Health Review 39 (Sep. 25  - Oct. 01, 2024).md"
HR1 = "Weekly Health Review 1 (Jan. 3 - Jan. 9, 2024).md"
CYCLE4 = "Cycle 4 (Jan. 3 - Jan. 9, 2024).md"
CONFLICTED = (
    "Cycle 153 (Nov. 11 - Nov. 17, 2026) "
    "(MacBook Pro's conflicted copy 2026-11-13).md"
)
REAL_153 = "Cycle 153 (Nov. 11 - Nov. 17, 2026).md"


def _index(**overrides) -> mod.VaultPeriodIndex:
    base = dict(
        weekly_cycles=mod.notes_from_filenames(
            [
                "Cycle 159 (Dec. 23 - Dec. 29, 2026).md",
                "Cycle 160 (Dec. 30 - Jan. 05, 2027).md",
                CYCLE4,
            ]
        ),
        health_reviews=mod.notes_from_filenames(
            [
                "Weekly Health Review 153 (Dec. 23 - Dec. 29, 2026).md",
                "Weekly Health Review 154 (Dec. 30 - Jan. 05, 2027).md",
                HR1,
                HR39,
            ]
        ),
        weekly_maps=mod.notes_from_filenames(["Weekly Map 2027-01-03.md"]),
        long_cycles=mod.notes_from_filenames(
            [
                "6-Week Cycle 18 (2026.12.26 - 2027.02.05).md",
                "2-Week Cooling Period 18 (2027.02.05 - 2027.02.19).md",
            ]
        ),
        newsletters=mod.notes_from_filenames(
            ["Weekly Newsletter Jan. 03, 2027.md"]
        ),
    )
    base.update(overrides)
    return mod.VaultPeriodIndex(**base)


def test_parse_legacy_unpadded_cycle_and_double_space_health_review():
    cycle = mod.parse_period_filename(CYCLE4)
    assert cycle is not None
    assert cycle.start == CYCLE4_START
    assert cycle.end == CYCLE4_END
    assert cycle.number == 4
    review = mod.parse_period_filename(HR39)
    assert review is not None
    assert review.start == date(2024, 9, 25)
    assert review.end == date(2024, 10, 1)
    assert review.number == 39
    assert review.stem == HR39[:-3]


def test_conflicted_copy_is_never_parsed_or_indexed():
    assert mod.parse_period_filename(CONFLICTED) is None
    assert mod.parse_period_filename(REAL_153) is not None
    notes = mod.notes_from_filenames([CONFLICTED, REAL_153])
    assert [note.stem for note in notes] == [REAL_153[:-3]]


def test_cycle_4_keeps_health_review_1_not_invented_155():
    index = _index()
    stems = mod.overlapping_health_review_stems(CYCLE4_START, CYCLE4_END, index)
    assert stems == ["Weekly Health Review 1 (Jan. 3 - Jan. 9, 2024)"]
    assert all("155" not in stem for stem in stems)


def test_cycle_160_pairs_with_health_review_154():
    index = _index()
    stems = mod.overlapping_health_review_stems(HR_START, HR_END, index)
    assert stems == [
        "Weekly Health Review 154 (Dec. 30 - Jan. 05, 2027)"
    ]
    health_files = [
        dropbox.files.FileMetadata(
            name=name,
            id=f"id:{name}",
            client_modified=datetime(2026, 12, 29),
            server_modified=datetime(2026, 12, 29),
            rev="aaaaaaaaaaaaaaaa",
            size=8,
            path_lower=f"/health/{name.lower()}",
            path_display=f"/health/{name}",
        )
        for name in (
            "Weekly Health Review 153 (Dec. 23 - Dec. 29, 2026).md",
            "Weekly Health Review 154 (Dec. 30 - Jan. 05, 2027).md",
        )
    ]
    with (
        patch.object(cycle_upd, "_find_folder_ending_with", return_value="/vault/_Weekly-Health-Review"),
        patch.object(cycle_upd, "_list_folder_entries_safe", return_value=health_files),
    ):
        props = cycle_upd.resolve_weekly_cycle_properties(
            HR_START,
            HR_END,
            160,
            dbx=MagicMock(),
            vault_path="/vault",
            weekly_cycle_entries=[],
        )
    assert props["_Weekly Health Reviews"] == [
        "[[Weekly Health Review 154 (Dec. 30 - Jan. 05, 2027)]]"
    ]


def test_shared_boundary_long_cycle_prefers_period_that_starts_on_date():
    index = _index()
    cooling_start = mod.note_containing(index.long_cycles, date(2027, 2, 5))
    assert cooling_start is not None
    assert cooling_start.kind == mod.KIND_COOLING
    assert cooling_start.number == 18
    cycle_start = mod.note_containing(index.long_cycles, date(2026, 12, 26))
    assert cycle_start is not None
    assert cycle_start.kind == mod.KIND_SIX_WEEK


def test_insert_only_newsletter_key_preserves_yaml_and_body_bytes():
    existing = (
        "---\n"
        "Start Date: 2026-12-30\n"
        "End Date: 2027-01-05\n"
        "Weekly Map:\n"
        "  - '[[Weekly Map 2027-01-03]]'\n"
        "_Weekly Health Reviews:\n"
        "  - '[[Weekly Health Review 154 (Dec. 30 - Jan. 05, 2027)]]'\n"
        "Journals:\n"
        "  - '[[Dec 30, 2026]]'\n"
        "---\n\n"
        "# Review\n"
        "keep me\n"
    )
    note = mod.PeriodNote(
        stem="Weekly Health Review 154 (Dec. 30 - Jan. 05, 2027)",
        start=HR_START,
        end=HR_END,
        number=154,
        kind=mod.KIND_HEALTH_REVIEW,
    )
    updated, status, inserted = mod.plan_insert_only(existing, _index(), note)
    assert status == "insert"
    assert inserted == ["Newsletter"]
    assert "Newsletter:\n  - \"[[Weekly Newsletter Jan. 03, 2027]]\"\n" in updated
    yaml_before, body_before = mod.split_note(existing)
    yaml_after, body_after = mod.split_note(updated)
    assert body_after == body_before
    assert "Weekly Map:\n  - '[[Weekly Map 2027-01-03]]'\n" in yaml_after
    assert yaml_after.index("Weekly Map:") < yaml_after.index("Newsletter:")
    assert yaml_after.index("Newsletter:") < yaml_after.index("Journals:")
    again, status2, inserted2 = mod.plan_insert_only(updated, _index(), note)
    assert status2 == "noop"
    assert inserted2 == []
    assert again == updated


def test_insert_only_weekly_map_puts_newsletter_before_journals():
    existing = (
        "---\n"
        "Week Start Date: 2026-12-28\n"
        "Week End Date: 2027-01-03\n"
        "_Weekly Health Reviews:\n"
        "  - '[[Weekly Health Review 154 (Dec. 30 - Jan. 05, 2027)]]'\n"
        "Journals:\n"
        "  - '[[Dec 28, 2026]]'\n"
        "---\nbody with no final newline"
    )
    note = mod.PeriodNote(
        stem="Weekly Map 2027-01-03",
        start=date(2026, 12, 28),
        end=date(2027, 1, 3),
        kind=mod.KIND_WEEKLY_MAP,
    )
    updated, status, inserted = mod.plan_insert_only(existing, _index(), note)
    assert status == "insert"
    assert inserted == ["Newsletter"]
    yaml_after, body_after = mod.split_note(updated)
    assert body_after == "\nbody with no final newline"
    assert yaml_after.index("_Weekly Health Reviews:") < yaml_after.index("Newsletter:")
    assert yaml_after.index("Newsletter:") < yaml_after.index("Journals:")


def test_insert_only_long_cycle_appends_newsletters_after_health_reviews():
    existing = (
        "---\n"
        "Cycle Start Date: 2026-12-26\n"
        "_Weekly Health Reviews:\n"
        "  - '[[Weekly Health Review 154 (Dec. 30 - Jan. 05, 2027)]]'\n"
        "---"
    )
    note = mod.PeriodNote(
        stem="6-Week Cycle 18 (2026.12.26 - 2027.02.05)",
        start=date(2026, 12, 26),
        end=date(2027, 2, 5),
        number=18,
        kind=mod.KIND_SIX_WEEK,
    )
    updated, status, inserted = mod.plan_insert_only(existing, _index(), note)
    assert status == "insert"
    assert inserted == ["_Newsletters"]
    yaml_after, body_after = mod.split_note(updated)
    assert body_after == ""
    assert yaml_after.index("_Weekly Health Reviews:") < yaml_after.index("_Newsletters:")
    assert "Weekly Newsletter Jan. 03, 2027" in yaml_after
    assert "Weekly Newsletter Feb. 07, 2027" not in yaml_after


def test_insert_only_newsletter_prepends_to_exact_original_bytes():
    original = "\n\n\n"
    note = mod.PeriodNote(
        stem="Weekly Newsletter Nov. 16, 2025",
        start=date(2025, 11, 10),
        end=date(2025, 11, 16),
        kind=mod.KIND_NEWSLETTER,
    )
    updated, status, inserted = mod.plan_insert_only(original, _index(), note)
    assert status == "prepend"
    assert inserted
    assert updated.endswith(original)
    assert mod.note_body(updated) == original


def test_full_update_keeps_leading_newlines_and_missing_final_newline():
    existing = "---\nMood: focused\n---\n\n\n# Plan"
    wm_note = mod.PeriodNote(
        stem="Weekly Map 2027-01-03",
        start=date(2026, 12, 28),
        end=date(2027, 1, 3),
        kind=mod.KIND_WEEKLY_MAP,
    )
    updated = mod.apply_weekly_map_update(existing, _index(), wm_note)
    assert mod.note_body(updated) == "\n\n\n# Plan"
    assert not updated.endswith("\n")


def test_weekly_cycle_insert_only_does_not_rewrite_other_keys():
    existing = (
        "---\n"
        "Cycle Start Date: 2026-12-30\n"
        "Weekly Map:\n"
        "  - '[[Weekly Map 2027-01-03]]'\n"
        "_Weekly Health Reviews:\n"
        "  - '[[Weekly Health Review 154 (Dec. 30 - Jan. 05, 2027)]]'\n"
        "Journals:\n"
        "  - '[[Dec 30, 2026]]'\n"
        "---\n\n### Wednesday -\n"
    )
    updated = cycle_upd.apply_weekly_cycle_properties(
        existing,
        {"Newsletter": ["[[Weekly Newsletter Jan. 03, 2027]]"]},
        insert_only=True,
    )
    assert updated is not None
    yaml_before, body_before = mod.split_note(existing)
    yaml_after, body_after = mod.split_note(updated)
    assert body_after == body_before
    assert "  - '[[Weekly Map 2027-01-03]]'" in yaml_after
    assert "Newsletter:" in yaml_after
    assert yaml_after.index("Weekly Map:") < yaml_after.index("Newsletter:")
    assert yaml_after.index("Newsletter:") < yaml_after.index("_Weekly Health Reviews:")
    again = cycle_upd.apply_weekly_cycle_properties(
        updated,
        {"Newsletter": ["[[Weekly Newsletter Jan. 03, 2027]]"]},
        insert_only=True,
    )
    assert again == updated


def test_conflicted_copy_excluded_from_stem_lookup():
    entries = [
        dropbox.files.FileMetadata(
            name=CONFLICTED,
            id="id:bad",
            client_modified=datetime(2026, 11, 13),
            server_modified=datetime(2026, 11, 13),
            rev="aaaaaaaaaaaaaaaa",
            size=8,
            path_lower="/cycles/" + CONFLICTED.lower(),
            path_display="/cycles/" + CONFLICTED,
        ),
        dropbox.files.FileMetadata(
            name=REAL_153,
            id="id:good",
            client_modified=datetime(2026, 11, 13),
            server_modified=datetime(2026, 11, 13),
            rev="bbbbbbbbbbbbbbbb",
            size=8,
            path_lower="/cycles/" + REAL_153.lower(),
            path_display="/cycles/" + REAL_153,
        ),
    ]
    stem = cycle_upd._find_stem_containing(entries, "(Nov. 11 - Nov. 17, 2026)")
    assert stem == REAL_153[:-3]
    parsed = cycle_upd._find_stem_for_range(
        entries, date(2026, 11, 11), date(2026, 11, 17), mod.KIND_CYCLE
    )
    assert parsed == REAL_153[:-3]


def test_update_with_retry_skips_recent_server_modified():
    mock_dbx = MagicMock()
    metadata = MagicMock()
    metadata.rev = "0123456789abcdef"
    metadata.path_display = "/vault/note.md"
    metadata.server_modified = datetime.now(timezone.utc) - timedelta(seconds=10)
    response = MagicMock()
    response.content = b"hello"
    mock_dbx.files_download.return_value = (metadata, response)
    status, _meta, content = update_with_retry(
        mock_dbx, "/vault/note.md", lambda text: (text + "x", True)
    )
    assert status == "skipped_recent"
    assert content == "hello"
    mock_dbx.files_upload.assert_not_called()
    assert is_recently_modified(metadata.server_modified) is True
    old = datetime.now(timezone.utc) - timedelta(seconds=200)
    assert is_recently_modified(old) is False


def test_bulk_report_counts_insert_only_and_asserts_body():
    index = _index()
    hr_path = (
        "/vault/Weekly Health Review 154 (Dec. 30 - Jan. 05, 2027).md"
    )
    existing = (
        "---\n"
        "Start Date: 2026-12-30\n"
        "Weekly Map:\n"
        "  - '[[Weekly Map 2027-01-03]]'\n"
        "Journals:\n"
        "  - '[[Dec 30, 2026]]'\n"
        "---\n\n# body\n"
    )
    note = index.health_reviews[1]
    note = note.__class__(**{**note.__dict__, "path_display": hr_path})
    index.health_reviews[1] = note
    reports = report_period_note_backfill(
        note_types=("health-review",),
        index=index,
        contents={hr_path: existing},
    )
    assert reports
    insert_reports = [row for row in reports if row.path == hr_path]
    assert insert_reports[0].status == "insert"
    assert insert_reports[0].body_identical is True
    assert "Newsletter" in insert_reports[0].inserted_keys
    text = format_report(reports)
    assert "insert=" in text
    assert "body-identical failures: 0" in text
