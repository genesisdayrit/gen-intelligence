"""Tests for cycle summary email / Obsidian orchestration."""

import os
import sys
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytz

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SYSTEM_TIMEZONE", "America/Chicago")

from scripts.send_cycle_summary_email import (
    collect_last_cycle_headlines,
    run_cycle_summary_email,
)

CST = pytz.timezone("America/Chicago")
CYCLE_START = CST.localize(datetime(2026, 10, 28, 3, 30))
CYCLE_END = CST.localize(datetime(2026, 11, 3, 3, 30))

LAST_CYCLE = {
    "initiative_headlines": [
        {"initiative_name": "Hub OS", "parsed_headlines": ["Shipped headlines"]}
    ],
    "other_headlines": [],
    "todoist_tasks": [],
}
PROJECTED = [
    {"initiative_name": "Hub OS", "projected_headline": "Write the note"},
]


def _run_patches(**overrides):
    """Common patches for run_cycle_summary_email. Extra keys override defaults."""
    defaults = {
        "scripts.send_cycle_summary_email.get_cycle_bounds": (CYCLE_START, CYCLE_END),
        "scripts.send_cycle_summary_email.get_openai_client": MagicMock(),
        "scripts.send_cycle_summary_email.collect_last_cycle_headlines": LAST_CYCLE,
        "scripts.send_cycle_summary_email.collect_projected_headlines": PROJECTED,
        "scripts.send_cycle_summary_email.collect_initiative_completions": [],
        "scripts.send_cycle_summary_email.build_html_email": "<html>summary</html>",
        "scripts.send_cycle_summary_email.send_html_email": True,
        "scripts.send_cycle_summary_email.write_cycle_summary_headlines": {
            "status": "updated"
        },
    }
    defaults.update(overrides)
    return defaults


def _patch_run(overrides=None):
    specs = _run_patches(**(overrides or {}))
    return [
        patch(target, return_value=value) for target, value in specs.items()
    ]


def test_obsidian_only_skips_email_todoist_and_html_fetches():
    """Wednesday path: no Gmail, no Todoist, no initiative-completion HTML."""
    patches = _patch_run()
    with patches[0], patches[1], patches[2] as mock_last, patches[3], patches[
        4
    ] as mock_completions, patches[5] as mock_html, patches[6] as mock_send, patches[
        7
    ] as mock_write:
        success = run_cycle_summary_email(
            current=False,
            send_email=False,
            write_obsidian=True,
        )

    assert success is True
    mock_last.assert_called_once()
    assert mock_last.call_args.kwargs["include_todoist"] is False
    mock_completions.assert_not_called()
    mock_html.assert_not_called()
    mock_send.assert_not_called()
    mock_write.assert_called_once()
    assert mock_write.call_args.args[0] == CYCLE_END
    assert mock_write.call_args.kwargs["dry_run"] is False


def test_email_only_does_not_write_obsidian():
    """Tuesday path: send email, skip Obsidian."""
    patches = _patch_run()
    with patches[0], patches[1], patches[2] as mock_last, patches[3], patches[
        4
    ] as mock_completions, patches[5] as mock_html, patches[6] as mock_send, patches[
        7
    ] as mock_write:
        success = run_cycle_summary_email(
            current=True,
            send_email=True,
            write_obsidian=False,
        )

    assert success is True
    assert mock_last.call_args.kwargs["include_todoist"] is True
    mock_completions.assert_called_once()
    mock_html.assert_called_once()
    mock_send.assert_called_once()
    mock_write.assert_not_called()


def test_email_dry_run_does_not_send_or_write():
    patches = _patch_run()
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[
        6
    ] as mock_send, patches[7] as mock_write:
        success = run_cycle_summary_email(
            current=True,
            dry_run=True,
            send_email=True,
            write_obsidian=False,
        )

    assert success is True
    mock_send.assert_not_called()
    mock_write.assert_not_called()


def test_dry_run_skips_email_and_dropbox_write():
    patches = _patch_run()
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[
        6
    ] as mock_send, patches[7] as mock_write:
        success = run_cycle_summary_email(
            current=False,
            dry_run=True,
            send_email=False,
            write_obsidian=True,
        )

    assert success is True
    mock_send.assert_not_called()
    mock_write.assert_called_once()
    assert mock_write.call_args.kwargs["dry_run"] is True


def test_email_still_sends_when_obsidian_write_raises():
    patches = _patch_run()
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[
        6
    ] as mock_send, patch(
        "scripts.send_cycle_summary_email.write_cycle_summary_headlines",
        side_effect=RuntimeError("dropbox down"),
    ):
        success = run_cycle_summary_email(
            current=False,
            send_email=True,
            write_obsidian=True,
        )

    assert success is True
    mock_send.assert_called_once()


def test_obsidian_write_still_runs_when_email_raises():
    patches = _patch_run()
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patch(
        "scripts.send_cycle_summary_email.send_html_email",
        side_effect=RuntimeError("gmail down"),
    ) as mock_send, patches[7] as mock_write:
        success = run_cycle_summary_email(
            current=True,
            send_email=True,
            write_obsidian=True,
        )

    assert success is False
    mock_write.assert_called_once()
    mock_send.assert_called_once()


def test_obsidian_only_does_not_require_gmail_credentials(monkeypatch):
    monkeypatch.delenv("GMAIL_ACCOUNT", raising=False)
    monkeypatch.delenv("GMAIL_PASSWORD", raising=False)
    patches = _patch_run()
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[
        6
    ] as mock_send, patches[7]:
        success = run_cycle_summary_email(
            current=False,
            send_email=False,
            write_obsidian=True,
        )
    assert success is True
    mock_send.assert_not_called()


def test_collect_last_cycle_headlines_skips_todoist_when_disabled():
    client = MagicMock()
    with (
        patch(
            "scripts.send_cycle_summary_email.fetch_initiatives",
            return_value=[],
        ),
        patch(
            "scripts.send_cycle_summary_email.fetch_all_completed_issues_in_range",
            return_value=[],
        ),
        patch(
            "scripts.send_cycle_summary_email.fetch_todoist_completions"
        ) as mock_todoist,
        patch(
            "scripts.send_cycle_summary_email.generate_other_headlines",
            return_value={"parsed_headlines": []},
        ),
    ):
        result = collect_last_cycle_headlines(
            client,
            CYCLE_START,
            CYCLE_END,
            include_todoist=False,
        )

    mock_todoist.assert_not_called()
    assert result["todoist_tasks"] == []
