"""Debounced Redis queue for Todoist completed-task Obsidian writes.

``item:completed`` webhooks enqueue a line and return 200. A coalescing
flush (default 45s after the first item in a burst) writes every pending
line in one ``update_with_retry`` per note (Daily Action and Weekly Cycle).

Line format, dedup, and section placement stay in
``apply_todoist_entries`` / ``apply_weekly_cycle_entries``.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

from config import redis_client
from services.obsidian.add_todoist_completed import append_todoist_completed_many
from services.obsidian.add_weekly_cycle_completed import append_weekly_cycle_completed_many

logger = logging.getLogger(__name__)

QUEUE_KEY = "todoist:completed:pending"
FLUSH_SCHEDULED_KEY = "todoist:completed:flush_scheduled"
DEFAULT_FLUSH_SECONDS = 45


def flush_seconds() -> int:
    raw = (os.getenv("TODOIST_COMPLETED_FLUSH_SECONDS") or "").strip()
    if not raw:
        return DEFAULT_FLUSH_SECONDS
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "Invalid TODOIST_COMPLETED_FLUSH_SECONDS=%r; using %s",
            raw,
            DEFAULT_FLUSH_SECONDS,
        )
        return DEFAULT_FLUSH_SECONDS
    return max(1, min(value, 300))


def _parse_logged_at(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def encode_queue_item(
    task_content: str,
    logged_at: datetime | None = None,
) -> str:
    if logged_at is None:
        logged_at = datetime.now(timezone.utc)
    elif logged_at.tzinfo is None:
        logged_at = logged_at.replace(tzinfo=timezone.utc)
    else:
        logged_at = logged_at.astimezone(timezone.utc)
    return json.dumps({
        "task_content": task_content,
        "logged_at": logged_at.isoformat(),
    })


def decode_queue_item(raw: object) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        data = json.loads(raw) if not isinstance(raw, dict) else raw
    except (TypeError, ValueError, json.JSONDecodeError):
        logger.warning("Todoist completed queue item is not JSON: %r", raw)
        return None
    if not isinstance(data, dict):
        return None
    task_content = data.get("task_content")
    if not isinstance(task_content, str) or not task_content.strip():
        return None
    return {
        "task_content": task_content,
        "logged_at": _parse_logged_at(data.get("logged_at")),
    }


def drain_pending(*, client=None) -> list[dict[str, Any]]:
    """Atomically pop every pending completed-task line."""
    redis = client if client is not None else redis_client
    try:
        pipe = redis.pipeline()
        pipe.lrange(QUEUE_KEY, 0, -1)
        pipe.delete(QUEUE_KEY)
        raw_items, _deleted = pipe.execute()
    except Exception:
        logger.exception("Failed to drain Todoist completed queue")
        return []

    items: list[dict[str, Any]] = []
    for raw in raw_items or []:
        decoded = decode_queue_item(raw)
        if decoded is not None:
            items.append(decoded)
    return items


def schedule_flush(
    *,
    client=None,
    spawn: bool = True,
    delay_seconds: int | None = None,
    sleeper: Callable[[float], None] | None = None,
    spawner: Callable[[Callable[[], None]], None] | None = None,
) -> bool:
    """Coalesce a burst: first enqueue starts a flush; later ones join it.

    Uses Redis SET NX so only one flush is scheduled per window. After the
    flush, leftover items (arrived during the write) start a new window.
    """
    redis = client if client is not None else redis_client
    delay = flush_seconds() if delay_seconds is None else delay_seconds
    try:
        acquired = redis.set(FLUSH_SCHEDULED_KEY, "1", nx=True, ex=delay + 30)
    except Exception:
        logger.exception("Failed to schedule Todoist completed flush")
        return False
    if not acquired:
        return False
    if not spawn:
        return True

    wait = sleeper or time.sleep

    def _run() -> None:
        try:
            wait(delay)
            flush_completed_tasks(client=redis)
        except Exception:
            logger.exception("Todoist completed flush failed")
            try:
                redis.delete(FLUSH_SCHEDULED_KEY)
            except Exception:
                logger.exception("Failed to clear Todoist completed flush lock")

    if spawner is not None:
        spawner(_run)
        return True

    try:
        from scheduler import scheduler

        if getattr(scheduler, "running", False):
            from datetime import timedelta

            import pytz

            scheduler.add_job(
                flush_completed_tasks,
                trigger="date",
                run_date=datetime.now(pytz.utc) + timedelta(seconds=delay),
                id="todoist_completed_flush_once",
                replace_existing=False,
                misfire_grace_time=120,
                kwargs={"client": None},
            )
            return True
    except Exception:
        logger.exception("Could not schedule APScheduler Todoist flush; using thread")

    thread = threading.Thread(
        target=_run,
        daemon=True,
        name="todoist-completed-flush",
    )
    thread.start()
    return True


def enqueue_completed_task(
    task_content: str,
    logged_at: datetime | None = None,
    *,
    client=None,
    spawn: bool = True,
) -> str:
    """Queue a completed task for the next batched Obsidian write.

    Returns ``queued`` on Redis success, or ``direct`` if Redis failed and
    the live writers ran immediately so the line is not dropped.
    """
    redis = client if client is not None else redis_client
    encoded = encode_queue_item(task_content, logged_at)
    try:
        redis.rpush(QUEUE_KEY, encoded)
        schedule_flush(client=redis, spawn=spawn)
        return "queued"
    except Exception:
        logger.exception(
            "Redis enqueue failed for completed task; writing to Obsidian immediately"
        )
        from services.obsidian.append_completed_task import append_completed_task

        append_completed_task(task_content)
        return "direct"


def flush_completed_tasks(*, client=None, spawn: bool = True) -> dict[str, Any]:
    """Write every pending line in one rev-safe update per note."""
    redis = client if client is not None else redis_client
    result: dict[str, Any] = {
        "count": 0,
        "daily_action": "empty",
        "weekly_cycle": "empty",
    }
    try:
        items = drain_pending(client=redis)
        result["count"] = len(items)
        if not items:
            return result

        tasks = [(item["task_content"], item.get("logged_at")) for item in items]
        try:
            append_todoist_completed_many(tasks)
            result["daily_action"] = "ok"
        except Exception as exc:
            result["daily_action"] = str(exc)
            logger.exception("Failed to batch-write completed tasks to Daily Action")
            _requeue(items, client=redis)

        try:
            append_weekly_cycle_completed_many(tasks)
            result["weekly_cycle"] = "ok"
        except Exception as exc:
            result["weekly_cycle"] = str(exc)
            logger.exception("Failed to batch-write completed tasks to Weekly Cycle")
            if result["daily_action"] == "ok":
                _requeue(items, client=redis)

        return result
    finally:
        try:
            redis.delete(FLUSH_SCHEDULED_KEY)
        except Exception:
            logger.exception("Failed to clear Todoist completed flush lock")
        try:
            leftover = redis.llen(QUEUE_KEY)
        except Exception:
            leftover = 0
        if leftover:
            schedule_flush(client=redis, spawn=spawn)


def _requeue(items: list[dict[str, Any]], *, client) -> None:
    """Put failed items back so the next window retries. Dedup on write."""
    for item in items:
        try:
            client.rpush(
                QUEUE_KEY,
                encode_queue_item(item["task_content"], item.get("logged_at")),
            )
        except Exception:
            logger.exception("Failed to re-queue completed task %s", item.get("task_content"))
