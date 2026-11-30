"""GitHub push → Todoist filters, freshness window, burst cap, and webhook."""

import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("TG_WEBHOOK_SECRET", "test-secret")
os.environ.setdefault("LINK_SHARE_API_KEY", "test-link-api-key")
os.environ.setdefault("MANUS_API_KEY", "test-manus-key")
os.environ.setdefault("SYSTEM_TIMEZONE", "US/Eastern")

from fastapi.testclient import TestClient

from main import app
from services.github.push import (
    DEFAULT_MAX_COMMITS,
    DEFAULT_OWNER_LOGIN,
    format_burst_task,
    format_commit_task,
    is_bot_actor,
    is_owner_commit,
    owner_emails,
    owner_logins,
    process_github_push_event,
    select_push_commits,
    tasks_for_selected_commits,
)

client = TestClient(app)

PUSHED_AT = datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc)
FRESH = "2026-11-30T18:30:00Z"
STALE = "2026-11-29T12:00:00Z"


def _person(username=None, email=None, name=None):
    person = {}
    if username is not None:
        person["username"] = username
    if email is not None:
        person["email"] = email
    if name is not None:
        person["name"] = name
    return person


def _commit(
    message="ship it",
    *,
    username="genesisdayrit",
    email="genesisdayrit@users.noreply.github.com",
    timestamp=FRESH,
    distinct=True,
    committer_username=None,
    sha="abc1234deadbeef",
):
    author = _person(username=username, email=email, name=username)
    committer_login = committer_username if committer_username is not None else username
    return {
        "id": sha,
        "message": message,
        "timestamp": timestamp,
        "distinct": distinct,
        "author": author,
        "committer": _person(username=committer_login, email=email),
        "url": f"https://github.com/genesisdayrit/index/commit/{sha}",
    }


def _payload(commits, *, pusher="genesisdayrit", ref="refs/heads/main", compare=None):
    return {
        "ref": ref,
        "pusher": {"name": pusher},
        "commits": commits,
        "compare": compare or "https://github.com/genesisdayrit/index/compare/aaa...bbb",
        "repository": {
            "name": "index",
            "pushed_at": "2026-11-30T19:00:00Z",
        },
        "head_commit": commits[-1] if commits else None,
    }


def test_owner_logins_default_to_genesisdayrit(monkeypatch):
    monkeypatch.delenv("GITHUB_OWNER_LOGINS", raising=False)
    monkeypatch.delenv("GITHUB_USERNAME", raising=False)
    assert owner_logins() == {DEFAULT_OWNER_LOGIN}


def test_owner_logins_include_github_username(monkeypatch):
    monkeypatch.delenv("GITHUB_OWNER_LOGINS", raising=False)
    monkeypatch.setenv("GITHUB_USERNAME", "GenesisDayrit")
    assert owner_logins() == {"genesisdayrit"}


def test_owner_emails_include_noreply_form(monkeypatch):
    monkeypatch.delenv("GITHUB_OWNER_LOGINS", raising=False)
    monkeypatch.delenv("GITHUB_USERNAME", raising=False)
    monkeypatch.setenv("GITHUB_OWNER_EMAILS", "me@example.com")
    emails = owner_emails({"genesisdayrit"})
    assert "me@example.com" in emails
    assert "genesisdayrit@users.noreply.github.com" in emails


def test_owner_commit_matches_author_username():
    assert is_owner_commit(
        _commit(username="genesisdayrit"),
        logins={"genesisdayrit"},
        emails={"genesisdayrit@users.noreply.github.com"},
    )


def test_owner_commit_matches_committer_username():
    commit = _commit(username="other-dev", committer_username="genesisdayrit")
    assert is_owner_commit(
        commit,
        logins={"genesisdayrit"},
        emails=set(),
    )


def test_owner_commit_matches_author_email():
    commit = _commit(username=None, email="me@example.com")
    assert is_owner_commit(
        commit,
        logins={"genesisdayrit"},
        emails={"me@example.com"},
    )


def test_owner_commit_matches_id_plus_noreply():
    commit = _commit(username=None, email="12345+genesisdayrit@users.noreply.github.com")
    assert is_owner_commit(
        commit,
        logins={"genesisdayrit"},
        emails={"genesisdayrit@users.noreply.github.com"},
    )


def test_foreign_author_is_rejected():
    commit = _commit(username="someone-else", email="other@example.com")
    assert not is_owner_commit(
        commit,
        logins={"genesisdayrit"},
        emails={"genesisdayrit@users.noreply.github.com"},
    )


def test_bot_author_is_skipped_even_if_committer_is_owner():
    commit = _commit(
        username="dependabot[bot]",
        email="49699333+dependabot[bot]@users.noreply.github.com",
        committer_username="genesisdayrit",
    )
    assert is_bot_actor(commit["author"])
    assert not is_owner_commit(
        commit,
        logins={"genesisdayrit"},
        emails=set(),
    )


def test_web_flow_committer_keeps_owner_authored_commit():
    commit = _commit(username="genesisdayrit", committer_username="web-flow")
    assert is_owner_commit(
        commit,
        logins={"genesisdayrit"},
        emails={"genesisdayrit@users.noreply.github.com"},
    )


def test_select_skips_merge_non_distinct_stale_and_foreign():
    commits = [
        _commit(message="Merge pull request #1 from x", sha="1" * 40),
        _commit(message="Merge branch 'main'", sha="2" * 40),
        _commit(message="rebase leftover", distinct=False, sha="3" * 40),
        _commit(message="old history", timestamp=STALE, sha="4" * 40),
        _commit(
            message="other people",
            username="alice",
            email="alice@example.com",
            sha="5" * 40,
        ),
        _commit(message="fresh owner work", sha="6" * 40),
        _commit(
            message="bot bump",
            username="dependabot[bot]",
            email="49699333+dependabot[bot]@users.noreply.github.com",
            sha="7" * 40,
        ),
    ]
    selected = select_push_commits(
        commits,
        pushed_at=PUSHED_AT,
        logins={"genesisdayrit"},
        emails={"genesisdayrit@users.noreply.github.com"},
        age_hours=24,
    )
    assert [c["message"] for c in selected] == ["fresh owner work"]


def test_freshness_window_is_relative_to_push_time():
    almost_stale = (PUSHED_AT - timedelta(hours=24, seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    just_fresh = (PUSHED_AT - timedelta(hours=23, minutes=59)).strftime("%Y-%m-%dT%H:%M:%SZ")
    selected = select_push_commits(
        [
            _commit(message="too old", timestamp=almost_stale, sha="a" * 40),
            _commit(message="still fresh", timestamp=just_fresh, sha="b" * 40),
        ],
        pushed_at=PUSHED_AT,
        logins={"genesisdayrit"},
        emails=set(),
        age_hours=24,
    )
    assert [c["message"] for c in selected] == ["still fresh"]


def test_burst_cap_collapses_to_one_summary_task():
    commits = [_commit(message=f"c{i}", sha=f"{i:040d}") for i in range(DEFAULT_MAX_COMMITS + 1)]
    compare = "https://github.com/genesisdayrit/index/compare/aaa...bbb"
    tasks = tasks_for_selected_commits("index", commits, compare_url=compare, cap=10)
    assert len(tasks) == 1
    content, description = tasks[0]
    assert content == format_burst_task("index", 11, compare)[0]
    assert "index: 11 commits pushed" in content
    assert compare in content
    assert description == compare


def test_at_cap_still_creates_one_task_per_commit():
    commits = [_commit(message=f"c{i}", sha=f"{i:040d}") for i in range(DEFAULT_MAX_COMMITS)]
    tasks = tasks_for_selected_commits("index", commits, cap=10)
    assert len(tasks) == 10
    assert tasks[0][0] == format_commit_task("index", commits[0])
    assert tasks[0][1] is None


def test_long_commit_message_truncated_like_today():
    message = "x" * 80
    content = format_commit_task("index", _commit(message=message))
    assert content == f"index: {'x' * 50}..."


@patch("services.github.push.create_completed_todoist_task")
def test_process_creates_one_task_for_owner_commit(mock_create):
    mock_create.return_value = {"success": True, "task_id": "t1", "error": None}
    payload = _payload([_commit(message="fix webhook fan-out")])
    result = process_github_push_event(payload, now=PUSHED_AT)
    assert result["selected"] == 1
    assert result["created"] == 1
    mock_create.assert_called_once()
    assert mock_create.call_args.args[0] == "index: fix webhook fan-out"


@patch("services.github.push.create_completed_todoist_task")
def test_process_ignores_non_owner_pusher(mock_create):
    payload = _payload([_commit()], pusher="stranger")
    result = process_github_push_event(payload, now=PUSHED_AT)
    assert result["status"] == "ignored"
    mock_create.assert_not_called()


@patch("services.github.push.create_completed_todoist_task")
def test_process_caps_a_large_history_push(mock_create):
    mock_create.return_value = {"success": True, "task_id": "t1", "error": None}
    commits = [_commit(message=f"c{i}", sha=f"{i:040d}") for i in range(42)]
    payload = _payload(commits)
    result = process_github_push_event(payload, now=PUSHED_AT)
    assert result["selected"] == 42
    assert result["created"] == 1
    mock_create.assert_called_once()
    content = mock_create.call_args.args[0]
    assert content.startswith("index: 42 commits pushed")


@patch("main.process_github_push_event")
def test_webhook_returns_200_and_processes_in_background(mock_process):
    mock_process.return_value = {"status": "ok", "selected": 1, "created": 1, "errors": []}
    payload = _payload([_commit(message="background me")])
    with patch("main.GITHUB_WEBHOOK_SECRET", None):
        response = client.post(
            "/github/webhook",
            json=payload,
            headers={"X-GitHub-Event": "push"},
        )
    assert response.status_code == 200
    assert response.json() == {"status": "accepted"}
    mock_process.assert_called_once()


@patch("services.github.push.create_completed_todoist_task")
def test_webhook_ignores_non_main_without_todoist_calls(mock_create):
    payload = _payload([_commit()], ref="refs/heads/feature")
    with patch("main.GITHUB_WEBHOOK_SECRET", None):
        response = client.post(
            "/github/webhook",
            json=payload,
            headers={"X-GitHub-Event": "push"},
        )
    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}
    mock_create.assert_not_called()
