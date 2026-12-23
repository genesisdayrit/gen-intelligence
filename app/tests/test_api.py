"""API endpoint tests."""

import base64
import hashlib
import os
import sys
import time
from unittest.mock import patch

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Set required env vars before importing app
os.environ.setdefault("TG_WEBHOOK_SECRET", "test-secret")
os.environ.setdefault("LINK_SHARE_API_KEY", "test-link-api-key")
os.environ.setdefault("MANUS_API_KEY", "test-manus-key")
os.environ.setdefault("READWISE_WEBHOOK_SECRET", "test-readwise-secret")
os.environ.setdefault("WEBHOOK_BASE_URL", "")

from cryptography.hazmat.primitives import hashes as crypto_hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding as crypto_padding
from cryptography.hazmat.primitives.asymmetric import rsa as rsa_gen
from fastapi.testclient import TestClient

from main import WRITE_LINEAR_UPDATES_TO_OBSIDIAN, WRITE_MANUS_TO_OBSIDIAN, app

client = TestClient(app)

# Generate a test RSA key pair for Manus webhook tests
_test_private_key = rsa_gen.generate_private_key(public_exponent=65537, key_size=2048)
_test_public_key_pem = _test_private_key.public_key().public_bytes(
    serialization.Encoding.PEM,
    serialization.PublicFormat.SubjectPublicKeyInfo,
).decode()


def _sign_manus_payload(payload: bytes, url: str, timestamp: str) -> str:
    """Create a valid Manus RSA-SHA256 signature for testing."""
    body_sha256 = hashlib.sha256(payload).hexdigest()
    signed_content = f"{timestamp}.{url}.{body_sha256}"
    signature = _test_private_key.sign(
        signed_content.encode(),
        crypto_padding.PKCS1v15(),
        crypto_hashes.SHA256(),
    )
    return base64.b64encode(signature).decode()


# Mock responses for share services to prevent creating actual files
def mock_add_shared_link(url, title=None):
    """Mock that returns success without creating files."""
    return {"success": True, "action": "created", "error": None, "file_path": "test.md", "vault_name": "test"}


def mock_add_youtube_link(url, **_kwargs):
    """Mock that returns success without creating files."""
    return {"success": True, "action": "created", "error": None}


def test_health_endpoint():
    """Health check returns healthy status."""
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "healthy"}


def test_webhook_requires_auth():
    """Webhook endpoint rejects requests without valid secret."""
    response = client.post("/telegram/webhook", json={"update_id": 123})
    assert response.status_code == 401


def test_webhook_with_valid_secret():
    """Webhook accepts requests with valid secret and ignores non-channel posts."""
    response = client.post(
        "/telegram/webhook",
        json={"update_id": 123},
        headers={"X-Telegram-Bot-API-Secret-Token": "test-secret"},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}


# Link sharing endpoint tests
def test_share_link_requires_api_key():
    """Share link endpoint rejects requests without API key."""
    response = client.post(
        "/share/link",
        json={"url": "https://example.com"},
    )
    assert response.status_code == 401


def test_share_link_rejects_invalid_key():
    """Share link endpoint rejects requests with invalid API key."""
    response = client.post(
        "/share/link",
        json={"url": "https://example.com"},
        headers={"X-API-Key": "wrong-key"},
    )
    assert response.status_code == 401


@patch("main.add_shared_link", mock_add_shared_link)
def test_share_link_accepts_valid_request():
    """Share link endpoint accepts request with valid API key and returns 202."""
    response = client.post(
        "/share/link",
        json={"url": "https://example.com", "title": "Example"},
        headers={"X-API-Key": "test-link-api-key"},
    )
    assert response.status_code == 202
    assert response.json()["status"] == "accepted"


@patch("main.add_shared_link", mock_add_shared_link)
def test_share_link_accepts_without_title():
    """Share link endpoint accepts request without title."""
    response = client.post(
        "/share/link",
        json={"url": "https://example.com/page"},
        headers={"X-API-Key": "test-link-api-key"},
    )
    assert response.status_code == 202
    assert response.json()["status"] == "accepted"


def test_share_link_requires_url():
    """Share link endpoint requires url field."""
    response = client.post(
        "/share/link",
        json={"title": "Missing URL"},
        headers={"X-API-Key": "test-link-api-key"},
    )
    assert response.status_code == 422


@patch("main._process_youtube_link")
@patch("main._process_shared_link")
@patch("main._process_spotify_episode_link")
def test_share_link_routes_spotify_episode_when_title_is_url(
    mock_spotify, mock_shared, mock_youtube
):
    """iOS share sheet sends the Spotify URL as both url and title."""
    url = (
        "https://open.spotify.com/episode/597oFlEyEjlnvdBjG6Ced8"
        "?si=1X_XZdToQEigot0W__fGZg&utm_source=copy-link"
    )
    response = client.post(
        "/share/link",
        json={"url": url, "title": url},
        headers={"X-API-Key": "test-link-api-key"},
    )
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "accepted"
    assert "Spotify episode" in body["message"]
    assert "vault_name" in body
    assert "file_path" in body
    mock_spotify.assert_called_once_with(url, url)
    mock_shared.assert_not_called()
    mock_youtube.assert_not_called()


@patch("main._process_youtube_link")
@patch("main._process_shared_link")
@patch("main._process_spotify_episode_link")
def test_share_link_still_routes_generic_and_youtube(
    mock_spotify, mock_shared, mock_youtube
):
    """Spotify routing must not steal YouTube or generic web links."""
    generic = client.post(
        "/share/link",
        json={"url": "https://example.com/article", "title": "Example"},
        headers={"X-API-Key": "test-link-api-key"},
    )
    assert generic.status_code == 202
    mock_shared.assert_called_once()
    mock_spotify.assert_not_called()

    youtube = client.post(
        "/share/link",
        json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "title": "Rick"},
        headers={"X-API-Key": "test-link-api-key"},
    )
    assert youtube.status_code == 202
    mock_youtube.assert_called_once()
    mock_spotify.assert_not_called()


# Share readiness (health) endpoint tests
def test_share_health_requires_api_key():
    """Share health endpoint rejects requests without API key."""
    response = client.get("/share/health")
    assert response.status_code == 401


def test_share_health_rejects_invalid_key():
    """Share health endpoint rejects requests with invalid API key."""
    response = client.get("/share/health", headers={"X-API-Key": "wrong-key"})
    assert response.status_code == 401


@patch(
    "main.check_save_readiness",
    lambda: {
        "ready": True,
        "checks": [{"name": "Vault path configured", "ok": True, "detail": "/vault"}],
    },
)
def test_share_health_ready_returns_200():
    """Share health endpoint returns 200 with ready=True when all checks pass."""
    response = client.get("/share/health", headers={"X-API-Key": "test-link-api-key"})
    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is True
    assert body["checks"][0]["ok"] is True


@patch(
    "main.check_save_readiness",
    lambda: {
        "ready": False,
        "checks": [
            {"name": "Dropbox connection", "ok": False, "detail": "token expired"}
        ],
    },
)
def test_share_health_not_ready_returns_503():
    """Share health endpoint returns 503 with failing check details when not ready."""
    response = client.get("/share/health", headers={"X-API-Key": "test-link-api-key"})
    assert response.status_code == 503
    body = response.json()
    assert body["ready"] is False
    assert body["checks"][0]["ok"] is False
    assert body["checks"][0]["detail"] == "token expired"


# YouTube sharing endpoint tests
def test_share_youtube_requires_api_key():
    """Share YouTube endpoint rejects requests without API key."""
    response = client.post(
        "/share/youtube",
        json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
    )
    assert response.status_code == 401


def test_share_youtube_rejects_invalid_key():
    """Share YouTube endpoint rejects requests with invalid API key."""
    response = client.post(
        "/share/youtube",
        json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
        headers={"X-API-Key": "wrong-key"},
    )
    assert response.status_code == 401


@patch("main.add_youtube_link", mock_add_youtube_link)
def test_share_youtube_accepts_valid_request():
    """Share YouTube endpoint accepts request with valid API key and returns 202."""
    response = client.post(
        "/share/youtube",
        json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
        headers={"X-API-Key": "test-link-api-key"},
    )
    assert response.status_code == 202
    assert response.json()["status"] == "accepted"


def test_share_youtube_rejects_non_youtube_url():
    """Share YouTube endpoint rejects non-YouTube URLs with 422."""
    response = client.post(
        "/share/youtube",
        json={"url": "https://example.com/video"},
        headers={"X-API-Key": "test-link-api-key"},
    )
    assert response.status_code == 422


@patch("main.add_youtube_link", mock_add_youtube_link)
def test_share_youtube_accepts_short_url():
    """Share YouTube endpoint accepts youtu.be short URLs."""
    response = client.post(
        "/share/youtube",
        json={"url": "https://youtu.be/dQw4w9WgXcQ"},
        headers={"X-API-Key": "test-link-api-key"},
    )
    assert response.status_code == 202


@patch("main.add_youtube_link", mock_add_youtube_link)
def test_share_youtube_accepts_shorts_url():
    """Share YouTube endpoint accepts YouTube Shorts URLs."""
    response = client.post(
        "/share/youtube",
        json={"url": "https://www.youtube.com/shorts/dQw4w9WgXcQ"},
        headers={"X-API-Key": "test-link-api-key"},
    )
    assert response.status_code == 202


@patch("main.add_youtube_link", mock_add_youtube_link)
def test_share_youtube_accepts_mobile_url():
    """Share YouTube endpoint accepts mobile YouTube URLs."""
    response = client.post(
        "/share/youtube",
        json={"url": "https://m.youtube.com/watch?v=dQw4w9WgXcQ"},
        headers={"X-API-Key": "test-link-api-key"},
    )
    assert response.status_code == 202


@patch("main.add_youtube_link", mock_add_youtube_link)
def test_share_youtube_accepts_embed_url():
    """Share YouTube endpoint accepts embed URLs."""
    response = client.post(
        "/share/youtube",
        json={"url": "https://www.youtube.com/embed/dQw4w9WgXcQ"},
        headers={"X-API-Key": "test-link-api-key"},
    )
    assert response.status_code == 202


def test_share_youtube_requires_url():
    """Share YouTube endpoint requires url field."""
    response = client.post(
        "/share/youtube",
        json={},
        headers={"X-API-Key": "test-link-api-key"},
    )
    assert response.status_code == 422


# Linear webhook tests
@patch(
    "main.upsert_issue_touched",
    return_value={
        "daily_action_success": True,
        "daily_action_action": "created",
        "weekly_cycle_success": True,
        "weekly_cycle_action": "created",
    },
)
def test_linear_webhook_filters_non_user_actor(mock_upsert_issue_touched):
    """Linear webhook should ignore non-user actor events while returning 200."""
    response = client.post(
        "/linear/webhook",
        json={
            "action": "update",
            "type": "Issue",
            "actor": {"type": "integration", "name": "GitHub"},
            "updatedFrom": {"stateId": "old-state"},
            "data": {
                "title": "Auto-close task",
                "number": 333,
                "team": {"key": "GD"},
                "project": {"name": "Gen Intelligence"},
                "state": {"name": "Done"},
                "url": "https://linear.app/chapters/issue/gd-333/auto-close-task",
            },
        },
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    mock_upsert_issue_touched.assert_not_called()


@patch(
    "main.upsert_issue_touched",
    return_value={
        "daily_action_success": True,
        "daily_action_action": "created",
        "weekly_cycle_success": True,
        "weekly_cycle_action": "created",
    },
)
def test_linear_webhook_filters_missing_actor_type(mock_upsert_issue_touched):
    """Linear webhook should ignore events when actor type is missing."""
    response = client.post(
        "/linear/webhook",
        json={
            "action": "update",
            "type": "Issue",
            "updatedFrom": {"stateId": "old-state"},
            "data": {
                "title": "System generated update",
                "number": 334,
                "team": {"key": "GD"},
                "project": {"name": "Gen Intelligence"},
                "state": {"name": "Done"},
                "url": "https://linear.app/chapters/issue/gd-334/system-generated-update",
            },
        },
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    mock_upsert_issue_touched.assert_not_called()


@patch(
    "main.upsert_issue_touched",
    return_value={
        "daily_action_success": True,
        "daily_action_action": "created",
        "weekly_cycle_success": True,
        "weekly_cycle_action": "created",
    },
)
def test_linear_webhook_processes_user_actor(mock_upsert_issue_touched):
    """Linear webhook should continue processing user-triggered updates."""
    response = client.post(
        "/linear/webhook",
        json={
            "action": "update",
            "type": "Issue",
            "actor": {"type": "user", "name": "Alice"},
            "updatedFrom": {"stateId": "old-state"},
            "data": {
                "title": "Filter webhook actor types",
                "number": 333,
                "team": {"key": "GD"},
                "project": {"name": "Gen Intelligence"},
                "state": {"name": "In Progress"},
                "url": "https://linear.app/chapters/issue/gd-333/filter-webhook-actor-types",
            },
        },
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    mock_upsert_issue_touched.assert_called_once()
    call_kwargs = mock_upsert_issue_touched.call_args.kwargs
    assert call_kwargs["issue_identifier"] == "GD-333"
    assert call_kwargs["project_name"] == "Gen Intelligence"
    assert call_kwargs["issue_title"] == "Filter webhook actor types"
    assert call_kwargs["status_name"] == "In Progress"
    assert call_kwargs["status_changed"] is True


# Manus webhook tests
def test_manus_webhook_verification_ping():
    """Manus webhook accepts verification pings (no signature headers)."""
    response = client.post("/manus/webhook", json={"event_type": "task_created"})
    assert response.status_code == 200
    assert response.json() == {"status": "received"}


def test_manus_webhook_partial_headers():
    """Manus webhook rejects requests with only one signature header."""
    response = client.post(
        "/manus/webhook",
        json={"event_type": "task_created"},
        headers={"X-Webhook-Signature": "some-sig"},
    )
    assert response.status_code == 401


@patch("main.fetch_manus_public_key", return_value=_test_public_key_pem)
def test_manus_webhook_expired_timestamp(mock_fetch):
    """Manus webhook rejects requests with expired timestamp."""
    payload = b'{"event_type": "task_created", "task_id": "123"}'
    old_timestamp = str(int(time.time()) - 600)  # 10 minutes ago
    url = "http://testserver/manus/webhook"
    sig = _sign_manus_payload(payload, url, old_timestamp)

    response = client.post(
        "/manus/webhook",
        content=payload,
        headers={
            "Content-Type": "application/json",
            "X-Webhook-Signature": sig,
            "X-Webhook-Timestamp": old_timestamp,
        },
    )
    assert response.status_code == 401
    assert "Timestamp expired" in response.json()["detail"]


@patch("main.fetch_manus_public_key", return_value=_test_public_key_pem)
def test_manus_webhook_invalid_signature(mock_fetch):
    """Manus webhook rejects requests with invalid signature."""
    payload = b'{"event_type": "task_created", "task_id": "123"}'
    timestamp = str(int(time.time()))

    response = client.post(
        "/manus/webhook",
        content=payload,
        headers={
            "Content-Type": "application/json",
            "X-Webhook-Signature": "aW52YWxpZHNpZ25hdHVyZQ==",
            "X-Webhook-Timestamp": timestamp,
        },
    )
    assert response.status_code == 401
    assert "Invalid signature" in response.json()["detail"]


@patch("main.fetch_manus_public_key", return_value=_test_public_key_pem)
def test_manus_webhook_valid_task_created(mock_fetch):
    """Manus webhook accepts valid task_created event."""
    payload = b'{"event_type": "task_created", "task_id": "abc-123"}'
    timestamp = str(int(time.time()))
    url = "http://testserver/manus/webhook"
    sig = _sign_manus_payload(payload, url, timestamp)

    response = client.post(
        "/manus/webhook",
        content=payload,
        headers={
            "Content-Type": "application/json",
            "X-Webhook-Signature": sig,
            "X-Webhook-Timestamp": timestamp,
        },
    )
    assert response.status_code == 200
    assert response.json() == {"status": "received"}


@patch("main.fetch_manus_public_key", return_value=_test_public_key_pem)
def test_manus_webhook_valid_task_progress(mock_fetch):
    """Manus webhook accepts valid task_progress event."""
    payload = b'{"event_type": "task_progress", "task_id": "abc-123", "progress": {"step": 3, "total": 10}}'
    timestamp = str(int(time.time()))
    url = "http://testserver/manus/webhook"
    sig = _sign_manus_payload(payload, url, timestamp)

    response = client.post(
        "/manus/webhook",
        content=payload,
        headers={
            "Content-Type": "application/json",
            "X-Webhook-Signature": sig,
            "X-Webhook-Timestamp": timestamp,
        },
    )
    assert response.status_code == 200
    assert response.json() == {"status": "received"}


@patch("main.fetch_manus_public_key", return_value=_test_public_key_pem)
def test_manus_webhook_valid_task_stopped(mock_fetch):
    """Manus webhook accepts valid task_stopped event."""
    payload = b'{"event_type": "task_stopped", "task_id": "abc-123", "status": "completed"}'
    timestamp = str(int(time.time()))
    url = "http://testserver/manus/webhook"
    sig = _sign_manus_payload(payload, url, timestamp)

    response = client.post(
        "/manus/webhook",
        content=payload,
        headers={
            "Content-Type": "application/json",
            "X-Webhook-Signature": sig,
            "X-Webhook-Timestamp": timestamp,
        },
    )
    assert response.status_code == 200
    assert response.json() == {"status": "received"}


@patch("main.fetch_manus_public_key", side_effect=Exception("Network error"))
def test_manus_webhook_key_fetch_failure(mock_fetch):
    """Manus webhook returns 500 when public key fetch fails."""
    payload = b'{"event_type": "task_created", "task_id": "123"}'
    timestamp = str(int(time.time()))

    response = client.post(
        "/manus/webhook",
        content=payload,
        headers={
            "Content-Type": "application/json",
            "X-Webhook-Signature": "dW51c2Vk",
            "X-Webhook-Timestamp": timestamp,
        },
    )
    assert response.status_code == 500


def test_linear_updates_write_flag_is_enabled():
    assert WRITE_LINEAR_UPDATES_TO_OBSIDIAN is True


def test_manus_write_flag_is_disabled():
    assert WRITE_MANUS_TO_OBSIDIAN is False


@patch("main.upsert_manus_task")
@patch("main.verify_manus_signature", return_value=True)
@patch("main.fetch_manus_public_key", return_value="unused")
@patch("main._is_manus_timestamp_valid", return_value=True)
def test_manus_webhook_acknowledges_without_writing(mock_ts, mock_fetch, mock_verify, mock_upsert):
    """/manus/webhook returns 200 but does not write while the flag is off."""
    payload = (
        b'{"event_type":"task_created","task_detail":'
        b'{"task_id":"abc-123","task_title":"Do a thing","task_url":"https://manus.im/app/abc-123"}}'
    )
    response = client.post(
        "/manus/webhook",
        content=payload,
        headers={
            "Content-Type": "application/json",
            "X-Webhook-Signature": "dW51c2Vk",
            "X-Webhook-Timestamp": str(int(time.time())),
        },
    )
    assert response.status_code == 200
    assert response.json() == {"status": "received"}
    mock_upsert.assert_not_called()


@patch("main.verify_manus_signature", return_value=True)
@patch("main.fetch_manus_public_key", return_value="unused")
@patch("main._is_manus_timestamp_valid", return_value=True)
def test_manus_webhook_invalid_json(mock_ts, mock_fetch, mock_verify):
    """Manus webhook returns 400 for invalid JSON body."""
    response = client.post(
        "/manus/webhook",
        content=b"not json",
        headers={
            "Content-Type": "application/json",
            "X-Webhook-Signature": "dW51c2Vk",
            "X-Webhook-Timestamp": str(int(time.time())),
        },
    )
    assert response.status_code == 400
