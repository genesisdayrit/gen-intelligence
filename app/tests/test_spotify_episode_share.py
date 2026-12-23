"""Spotify episode share: URL parsing, metadata, KH notes, /share/link routing."""

from __future__ import annotations

import os
import sys
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import dropbox
import pytest
import pytz

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("TG_WEBHOOK_SECRET", "test-secret")
os.environ.setdefault("LINK_SHARE_API_KEY", "test-link-api-key")
os.environ.setdefault("MANUS_API_KEY", "test-manus-key")
os.environ.setdefault("READWISE_WEBHOOK_SECRET", "test-readwise-secret")
os.environ["SYSTEM_TIMEZONE"] = "America/Los_Angeles"
os.environ.setdefault("DROPBOX_OBSIDIAN_VAULT_PATH", "/obsidian/personal")
os.environ.setdefault("DROPBOX_ACCESS_KEY", "test-key")
os.environ.setdefault("DROPBOX_ACCESS_SECRET", "test-secret")
os.environ.setdefault("DROPBOX_REFRESH_TOKEN", "test-refresh")


@pytest.fixture(autouse=True)
def _force_la_timezone(monkeypatch):
    monkeypatch.setenv("SYSTEM_TIMEZONE", "America/Los_Angeles")
    monkeypatch.setenv("DROPBOX_OBSIDIAN_VAULT_PATH", "/obsidian/personal")


from services.obsidian.add_readwise_buffet import journal_filename  # noqa: E402
from services.obsidian.add_shared_link import (  # noqa: E402
    _sanitize_filename,
    get_predicted_link_path,
)
from services.obsidian.add_spotify_episode import (  # noqa: E402
    add_spotify_episode_link,
    canonical_spotify_episode_url,
    episode_author_value,
    episode_creator_names,
    extract_spotify_episode_id,
    fetch_spotify_episode_metadata,
    format_duration_ms,
    html_description_to_paragraphs,
    is_unusable_share_title,
    is_valid_spotify_episode_url,
    parse_episode_description,
    render_episode_body,
    resolve_episode_title,
)
from services.obsidian.utils.date_helpers import get_effective_date  # noqa: E402

LA = pytz.timezone("America/Los_Angeles")
FIXED_LOCAL = LA.localize(datetime(2026, 8, 22, 15, 0))
FIXED_UTC = FIXED_LOCAL.astimezone(timezone.utc)
JOURNAL_DATE = journal_filename(get_effective_date(FIXED_LOCAL)).removesuffix(".md")
assert JOURNAL_DATE == "Aug 22, 2026"

KH_PATH = "/obsidian/personal/_knowledge-hub"
JOURNAL_FOLDER = "/obsidian/personal/01_daily/_journal"
JOURNAL_PATH = f"{JOURNAL_FOLDER}/{JOURNAL_DATE}.md"

EPISODE_ID = "597oFlEyEjlnvdBjG6Ced8"
CANONICAL_URL = f"https://open.spotify.com/episode/{EPISODE_ID}"
IOS_SHARE_URL = (
    f"https://open.spotify.com/episode/{EPISODE_ID}"
    "?si=1X_XZdToQEigot0W__fGZg&utm_source=copy-link"
)
EPISODE_TITLE = (
    'Christine - On Coordinating "The Network", Flourishing, and Finding Work'
)
# Live html_description shape: <p> paragraphs, <p><br /></p> spacers,
# HTML entities, and timestamped chapter lines at the end.
CHRISTINE_HTML = (
    "<p>Christine joins Andrew to talk about coordinating &#34;The Network&#34;, "
    "flourishing, and finding work. Recorded December 23, 2026.</p>"
    "<p><br /></p>"
    "<p>Find Christine at &#64;christine and don&#39;t miss Fractal Fest.</p>"
    "<p><br /></p>"
    "<p>00:00 Hanging out and scheming</p>"
    "<p>00:35 Coordination problems in the network</p>"
    "<p>12:04 Flourishing vs optimizing</p>"
    "<p>01:05:04 Come to Fractal Fest</p>"
)

SAMPLE_JOURNAL = """---
date: 2026-08-22
---

### Content Buffet:
- 

### Content Planning
- plan something
"""


def _web_api_payload(**overrides):
    payload = {
        "id": EPISODE_ID,
        "name": EPISODE_TITLE,
        "description": (
            "Christine joins Andrew to talk about coordinating \"The Network\", "
            "flourishing, and finding work. Recorded December 23, 2026."
            "00:00 Hanging out and scheming00:35 Coordination problems in the network"
        ),
        "html_description": CHRISTINE_HTML,
        "release_date": "2026-12-23",
        "duration_ms": 4035041,
        "external_urls": {"spotify": CANONICAL_URL},
        "show": {
            "name": "The Fractal Podcast",
            "publisher": "Andrew Rose",
        },
    }
    payload.update(overrides)
    return payload


def _metadata(**overrides):
    data = {
        "name": EPISODE_TITLE,
        "show_name": "The Fractal Podcast",
        "publisher": "Andrew Rose",
        "canonical_url": CANONICAL_URL,
        "release_date": "2026-12-23",
        "duration_ms": 4035041,
        "html_description": CHRISTINE_HTML,
        "description": "plain concatenated description",
        "source": "web_api",
    }
    data.update(overrides)
    return data


def _http_response(status=200, payload=None):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = payload if payload is not None else {}
    return response


def _not_found_api_error() -> dropbox.exceptions.ApiError:
    error = MagicMock()
    error.is_path.return_value = True
    error.get_path.return_value.is_not_found.return_value = True
    return dropbox.exceptions.ApiError("req", error, "", "")


def _rev_conflict_api_error():
    reason = dropbox.files.WriteError.conflict(dropbox.files.WriteConflictError.file)
    failed = dropbox.files.UploadWriteFailed(reason=reason, upload_session_id="sess")
    return dropbox.exceptions.ApiError(
        "req", dropbox.files.UploadError.path(failed), "", ""
    )


def _mock_dbx(*, kh_exists=False, kh_content=None, journal_content=SAMPLE_JOURNAL, journal_missing=False):
    uploads: list[dict] = []
    mock_dbx = MagicMock()

    def get_metadata(path):
        if KH_PATH in path:
            if kh_exists or any(u["path"] == path for u in uploads):
                return MagicMock()
            raise _not_found_api_error()
        raise _not_found_api_error()

    def download(path):
        response = MagicMock()
        metadata = MagicMock()
        metadata.rev = "aaaaaaaaaaaaaaaa"
        metadata.path_display = path
        if JOURNAL_FOLDER in path:
            if journal_missing:
                raise FileNotFoundError(f"Journal not found: {path}")
            response.content = journal_content.encode("utf-8")
            return metadata, response
        for upload in reversed(uploads):
            if upload["path"] == path:
                response.content = upload["content"].encode("utf-8")
                return metadata, response
        if KH_PATH in path and not kh_exists:
            raise FileNotFoundError(f"not found: {path}")
        response.content = (kh_content or "").encode("utf-8")
        return metadata, response

    def capture_upload(data, path, mode=None, autorename=None):
        uploads.append(
            {
                "content": data.decode("utf-8"),
                "path": path,
                "mode": mode,
                "autorename": autorename,
            }
        )

    def list_folder(path, **_kwargs):
        result = MagicMock()
        result.has_more = False
        result.entries = []
        return result

    def search_v2(query, options=None, **_kwargs):
        result = MagicMock()
        result.has_more = False
        result.matches = []
        return result

    mock_dbx.files_get_metadata.side_effect = get_metadata
    mock_dbx.files_download.side_effect = download
    mock_dbx.files_upload.side_effect = capture_upload
    mock_dbx.files_list_folder.side_effect = list_folder
    mock_dbx.files_search_v2.side_effect = search_v2
    return mock_dbx, uploads


def _configure_frozen_datetime(mock_dt):
    mock_dt.now.return_value = FIXED_UTC


@contextmanager
def _patched(patches, datetime_target=None):
    with ExitStack() as stack:
        if datetime_target:
            mock_dt = stack.enter_context(patch(datetime_target))
            _configure_frozen_datetime(mock_dt)
        for p in patches:
            stack.enter_context(p)
        yield


def _spotify_patches(mock_dbx, metadata=None):
    return [
        patch(
            "services.obsidian.add_spotify_episode._get_dropbox_client",
            return_value=mock_dbx,
        ),
        patch(
            "services.obsidian.add_spotify_episode._find_knowledge_hub_path",
            return_value=KH_PATH,
        ),
        patch(
            "services.obsidian.add_spotify_episode.fetch_spotify_episode_metadata",
            return_value=metadata or _metadata(),
        ),
        patch(
            "services.obsidian.add_readwise_buffet._resolve_journal_folder",
            return_value=JOURNAL_FOLDER,
        ),
    ]


def _kh_upload(uploads: list[dict]) -> dict:
    matches = [u for u in uploads if KH_PATH in u["path"]]
    assert matches, f"expected Knowledge Hub upload, got {uploads}"
    return matches[-1]


def _journal_upload(uploads: list[dict]) -> dict | None:
    matches = [u for u in uploads if JOURNAL_FOLDER in u["path"]]
    return matches[-1] if matches else None


# ---------------------------------------------------------------------------
# URL parsing / canonicalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        CANONICAL_URL,
        IOS_SHARE_URL,
        f"{CANONICAL_URL}/",
        f"https://open.spotify.com/intl-en/episode/{EPISODE_ID}",
        f"https://open.spotify.com/intl-pt-br/episode/{EPISODE_ID}?si=abc",
        f"spotify:episode:{EPISODE_ID}",
        f"http://open.spotify.com/episode/{EPISODE_ID}",
    ],
)
def test_extracts_episode_id_from_common_url_shapes(url):
    assert extract_spotify_episode_id(url) == EPISODE_ID
    assert is_valid_spotify_episode_url(url)
    assert canonical_spotify_episode_url(url) == CANONICAL_URL


@pytest.mark.parametrize(
    "url",
    [
        "https://open.spotify.com/track/597oFlEyEjlnvdBjG6Ced8",
        "https://open.spotify.com/show/597oFlEyEjlnvdBjG6Ced8",
        "https://example.com/episode/597oFlEyEjlnvdBjG6Ced8",
        "https://www.youtube.com/watch?v=abcdefghijk",
        "",
        None,
    ],
)
def test_rejects_non_episode_urls(url):
    assert extract_spotify_episode_id(url) is None
    assert not is_valid_spotify_episode_url(url)
    assert canonical_spotify_episode_url(url) is None


def test_unusable_share_title_covers_ios_share_sheet():
    assert is_unusable_share_title(None)
    assert is_unusable_share_title("")
    assert is_unusable_share_title("Spotify")
    assert is_unusable_share_title(IOS_SHARE_URL)
    assert is_unusable_share_title(CANONICAL_URL)
    assert is_unusable_share_title(f"spotify:episode:{EPISODE_ID}")
    assert is_unusable_share_title("https://open.spotify.com/episode/other")
    assert not is_unusable_share_title(EPISODE_TITLE)


# ---------------------------------------------------------------------------
# html_description → paragraphs + chapters
# ---------------------------------------------------------------------------


def test_html_description_unescapes_entities_and_splits_paragraphs():
    paragraphs = html_description_to_paragraphs(CHRISTINE_HTML)
    assert paragraphs[0] == (
        'Christine joins Andrew to talk about coordinating "The Network", '
        "flourishing, and finding work. Recorded December 23, 2026."
    )
    assert paragraphs[1] == "Find Christine at @christine and don't miss Fractal Fest."
    assert '"' in paragraphs[0]
    assert "@christine" in paragraphs[1]
    assert "don't" in paragraphs[1]
    assert "<p>" not in "".join(paragraphs)


def test_html_description_entity_unescape_numeric_and_named():
    paragraphs = html_description_to_paragraphs(
        "<p>She said &#34;hello&#34; &amp; he said &#39;hi&#39; to &#64;you</p>"
    )
    assert paragraphs == ['She said "hello" & he said \'hi\' to @you']


def test_parse_episode_description_extracts_real_chapter_format():
    description, chapters = parse_episode_description(CHRISTINE_HTML)
    assert description == [
        (
            'Christine joins Andrew to talk about coordinating "The Network", '
            "flourishing, and finding work. Recorded December 23, 2026."
        ),
        "Find Christine at @christine and don't miss Fractal Fest.",
    ]
    assert chapters[0] == ("00:00", "Hanging out and scheming")
    assert chapters[1] == ("00:35", "Coordination problems in the network")
    assert chapters[-1] == ("01:05:04", "Come to Fractal Fest")
    assert all(not line.startswith("00:") for line in description)
    body = render_episode_body(EPISODE_TITLE, description, chapters)
    assert "## Chapters" in body
    assert "- 00:00 Hanging out and scheming" in body
    assert "- 01:05:04 Come to Fractal Fest" in body
    assert "00:00 Hanging out and scheming" not in body.split("## Chapters")[0]


def test_parse_episode_description_omits_chapters_when_fewer_than_two():
    html_one = (
        "<p>A thoughtful conversation about work.</p>"
        "<p>00:00 Only one marker</p>"
    )
    description, chapters = parse_episode_description(html_one)
    assert chapters == []
    assert description == [
        "A thoughtful conversation about work.",
        "00:00 Only one marker",
    ]
    body = render_episode_body("Solo", description, chapters)
    assert "## Chapters" not in body


def test_parse_episode_description_no_chapters_keeps_paragraphs():
    html_none = "<p>Just a show notes blurb.</p><p><br /></p><p>No timestamps here.</p>"
    description, chapters = parse_episode_description(html_none)
    assert chapters == []
    assert description == ["Just a show notes blurb.", "No timestamps here."]
    body = render_episode_body("Blurb", description, chapters)
    assert "## Chapters" not in body
    assert "Just a show notes blurb." in body


@pytest.mark.parametrize(
    "line, expected",
    [
        ("00:00 Hanging out", ("00:00", "Hanging out")),
        ("1:05:04 Come to Fractal Fest", ("1:05:04", "Come to Fractal Fest")),
        ("01:05:04 Come to Fractal Fest", ("01:05:04", "Come to Fractal Fest")),
        ("12:04 - Flourishing", ("12:04", "Flourishing")),
        ("12:04 — Flourishing", ("12:04", "Flourishing")),
        ("12:04 – Flourishing", ("12:04", "Flourishing")),
        ("12:04: Flourishing", ("12:04", "Flourishing")),
    ],
)
def test_chapter_line_separators(line, expected):
    description, chapters = parse_episode_description(
        f"<p>Intro</p><p>{line}</p><p>00:00 Second chapter</p>"
    )
    assert expected in chapters
    assert line not in description
    assert "Intro" in description


def test_prefers_html_description_over_plain():
    description, chapters = parse_episode_description(
        CHRISTINE_HTML,
        "plain concatenated 00:00 Hanging out and scheming00:35 Coordination",
    )
    assert "plain concatenated" not in " ".join(description)
    assert chapters[0][1] == "Hanging out and scheming"


# ---------------------------------------------------------------------------
# Metadata extraction
# ---------------------------------------------------------------------------


def test_fetch_metadata_from_web_api():
    response = _http_response(200, _web_api_payload())
    with patch(
        "services.obsidian.add_spotify_episode.spotify_request", return_value=response
    ) as mock_request:
        metadata = fetch_spotify_episode_metadata(EPISODE_ID)

    mock_request.assert_called_once()
    assert mock_request.call_args.args[0] == "GET"
    assert EPISODE_ID in mock_request.call_args.args[1]
    assert mock_request.call_args.kwargs["params"] == {"market": "US"}
    assert metadata["name"] == EPISODE_TITLE
    assert metadata["show_name"] == "The Fractal Podcast"
    assert metadata["publisher"] == "Andrew Rose"
    assert metadata["canonical_url"] == CANONICAL_URL
    assert metadata["release_date"] == "2026-12-23"
    assert metadata["duration_ms"] == 4035041
    assert metadata["source"] == "web_api"


def test_fetch_metadata_identical_show_and_publisher():
    payload = _web_api_payload(show={"name": "Solo Show", "publisher": "Solo Show"})
    with patch(
        "services.obsidian.add_spotify_episode.spotify_request",
        return_value=_http_response(200, payload),
    ):
        metadata = fetch_spotify_episode_metadata(EPISODE_ID)
    assert episode_creator_names(metadata["show_name"], metadata["publisher"]) == [
        "Solo Show"
    ]
    assert episode_author_value(metadata["show_name"], metadata["publisher"]) == (
        "[[Solo Show]]"
    )


def test_fetch_metadata_missing_publisher():
    payload = _web_api_payload(show={"name": "The Fractal Podcast", "publisher": ""})
    with patch(
        "services.obsidian.add_spotify_episode.spotify_request",
        return_value=_http_response(200, payload),
    ):
        metadata = fetch_spotify_episode_metadata(EPISODE_ID)
    assert episode_creator_names(metadata["show_name"], metadata["publisher"]) == [
        "The Fractal Podcast"
    ]


def test_fetch_metadata_api_failure_falls_back_to_oembed():
    oembed = MagicMock()
    oembed.status_code = 200
    oembed.json.return_value = {"title": EPISODE_TITLE}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, url, params=None):
            return oembed

    with (
        patch(
            "services.obsidian.add_spotify_episode.spotify_request",
            side_effect=EnvironmentError("SPOTIFY_CLIENT_ID not set"),
        ),
        patch("services.obsidian.add_spotify_episode.httpx.Client", _Client),
    ):
        metadata = fetch_spotify_episode_metadata(EPISODE_ID)

    assert metadata["name"] == EPISODE_TITLE
    assert metadata["show_name"] is None
    assert metadata["publisher"] is None
    assert metadata["source"] == "oembed"


def test_fetch_metadata_non_200_and_oembed_failure_returns_empty_name():
    oembed = MagicMock()
    oembed.status_code = 404

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, url, params=None):
            return oembed

    with (
        patch(
            "services.obsidian.add_spotify_episode.spotify_request",
            return_value=_http_response(500, {}),
        ),
        patch("services.obsidian.add_spotify_episode.httpx.Client", _Client),
    ):
        metadata = fetch_spotify_episode_metadata(EPISODE_ID)

    assert metadata["name"] is None
    assert metadata["source"] is None


def test_resolve_episode_title_prefers_api_name_over_ios_url():
    assert resolve_episode_title(_metadata(), IOS_SHARE_URL) == EPISODE_TITLE
    assert resolve_episode_title(_metadata(name=None), IOS_SHARE_URL) is None
    assert resolve_episode_title(_metadata(name=None), "A real title") == "A real title"


def test_format_duration_ms_christine_episode():
    assert format_duration_ms(4035041) == "1:07:15"
    assert format_duration_ms(65000) == "1:05"
    assert format_duration_ms(None) is None


def test_episode_author_value_both_fields():
    value = episode_author_value("The Fractal Podcast", "Andrew Rose")
    assert value == ["[[The Fractal Podcast]]", "[[Andrew Rose]]"]


# ---------------------------------------------------------------------------
# Note rendering / Dropbox writes
# ---------------------------------------------------------------------------


def test_create_note_uses_episode_title_not_ios_url():
    mock_dbx, uploads = _mock_dbx(kh_exists=False)
    with _patched(
        _spotify_patches(mock_dbx),
        "services.obsidian.add_spotify_episode.datetime",
    ):
        result = add_spotify_episode_link(IOS_SHARE_URL, title=IOS_SHARE_URL)

    assert result["success"] is True
    assert result["action"] == "created"
    assert result["title"] == EPISODE_TITLE
    expected_stem = _sanitize_filename(EPISODE_TITLE)
    assert expected_stem == (
        "Christine - On Coordinating _The Network_, Flourishing, and Finding Work"
    )
    assert result["stem"] == expected_stem
    kh = _kh_upload(uploads)
    assert kh["path"].endswith(f"{expected_stem}.md")
    assert '"' not in kh["path"]
    content = kh["content"]
    assert f'## {EPISODE_TITLE}' in content
    assert '"The Network"' in content
    assert f"URL: {CANONICAL_URL}" in content
    assert "si=" not in content
    assert "utm_source" not in content
    assert 'author:\n  - "[[The Fractal Podcast]]"\n  - "[[Andrew Rose]]"' in content
    assert "release_date: 2026-12-23" in content
    assert 'duration: "1:07:15"' in content
    assert "duration_ms: 4035041" in content
    assert "Tags:\n  - spotify" in content
    assert "## Chapters" in content
    assert "- 00:00 Hanging out and scheming" in content
    assert "- 00:35 Coordination problems in the network" in content
    assert "- 01:05:04 Come to Fractal Fest" in content
    assert "Find Christine at @christine" in content
    assert kh["mode"].is_add()
    assert kh["autorename"] is False
    journal = _journal_upload(uploads)
    assert journal is not None
    assert f"- [[{expected_stem}]]" in journal["content"]


def test_create_note_identical_show_publisher_does_not_duplicate():
    mock_dbx, uploads = _mock_dbx(kh_exists=False)
    metadata = _metadata(show_name="Solo Show", publisher="Solo Show")
    with _patched(
        _spotify_patches(mock_dbx, metadata=metadata),
        "services.obsidian.add_spotify_episode.datetime",
    ):
        result = add_spotify_episode_link(CANONICAL_URL)

    assert result["success"] is True
    content = _kh_upload(uploads)["content"]
    assert 'author: "[[Solo Show]]"' in content
    assert content.count("[[Solo Show]]") == 1


def test_existing_note_does_not_clobber_body():
    existing_stem = _sanitize_filename(EPISODE_TITLE)
    existing = f"""---
Journal:
  - "[[Jan 1, 2026]]"
created time: 2026-01-01T00:00:00+00:00
modified time: 2026-01-01T00:00:00+00:00
URL: {CANONICAL_URL}
author:
Notes+Ideas:
---

## User edited heading

Keep this body.
"""
    mock_dbx, uploads = _mock_dbx(kh_exists=True, kh_content=existing)
    with _patched(
        _spotify_patches(mock_dbx),
        "services.obsidian.add_spotify_episode.datetime",
    ):
        result = add_spotify_episode_link(IOS_SHARE_URL, title=IOS_SHARE_URL)

    assert result["success"] is True
    assert result["action"] == "updated"
    kh = _kh_upload(uploads)
    assert kh["path"].endswith(f"{existing_stem}.md")
    assert "Keep this body." in kh["content"]
    assert "## User edited heading" in kh["content"]
    assert f"[[{JOURNAL_DATE}]]" in kh["content"]
    assert 'author:' in kh["content"]
    assert "[[The Fractal Podcast]]" in kh["content"]
    assert kh["mode"].is_update()
    assert kh["mode"].get_update() == "aaaaaaaaaaaaaaaa"
    assert kh["autorename"] is False
    journal = _journal_upload(uploads)
    assert journal is not None
    assert f"- [[{existing_stem}]]" in journal["content"]


def test_existing_note_already_linked_today_skips_without_clobber():
    existing = f"""---
Journal:
  - "[[{JOURNAL_DATE}]]"
created time: 2026-01-01T00:00:00+00:00
modified time: 2026-01-01T00:00:00+00:00
URL: {CANONICAL_URL}
author:
  - "[[The Fractal Podcast]]"
  - "[[Andrew Rose]]"
release_date: 2026-12-23
duration: 1:07:15
duration_ms: 4035041
---

## Already here
"""
    mock_dbx, uploads = _mock_dbx(kh_exists=True, kh_content=existing)
    with _patched(
        _spotify_patches(mock_dbx),
        "services.obsidian.add_spotify_episode.datetime",
    ):
        result = add_spotify_episode_link(CANONICAL_URL)

    assert result["success"] is True
    assert result["action"] == "skipped"
    assert uploads == []


def test_create_rev_conflict_uses_add_and_enqueues():
    mock_dbx, _uploads = _mock_dbx(kh_exists=False)
    mock_dbx.files_upload.side_effect = _rev_conflict_api_error()
    with (
        _patched(
            _spotify_patches(mock_dbx),
            "services.obsidian.add_spotify_episode.datetime",
        ),
        patch("services.obsidian.utils.dropbox_rev_safe.record_deferred_write") as mock_enqueue,
    ):
        result = add_spotify_episode_link(CANONICAL_URL)

    assert result["success"] is True
    assert result["action"] == "deferred"
    mode = mock_dbx.files_upload.call_args.kwargs["mode"]
    assert mode.is_add()
    assert not mode.is_overwrite()
    mock_enqueue.assert_called()
    assert mock_enqueue.call_args.kwargs["source"] == "spotify"
    assert mock_enqueue.call_args.kwargs["kind"] == "kh_create"


def test_update_rev_conflict_retries_then_enqueues():
    existing = f"""---
Journal:
  - "[[Jan 1, 2026]]"
URL: {CANONICAL_URL}
---

## Old
"""
    mock_dbx, _uploads = _mock_dbx(kh_exists=True, kh_content=existing)
    mock_dbx.files_upload.side_effect = _rev_conflict_api_error()
    with (
        _patched(
            _spotify_patches(mock_dbx),
            "services.obsidian.add_spotify_episode.datetime",
        ),
        patch("services.obsidian.utils.dropbox_rev_safe.record_deferred_write") as mock_enqueue,
    ):
        result = add_spotify_episode_link(CANONICAL_URL)

    assert result["success"] is True
    assert result["action"] == "deferred"
    assert mock_dbx.files_upload.call_count == 2
    mock_enqueue.assert_called()
    assert mock_enqueue.call_args.kwargs["source"] == "spotify"


def test_missing_metadata_sets_fallback():
    mock_dbx, uploads = _mock_dbx(kh_exists=False)
    empty = _metadata(
        name=None,
        show_name=None,
        publisher=None,
        html_description=None,
        description=None,
        source=None,
    )
    with _patched(_spotify_patches(mock_dbx, metadata=empty)):
        result = add_spotify_episode_link(IOS_SHARE_URL, title=IOS_SHARE_URL)

    assert result["success"] is False
    assert result["fallback"] is True
    assert result["title"] is None
    assert uploads == []


def test_predicted_path_ignores_ios_url_title():
    info = get_predicted_link_path(IOS_SHARE_URL, IOS_SHARE_URL)
    assert info["vault_name"] == "personal"
    assert info["file_path"]
    assert "si=" not in info["file_path"]
    assert "utm_source" not in info["file_path"]
    assert EPISODE_ID in info["file_path"] or "open.spotify.com" in info["file_path"]


# ---------------------------------------------------------------------------
# /share/link processor
# ---------------------------------------------------------------------------


def test_process_spotify_episode_mirrors_raindrop_with_episode_title():
    from main import _process_spotify_episode_link

    result = {
        "success": True,
        "action": "created",
        "error": None,
        "title": EPISODE_TITLE,
        "description": "Intro paragraph",
        "canonical_url": CANONICAL_URL,
        "fallback": False,
        "stem": _sanitize_filename(EPISODE_TITLE),
    }
    with (
        patch("main.add_spotify_episode_link", return_value=result) as mock_add,
        patch("main._mirror_to_raindrop") as mock_raindrop,
        patch("main.add_shared_link") as mock_shared,
    ):
        _process_spotify_episode_link(IOS_SHARE_URL, IOS_SHARE_URL)

    mock_add.assert_called_once_with(IOS_SHARE_URL, IOS_SHARE_URL)
    mock_raindrop.assert_called_once_with(CANONICAL_URL, EPISODE_TITLE, "Intro paragraph")
    mock_shared.assert_not_called()


def test_process_spotify_episode_fallback_does_not_pass_url_as_title():
    from main import _process_spotify_episode_link

    result = {
        "success": False,
        "action": None,
        "error": "Spotify episode metadata unavailable",
        "title": None,
        "canonical_url": CANONICAL_URL,
        "fallback": True,
    }
    with (
        patch("main.add_spotify_episode_link", return_value=result),
        patch(
            "main.add_shared_link",
            return_value={"success": True, "action": "created", "error": None},
        ) as mock_shared,
        patch("main._mirror_to_raindrop"),
    ):
        _process_spotify_episode_link(IOS_SHARE_URL, IOS_SHARE_URL)

    mock_shared.assert_called_once_with(CANONICAL_URL, None)
