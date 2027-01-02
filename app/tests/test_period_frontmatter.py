"""YAML frontmatter + deterministic vault links for period notes."""

import os
import sys
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

import dropbox
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SYSTEM_TIMEZONE", "America/Los_Angeles")
os.environ.setdefault("DROPBOX_OBSIDIAN_VAULT_PATH", "/obsidian/personal")
os.environ.setdefault("DROPBOX_ACCESS_KEY", "test-key")
os.environ.setdefault("DROPBOX_ACCESS_SECRET", "test-secret")
os.environ.setdefault("DROPBOX_REFRESH_TOKEN", "test-refresh")

from services.obsidian.utils import period_frontmatter as mod

HR_START = date(2026, 12, 30)
HR_END = date(2027, 1, 5)
MAP_START = date(2026, 12, 28)
MAP_END = date(2027, 1, 3)
LONG_START = date(2026, 12, 26)
LONG_END = date(2027, 2, 5)

APPROVED_HEALTH_REVIEW = """\
---
Start Date: 2026-12-30
End Date: 2027-01-05
Previous Health Review:
  - "[[Weekly Health Review 159 (Dec. 23 - Dec. 29, 2026)]]"
Next Health Review:
  - "[[Weekly Health Review 161 (Jan. 06 - Jan. 12, 2027)]]"
_Cycles:
  - "[[Cycle 160 (Dec. 30 - Jan. 05, 2027)]]"
_Long-Cycle:
  - "[[6-Week Cycle 18 (2026.12.26 - 2027.02.05)]]"
Weekly Map:
  - "[[Weekly Map 2027-01-03]]"
Newsletter:
  - "[[Weekly Newsletter Jan. 03, 2027]]"
Journals:
  - "[[Dec 30, 2026]]"
  - "[[Dec 31, 2026]]"
  - "[[Jan 1, 2027]]"
  - "[[Jan 2, 2027]]"
  - "[[Jan 3, 2027]]"
  - "[[Jan 4, 2027]]"
  - "[[Jan 5, 2027]]"
---
"""

APPROVED_WEEKLY_MAP = """\
---
Week Start Date: 2026-12-28
Week End Date: 2027-01-03
Previous Weekly Map:
  - "[[Weekly Map 2026-12-27]]"
Next Weekly Map:
  - "[[Weekly Map 2027-01-10]]"
_Cycles:
  - "[[Cycle 159 (Dec. 23 - Dec. 29, 2026)]]"
  - "[[Cycle 160 (Dec. 30 - Jan. 05, 2027)]]"
_Long-Cycle:
  - "[[6-Week Cycle 18 (2026.12.26 - 2027.02.05)]]"
_Weekly Health Reviews:
  - "[[Weekly Health Review 159 (Dec. 23 - Dec. 29, 2026)]]"
  - "[[Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027)]]"
Newsletter:
  - "[[Weekly Newsletter Jan. 03, 2027]]"
Journals:
  - "[[Dec 28, 2026]]"
  - "[[Dec 29, 2026]]"
  - "[[Dec 30, 2026]]"
  - "[[Dec 31, 2026]]"
  - "[[Jan 1, 2027]]"
  - "[[Jan 2, 2027]]"
  - "[[Jan 3, 2027]]"
---
"""

APPROVED_LONG_CYCLE_PREFIX = """\
---
Cycle Start Date: 2026-12-26
Cycle End Date: 2027-02-05
Previous Long Cycle:
  - "[[2-Week Cooling Period 17 (2026.12.12 - 2026.12.25)]]"
Next Long Cycle:
  - "[[2-Week Cooling Period 18 (2027.02.06 - 2027.02.19)]]"
"""

APPROVED_NEWSLETTER = """\
---
Week Start Date: 2026-12-28
Week End Date: 2027-01-03
Previous Newsletter:
  - "[[Weekly Newsletter Dec. 27, 2026]]"
Next Newsletter:
  - "[[Weekly Newsletter Jan. 10, 2027]]"
Week:
  - "[[Week-Ending-2027-01-03]]"
Weekly Map: "[[Weekly Map 2027-01-03]]"
_Cycles:
  - "[[Cycle 159 (Dec. 23 - Dec. 29, 2026)]]"
  - "[[Cycle 160 (Dec. 30 - Jan. 05, 2027)]]"
_Long-Cycle:
  - "[[6-Week Cycle 18 (2026.12.26 - 2027.02.05)]]"
_Weekly Health Reviews:
  - "[[Weekly Health Review 159 (Dec. 23 - Dec. 29, 2026)]]"
  - "[[Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027)]]"
Journals:
  - "[[Dec 28, 2026]]"
  - "[[Dec 29, 2026]]"
  - "[[Dec 30, 2026]]"
  - "[[Dec 31, 2026]]"
  - "[[Jan 1, 2027]]"
  - "[[Jan 2, 2027]]"
  - "[[Jan 3, 2027]]"
---
"""


def _index(**overrides) -> mod.VaultPeriodIndex:
    base = dict(
        weekly_cycles=mod.notes_from_filenames(
            [
                "Cycle 159 (Dec. 23 - Dec. 29, 2026).md",
                "Cycle 160 (Dec. 30 - Jan. 05, 2027).md",
            ]
        ),
        health_reviews=mod.notes_from_filenames(
            [
                "Weekly Health Review 159 (Dec. 23 - Dec. 29, 2026).md",
                "Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027).md",
            ]
        ),
        weekly_maps=mod.notes_from_filenames(["Weekly Map 2027-01-03.md"]),
        long_cycles=mod.notes_from_filenames(
            [
                "6-Week Cycle 18 (2026.12.26 - 2027.02.05).md",
                "2-Week Cooling Period 17 (2026.12.12 - 2026.12.25).md",
            ]
        ),
    )
    base.update(overrides)
    return mod.VaultPeriodIndex(**base)


def test_health_review_yaml_matches_approved_example_and_key_order():
    note = mod.build_health_review_note(HR_START, HR_END, _index(), number=160)
    assert note == APPROVED_HEALTH_REVIEW
    assert mod.yaml_key_order(note) == list(mod.HEALTH_REVIEW_KEYS)


def test_weekly_map_yaml_matches_approved_example_and_key_order():
    note = mod.build_weekly_map_note(MAP_START, MAP_END, _index())
    assert note == APPROVED_WEEKLY_MAP
    assert mod.yaml_key_order(note) == list(mod.WEEKLY_MAP_KEYS)


def test_newsletter_yaml_matches_approved_example_and_key_order():
    note = mod.build_newsletter_note(MAP_START, MAP_END, _index())
    assert note == APPROVED_NEWSLETTER
    assert mod.yaml_key_order(note) == list(mod.NEWSLETTER_KEYS)
    loaded = yaml.safe_load(note.split("---\n", 2)[1])
    assert loaded["Weekly Map"] == "[[Weekly Map 2027-01-03]]"
    assert loaded["Week"] == ["[[Week-Ending-2027-01-03]]"]
    assert loaded["Previous Newsletter"] == ["[[Weekly Newsletter Dec. 27, 2026]]"]
    assert loaded["Next Newsletter"] == ["[[Weekly Newsletter Jan. 10, 2027]]"]


def test_long_cycle_yaml_key_order_and_adjacent_prediction():
    note = mod.build_long_cycle_note(
        LONG_START, LONG_END, _index(), kind=mod.KIND_SIX_WEEK, number=18
    )
    assert note.startswith(APPROVED_LONG_CYCLE_PREFIX)
    assert mod.yaml_key_order(note) == list(mod.LONG_CYCLE_KEYS)
    assert "Journals:" not in note
    loaded = yaml.safe_load(note.split("---\n", 2)[1])
    assert loaded["Previous Long Cycle"] == [
        "[[2-Week Cooling Period 17 (2026.12.12 - 2026.12.25)]]"
    ]
    assert loaded["Next Long Cycle"] == [
        "[[2-Week Cooling Period 18 (2027.02.06 - 2027.02.19)]]"
    ]


def test_long_cycle_predicts_all_overlapping_weekly_cycles_from_anchor():
    index = _index(
        weekly_cycles=mod.notes_from_filenames(
            ["Cycle 159 (Dec. 23 - Dec. 29, 2026).md"]
        ),
        health_reviews=mod.notes_from_filenames(
            ["Weekly Health Review 159 (Dec. 23 - Dec. 29, 2026).md"]
        ),
        weekly_maps=[],
    )
    props = mod.build_long_cycle_properties(
        LONG_START, LONG_END, index, kind=mod.KIND_SIX_WEEK, number=18
    )
    cycles = props["_Cycles"]
    assert cycles[0] == "[[Cycle 159 (Dec. 23 - Dec. 29, 2026)]]"
    assert cycles[1] == "[[Cycle 160 (Dec. 30 - Jan. 05, 2027)]]"
    assert cycles[-1] == "[[Cycle 165 (Feb. 03 - Feb. 09, 2027)]]"
    assert len(cycles) == 7
    reviews = props["_Weekly Health Reviews"]
    assert reviews[0] == "[[Weekly Health Review 159 (Dec. 23 - Dec. 29, 2026)]]"
    assert len(reviews) == 7
    maps = props["Weekly Map"]
    assert maps[0] == "[[Weekly Map 2026-12-27]]"
    assert maps[-1] == "[[Weekly Map 2027-02-07]]"
    assert len(maps) == 7
    newsletters = props["_Newsletters"]
    assert newsletters[0] == "[[Weekly Newsletter Dec. 27, 2026]]"
    assert newsletters[-1] == "[[Weekly Newsletter Jan. 31, 2027]]"
    assert "[[Weekly Newsletter Feb. 07, 2027]]" not in newsletters
    assert len(newsletters) == 6


def test_cooling_period_predicts_adjacent_six_week_cycles():
    index = _index()
    props = mod.build_long_cycle_properties(
        date(2026, 12, 12),
        date(2026, 12, 25),
        index,
        kind=mod.KIND_COOLING,
        number=17,
    )
    assert props["Previous Long Cycle"] == [
        "[[6-Week Cycle 17 (2026.10.31 - 2026.12.11)]]"
    ]
    assert props["Next Long Cycle"] == [
        "[[6-Week Cycle 18 (2026.12.26 - 2027.02.05)]]"
    ]
    cycles = props["_Cycles"]
    assert "[[Cycle 157 (Dec. 09 - Dec. 15, 2026)]]" in cycles
    assert "[[Cycle 158 (Dec. 16 - Dec. 22, 2026)]]" in cycles
    assert "[[Cycle 159 (Dec. 23 - Dec. 29, 2026)]]" in cycles
    assert props["_Newsletters"] == [
        "[[Weekly Newsletter Dec. 13, 2026]]",
        "[[Weekly Newsletter Dec. 20, 2026]]",
    ]


def test_prefers_on_disk_filename_casing_over_predicted_stem():
    index = _index(
        weekly_cycles=mod.notes_from_filenames(
            ["cycle 160 (dec. 30 - jan. 05, 2027).md"]
        )
    )
    props = mod.build_health_review_properties(HR_START, HR_END, index, number=160)
    assert props["_Cycles"] == ["[[cycle 160 (dec. 30 - jan. 05, 2027)]]"]


def test_prefers_existing_weekly_map_filename_when_present():
    index = _index(
        weekly_maps=mod.notes_from_filenames(["Weekly Map 2026-12-27.md"])
    )
    props = mod.build_weekly_map_properties(MAP_START, MAP_END, index)
    assert props["Previous Weekly Map"] == ["[[Weekly Map 2026-12-27]]"]


def test_period_notes_link_newsletter_from_on_disk_or_standard_stem():
    """Cycle / health-review / map / long-cycle back-links use the #239 resolver."""
    index = _index(
        newsletters=mod.notes_from_filenames(
            ["Weekly Newsletter Jan 03, 2027.md"]
        )
    )
    hr = mod.build_health_review_properties(HR_START, HR_END, index, number=160)
    assert hr["Newsletter"] == ["[[Weekly Newsletter Jan 03, 2027]]"]
    wm = mod.build_weekly_map_properties(MAP_START, MAP_END, index)
    assert wm["Newsletter"] == ["[[Weekly Newsletter Jan 03, 2027]]"]
    lc = mod.build_long_cycle_properties(
        LONG_START, LONG_END, index, kind=mod.KIND_SIX_WEEK, number=18
    )
    assert lc["_Newsletters"][0] == "[[Weekly Newsletter Dec. 27, 2026]]"
    assert lc["_Newsletters"][1] == "[[Weekly Newsletter Jan 03, 2027]]"
    assert lc["_Newsletters"][2] == "[[Weekly Newsletter Jan. 10, 2027]]"
    assert len(lc["_Newsletters"]) == 6


def test_newsletter_uses_on_disk_health_review_numbers_not_cycle_numbers():
    """Vault health reviews run ~6 below cycle numbers because of historical gaps.

    Cycle 160 (Dec. 30 - Jan. 05, 2027) pairs with Weekly Health Review 154
    for the same Wed–Tue range. Newsletter links must use the on-disk
    filename matched by date range, not the cycle number.
    """
    index = _index(
        weekly_cycles=mod.notes_from_filenames(
            [
                "Cycle 159 (Dec. 23 - Dec. 29, 2026).md",
                "Cycle 160 (Dec. 30 - Jan. 05, 2027).md",
            ]
        ),
        health_reviews=mod.notes_from_filenames(
            [
                "Weekly Health Review 153 (Dec. 23 - Dec. 29, 2026).md",
                "Weekly Health Review 154 (Dec. 30 - Jan. 05, 2027).md",
            ]
        ),
        long_cycles=mod.notes_from_filenames(
            ["6-Week Cycle 18 (2026.12.26 - 2027.02.05).md"]
        ),
    )
    props = mod.build_newsletter_properties(MAP_START, MAP_END, index)
    assert props["_Cycles"] == [
        "[[Cycle 159 (Dec. 23 - Dec. 29, 2026)]]",
        "[[Cycle 160 (Dec. 30 - Jan. 05, 2027)]]",
    ]
    assert props["_Weekly Health Reviews"] == [
        "[[Weekly Health Review 153 (Dec. 23 - Dec. 29, 2026)]]",
        "[[Weekly Health Review 154 (Dec. 30 - Jan. 05, 2027)]]",
    ]
    assert props["_Long-Cycle"] == [
        "[[6-Week Cycle 18 (2026.12.26 - 2027.02.05)]]"
    ]
    reviews = " ".join(props["_Weekly Health Reviews"])
    assert "Health Review 159" not in reviews
    assert "Health Review 160" not in reviews


def test_newsletter_health_review_fallback_from_latest_file_not_cycle_number():
    """Missing health-review weeks predict from the latest HR file, not Cycle N."""
    index = _index(
        weekly_cycles=mod.notes_from_filenames(
            [
                "Cycle 159 (Dec. 23 - Dec. 29, 2026).md",
                "Cycle 160 (Dec. 30 - Jan. 05, 2027).md",
            ]
        ),
        health_reviews=mod.notes_from_filenames(
            ["Weekly Health Review 153 (Dec. 23 - Dec. 29, 2026).md"]
        ),
    )
    props = mod.build_newsletter_properties(MAP_START, MAP_END, index)
    assert props["_Weekly Health Reviews"] == [
        "[[Weekly Health Review 153 (Dec. 23 - Dec. 29, 2026)]]",
        "[[Weekly Health Review 154 (Dec. 30 - Jan. 05, 2027)]]",
    ]
    assert "Health Review 160" not in " ".join(props["_Weekly Health Reviews"])


def test_newsletter_prefers_on_disk_legacy_adjacent_filenames():
    index = _index(
        newsletters=mod.notes_from_filenames(
            [
                "Weekly Newsletter- Nov. 5, 2023.md",
                "Weekly Newsletter Dec 27, 2026.md",
            ]
        )
    )
    props = mod.build_newsletter_properties(MAP_START, MAP_END, index)
    assert props["Previous Newsletter"] == ["[[Weekly Newsletter Dec 27, 2026]]"]
    assert props["Next Newsletter"] == ["[[Weekly Newsletter Jan. 10, 2027]]"]


def test_parse_legacy_newsletter_filenames():
    cases = {
        "Weekly Newsletter Feb 11, 2024.md": date(2024, 2, 11),
        "Weekly Newsletter- Nov. 5, 2023.md": date(2023, 11, 5),
        "Weekly NewsletterJul. 07, 2024.md": date(2024, 7, 7),
        "Weekly Newsletter May 11 2025.md": date(2025, 5, 11),
        "Weekly Newsletter Oct 22. 2023.md": date(2023, 10, 22),
        "Weekly Newsletter Jan. 03, 2027.md": date(2027, 1, 3),
    }
    for name, sunday in cases.items():
        parsed = mod.parse_newsletter_filename(name)
        assert parsed is not None, name
        assert parsed.end == sunday
        assert parsed.start == sunday - timedelta(days=6)
        assert parsed.kind == mod.KIND_NEWSLETTER
        assert parsed.stem == name[:-3]


def test_parse_newsletter_skips_non_newsletters_and_unparseable():
    skipped = [
        "Interchapter 12.md",
        "Interchapter-Notes.md",
        "Weekly Business Review.md",
        "Weekly Business Newsletter Jan. 03, 2027.md",
        "Weekly Newsletter Jan. 01, 2027.md",  # Friday, not Sunday
        "Weekly Newsletter Recap 01, 2027.md",
        "Weekly Newsletter Feb 30, 2024.md",
        "random note.md",
    ]
    for name in skipped:
        assert mod.parse_newsletter_filename(name) is None, name
        assert mod.parse_period_filename(name) is None, name


def test_newsletter_updater_handles_empty_file_and_prose_without_frontmatter():
    note = mod.PeriodNote(
        stem="Weekly Newsletter Jan. 03, 2027",
        start=MAP_START,
        end=MAP_END,
        kind=mod.KIND_NEWSLETTER,
        filename="Weekly Newsletter Jan. 03, 2027.md",
    )
    empty = mod.apply_newsletter_update("", _index(), note)
    assert empty.startswith(APPROVED_NEWSLETTER.rstrip("\n"))
    assert mod.note_body(empty) == ""
    whitespace = "\n\n\n"
    spaced = mod.apply_newsletter_update(whitespace, _index(), note)
    assert mod.note_body(spaced) == whitespace
    prose = "This week I shipped the newsletter parser.\n\nMore notes.\n"
    updated = mod.apply_newsletter_update(prose, _index(), note)
    yaml_interior, body = mod.split_note(updated)
    loaded = yaml.safe_load(yaml_interior)
    assert loaded["Week Start Date"] == MAP_START
    assert body.lstrip("\r\n") == prose or updated.endswith(prose)
    assert "This week I shipped the newsletter parser." in body


def test_newsletter_updater_preserves_extra_yaml_keys_and_body():
    existing = """\
---
Status: draft
Custom Tag:
  - "[[Keep Me]]"
---

## Draft
keep this
"""
    note = mod.PeriodNote(
        stem="Weekly Newsletter Jan. 03, 2027",
        start=MAP_START,
        end=MAP_END,
        kind=mod.KIND_NEWSLETTER,
    )
    updated = mod.apply_newsletter_update(existing, _index(), note)
    loaded = yaml.safe_load(updated.split("---\n", 2)[1])
    assert loaded["Week End Date"] == MAP_END
    assert loaded["Status"] == "draft"
    assert loaded["Custom Tag"] == ["[[Keep Me]]"]
    assert mod.yaml_key_order(updated)[: len(mod.NEWSLETTER_KEYS)] == list(
        mod.NEWSLETTER_KEYS
    )
    assert "## Draft" in updated
    assert "keep this" in updated


def test_weekly_map_always_straddles_two_wed_tue_cycles_and_reviews():
    props = mod.build_weekly_map_properties(MAP_START, MAP_END, _index())
    assert props["_Cycles"] == [
        "[[Cycle 159 (Dec. 23 - Dec. 29, 2026)]]",
        "[[Cycle 160 (Dec. 30 - Jan. 05, 2027)]]",
    ]
    assert props["_Weekly Health Reviews"] == [
        "[[Weekly Health Review 159 (Dec. 23 - Dec. 29, 2026)]]",
        "[[Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027)]]",
    ]
    assert props["Newsletter"] == ["[[Weekly Newsletter Jan. 03, 2027]]"]


def test_weekly_map_straddling_two_long_cycles():
    """Mon–Sun week containing the 6-week / cooling boundary overlaps both."""
    index = _index()
    # Dec 22–27: Cooling 17 ends Dec 25, Cycle 18 starts Dec 26.
    props = mod.build_weekly_map_properties(
        date(2026, 12, 22), date(2026, 12, 27), index
    )
    assert props["_Long-Cycle"] == [
        "[[2-Week Cooling Period 17 (2026.12.12 - 2026.12.25)]]",
        "[[6-Week Cycle 18 (2026.12.26 - 2027.02.05)]]",
    ]
    assert props["_Cycles"] == [
        "[[Cycle 158 (Dec. 16 - Dec. 22, 2026)]]",
        "[[Cycle 159 (Dec. 23 - Dec. 29, 2026)]]",
    ]
    assert props["Newsletter"] == ["[[Weekly Newsletter Dec. 27, 2026]]"]


def test_health_review_straddling_two_long_cycles():
    index = _index()
    props = mod.build_health_review_properties(
        date(2026, 12, 23), date(2026, 12, 29), index, number=159
    )
    assert props["_Long-Cycle"] == [
        "[[2-Week Cooling Period 17 (2026.12.12 - 2026.12.25)]]",
        "[[6-Week Cycle 18 (2026.12.26 - 2027.02.05)]]",
    ]
    assert props["_Cycles"] == ["[[Cycle 159 (Dec. 23 - Dec. 29, 2026)]]"]
    assert props["Weekly Map"] == ["[[Weekly Map 2026-12-27]]"]
    assert props["Newsletter"] == ["[[Weekly Newsletter Dec. 27, 2026]]"]


def test_graceful_degradation_on_empty_optional_folders():
    empty = mod.VaultPeriodIndex()
    hr = mod.build_health_review_properties(HR_START, HR_END, empty, number=160)
    assert hr["_Cycles"] == ["[[Cycle 160 (Dec. 30 - Jan. 05, 2027)]]"]
    assert hr["_Long-Cycle"] == []
    assert hr["Previous Health Review"] == [
        "[[Weekly Health Review 159 (Dec. 23 - Dec. 29, 2026)]]"
    ]
    assert hr["Newsletter"] == ["[[Weekly Newsletter Jan. 03, 2027]]"]
    wm = mod.build_weekly_map_properties(MAP_START, MAP_END, empty)
    assert wm["_Cycles"] == []
    assert wm["_Weekly Health Reviews"] == []
    assert wm["_Long-Cycle"] == []
    assert wm["Previous Weekly Map"] == ["[[Weekly Map 2026-12-27]]"]
    assert wm["Newsletter"] == ["[[Weekly Newsletter Jan. 03, 2027]]"]
    nl = mod.build_newsletter_properties(MAP_START, MAP_END, empty)
    assert nl["_Cycles"] == []
    assert nl["_Weekly Health Reviews"] == []
    assert nl["_Long-Cycle"] == []
    assert nl["Previous Newsletter"] == ["[[Weekly Newsletter Dec. 27, 2026]]"]
    assert nl["Weekly Map"] == "[[Weekly Map 2027-01-03]]"
    lc = mod.build_long_cycle_properties(
        LONG_START, LONG_END, empty, kind=mod.KIND_SIX_WEEK, number=18
    )
    assert lc["_Cycles"] == []
    assert lc["_Weekly Health Reviews"] == []
    assert lc["Previous Long Cycle"] == [
        "[[2-Week Cooling Period 17 (2026.12.12 - 2026.12.25)]]"
    ]
    assert lc["_Newsletters"][0] == "[[Weekly Newsletter Dec. 27, 2026]]"
    assert len(lc["_Newsletters"]) == 6


def test_legacy_health_review_date_helper_still_strips_but_updater_keeps_body():
    body = "Start Date: 2026-12-30\nEnd Date: 2027-01-05\n\n# Notes\nhello\n"
    stripped = mod.strip_legacy_health_review_dates(body)
    assert "Start Date:" not in stripped
    assert "End Date:" not in stripped
    assert stripped.startswith("# Notes")
    note = mod.PeriodNote(
        stem="Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027)",
        start=HR_START,
        end=HR_END,
        number=160,
        kind=mod.KIND_HEALTH_REVIEW,
    )
    updated = mod.apply_health_review_update(body, _index(), note)
    remaining = mod.note_body(updated)
    assert remaining.endswith(body) or remaining == body
    assert updated.endswith(body)
    assert "# Notes" in remaining
    loaded = yaml.safe_load(updated.split("---\n", 2)[1])
    assert loaded["Start Date"] == HR_START
    assert loaded["End Date"] == HR_END


def test_updater_preserves_extra_yaml_keys_and_body():
    existing = """\
---
Start Date: 2020-01-01
Status: draft
Custom Tag:
  - "[[Keep Me]]"
---

## Review
user notes stay
"""
    note = mod.PeriodNote(
        stem="Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027)",
        start=HR_START,
        end=HR_END,
        number=160,
        kind=mod.KIND_HEALTH_REVIEW,
    )
    updated = mod.apply_health_review_update(existing, _index(), note)
    loaded = yaml.safe_load(updated.split("---\n", 2)[1])
    assert loaded["Start Date"] == HR_START
    assert loaded["Status"] == "draft"
    assert loaded["Custom Tag"] == ["[[Keep Me]]"]
    assert mod.yaml_key_order(updated)[: len(mod.HEALTH_REVIEW_KEYS)] == list(
        mod.HEALTH_REVIEW_KEYS
    )
    assert "Status" in mod.yaml_key_order(updated)
    assert "## Review" in updated
    assert "user notes stay" in updated


def test_weekly_map_and_long_cycle_updaters_preserve_body_and_extra_keys():
    existing = "---\nMood: focused\n---\n\n# Plan\nstuff\n"
    wm_note = mod.PeriodNote(
        stem="Weekly Map 2027-01-03",
        start=MAP_START,
        end=MAP_END,
        kind=mod.KIND_WEEKLY_MAP,
    )
    wm = mod.apply_weekly_map_update(existing, _index(), wm_note)
    wm_loaded = yaml.safe_load(wm.split("---\n", 2)[1])
    assert wm_loaded["Mood"] == "focused"
    assert "# Plan" in wm
    assert "stuff" in wm

    lc_note = mod.PeriodNote(
        stem="6-Week Cycle 18 (2026.12.26 - 2027.02.05)",
        start=LONG_START,
        end=LONG_END,
        number=18,
        kind=mod.KIND_SIX_WEEK,
    )
    lc = mod.apply_long_cycle_update(existing, _index(), lc_note)
    lc_loaded = yaml.safe_load(lc.split("---\n", 2)[1])
    assert lc_loaded["Mood"] == "focused"
    assert "# Plan" in lc


def test_strip_template_frontmatter_keeps_body():
    template = "---\nfoo: bar\n---\n\n# Weekly Map\n- [ ] task\n"
    body = mod.strip_frontmatter_body(template)
    assert body.startswith("# Weekly Map")
    assert "foo:" not in body
    note = mod.build_weekly_map_note(MAP_START, MAP_END, _index(), body=body)
    assert note.startswith("---\nWeek Start Date:")
    assert "# Weekly Map" in note
    assert "- [ ] task" in note
    assert note.count("---") >= 2


def test_parse_year_boundary_weekly_range():
    parsed = mod.parse_period_filename(
        "Cycle 160 (Dec. 30 - Jan. 05, 2027).md"
    )
    assert parsed.start == date(2026, 12, 30)
    assert parsed.end == date(2027, 1, 5)
    assert parsed.number == 160


def test_numbering_pattern_from_existing_long_cycles():
    """If on-disk neighbors use Cooling N+1 after Cycle N, prediction follows it."""
    index = mod.VaultPeriodIndex(
        long_cycles=mod.notes_from_filenames(
            [
                "6-Week Cycle 4 (2026.08.01 - 2026.09.11).md",
                "2-Week Cooling Period 5 (2026.09.12 - 2026.09.25).md",
            ]
        )
    )
    stem = mod.adjacent_long_cycle_stem(
        mod.KIND_SIX_WEEK, 18, LONG_START, LONG_END, "next", index
    )
    assert stem == "2-Week Cooling Period 19 (2027.02.06 - 2027.02.19)"


def test_load_vault_index_missing_optional_folders_is_empty():
    mock_dbx = MagicMock()
    result = MagicMock()
    result.entries = []
    result.has_more = False
    mock_dbx.files_list_folder.return_value = result
    index = mod.load_vault_period_index(mock_dbx, "/obsidian/personal")
    assert index.weekly_cycles == []
    assert index.health_reviews == []
    assert index.weekly_maps == []
    assert index.long_cycles == []
    assert index.newsletters == []


def _folder(name: str, path_display: str):
    return dropbox.files.FolderMetadata(
        name=name,
        id=f"id:{name}",
        path_lower=path_display.lower(),
        path_display=path_display,
    )


def _file(name: str, path_display: str):
    return dropbox.files.FileMetadata(
        name=name,
        id=f"id:{name}",
        client_modified=datetime(2026, 12, 30, 2, 0),
        server_modified=datetime(2026, 12, 30, 2, 0),
        rev="aaaaaaaaaaaaaaaa",
        size=16,
        path_lower=path_display.lower(),
        path_display=path_display,
    )


def test_load_vault_index_uses_path_display_stems():
    vault = "/obsidian/personal"
    weekly = f"{vault}/02_Weekly"
    cycles = f"{vault}/04_Cycles"
    health = f"{weekly}/_Weekly-Health-Review"
    maps = f"{weekly}/_Weekly-Maps"
    newsletters = f"{weekly}/_Newsletters"
    weekly_cycles = f"{cycles}/_Weekly-Cycles"
    long_cycles = f"{cycles}/_6-Week-Cycles"
    listings = {
        vault: [_folder("02_Weekly", weekly), _folder("04_Cycles", cycles)],
        weekly: [
            _folder("_Weekly-Health-Review", health),
            _folder("_Weekly-Maps", maps),
            _folder("_Newsletters", newsletters),
        ],
        cycles: [
            _folder("_Weekly-Cycles", weekly_cycles),
            _folder("_6-Week-Cycles", long_cycles),
        ],
        health: [
            _file(
                "Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027).md",
                f"{health}/Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027).md",
            )
        ],
        maps: [_file("Weekly Map 2027-01-03.md", f"{maps}/Weekly Map 2027-01-03.md")],
        newsletters: [
            _file(
                "Weekly Newsletter Feb 11, 2024.md",
                f"{newsletters}/Weekly Newsletter Feb 11, 2024.md",
            ),
            _file(
                "Interchapter 12.md",
                f"{newsletters}/Interchapter 12.md",
            ),
            _file(
                "Weekly Business Newsletter Jan. 03, 2027.md",
                f"{newsletters}/Weekly Business Newsletter Jan. 03, 2027.md",
            ),
        ],
        weekly_cycles: [
            _file(
                "Cycle 160 (Dec. 30 - Jan. 05, 2027).md",
                f"{weekly_cycles}/Cycle 160 (Dec. 30 - Jan. 05, 2027).md",
            )
        ],
        long_cycles: [
            _file(
                "6-Week Cycle 18 (2026.12.26 - 2027.02.05).md",
                f"{long_cycles}/6-Week Cycle 18 (2026.12.26 - 2027.02.05).md",
            )
        ],
    }

    mock_dbx = MagicMock()

    def list_folder(path):
        entries = listings.get(path) or listings.get(path.lower(), [])
        result = MagicMock()
        result.entries = entries
        result.has_more = False
        return result

    mock_dbx.files_list_folder.side_effect = list_folder
    index = mod.load_vault_period_index(mock_dbx, vault)
    assert index.health_reviews[0].stem == (
        "Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027)"
    )
    assert index.health_reviews[0].path_display.endswith(
        "Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027).md"
    )
    assert index.weekly_maps[0].end == date(2027, 1, 3)
    assert index.long_cycles[0].kind == mod.KIND_SIX_WEEK
    assert len(index.newsletters) == 1
    assert index.newsletters[0].stem == "Weekly Newsletter Feb 11, 2024"
    assert index.newsletters[0].end == date(2024, 2, 11)
    assert index.newsletters[0].path_display.endswith(
        "Weekly Newsletter Feb 11, 2024.md"
    )


def test_sort_keys_false_is_used_and_wikilinks_are_double_quoted():
    dumped = mod.dump_frontmatter(
        {"Zebra": 1, "Apple": ["[[Link]]"], "Start Date": HR_START}
    )
    assert dumped.index("Zebra:") < dumped.index("Apple:")
    assert '- "[[Link]]"' in dumped
    assert "Start Date: 2026-12-30" in dumped
