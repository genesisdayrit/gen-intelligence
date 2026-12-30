"""Tests for weekly cycle note creation, numbering, and vault template body."""

import os
import sys
from datetime import datetime
from unittest.mock import MagicMock, patch

import dropbox
import pytest
import pytz

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SYSTEM_TIMEZONE", "America/Los_Angeles")
os.environ.setdefault("DROPBOX_OBSIDIAN_VAULT_PATH", "/obsidian/personal")
os.environ.setdefault("DROPBOX_ACCESS_KEY", "test-key")
os.environ.setdefault("DROPBOX_ACCESS_SECRET", "test-secret")
os.environ.setdefault("DROPBOX_REFRESH_TOKEN", "test-refresh")

from scripts.obsidian.workflows.file_creation import create_new_cycle_page as mod
from services.obsidian.add_weekly_cycle_completed import DAY_SECTION_PATTERN
from services.obsidian.add_weekly_cycle_issues_touched import (
    DAY_SECTION_PATTERN as ISSUES_DAY_SECTION_PATTERN,
)
from services.obsidian.add_weekly_cycle_updates import (
    DAY_SECTION_PATTERN as UPDATES_DAY_SECTION_PATTERN,
)

MODULE = "scripts.obsidian.workflows.file_creation.create_new_cycle_page"
LA = pytz.timezone("America/Los_Angeles")
VAULT = "/obsidian/personal"
CYCLES = "/obsidian/personal/04_Cycles"
WEEKLY_CYCLES = "/obsidian/personal/04_Cycles/_Weekly-Cycles"
CYCLE_151 = "Cycle 151 (Oct. 28 - Nov. 03, 2026).md"
CYCLE_151_PATH = f"{WEEKLY_CYCLES}/{CYCLE_151}"
CYCLE_150 = "Cycle 150 (Oct. 21 - Oct. 27, 2026).md"

TEMPLATES = "/obsidian/personal/15_Templates"
CYCLE_TEMPLATES = f"{TEMPLATES}/cycle-templates"
TEMPLATE_FILE = "weekly-cycle-review-retro-planning-template.md"
SIBLING_FILE = "weekly_cycle_template.md"
TEMPLATE_PATH = f"{CYCLE_TEMPLATES}/{TEMPLATE_FILE}"
SIBLING_PATH = f"{CYCLE_TEMPLATES}/{SIBLING_FILE}"

REVIEW_RETRO_PLANNING_TEMPLATE = (
    "## Review\n"
    "\n"
    "- What moved this cycle?\n"
    "\n"
    "## Retrospective\n"
    "\n"
    "- What should change?\n"
    "\n"
    "## Cycle Planning\n"
    "\n"
    "- Next cycle focus\n"
    "\n"
    "---\n"
    "\n"
    "### Wednesday -\n"
    "\n"
    "---\n"
    "\n"
    "### Thursday -\n"
    "\n"
    "---\n"
    "\n"
    "### Friday -\n"
    "\n"
    "---\n"
    "\n"
    "### Saturday -\n"
    "\n"
    "---\n"
    "\n"
    "### Sunday -\n"
    "\n"
    "---\n"
    "\n"
    "### Monday -\n"
    "\n"
    "---\n"
    "\n"
    "### Tuesday -\n"
    "\n"
    "---\n"
    "\n"
    "### Other Notes and Follow-Up:\n"
)

SIBLING_TEMPLATE_BODY = (
    "# Sibling weekly_cycle_template — must not be used\n"
    "SIBLING_WEEKLY_CYCLE_TEMPLATE_BODY\n"
)

TEMPLATE_WITH_FRONTMATTER = (
    "---\n"
    "cssclasses:\n"
    "- cycle\n"
    "aliases:\n"
    "- weekly-cycle\n"
    "---\n"
    "\n"
    + REVIEW_RETRO_PLANNING_TEMPLATE
)


@pytest.fixture(autouse=True)
def _pin_vault_path(monkeypatch):
    monkeypatch.setenv("DROPBOX_OBSIDIAN_VAULT_PATH", VAULT)


def _dt(year, month, day, hour=1, minute=30):
    return LA.localize(datetime(year, month, day, hour, minute))


@pytest.mark.parametrize(
    "now, expected",
    [
        (_dt(2026, 10, 27, 1, 30), "2026-10-28"),  # Tuesday scheduled slot
        (_dt(2026, 10, 28, 1, 30), "2026-11-04"),  # Wednesday still targets next week
        (_dt(2026, 10, 26, 12, 0), "2026-10-28"),  # Monday → this week's Wednesday
    ],
)
def test_next_cycle_wednesday_is_wednesday_after_now(now, expected):
    target = mod.next_cycle_wednesday(now)
    assert target.strftime("%Y-%m-%d") == expected
    assert target.weekday() == 2


def test_cycle_bounds_for_date_are_wed_tue_containing_target():
    start, end = mod.cycle_bounds_for_date(datetime(2026, 10, 29))  # Thursday
    assert start.strftime("%Y-%m-%d") == "2026-10-28"
    assert end.strftime("%Y-%m-%d") == "2026-11-03"
    assert start.weekday() == 2
    assert end.weekday() == 1


def test_day_headings_match_weekly_cycle_writer_search():
    assert mod.WEEKLY_CYCLE_DAY_HEADINGS == (
        "### Wednesday -",
        "### Thursday -",
        "### Friday -",
        "### Saturday -",
        "### Sunday -",
        "### Monday -",
        "### Tuesday -",
    )
    for heading in mod.WEEKLY_CYCLE_DAY_HEADINGS:
        assert heading == f"### {heading[4:-2]} -"
        assert DAY_SECTION_PATTERN.match(heading)
        assert UPDATES_DAY_SECTION_PATTERN.match(heading)
        assert ISSUES_DAY_SECTION_PATTERN.match(heading)
        assert heading.strip() == heading


def _frontmatter_and_body(content: str) -> tuple[str, str]:
    assert content.startswith("---\n")
    _fence, rest = content.split("---\n", 1)
    yaml_block, body = rest.split("\n---\n", 1)
    return yaml_block, body


def test_build_cycle_content_includes_dates_and_writer_headings():
    start, end = mod.cycle_bounds_for_date(datetime(2026, 10, 28))
    content = mod.build_cycle_content(start, end, cycle_number=151)
    assert content.startswith("---\n")
    yaml_block, body = _frontmatter_and_body(content)
    assert "Cycle Start Date: 2026-10-28" in yaml_block
    assert "Cycle End Date: 2026-11-03" in yaml_block
    assert "Cycle Start Date:" not in body
    assert "Cycle End Date:" not in body
    lines = [line.strip() for line in body.splitlines()]
    for heading in mod.WEEKLY_CYCLE_DAY_HEADINGS:
        assert heading in lines
        assert f"Could not find day section '{heading}'" not in content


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
        client_modified=datetime(2026, 10, 27, 1, 30),
        server_modified=datetime(2026, 10, 27, 1, 30),
        rev="aaaaaaaaaaaaaaaa",
        size=16,
        path_lower=path_display.lower(),
        path_display=path_display,
    )


def _list_result(entries):
    result = MagicMock()
    result.entries = entries
    result.has_more = False
    return result


def _listings(
    *,
    cycle_files=None,
    include_templates=False,
    include_cycle_templates=True,
    include_template_file=True,
    include_sibling_file=True,
    sibling_first=False,
):
    cycle_files = cycle_files if cycle_files is not None else []
    vault_entries = [_folder("04_Cycles", CYCLES)]
    if include_templates:
        vault_entries.append(_folder("15_Templates", TEMPLATES))

    mapping = {
        VAULT: vault_entries,
        CYCLES: [_folder("_Weekly-Cycles", WEEKLY_CYCLES)],
        WEEKLY_CYCLES: cycle_files,
    }
    if include_templates:
        if include_cycle_templates:
            mapping[TEMPLATES] = [_folder("cycle-templates", CYCLE_TEMPLATES)]
            template_files = []
            sibling = _file(SIBLING_FILE, SIBLING_PATH)
            target = _file(TEMPLATE_FILE, TEMPLATE_PATH)
            if include_sibling_file and sibling_first:
                template_files.append(sibling)
            if include_template_file:
                template_files.append(target)
            if include_sibling_file and not sibling_first:
                template_files.append(sibling)
            mapping[CYCLE_TEMPLATES] = template_files
        else:
            mapping[TEMPLATES] = [_folder("daily-templates", f"{TEMPLATES}/daily-templates")]
    return {key.lower(): value for key, value in mapping.items()} | mapping


def _download(content: str):
    response = MagicMock()
    response.content = content.encode("utf-8")
    return MagicMock(), response


def _download_missing() -> dropbox.exceptions.ApiError:
    error = dropbox.files.DownloadError.path(dropbox.files.LookupError.not_found)
    return dropbox.exceptions.ApiError("req", error, "", "")


def _mock_dbx(listings, *, template_content=None, download_error=None, download_bytes=None):
    mock_dbx = MagicMock()

    def list_folder(path):
        for key, entries in listings.items():
            if key.lower() == path.lower():
                return _list_result(entries)
        return _list_result([])

    mock_dbx.files_list_folder.side_effect = list_folder
    mock_dbx.files_upload.return_value = MagicMock(rev="bbbbbbbbbbbbbbbb")
    if download_error is not None:
        mock_dbx.files_download.side_effect = download_error
    elif download_bytes is not None:
        response = MagicMock()
        response.content = download_bytes
        mock_dbx.files_download.return_value = (MagicMock(), response)
    elif template_content is not None:
        mock_dbx.files_download.return_value = _download(template_content)
    else:
        mock_dbx.files_download.side_effect = _download_missing()
    return mock_dbx


def _assert_writer_day_headings(content: str, *, once: bool = True):
    lines = content.splitlines()
    for heading in mod.WEEKLY_CYCLE_DAY_HEADINGS:
        assert heading in lines
        assert DAY_SECTION_PATTERN.match(heading)
        assert UPDATES_DAY_SECTION_PATTERN.match(heading)
        assert ISSUES_DAY_SECTION_PATTERN.match(heading)
        if once:
            assert lines.count(heading) == 1


def _run_create(
    *,
    include_templates=False,
    include_cycle_templates=True,
    include_template_file=True,
    include_sibling_file=True,
    sibling_first=False,
    template_content=None,
    download_error=None,
    download_bytes=None,
    cycle_files=None,
    use_ensure=False,
):
    existing = _file(CYCLE_150, f"{WEEKLY_CYCLES}/{CYCLE_150}")
    files = cycle_files if cycle_files is not None else [existing]
    mock_dbx = _mock_dbx(
        _listings(
            cycle_files=files,
            include_templates=include_templates,
            include_cycle_templates=include_cycle_templates,
            include_template_file=include_template_file,
            include_sibling_file=include_sibling_file,
            sibling_first=sibling_first,
        ),
        template_content=template_content,
        download_error=download_error,
        download_bytes=download_bytes,
    )
    if use_ensure:
        stem = mod.ensure_weekly_cycle_file(mock_dbx, VAULT, datetime(2026, 10, 29))
        return stem, mock_dbx
    with (
        patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{MODULE}._now", return_value=_dt(2026, 10, 27, 1, 30)),
    ):
        result = mod.create_new_cycle_page()
    return result, mock_dbx


def test_create_new_cycle_page_tuesday_creates_cycle_151_with_headings():
    """Tue 2026-10-27 01:30 PT creates Cycle 151 (Oct. 28 - Nov. 03, 2026)."""
    existing = _file(CYCLE_150, f"{WEEKLY_CYCLES}/{CYCLE_150}")
    mock_dbx = _mock_dbx(_listings(cycle_files=[existing]))

    with (
        patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{MODULE}._now", return_value=_dt(2026, 10, 27, 1, 30)),
    ):
        assert mod.create_new_cycle_page() is True

    mock_dbx.files_upload.assert_called_once()
    args, kwargs = mock_dbx.files_upload.call_args
    assert args[1] == CYCLE_151_PATH
    assert kwargs["mode"].is_add()
    assert not kwargs["mode"].is_overwrite()
    assert kwargs["autorename"] is False
    uploaded = args[0].decode("utf-8")
    yaml_block, body = _frontmatter_and_body(uploaded)
    assert "Cycle Start Date: 2026-10-28" in yaml_block
    assert "Cycle End Date: 2026-11-03" in yaml_block
    assert "Cycle Start Date:" not in body
    assert "Previous Cycle:" in yaml_block
    assert '[[Cycle 150 (Oct. 21 - Oct. 27, 2026)]]' in yaml_block
    assert '[[Cycle 152 (Nov. 04 - Nov. 10, 2026)]]' in yaml_block
    assert "Weekly Map 2026-11-01" in yaml_block
    assert "Weekly Health Review 151 (Oct. 28 - Nov. 03, 2026)" in yaml_block
    assert "[[Oct 28, 2026]]" in yaml_block
    assert "[[Nov 3, 2026]]" in yaml_block
    for heading in mod.WEEKLY_CYCLE_DAY_HEADINGS:
        assert heading in uploaded.splitlines()
        assert heading in body.splitlines()


def test_create_new_cycle_page_skips_when_date_range_exists_case_insensitive():
    existing = _file(
        "cycle 151 (oct. 28 - nov. 03, 2026).md",
        f"{WEEKLY_CYCLES}/cycle 151 (oct. 28 - nov. 03, 2026).md",
    )
    mock_dbx = _mock_dbx(_listings(cycle_files=[existing]))

    with (
        patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{MODULE}._now", return_value=_dt(2026, 10, 27, 1, 30)),
    ):
        assert mod.create_new_cycle_page() is True

    mock_dbx.files_upload.assert_not_called()


def test_ensure_weekly_cycle_file_uses_target_date_not_next_wednesday():
    """Self-heal path: create the journal's cycle, not the scheduled next week."""
    existing = _file(CYCLE_150, f"{WEEKLY_CYCLES}/{CYCLE_150}")
    mock_dbx = _mock_dbx(_listings(cycle_files=[existing]))
    stem = mod.ensure_weekly_cycle_file(mock_dbx, VAULT, datetime(2026, 10, 29))
    assert stem == "Cycle 151 (Oct. 28 - Nov. 03, 2026)"
    args, kwargs = mock_dbx.files_upload.call_args
    assert args[1] == CYCLE_151_PATH
    assert kwargs["mode"].is_add()
    uploaded = args[0].decode("utf-8")
    assert uploaded.startswith("---\n")
    assert "### Wednesday -" in uploaded
    assert "### Tuesday -" in uploaded
    _yaml_block, body = _frontmatter_and_body(uploaded)
    assert body.lstrip("\n").startswith("### Wednesday -")


def test_strip_body_only_template_is_verbatim():
    assert mod._strip_template_frontmatter(REVIEW_RETRO_PLANNING_TEMPLATE) == (
        REVIEW_RETRO_PLANNING_TEMPLATE
    )


def test_strip_template_frontmatter_drops_yaml_and_keeps_body(caplog):
    body = mod._strip_template_frontmatter(TEMPLATE_WITH_FRONTMATTER)
    assert body == REVIEW_RETRO_PLANNING_TEMPLATE
    assert "cssclasses" not in body
    assert "aliases" not in body
    assert any("Ignoring YAML frontmatter" in rec.message for rec in caplog.records)


def test_strip_template_frontmatter_keeps_body_dividers():
    body = mod._strip_template_frontmatter(TEMPLATE_WITH_FRONTMATTER)
    assert body.count("---") == REVIEW_RETRO_PLANNING_TEMPLATE.count("---")
    assert "### Wednesday -" in body.splitlines()


def test_resolve_template_body_none_is_fallback_sentinel():
    assert mod._resolve_weekly_cycle_template_body(None) is None


def test_build_cycle_content_uses_template_body_under_yaml():
    start, end = mod.cycle_bounds_for_date(datetime(2026, 10, 28))
    content = mod.build_cycle_content(
        start, end, 151, template_body=REVIEW_RETRO_PLANNING_TEMPLATE
    )
    yaml_block, body = _frontmatter_and_body(content)
    assert "Cycle Start Date: 2026-10-28" in yaml_block
    assert "Cycle End Date: 2026-11-03" in yaml_block
    assert "Cycle Start Date:" not in body
    assert body.lstrip("\n") == REVIEW_RETRO_PLANNING_TEMPLATE
    assert content.count("### Wednesday -") == 1
    assert "## Review" in content
    assert "### Other Notes and Follow-Up:" in content
    _assert_writer_day_headings(content)


def test_build_cycle_content_fallback_omits_review_sections():
    start, end = mod.cycle_bounds_for_date(datetime(2026, 10, 28))
    content = mod.build_cycle_content(start, end, 151)
    assert "## Review" not in content
    assert "### Other Notes and Follow-Up:" not in content
    _assert_writer_day_headings(content)


def test_create_applies_vault_template_under_cycle_dates():
    result, mock_dbx = _run_create(
        include_templates=True,
        sibling_first=True,
        template_content=REVIEW_RETRO_PLANNING_TEMPLATE,
    )
    assert result is True
    mock_dbx.files_download.assert_called_once()
    downloaded_path = mock_dbx.files_download.call_args.args[0]
    assert downloaded_path.lower() == TEMPLATE_PATH.lower()
    assert SIBLING_FILE.lower() not in downloaded_path.lower()

    args, kwargs = mock_dbx.files_upload.call_args
    assert args[1] == CYCLE_151_PATH
    assert kwargs["mode"].is_add()
    assert not kwargs["mode"].is_overwrite()
    assert kwargs["autorename"] is False
    uploaded = args[0].decode("utf-8")
    yaml_block, body = _frontmatter_and_body(uploaded)
    assert "Cycle Start Date: 2026-10-28" in yaml_block
    assert "Cycle End Date: 2026-11-03" in yaml_block
    assert body.lstrip("\n").startswith("## Review")
    assert REVIEW_RETRO_PLANNING_TEMPLATE.strip() in uploaded
    assert "SIBLING_WEEKLY_CYCLE_TEMPLATE_BODY" not in uploaded
    assert uploaded.count("### Wednesday -") == 1
    assert uploaded.count("### Tuesday -") == 1
    assert "### Other Notes and Follow-Up:" in uploaded
    _assert_writer_day_headings(uploaded)


def test_create_does_not_match_sibling_weekly_cycle_template():
    result, mock_dbx = _run_create(
        include_templates=True,
        sibling_first=True,
        include_template_file=True,
        template_content=REVIEW_RETRO_PLANNING_TEMPLATE,
    )
    assert result is True
    downloaded_path = mock_dbx.files_download.call_args.args[0]
    assert downloaded_path.lower().endswith(TEMPLATE_FILE.lower())
    assert SIBLING_FILE not in downloaded_path
    uploaded = mock_dbx.files_upload.call_args.args[0].decode("utf-8")
    assert "SIBLING_WEEKLY_CYCLE_TEMPLATE_BODY" not in uploaded
    assert "## Review" in uploaded


def test_lookup_stem_skips_sibling_when_target_missing(caplog):
    result, mock_dbx = _run_create(
        include_templates=True,
        include_template_file=False,
        include_sibling_file=True,
        sibling_first=True,
        template_content=SIBLING_TEMPLATE_BODY,
    )
    assert result is True
    mock_dbx.files_download.assert_not_called()
    uploaded = mock_dbx.files_upload.call_args.args[0].decode("utf-8")
    assert "SIBLING_WEEKLY_CYCLE_TEMPLATE_BODY" not in uploaded
    assert "## Review" not in uploaded
    _assert_writer_day_headings(uploaded)
    assert any("fallback" in rec.message.lower() for rec in caplog.records)


def test_create_strips_template_frontmatter_if_present(caplog):
    result, mock_dbx = _run_create(
        include_templates=True,
        template_content=TEMPLATE_WITH_FRONTMATTER,
    )
    assert result is True
    uploaded = mock_dbx.files_upload.call_args.args[0].decode("utf-8")
    yaml_block, body = _frontmatter_and_body(uploaded)
    assert "Cycle Start Date: 2026-10-28" in yaml_block
    assert body.lstrip("\n").startswith("## Review")
    assert "cssclasses" not in uploaded
    assert "aliases" not in uploaded
    assert REVIEW_RETRO_PLANNING_TEMPLATE.strip() in uploaded
    _assert_writer_day_headings(uploaded)
    assert any("Ignoring YAML frontmatter" in rec.message for rec in caplog.records)


def test_create_missing_templates_folder_uses_fallback(caplog):
    result, mock_dbx = _run_create(include_templates=False)
    assert result is True
    mock_dbx.files_download.assert_not_called()
    uploaded = mock_dbx.files_upload.call_args.args[0].decode("utf-8")
    assert "## Review" not in uploaded
    assert "### Other Notes and Follow-Up:" not in uploaded
    _assert_writer_day_headings(uploaded)
    assert any("fallback" in rec.message.lower() for rec in caplog.records)


def test_create_missing_cycle_templates_subfolder_uses_fallback(caplog):
    result, mock_dbx = _run_create(
        include_templates=True,
        include_cycle_templates=False,
    )
    assert result is True
    mock_dbx.files_download.assert_not_called()
    uploaded = mock_dbx.files_upload.call_args.args[0].decode("utf-8")
    _assert_writer_day_headings(uploaded)
    assert "## Review" not in uploaded
    assert any("fallback" in rec.message.lower() for rec in caplog.records)


def test_create_missing_template_file_uses_fallback(caplog):
    result, mock_dbx = _run_create(
        include_templates=True,
        include_template_file=False,
        include_sibling_file=True,
    )
    assert result is True
    mock_dbx.files_download.assert_not_called()
    uploaded = mock_dbx.files_upload.call_args.args[0].decode("utf-8")
    _assert_writer_day_headings(uploaded)
    assert any("fallback" in rec.message.lower() for rec in caplog.records)


def test_create_download_error_uses_fallback(caplog):
    result, mock_dbx = _run_create(
        include_templates=True,
        download_error=_download_missing(),
    )
    assert result is True
    uploaded = mock_dbx.files_upload.call_args.args[0].decode("utf-8")
    assert "## Review" not in uploaded
    _assert_writer_day_headings(uploaded)
    assert any("fallback" in rec.message.lower() for rec in caplog.records)


def test_create_decode_error_uses_fallback(caplog):
    result, mock_dbx = _run_create(
        include_templates=True,
        download_bytes=b"\xff\xfe not utf-8",
    )
    assert result is True
    uploaded = mock_dbx.files_upload.call_args.args[0].decode("utf-8")
    assert "## Review" not in uploaded
    _assert_writer_day_headings(uploaded)
    assert any("fallback" in rec.message.lower() for rec in caplog.records)
    assert any("decode" in rec.message.lower() for rec in caplog.records)


def test_ensure_weekly_cycle_file_applies_template_create_only():
    stem, mock_dbx = _run_create(
        include_templates=True,
        sibling_first=True,
        template_content=REVIEW_RETRO_PLANNING_TEMPLATE,
        use_ensure=True,
    )
    assert stem == "Cycle 151 (Oct. 28 - Nov. 03, 2026)"
    args, kwargs = mock_dbx.files_upload.call_args
    assert args[1] == CYCLE_151_PATH
    assert kwargs["mode"].is_add()
    assert not kwargs["mode"].is_overwrite()
    assert kwargs["autorename"] is False
    uploaded = args[0].decode("utf-8")
    yaml_block, body = _frontmatter_and_body(uploaded)
    assert "Cycle Start Date: 2026-10-28" in yaml_block
    assert "Cycle End Date: 2026-11-03" in yaml_block
    assert body.lstrip("\n").startswith("## Review")
    assert "## Review" in uploaded
    assert "### Other Notes and Follow-Up:" in uploaded
    _assert_writer_day_headings(uploaded)


def test_ensure_skips_existing_without_loading_template():
    existing = _file(
        "cycle 151 (oct. 28 - nov. 03, 2026).md",
        f"{WEEKLY_CYCLES}/cycle 151 (oct. 28 - nov. 03, 2026).md",
    )
    mock_dbx = _mock_dbx(
        _listings(cycle_files=[existing], include_templates=True),
        template_content=REVIEW_RETRO_PLANNING_TEMPLATE,
    )
    stem = mod.ensure_weekly_cycle_file(mock_dbx, VAULT, datetime(2026, 10, 29))
    assert stem == "cycle 151 (oct. 28 - nov. 03, 2026)"
    mock_dbx.files_upload.assert_not_called()
    mock_dbx.files_download.assert_not_called()
