"""Redis-batched Todoist completed-task writes to Daily Action / Weekly Cycle."""

import os
import sys
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytz

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DROPBOX_OBSIDIAN_VAULT_PATH", "/test/vault")
os.environ.setdefault("DROPBOX_ACCESS_KEY", "test-key")
os.environ.setdefault("DROPBOX_ACCESS_SECRET", "test-secret")
os.environ.setdefault("DROPBOX_REFRESH_TOKEN", "test-refresh")
os.environ.setdefault("SYSTEM_TIMEZONE", "US/Eastern")
os.environ.setdefault("TG_WEBHOOK_SECRET", "test-secret")
os.environ.setdefault("LINK_SHARE_API_KEY", "test-link-api-key")
os.environ.setdefault("MANUS_API_KEY", "test-manus-key")

from fastapi.testclient import TestClient

from main import app
from services.obsidian.add_todoist_completed import (
    TODOIST_COMPLETED_HEADER,
    apply_todoist_entries,
    format_todoist_log_entry,
)
from services.obsidian.add_weekly_cycle_completed import (
    COMPLETED_TASKS_HEADER,
    apply_weekly_cycle_entries,
)
from services.obsidian.todoist_completed_batch import (
    QUEUE_KEY,
    decode_queue_item,
    drain_pending,
    enqueue_completed_task,
    flush_completed_tasks,
    schedule_flush,
)

client = TestClient(app)

TZ = pytz.timezone("US/Eastern")
LOGGED_AT = TZ.localize(datetime(2026, 11, 30, 14, 30))


class FakeRedis:
    """List + string Redis for the completed-task queue."""

    def __init__(self):
        self.kv: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}

    def rpush(self, key, *values):
        bucket = self.lists.setdefault(key, [])
        bucket.extend(values)
        return len(bucket)

    def lrange(self, key, start, end):
        items = list(self.lists.get(key, []))
        if end == -1:
            return items[start:]
        return items[start : end + 1]

    def llen(self, key):
        return len(self.lists.get(key, []))

    def delete(self, *keys):
        removed = 0
        for key in keys:
            if key in self.kv:
                del self.kv[key]
                removed += 1
            if key in self.lists:
                del self.lists[key]
                removed += 1
        return removed

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.kv:
            return None
        self.kv[key] = value
        return True

    def get(self, key):
        return self.kv.get(key)

    def pipeline(self):
        return FakePipeline(self)


class FakePipeline:
    def __init__(self, redis: FakeRedis):
        self.redis = redis
        self.ops = []

    def lrange(self, key, start, end):
        self.ops.append(("lrange", key, start, end))
        return self

    def delete(self, *keys):
        self.ops.append(("delete", keys))
        return self

    def execute(self):
        results = []
        for op in self.ops:
            if op[0] == "lrange":
                results.append(self.redis.lrange(op[1], op[2], op[3]))
            elif op[0] == "delete":
                results.append(self.redis.delete(*op[1]))
        self.ops = []
        return results


SAMPLE_DA = f"""---
date: 2026-11-30
---

Daily Review:
- ok
---

{TODOIST_COMPLETED_HEADER}
[01:00 PM] Already done
"""

SAMPLE_WEEKLY = """### Monday -
##### Completed Tasks:
[01:00 PM] Already done
---
"""


def _entries(*contents: str):
    return [
        (content, format_todoist_log_entry(content, LOGGED_AT))
        for content in contents
    ]


def test_apply_todoist_inserts_batch_after_existing_line():
    updated, action = apply_todoist_entries(
        SAMPLE_DA,
        _entries("index: one", "index: two"),
    )
    assert action == "inserted"
    assert updated is not None
    todoist = updated.split(TODOIST_COMPLETED_HEADER, 1)[1]
    assert "[01:00 PM] Already done" in todoist
    assert "[14:30 PM] index: one" in todoist
    assert "[14:30 PM] index: two" in todoist
    one_at = todoist.index("index: one")
    two_at = todoist.index("index: two")
    assert one_at < two_at


def test_apply_todoist_dedups_against_note_and_batch():
    updated, action = apply_todoist_entries(
        SAMPLE_DA,
        _entries("Already done", "new task", "new task"),
    )
    assert action == "inserted"
    assert updated is not None
    assert updated.count("new task") == 1
    assert updated.count("Already done") == 1


def test_apply_todoist_skips_when_all_duplicate():
    updated, action = apply_todoist_entries(SAMPLE_DA, _entries("Already done"))
    assert action == "skipped"
    assert updated is None


def test_apply_todoist_creates_section_with_same_placement():
    note = """---
date: 2026-11-30
---

Daily Review:
- ok
---
"""
    updated, action = apply_todoist_entries(note, _entries("first", "second"))
    assert action == "inserted"
    assert TODOIST_COMPLETED_HEADER in updated
    header_at = updated.index(TODOIST_COMPLETED_HEADER)
    first_at = updated.index("first")
    second_at = updated.index("second")
    assert header_at < first_at < second_at


def test_apply_weekly_batch_keeps_section_and_dedup():
    entries = _entries("Already done", "index: one", "index: one")
    updated, action = apply_weekly_cycle_entries(
        SAMPLE_WEEKLY,
        entries,
        "### Monday -",
    )
    assert action == "inserted"
    assert updated.count("index: one") == 1
    assert COMPLETED_TASKS_HEADER in updated
    assert updated.index("Already done") < updated.index("index: one")


def test_enqueue_then_flush_is_one_write_per_note():
    fake = FakeRedis()

    with (
        patch(
            "services.obsidian.todoist_completed_batch.append_todoist_completed_many"
        ) as mock_daily,
        patch(
            "services.obsidian.todoist_completed_batch.append_weekly_cycle_completed_many"
        ) as mock_weekly,
    ):
        assert (
            enqueue_completed_task("task-a", LOGGED_AT, client=fake, spawn=False)
            == "queued"
        )
        assert (
            enqueue_completed_task("task-b", LOGGED_AT, client=fake, spawn=False)
            == "queued"
        )
        assert fake.llen(QUEUE_KEY) == 2
        result = flush_completed_tasks(client=fake, spawn=False)

    assert result["count"] == 2
    assert result["daily_action"] == "ok"
    assert result["weekly_cycle"] == "ok"
    assert fake.llen(QUEUE_KEY) == 0
    mock_daily.assert_called_once()
    mock_weekly.assert_called_once()
    daily_tasks = mock_daily.call_args.args[0]
    weekly_tasks = mock_weekly.call_args.args[0]
    assert [row[0] for row in daily_tasks] == ["task-a", "task-b"]
    assert [row[0] for row in weekly_tasks] == ["task-a", "task-b"]


def test_schedule_flush_coalesces_a_burst():
    fake = FakeRedis()
    spawned: list = []

    def capture(fn):
        spawned.append(fn)

    first = schedule_flush(client=fake, spawn=True, delay_seconds=45, spawner=capture)
    second = schedule_flush(client=fake, spawn=True, delay_seconds=45, spawner=capture)
    assert first is True
    assert second is False
    assert len(spawned) == 1


def test_drain_pending_is_atomic():
    fake = FakeRedis()
    enqueue_completed_task("only", LOGGED_AT, client=fake, spawn=False)
    items = drain_pending(client=fake)
    assert [item["task_content"] for item in items] == ["only"]
    assert drain_pending(client=fake) == []
    decoded = decode_queue_item(None)
    assert decoded is None


def test_empty_flush_does_not_touch_dropbox():
    fake = FakeRedis()
    with (
        patch(
            "services.obsidian.todoist_completed_batch.append_todoist_completed_many"
        ) as mock_daily,
        patch(
            "services.obsidian.todoist_completed_batch.append_weekly_cycle_completed_many"
        ) as mock_weekly,
    ):
        result = flush_completed_tasks(client=fake, spawn=False)
    assert result["count"] == 0
    mock_daily.assert_not_called()
    mock_weekly.assert_not_called()


def test_flush_requeues_when_daily_action_write_fails():
    fake = FakeRedis()
    enqueue_completed_task("retry-me", LOGGED_AT, client=fake, spawn=False)
    with (
        patch(
            "services.obsidian.todoist_completed_batch.append_todoist_completed_many",
            side_effect=RuntimeError("dropbox down"),
        ),
        patch(
            "services.obsidian.todoist_completed_batch.append_weekly_cycle_completed_many"
        ),
    ):
        result = flush_completed_tasks(client=fake, spawn=False)
    assert result["daily_action"] == "dropbox down"
    assert fake.llen(QUEUE_KEY) == 1


@patch("main.enqueue_completed_task", return_value="queued")
def test_todoist_webhook_enqueues_instead_of_writing(mock_enqueue):
    with patch("main.TODOIST_CLIENT_SECRET", None):
        response = client.post(
            "/todoist/webhook",
            json={
                "event_name": "item:completed",
                "user_id": "1",
                "event_data": {"id": "42", "content": "Buy milk", "project_id": "p"},
            },
        )
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    mock_enqueue.assert_called_once()
    assert mock_enqueue.call_args.args[0] == "Buy milk"


def test_batch_daily_action_uses_update_with_retry():
    from services.obsidian.add_todoist_completed import append_todoist_completed_many

    mock_dbx = MagicMock()
    metadata = MagicMock()
    metadata.rev = "aaaaaaaaaaaaaaaa"
    metadata.path_display = "/test/vault/_Daily/_Daily-Action/DA 2026-11-30.md"
    response = MagicMock()
    response.content = SAMPLE_DA.encode("utf-8")
    mock_dbx.files_download.return_value = (metadata, response)

    with (
        patch("services.obsidian.add_todoist_completed._get_dropbox_client", return_value=mock_dbx),
        patch(
            "services.obsidian.add_todoist_completed._find_daily_folder",
            return_value="/test/vault/_Daily",
        ),
        patch(
            "services.obsidian.add_todoist_completed._find_daily_action_folder",
            return_value="/test/vault/_Daily/_Daily-Action",
        ),
        patch(
            "services.obsidian.add_todoist_completed._get_today_daily_action_path",
            return_value="/test/vault/_Daily/_Daily-Action/DA 2026-11-30.md",
        ),
    ):
        append_todoist_completed_many(
            [("index: one", LOGGED_AT), ("index: two", LOGGED_AT)],
            LOGGED_AT,
        )

    mock_dbx.files_upload.assert_called_once()
    kwargs = mock_dbx.files_upload.call_args.kwargs
    assert kwargs["mode"].is_update()
    assert not kwargs["mode"].is_overwrite()
    uploaded = mock_dbx.files_upload.call_args.args[0].decode("utf-8")
    assert "index: one" in uploaded
    assert "index: two" in uploaded
    assert uploaded.count("files_upload") == 0
