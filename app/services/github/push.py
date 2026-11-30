"""Filter GitHub push webhook commits before creating Todoist tasks.

A single push can include hundreds of historical commits (force-push, repo
import, merge of old history). Creating one Todoist task per commit then
rewrites the Daily Action note once per ``item:completed`` webhook.

This module keeps only the owner's recent commits and caps bursts so a
large push becomes one summary task.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from services.todoist.client import create_completed_todoist_task

logger = logging.getLogger(__name__)

DEFAULT_OWNER_LOGIN = "genesisdayrit"
DEFAULT_MAX_AGE_HOURS = 24
DEFAULT_MAX_COMMITS = 10

_MERGE_PREFIXES = ("Merge pull request", "Merge branch", "Merge remote-tracking branch")
_BOT_USERNAMES = frozenset({
    "web-flow",
    "github-actions",
    "github-actions[bot]",
    "dependabot",
    "dependabot[bot]",
    "renovate",
    "renovate[bot]",
})
_NOREPLY_DOMAIN = "users.noreply.github.com"


def _csv_env(name: str, default: str = "") -> list[str]:
    raw = os.getenv(name)
    if raw is None:
        raw = default
    return [part.strip() for part in raw.split(",") if part.strip()]


def owner_logins() -> set[str]:
    """GitHub usernames treated as the vault owner.

    ``GITHUB_OWNER_LOGINS`` is a comma-separated list (default
    ``genesisdayrit``). ``GITHUB_USERNAME`` is always included when set so
    existing deploys keep working.
    """
    configured = _csv_env("GITHUB_OWNER_LOGINS")
    logins = {login.lower() for login in configured} if configured else {DEFAULT_OWNER_LOGIN}
    username = (os.getenv("GITHUB_USERNAME") or "").strip()
    if username:
        logins.add(username.lower())
    return logins


def owner_emails(logins: set[str] | None = None) -> set[str]:
    """Author emails treated as the vault owner.

    Includes ``GITHUB_OWNER_EMAILS`` plus the GitHub noreply form
    ``{login}@users.noreply.github.com`` for each owner login.
    """
    logins = owner_logins() if logins is None else logins
    emails = {email.lower() for email in _csv_env("GITHUB_OWNER_EMAILS")}
    for login in logins:
        emails.add(f"{login}@{_NOREPLY_DOMAIN}")
    return emails


def max_age_hours() -> float:
    raw = (os.getenv("GITHUB_PUSH_MAX_AGE_HOURS") or "").strip()
    if not raw:
        return float(DEFAULT_MAX_AGE_HOURS)
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Invalid GITHUB_PUSH_MAX_AGE_HOURS=%r; using %s", raw, DEFAULT_MAX_AGE_HOURS)
        return float(DEFAULT_MAX_AGE_HOURS)
    return value if value >= 0 else float(DEFAULT_MAX_AGE_HOURS)


def max_commits() -> int:
    raw = (os.getenv("GITHUB_PUSH_MAX_COMMITS") or "").strip()
    if not raw:
        return DEFAULT_MAX_COMMITS
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Invalid GITHUB_PUSH_MAX_COMMITS=%r; using %s", raw, DEFAULT_MAX_COMMITS)
        return DEFAULT_MAX_COMMITS
    return value if value >= 1 else DEFAULT_MAX_COMMITS


def parse_github_datetime(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def push_time(payload: dict[str, Any], *, now: datetime | None = None) -> datetime:
    """Instant the push is compared against for the freshness window."""
    repo = payload.get("repository") or {}
    for candidate in (
        repo.get("pushed_at"),
        (payload.get("head_commit") or {}).get("timestamp"),
    ):
        parsed = parse_github_datetime(candidate if isinstance(candidate, str) else None)
        if parsed is not None:
            return parsed
    current = now if now is not None else datetime.now(timezone.utc)
    if current.tzinfo is None:
        return current.replace(tzinfo=timezone.utc)
    return current


def _person(commit: dict[str, Any], key: str) -> dict[str, Any]:
    person = commit.get(key) or {}
    return person if isinstance(person, dict) else {}


def _username(person: dict[str, Any]) -> str:
    for key in ("username", "login"):
        value = person.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def _email(person: dict[str, Any]) -> str:
    value = person.get("email")
    return value.strip().lower() if isinstance(value, str) else ""


def _name(person: dict[str, Any]) -> str:
    value = person.get("name")
    return value.strip().lower() if isinstance(value, str) else ""


def is_bot_actor(person: dict[str, Any] | None) -> bool:
    """True for GitHub Apps, Dependabot, and the GitHub web-flow user."""
    if not person:
        return False
    username = _username(person)
    name = _name(person)
    email = _email(person)
    if username.endswith("[bot]") or "[bot]" in username:
        return True
    if name.endswith("[bot]") or "[bot]" in name:
        return True
    if username in _BOT_USERNAMES:
        return True
    if email.endswith(f"@{_NOREPLY_DOMAIN}") and "[bot]" in email:
        return True
    return False


def _noreply_login(email: str) -> str | None:
    if not email.endswith(f"@{_NOREPLY_DOMAIN}"):
        return None
    local = email.split("@", 1)[0]
    if "+" in local:
        _uid, login = local.split("+", 1)
        return login.lower() or None
    return local.lower() or None


def email_matches_owner(email: str, *, logins: set[str], emails: set[str]) -> bool:
    if not email:
        return False
    if email in emails:
        return True
    noreply_login = _noreply_login(email)
    return bool(noreply_login and noreply_login in logins)


def is_owner_commit(
    commit: dict[str, Any],
    *,
    logins: set[str] | None = None,
    emails: set[str] | None = None,
) -> bool:
    """Keep commits whose author or committer is the owner. Skip bot authors."""
    logins = owner_logins() if logins is None else logins
    emails = owner_emails(logins) if emails is None else emails
    author = _person(commit, "author")
    committer = _person(commit, "committer")
    if is_bot_actor(author):
        return False
    if _username(author) in logins or _username(committer) in logins:
        return True
    return email_matches_owner(_email(author), logins=logins, emails=emails)


def is_merge_commit(commit: dict[str, Any]) -> bool:
    message = commit.get("message") or ""
    first_line = message.split("\n", 1)[0]
    return first_line.startswith(_MERGE_PREFIXES)


def is_fresh_commit(
    commit: dict[str, Any],
    *,
    pushed_at: datetime,
    max_age: timedelta,
) -> bool:
    timestamp = parse_github_datetime(commit.get("timestamp") if isinstance(commit.get("timestamp"), str) else None)
    if timestamp is None:
        return True
    if timestamp.tzinfo is None and pushed_at.tzinfo is not None:
        timestamp = timestamp.replace(tzinfo=pushed_at.tzinfo)
    elif pushed_at.tzinfo is None and timestamp.tzinfo is not None:
        pushed_at = pushed_at.replace(tzinfo=timestamp.tzinfo)
    return (pushed_at - timestamp) <= max_age


def select_push_commits(
    commits: list[dict[str, Any]] | None,
    *,
    pushed_at: datetime,
    logins: set[str] | None = None,
    emails: set[str] | None = None,
    age_hours: float | None = None,
) -> list[dict[str, Any]]:
    """Filter webhook commits: skip merges, bots, non-owners, and stale SHAs."""
    logins = owner_logins() if logins is None else logins
    emails = owner_emails(logins) if emails is None else emails
    max_age = timedelta(hours=max_age_hours() if age_hours is None else age_hours)
    selected: list[dict[str, Any]] = []
    for commit in commits or []:
        if not isinstance(commit, dict):
            continue
        if commit.get("distinct") is False:
            continue
        if is_merge_commit(commit):
            continue
        if not is_owner_commit(commit, logins=logins, emails=emails):
            continue
        if not is_fresh_commit(commit, pushed_at=pushed_at, max_age=max_age):
            continue
        selected.append(commit)
    return selected


def _first_line(message: str | None) -> str:
    return (message or "(no message)").split("\n", 1)[0]


def format_commit_task(repo_name: str, commit: dict[str, Any]) -> str:
    first_line = _first_line(commit.get("message"))
    short = first_line[:50] + "..." if len(first_line) > 50 else first_line
    return f"{repo_name}: {short}"


def format_burst_task(repo_name: str, count: int, compare_url: str | None = None) -> tuple[str, str | None]:
    content = f"{repo_name}: {count} commits pushed"
    description = compare_url or None
    if compare_url:
        content = f"{content} ({compare_url})"
    return content, description


def tasks_for_selected_commits(
    repo_name: str,
    commits: list[dict[str, Any]],
    *,
    compare_url: str | None = None,
    cap: int | None = None,
) -> list[tuple[str, str | None]]:
    """Map filtered commits to Todoist (content, description) pairs.

    If more than ``cap`` commits remain, return one summary task instead.
    """
    limit = max_commits() if cap is None else cap
    if not commits:
        return []
    if len(commits) > limit:
        return [format_burst_task(repo_name, len(commits), compare_url)]
    return [(format_commit_task(repo_name, commit), None) for commit in commits]


def pusher_is_owner(payload: dict[str, Any], *, logins: set[str] | None = None) -> bool:
    logins = owner_logins() if logins is None else logins
    pusher = ((payload.get("pusher") or {}).get("name") or "").strip().lower()
    if not pusher:
        return False
    return pusher in logins


def process_github_push_event(payload: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """Create Todoist completed-tasks for an owner's fresh main-branch push.

    Intended to run in a FastAPI background task so the webhook can return
    200 before any Todoist HTTP calls.
    """
    result: dict[str, Any] = {"status": "ok", "selected": 0, "created": 0, "errors": []}
    logins = owner_logins()
    if not pusher_is_owner(payload, logins=logins):
        pusher = (payload.get("pusher") or {}).get("name")
        logger.info(
            "GitHub push by %s (not owner %s), ignoring",
            pusher,
            ",".join(sorted(logins)),
        )
        result["status"] = "ignored"
        return result

    repo = payload.get("repository") or {}
    repo_name = repo.get("name") or "unknown-repo"
    pushed_at = push_time(payload, now=now)
    selected = select_push_commits(
        payload.get("commits") or [],
        pushed_at=pushed_at,
        logins=logins,
    )
    result["selected"] = len(selected)
    compare_url = payload.get("compare") if isinstance(payload.get("compare"), str) else None
    tasks = tasks_for_selected_commits(repo_name, selected, compare_url=compare_url)
    if not tasks:
        logger.info(
            "GitHub push | %s | no owner commits in the last %sh",
            repo_name,
            max_age_hours(),
        )
        return result

    logger.info(
        "GitHub push | %s | creating %s Todoist task(s) from %s filtered commit(s)",
        repo_name,
        len(tasks),
        len(selected),
    )
    for content, description in tasks:
        created = create_completed_todoist_task(content, description)
        if created["success"]:
            result["created"] += 1
            logger.info("Created and completed Todoist task: id=%s", created["task_id"])
        else:
            error = created.get("error") or "unknown error"
            result["errors"].append(error)
            logger.error("Failed to create/complete Todoist task: %s", error)
    return result
