"""Rev-safe updater for period-note YAML frontmatter."""

import os
import sys
from datetime import date
from unittest.mock import MagicMock, patch

import dropbox
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SYSTEM_TIMEZONE", "America/Los_Angeles")
os.environ.setdefault("DROPBOX_OBSIDIAN_VAULT_PATH", "/obsidian/personal")
os.environ.setdefault("DROPBOX_ACCESS_KEY", "test-key")
os.environ.setdefault("DROPBOX_ACCESS_SECRET", "test-secret")
os.environ.setdefault("DROPBOX_REFRESH_TOKEN", "test-refresh")

from scripts.obsidian.workflows.file_updates import update_period_note_properties as upd
from services.obsidian.utils.period_frontmatter import notes_from_filenames

MODULE = "scripts.obsidian.workflows.file_updates.update_period_note_properties"
HEALTH_PATH = (
    "/obsidian/personal/02_Weekly/_Weekly-Health-Review/"
    "Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027).md"
)
REV = "aaaaaaaaaaaaaaaa"


def _rev_conflict() -> dropbox.exceptions.ApiError:
    reason = dropbox.files.WriteError.conflict(dropbox.files.WriteConflictError.file)
    path_err = dropbox.files.UploadError.path(
        dropbox.files.UploadWriteFailed(reason=reason, upload_session_id="")
    )
    return dropbox.exceptions.ApiError("req", path_err, "", "")


def _health_note():
    parsed = notes_from_filenames(
        ["Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027).md"]
    )[0]
    return parsed.__class__(
        **{
            **parsed.__dict__,
            "path_display": HEALTH_PATH,
            "filename": "Weekly Health Review 160 (Dec. 30 - Jan. 05, 2027).md",
        }
    )


def _index_with_health():
    from services.obsidian.utils.period_frontmatter import VaultPeriodIndex

    note = _health_note()
    return VaultPeriodIndex(
        health_reviews=[note],
        weekly_cycles=notes_from_filenames(
            ["Cycle 160 (Dec. 30 - Jan. 05, 2027).md"]
        ),
        weekly_maps=notes_from_filenames(["Weekly Map 2027-01-03.md"]),
        long_cycles=notes_from_filenames(
            ["6-Week Cycle 18 (2026.12.26 - 2027.02.05).md"]
        ),
    )


def test_resolve_target_note_by_contained_date():
    index = _index_with_health()
    found = upd.resolve_target_note("health-review", date(2026, 12, 31), index)
    assert found is not None
    assert found.number == 160
    assert upd.resolve_target_note("health-review", date(2026, 1, 1), index) is None


def test_update_health_review_uses_update_mode_and_strips_legacy_dates():
    index = _index_with_health()
    metadata = MagicMock()
    metadata.rev = REV
    metadata.path_display = HEALTH_PATH
    response = MagicMock()
    response.content = (
        "Start Date: 2026-12-30\nEnd Date: 2027-01-05\n\n# Old body\n"
    ).encode("utf-8")
    mock_dbx = MagicMock()
    mock_dbx.files_download.return_value = (metadata, response)

    with (
        patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{MODULE}.load_vault_period_index", return_value=index),
    ):
        assert upd.update_period_note_properties(
            "health-review", date(2026, 12, 30)
        ) is True

    mock_dbx.files_upload.assert_called_once()
    args, kwargs = mock_dbx.files_upload.call_args
    assert kwargs["mode"].is_update()
    assert kwargs["mode"].get_update() == REV
    assert not kwargs["mode"].is_overwrite()
    assert kwargs["autorename"] is False
    uploaded = args[0].decode("utf-8")
    assert uploaded.startswith("---\n")
    body = uploaded.split("---\n", 2)[2]
    assert "Start Date: 2026-12-30" not in body
    assert "# Old body" in body
    loaded = yaml.safe_load(uploaded.split("---\n", 2)[1])
    assert loaded["Start Date"] == date(2026, 12, 30)
    assert loaded["_Cycles"] == ["[[Cycle 160 (Dec. 30 - Jan. 05, 2027)]]"]


def test_update_rev_conflict_enqueues_and_does_not_overwrite():
    index = _index_with_health()
    metadata = MagicMock()
    metadata.rev = REV
    metadata.path_display = HEALTH_PATH
    response = MagicMock()
    response.content = b"---\nStatus: draft\n---\n\nbody\n"
    mock_dbx = MagicMock()
    mock_dbx.files_download.return_value = (metadata, response)
    mock_dbx.files_upload.side_effect = _rev_conflict()

    with (
        patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{MODULE}.load_vault_period_index", return_value=index),
        patch(
            "services.obsidian.utils.dropbox_rev_safe.record_deferred_write"
        ) as enqueue,
    ):
        assert upd.update_period_note_properties(
            "health-review", date(2026, 12, 30)
        ) is True

    assert mock_dbx.files_upload.call_count == 2
    for call in mock_dbx.files_upload.call_args_list:
        assert call.kwargs["mode"].is_update()
        assert not call.kwargs["mode"].is_overwrite()
    enqueue.assert_called()


def test_update_missing_note_returns_false():
    from services.obsidian.utils.period_frontmatter import VaultPeriodIndex

    mock_dbx = MagicMock()
    with (
        patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{MODULE}.load_vault_period_index", return_value=VaultPeriodIndex()),
    ):
        assert upd.update_period_note_properties(
            "weekly-map", date(2027, 1, 3)
        ) is False
    mock_dbx.files_upload.assert_not_called()


def test_dry_run_prints_without_upload(capsys):
    index = _index_with_health()
    metadata = MagicMock()
    metadata.rev = REV
    metadata.path_display = HEALTH_PATH
    response = MagicMock()
    response.content = b"# body\n"
    mock_dbx = MagicMock()
    mock_dbx.files_download.return_value = (metadata, response)

    with (
        patch(f"{MODULE}._get_dropbox_client", return_value=mock_dbx),
        patch(f"{MODULE}.load_vault_period_index", return_value=index),
    ):
        assert upd.update_period_note_properties(
            "health-review", date(2026, 12, 30), dry_run=True
        ) is True

    mock_dbx.files_upload.assert_not_called()
    printed = capsys.readouterr().out
    assert printed.startswith("---\n")
    assert "Start Date: 2026-12-30" in printed
