"""Append Readwise webhook events to the Obsidian journal Content Buffet."""

import logging
import os
import re
from datetime import datetime
from typing import Callable, Literal
from urllib.parse import urlparse

import dropbox
import pytz
import requests
from dotenv import load_dotenv

from services.obsidian.utils.author_yaml import (
    author_frontmatter_value,
    author_yaml_field,
    is_plain_to_wikilink_author_upgrade,
    is_site_host_author,
    plain_author_label,
    split_author_names,
)
from services.obsidian.utils.date_helpers import get_effective_date
from services.obsidian.utils.dropbox_rev_safe import (
    DownloadedNote as _DownloadedNote,
    create_or_defer,
    download_text_with_rev,
    update_with_retry,
)
from services.obsidian.utils.readwise_concurrency import (
    READER_SINGLEFLIGHT_TTL_SECONDS,
    claim_reader_document_singleflight,
    get_hub_path_for_book_id,
    lock_readwise_target,
    normalize_knowledge_hub_url,
    release_reader_document_singleflight,
    set_hub_path_for_book_id,
    strip_tracking_query,
)
from services.obsidian.utils.tweet_highlight_quote import tweet_highlight_quote
from services.obsidian.utils.substack_note import (
    BOOKMARKED_SUBSTACK_NOTES_HEADER,
    attach_substack_titles,
    canonical_substack_note_url,
    format_substack_journal_bullet,
    format_substack_page_entry,
    is_substack_note_payload,
    is_substack_note_url,
    maybe_rename_reader_document,
    new_substack_page_markdown,
    source_url_from_payload,
    substack_dedup_keys,
    substack_note_page_title,
    substack_profile_url,
)
from services.raindrop.client import create_bookmark
from services.dropbox.client import get_dropbox_client as _get_dropbox_client

load_dotenv()

logger = logging.getLogger(__name__)

CONTENT_BUFFET_HEADER = "### Content Buffet:"
BOOKMARKED_TWEETS_HEADER = "### Bookmarked Tweets"
BOOK_HIGHLIGHTS_HEADER = "### Book highlights"
ARTICLE_HIGHLIGHTS_HEADER = "### Article highlights"
TRANSCRIPT_HIGHLIGHTS_HEADER = "### Transcript Highlights"
_VIDEO_CATEGORIES = {"videos", "video", "youtube"}
_VIDEO_SOURCES = {"youtube"}
CONTENT_PLANNING_HEADER_PREFIX = "### Content Planning"
EMPTY_PLACEHOLDER = re.compile(r"^-\s*$")
HEADING_PREFIX = "### "
_ATX_HEADING = re.compile(r"^#{1,6}(?:\s|$)")
BOOK_DETAIL_URL = "https://readwise.io/api/v2/books/{book_id}/"
HIGHLIGHT_OPEN_URL = "https://readwise.io/open/{highlight_id}"
HIGHLIGHT_LINK_LABEL = "Link"
READER_DOC_URL = "https://read.readwise.io/read/{document_id}"
DOCUMENT_CREATED_EVENTS = {
    "reader.any_document.created",
    "reader.non_feed_document.created",
    "reader.feed_document.created",
}
READER_ANNOTATION_CATEGORIES = {"highlight", "note"}
_IGNORED_READER_SUFFIXES = (
    ".tags_updated",
    ".finished",
    ".archived",
    ".moved_to_later",
    ".moved_to_inbox",
    ".shortlisted",
)
_SHORT_ATTR_MAX = 80
_RESOLVED_STEM_KEY = "_kh_resolved_stem"
_RESOLVED_PATH_KEY = "_kh_resolved_path"
_PART_SUFFIX = re.compile(r"(Part\s+\d+\b.*)$", re.I)

# book_id → title/author/category/source/source_url/highlights_url (or None after a failed lookup)
_book_cache: dict[str, dict | None] = {}

_AUTHOR_TWITTER_SUFFIX = re.compile(r"\s+on twitter\s*$", re.I)
_AUTHOR_HANDLE = re.compile(r"@([^\s]+)")
_TWEETS_FROM_TITLE = re.compile(r"^tweets from\b", re.I)
_TWEETS_FROM_AT_TITLE = re.compile(r"^tweets from @(.+)$", re.I)
_X_PROFILE_KEY = re.compile(r"^X Profile\s*:")
_SUBSTACK_PROFILE_KEY = re.compile(r"^Substack Profile\s*:")
_PEOPLE_KEY = re.compile(r"^People\s*:")
_TITLE_KEY = re.compile(r"^title\s*:", re.I)
_TWITTER_HOSTS = {"twitter.com", "x.com", "mobile.twitter.com"}
_TWITTER_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_TWITTER_RESERVED_PATHS = frozenset(
    {
        "i",
        "intent",
        "home",
        "search",
        "hashtag",
        "explore",
        "settings",
        "article",
        "compose",
        "notifications",
        "messages",
        "share",
        "login",
        "signup",
        "tos",
        "privacy",
        "about",
        "download",
        "account",
        "web",
        "status",
    }
)
_X_ARTICLE_KEY = "_x_article"

# Same image-embed rules as the journal tweet strip (separate PR). Used
# locally for Bookmarked Tweets until ``tweet_highlight_quote`` is on main.
# Live Aug 23, 2026 journal: t.co then one or more space-separated
# ``![](https://pbs.twimg.com/media/....jpg)``.
_EMPTY_ALT_TWIMG_MEDIA = re.compile(
    r"(?:!\[\]\(\s*https?://pbs\.twimg\.com/media/[^)\s]+\s*\)(?:\s+)?)+",
    re.IGNORECASE,
)
_MARKDOWN_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_HTML_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE | re.DOTALL)
_HTML_IMG_CLOSE = re.compile(r"</img\s*>", re.IGNORECASE)
_TWEET_MEDIA_URL = re.compile(
    r"(?:https?://)?(?:pbs\.twimg\.com|pic\.twitter\.com|video\.twimg\.com)"
    r"/[^\s<>)\]'\"]+",
    re.IGNORECASE,
)


def _system_tz() -> pytz.BaseTzInfo:
    return pytz.timezone(os.getenv("SYSTEM_TIMEZONE", "America/Los_Angeles"))


def journal_filename(dt: datetime) -> str:
    """Title-case month, unpadded day — e.g. ``Aug 22, 2026.md``.

    Do not lowercase this filename; Dropbox 404s on ``aug 22, 2026.md``.
    """
    return f"{dt.strftime('%b')} {dt.day}, {dt.strftime('%Y')}.md"


def _as_system_tz(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return _system_tz().localize(dt)
    return dt.astimezone(_system_tz())


def parse_highlight_datetime(value: object) -> datetime | None:
    """Parse an ISO8601 timestamp into SYSTEM_TIMEZONE.

    Z / offset values are treated as UTC (or the given offset), then converted
    to local time. Naive values are assumed UTC.
    """
    text = _nonempty(value)
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        logger.info("Readwise timestamp not parseable: %s", value)
        return None
    if parsed.tzinfo is None:
        parsed = pytz.UTC.localize(parsed)
    return parsed.astimezone(_system_tz())


def _local_datetime_from_keys(
    payload: dict,
    keys: tuple[str, ...],
    now: datetime | None = None,
) -> datetime:
    for key in keys:
        parsed = parse_highlight_datetime(payload.get(key))
        if parsed is not None:
            return parsed
    if now is None:
        return datetime.now(_system_tz())
    return _as_system_tz(now)


def highlight_local_datetime(payload: dict, now: datetime | None = None) -> datetime:
    """Local time for journal dating: highlighted_at, created_at, updated, else now."""
    return _local_datetime_from_keys(payload, ("highlighted_at", "created_at", "updated"), now)


def document_local_datetime(payload: dict, now: datetime | None = None) -> datetime:
    """Local time for journal dating: created_at, saved_at, updated_at, else now."""
    return _local_datetime_from_keys(payload, ("created_at", "saved_at", "updated_at"), now)


def get_today_journal_path(journal_folder_path: str, now: datetime | None = None) -> str:
    """Journal path for the effective date (3am local rollover)."""
    if now is None:
        now = datetime.now(_system_tz())
    else:
        now = _as_system_tz(now)
    return f"{journal_folder_path}/{journal_filename(get_effective_date(now))}"


def get_highlight_journal_path(
    journal_folder_path: str,
    payload: dict,
    now: datetime | None = None,
) -> str:
    """Journal path for a highlight's created time (3am local rollover)."""
    local = highlight_local_datetime(payload, now=now)
    return f"{journal_folder_path}/{journal_filename(get_effective_date(local))}"


def get_document_journal_path(
    journal_folder_path: str,
    payload: dict,
    now: datetime | None = None,
) -> str:
    """Journal path for a Reader document's created time (3am local rollover)."""
    local = document_local_datetime(payload, now=now)
    return f"{journal_folder_path}/{journal_filename(get_effective_date(local))}"




def _find_folder_by_suffix(dbx: dropbox.Dropbox, parent_path: str, suffix: str) -> str:
    result = dbx.files_list_folder(parent_path)
    while True:
        for entry in result.entries:
            if isinstance(entry, dropbox.files.FolderMetadata) and entry.name.endswith(suffix):
                return entry.path_lower
        if not result.has_more:
            break
        result = dbx.files_list_folder_continue(result.cursor)
    raise FileNotFoundError(f"Could not find '{suffix}' folder in {parent_path}")


def _get_file_content(dbx: dropbox.Dropbox, file_path: str) -> str:
    try:
        _, response = dbx.files_download(file_path)
        return response.content.decode("utf-8")
    except dropbox.exceptions.ApiError as e:
        if isinstance(e.error, dropbox.files.DownloadError):
            raise FileNotFoundError(f"Journal not found: {file_path}") from e
        raise


def _download_text_with_rev(dbx: dropbox.Dropbox, file_path: str) -> _DownloadedNote:
    """Download a note and capture the Dropbox rev for a later update() write."""
    try:
        return download_text_with_rev(dbx, file_path)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Journal not found: {file_path}") from exc


def _payload_ref(payload: dict, fallback: str) -> str:
    for key in ("id", "highlight_id", "note_title", "url"):
        value = payload.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return fallback


def _readwise_defer_spec(payload: dict, target: str, kind: str) -> dict:
    return {
        "source": "readwise",
        "kind": kind,
        "payload_ref": _payload_ref(payload, target),
        "target": target,
        "payload": payload,
    }


def _rev_safe_update_with_retry(
    dbx: dropbox.Dropbox,
    file_path: str,
    apply_fn: Callable[[str], tuple[str | None, object]],
    *,
    downloaded: _DownloadedNote | None = None,
    max_attempts: int = 2,
    defer: object | None = None,
) -> tuple[str, object, str | None]:
    """Shared rev-safe update: rematch once, then enqueue for hourly reconcile."""
    return update_with_retry(
        dbx,
        file_path,
        apply_fn,
        downloaded=downloaded,
        max_attempts=max_attempts,
        defer=defer,
    )


def _rev_safe_create(
    dbx: dropbox.Dropbox,
    file_path: str,
    content: str,
    *,
    defer: object | None = None,
) -> bool:
    """Shared rev-safe create (WriteMode.add). False if the path already exists."""
    return create_or_defer(dbx, file_path, content, defer=defer)


def _nonempty(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _collapse(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _http_url(*candidates: object) -> str | None:
    for candidate in candidates:
        text = _nonempty(candidate)
        if text and text.startswith(("http://", "https://")):
            return text
    return None


def is_highlight_event(payload: dict) -> bool:
    """True for ``readwise.highlight.created`` and highlight-shaped payloads."""
    event_type = str(payload.get("event_type") or "")
    if event_type == "readwise.highlight.created" or event_type.startswith("readwise.highlight"):
        return True
    if event_type.startswith("reader."):
        return False
    return _nonempty(payload.get("text")) is not None and payload.get("book_id") is not None


def is_reader_annotation_document(payload: dict) -> bool:
    """True for Reader child docs (highlights/notes) that duplicate highlight webhooks.

    Reader models highlights and notes as Documents (``category=highlight|note``,
    ``parent_id`` set). Those may fire ``reader.any_document.created`` but must
    not be written as document bullets.
    """
    category = str(payload.get("category") or "").strip().lower()
    if category in READER_ANNOTATION_CATEGORIES:
        return True
    return _nonempty(payload.get("parent_id")) is not None


def is_document_event(payload: dict) -> bool:
    """True for persistable Reader ``*_document.created`` parent documents."""
    if is_reader_annotation_document(payload):
        return False
    event_type = str(payload.get("event_type") or "")
    if event_type in DOCUMENT_CREATED_EVENTS:
        return True
    if event_type.startswith("reader.") and event_type.endswith("document.created"):
        return True
    if not event_type.startswith("reader."):
        return False
    if any(event_type.endswith(suffix) for suffix in _IGNORED_READER_SUFFIXES):
        return False
    return _nonempty(payload.get("title")) is not None or _http_url(payload.get("url")) is not None


def clear_book_cache() -> None:
    _book_cache.clear()


def fetch_book(book_id: object) -> dict | None:
    """GET /api/v2/books/{book_id}/. Cached in-process. Never raises."""
    if book_id is None or book_id == "":
        return None
    key = str(book_id)
    if key in _book_cache:
        return _book_cache[key]

    token = os.getenv("READWISE_TOKEN")
    if not token:
        return None

    try:
        response = requests.get(
            BOOK_DETAIL_URL.format(book_id=key),
            headers={"Authorization": f"Token {token}"},
            timeout=10,
        )
    except Exception:
        logger.exception("Readwise book lookup failed for %s", key)
        return None

    if response.status_code != 200:
        logger.info("Readwise book lookup %s returned %s", key, response.status_code)
        _book_cache[key] = None
        return None

    try:
        data = response.json()
    except Exception:
        logger.exception("Readwise book lookup returned invalid JSON for %s", key)
        _book_cache[key] = None
        return None

    book = {
        "title": _nonempty(data.get("title")),
        "author": _nonempty(data.get("author")),
        "category": _nonempty(data.get("category")),
        "source": _nonempty(data.get("source")),
        "highlights_url": _nonempty(data.get("highlights_url")),
        "source_url": _nonempty(data.get("source_url")),
    }
    readable = _nonempty(data.get("readable_title"))
    if readable:
        book["readable_title"] = readable
    _book_cache[key] = book
    return book


def _wikilink_target(text: str) -> str | None:
    """Sanitize a string for use inside ``[[...]]``.

    Only characters that would break a wikilink are removed: ``|``, ``#``,
    ``^``, and ``]]``. Returns None if nothing usable remains.
    """
    cleaned = _collapse(text).replace("]]", "")
    cleaned = re.sub(r"[|#^]", "", cleaned)
    return _collapse(cleaned) or None


def _sanitize_note_filename(title: str) -> str:
    """Same filename sanitizer Knowledge Hub uses for share-link notes."""
    from services.obsidian.add_shared_link import _sanitize_filename

    return _sanitize_filename(title)


def preferred_knowledge_hub_title(
    title: str | None,
    readable_title: str | None = None,
) -> str | None:
    """Choose the KH title when Readwise's ``title`` is truncated.

    Use ``readable_title`` when ``title`` ends in ``:`` or ``-``, or when
    ``title`` is a strict prefix of ``readable_title``. Otherwise keep
    ``title`` (or ``readable_title`` if title is empty).
    """
    raw = _nonempty(title)
    readable = _nonempty(readable_title)
    if not raw:
        return readable
    if not readable:
        return raw
    stripped = raw.rstrip()
    if stripped.endswith((":", "-")):
        return readable
    if readable.casefold().startswith(stripped.casefold()) and (
        readable.casefold() != stripped.casefold()
    ):
        return readable
    return raw


def knowledge_hub_note_stem(
    title: str | None,
    *,
    readable_title: str | None = None,
) -> str | None:
    """Turn a document/book title into the Knowledge Hub filename stem.

    Applies ``_sanitize_filename`` then ``_wikilink_from_note_stem`` so
    highlight wikilinks resolve to the same note a share/document save created.
    Title-only — regular iOS share-link uses this shape. YouTube notes
    use ``reader_knowledge_hub_note_stem`` (Title by Author when author
    exists) so later highlights resolve to the same file.
    When ``readable_title`` is passed, a truncated ``title`` (trailing
    ``:`` / ``-``, or a prefix of ``readable_title``) uses that instead.
    Returns None when the title is empty or sanitizes to junk.
    """
    text = preferred_knowledge_hub_title(title, readable_title)
    if not text:
        return None
    stem = _wikilink_from_note_stem(_sanitize_note_filename(text))
    if not stem or not re.search(r"[^\W_]", stem, re.UNICODE):
        return None
    return stem


def reader_knowledge_hub_note_stem(
    title: str | None,
    author: str | None = None,
    *,
    readable_title: str | None = None,
) -> str | None:
    """Reader KH filename stem: ``Title by Author`` when author/creator exists.

    Same sanitizing as share-link (``_sanitize_filename`` then wikilink
    sanitize). No usable author → title-only stem. Empty/junk title → None.
    Author is always plain text — never ``Title by [[Author]]``.
    Truncated titles prefer ``readable_title`` (see
    ``preferred_knowledge_hub_title``).
    """
    chosen = preferred_knowledge_hub_title(title, readable_title)
    base = knowledge_hub_note_stem(chosen)
    if not base:
        return None
    author_text = plain_author_label(author)
    if author_text and knowledge_hub_note_stem(author_text):
        return knowledge_hub_note_stem(f"{chosen} by {author_text}")
    return base


def youtube_knowledge_hub_note_stem(
    title: str | None,
    author: str | None = None,
    *,
    fallback_title: str | None = None,
    fallback_author: str | None = None,
) -> str | None:
    """YouTube KH stem — same function as Reader docs, with a YouTube fallback.

    Prefer Reader list/webhook ``title`` + a usable ``author``/``creator``.
    A site-host author (``youtube.com``) is ignored so the stem can use
    the yt-dlp/oEmbed channel (``fallback_author``), same as before
    Reader existed. If Reader has no title yet, use the YouTube title
    and channel through the same ``reader_knowledge_hub_note_stem`` helper.
    """
    author_text = plain_author_label(author)
    if author_text:
        return reader_knowledge_hub_note_stem(title, author_text) or (
            reader_knowledge_hub_note_stem(fallback_title, fallback_author)
        )
    return reader_knowledge_hub_note_stem(title, fallback_author) or (
        reader_knowledge_hub_note_stem(fallback_title, fallback_author)
    )


def document_page_url(payload: dict) -> str | None:
    """Prefer ``source_url`` when it is an http(s) page, else Reader permalink."""
    return _http_url(payload.get("source_url")) or _document_permalink(payload)


def _reader_document_id(payload: dict) -> str | None:
    value = payload.get("id")
    if value is None or value == "":
        return None
    return str(value)


def _reader_author(payload: dict) -> str | None:
    author = _nonempty(payload.get("author")) or _nonempty(payload.get("creator"))
    if author and is_site_host_author(author):
        return None
    return author


def _reader_personal_url(payload: dict) -> str | None:
    """Personal Reader link: payload ``url`` if it is already one, else ``/read/{id}``."""
    url = _http_url(payload.get("url"))
    if url and "read.readwise.io/read/" in url:
        return url
    doc_id = _reader_document_id(payload)
    if doc_id:
        return READER_DOC_URL.format(document_id=doc_id)
    return None


def _as_published_date(value: object) -> str | None:
    """YYYY-MM-DD from a payload date. None if missing or unparseable (never invented)."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts <= 0:
            return None
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=pytz.UTC).date().isoformat()
        except (OSError, OverflowError, ValueError):
            return None
    text = _nonempty(value)
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        return datetime.fromisoformat(iso).date().isoformat()
    except ValueError:
        return None


def _published_date_value(payload: dict) -> str | None:
    for key in ("published_date", "published", "published_at", "date_published"):
        parsed = _as_published_date(payload.get(key))
        if parsed:
            return parsed
    return None


def _document_saved_at_iso(payload: dict) -> str | None:
    """ISO timestamp used for the document. Keep the original timezone string."""
    for key in ("created_at", "saved_at", "updated", "updated_at"):
        value = payload.get(key)
        if isinstance(value, datetime):
            return value.isoformat()
        text = _nonempty(value)
        if text:
            return text
    return None


def reader_document_extra_frontmatter(payload: dict) -> dict:
    """KH YAML extras for a Reader parent document. Omits empty fields."""
    extra: dict = {}
    source = _http_url(payload.get("source_url"))
    if source:
        extra["URL"] = source
    author = _reader_author(payload)
    if author:
        formatted = author_frontmatter_value(
            author, is_tweet=_is_tweet_book(_book_from_payload(payload))
        )
        if formatted:
            extra["author"] = formatted
    doc_id = _reader_document_id(payload)
    if doc_id:
        extra["readwise_id"] = doc_id
    book_id = _payload_book_id(payload)
    if book_id:
        extra["readwise_book_id"] = book_id
    readwise_url = _reader_personal_url(payload)
    if readwise_url:
        extra["readwise_url"] = readwise_url
    published = _published_date_value(payload)
    if published:
        extra["published"] = published
    saved = _document_saved_at_iso(payload)
    if saved:
        extra["saved_at"] = saved
    return extra


def document_journal_date(payload: dict, now: datetime | None = None) -> str:
    """3am-aware journal date label for a Reader document (e.g. ``Aug 22, 2026``)."""
    local = document_local_datetime(payload, now=now)
    return journal_filename(get_effective_date(local)).removesuffix(".md")


def _youtube_url_for_document(payload: dict, url: str | None) -> str | None:
    """Return a YouTube URL from the document if source/url is YouTube."""
    from services.obsidian.add_youtube_link import is_valid_youtube_url

    for href in (url, _http_url(payload.get("source_url")), _http_url(payload.get("url"))):
        if href and is_valid_youtube_url(href):
            return href
    return None


def _create_shared_link(
    url: str,
    title: str | None,
    journal_date: str,
    extra_frontmatter: dict | None = None,
    readable_title: str | None = None,
) -> dict:
    from services.obsidian.add_shared_link import add_shared_link

    return add_shared_link(
        url,
        title=title,
        journal_date=journal_date,
        extra_frontmatter=extra_frontmatter,
        readable_title=readable_title,
    )


def _create_youtube_link(
    url: str,
    journal_date: str,
    extra_frontmatter: dict | None = None,
    title: str | None = None,
    author: str | None = None,
) -> dict:
    """Save a YouTube Reader document onto the shared Reader stem.

    Filename / buffet use ``reader_knowledge_hub_note_stem`` (Title by
    Author when author exists). If a note already exists for this stem,
    title-only stem, YouTube URL / video id, or ``readwise_id``, only
    fill-if-empty extras — never a second file and never a rename.
    """
    from services.obsidian.add_youtube_link import add_youtube_link

    return add_youtube_link(
        url,
        journal_date=journal_date,
        extra_frontmatter=extra_frontmatter,
        note_title=title,
        note_author=author,
    )


def _book_from_payload(payload: dict) -> dict:
    """Book fields already present on a webhook/export payload."""
    book = {
        "title": _nonempty(payload.get("title")),
        "readable_title": _nonempty(payload.get("readable_title")),
        "author": _nonempty(payload.get("author")) or _nonempty(payload.get("creator")),
        "category": _nonempty(payload.get("category")),
        "source": _nonempty(payload.get("source")),
        "source_url": _nonempty(payload.get("source_url")),
    }
    if payload.get(_X_ARTICLE_KEY):
        book[_X_ARTICLE_KEY] = True
    return book


def _payload_book_id(payload: dict, book: dict | None = None) -> str | None:
    """Readwise book id from a highlight/document payload or book lookup."""
    for source in (payload, book or {}):
        for key in ("book_id", "user_book_id", "readwise_book_id"):
            value = source.get(key)
            if value is not None and value != "":
                return str(value).strip() or None
    return None


def _payload_readable_title(payload: dict, book: dict | None = None) -> str | None:
    return _nonempty((book or {}).get("readable_title")) or _nonempty(
        payload.get("readable_title")
    )


def _has_book_identity(book: dict | None) -> bool:
    if not book:
        return False
    return any(book.get(key) for key in ("title", "author", "category", "source", "source_url"))


def _twitter_host(url: object) -> str | None:
    """``twitter.com`` / ``x.com`` host, or None. Strips ``www.``."""
    text = _nonempty(url)
    if not text:
        return None
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host not in _TWITTER_HOSTS:
        return None
    return host


def _twitter_path_parts(url: object) -> list[str]:
    """Path segments with query string and trailing slashes stripped."""
    text = _nonempty(url)
    if not text:
        return []
    parsed = urlparse(text)
    return [part for part in parsed.path.split("/") if part]


def _twitter_handle_from_url(url: object) -> str | None:
    """Handle from ``x.com/<handle>`` or ``x.com/<handle>/status/<id>``.

    Reserved first segments (``i``, ``intent``, ``home``, ``article``, …)
    and ``/i/article/`` / ``/i/web/status/`` URLs return None. The handle
    must match ``^[A-Za-z0-9_]{1,15}$`` and must not be purely numeric.
    """
    if not _twitter_host(url):
        return None
    parts = _twitter_path_parts(url)
    if not parts:
        return None
    if parts[0].lower() in _TWITTER_RESERVED_PATHS:
        return None
    handle = parts[0]
    lowered = [part.lower() for part in parts]
    if "status" in lowered:
        idx = lowered.index("status")
        if idx == 0:
            return None
        handle = parts[idx - 1]
        if handle.lower() in _TWITTER_RESERVED_PATHS:
            return None
    handle = handle.lstrip("@")
    if not _TWITTER_HANDLE_RE.fullmatch(handle):
        return None
    if handle.isdigit():
        return None
    return handle


def _x_url_is_article_path(url: object) -> bool:
    """True for ``x.com/i/article/...`` and ``x.com/article/...``."""
    if not _twitter_host(url):
        return False
    parts = [part.lower() for part in _twitter_path_parts(url)]
    if len(parts) >= 2 and parts[0] == "i" and parts[1] == "article":
        return True
    return bool(parts) and parts[0] == "article"


def _looks_like_tweet_or_handle_title(title: str) -> bool:
    """True for ``Tweets from …`` or a bare @handle-style title."""
    if _TWEETS_FROM_TITLE.search(title):
        return True
    token = title.strip().lstrip("@")
    return bool(_TWITTER_HANDLE_RE.fullmatch(token))


def _looks_like_article_title(title: object) -> bool:
    """True for a real article title, not tweet text or a handle-style title."""
    text = _nonempty(title)
    if not text or _looks_like_tweet_or_handle_title(text):
        return False
    if re.search(r"https?://|\bt\.co/", text, re.I):
        return False
    return len(text.split()) >= 2


def _author_has_tweet_handle(author: object) -> bool:
    text = _nonempty(author)
    return bool(text and _AUTHOR_HANDLE.search(text))


def _is_x_article_book(book: dict | None) -> bool:
    """True for an X Article misfiled as a tweet, or an attach-time URL match.

    Signals, in order: an existing-KH override flag; an ``/i/article/``
    (or ``/article/``) path; otherwise an x.com/twitter.com book whose
    title looks like an article and whose author has no ``@handle``.
    """
    if not book:
        return False
    if book.get(_X_ARTICLE_KEY):
        return True
    url = book.get("source_url")
    if not _twitter_host(url):
        return False
    if _x_url_is_article_path(url):
        return True
    if _author_has_tweet_handle(book.get("author")):
        return False
    return _looks_like_article_title(book.get("title"))


def _tweet_handle(book: dict | None) -> str | None:
    """Extract @handle from author, else twitter.com/x.com source_url."""
    if not book:
        return None
    author = _nonempty(book.get("author"))
    if author:
        stripped = _AUTHOR_TWITTER_SUFFIX.sub("", author)
        match = _AUTHOR_HANDLE.search(stripped) or _AUTHOR_HANDLE.search(author)
        if match:
            return match.group(1)
    return _twitter_handle_from_url(book.get("source_url"))


def _is_tweet_book(book: dict | None) -> bool:
    """True for Readwise tweet sources (category/source/title/author/url).

    X Articles on x.com/twitter.com are excluded so they take the
    ``### Article highlights`` path instead of ``Tweets from @handle``.
    """
    if not book:
        return False
    if is_substack_note_payload(book) or is_substack_note_url(book.get("source_url")):
        return False
    if _is_x_article_book(book):
        return False
    category = (_nonempty(book.get("category")) or "").lower()
    source = (_nonempty(book.get("source")) or "").lower()
    if category == "tweets" or source == "twitter":
        return True
    title = _nonempty(book.get("title"))
    if title and _TWEETS_FROM_TITLE.search(title):
        return True
    author = _nonempty(book.get("author"))
    if author and _AUTHOR_HANDLE.search(author) and re.search(r"\bon twitter\b", author, re.I):
        return True
    return _twitter_handle_from_url(book.get("source_url")) is not None


def _tweet_wikilink_target(book: dict | None) -> str | None:
    """``Tweets from @{handle}`` when this is a tweet book with a handle."""
    if not _is_tweet_book(book):
        return None
    handle = _tweet_handle(book)
    if not handle:
        return None
    return _wikilink_target(f"Tweets from @{handle}")


def _highlight_permalink(payload: dict) -> str | None:
    """``https://readwise.io/open/{id}``. Prefer this over payload.url (often null)."""
    highlight_id = payload.get("id")
    if highlight_id is not None and highlight_id != "":
        return HIGHLIGHT_OPEN_URL.format(highlight_id=highlight_id)
    return _http_url(payload.get("readwise_url"))


def _quoted_highlight_text(text: str, highlight_url: str | None = None) -> str:
    """Quoted highlight text plus optional trailing ``([Link](url))``.

    The quote stays regular markdown text so Obsidian does not color the
    whole line as a link. Only the ``Link`` label is clickable. No URL
    means quoted text only — never an empty ``(Link)``.
    """
    quote = f'"{text}"'
    if highlight_url:
        return f"{quote} ([{HIGHLIGHT_LINK_LABEL}]({highlight_url}))"
    return quote


def _resolve_highlight_book(payload: dict) -> dict | None:
    """Book identity from the payload, else GET /api/v2/books/{id}/."""
    book = _book_from_payload(payload)
    if not _has_book_identity(book):
        book = fetch_book(payload.get("book_id"))
    return book


def format_readwise_bullet(payload: dict) -> str | None:
    """Build a compact highlight bullet. Looks up book title/author when possible.

    Export payloads include ``title``, ``author``, and tweet-detection fields;
    use those and skip the books API. Webhook payloads typically omit them,
    so fall back to GET /api/v2/books/{id}/.
    """
    if not is_highlight_event(payload):
        return None
    return _format_highlight(payload, _resolve_highlight_book(payload))


def _host_from_url(value: object) -> str | None:
    text = _nonempty(value)
    if not text:
        return None
    parsed = urlparse(text)
    host = parsed.netloc
    if not host or "@" in host:
        return None
    if host.lower().startswith("www."):
        host = host[4:]
    return host or None


def _short_attr(value: object) -> str | None:
    text = _nonempty(value)
    if not text:
        return None
    collapsed = _collapse(text)
    if len(collapsed) > _SHORT_ATTR_MAX:
        return None
    if collapsed.startswith(("http://", "https://")):
        return None
    return collapsed


def _document_permalink(payload: dict) -> str | None:
    """Prefer the official Reader URL; never invent a bookreview link."""
    url = _http_url(payload.get("url"))
    if url:
        return url
    doc_id = payload.get("id")
    if doc_id is not None and doc_id != "":
        return READER_DOC_URL.format(document_id=doc_id)
    return None


def format_document_bullet(payload: dict) -> str | None:
    """Build a Reader document bullet: ``- [Title](https://read.readwise.io/read/{id})``."""
    if not is_document_event(payload):
        return None
    url = _document_permalink(payload)
    title = _nonempty(payload.get("title"))
    site_name = _nonempty(payload.get("site_name"))
    display = title or site_name or _host_from_url(payload.get("source_url"))
    if not display and url:
        display = _host_from_url(url)
    if not display:
        return None

    collapsed = _collapse(display)
    if url:
        line = f"- [{collapsed}]({url})"
    else:
        line = f"- {collapsed}"

    extra = _short_attr(payload.get("author"))
    if extra is None or extra == collapsed:
        extra = _short_attr(payload.get("site_name"))
    if extra and extra != collapsed:
        line += f" — {extra}"
    return line


def _format_highlight(payload: dict, book: dict | None = None) -> str | None:
    if is_substack_note_payload(payload, book):
        return _format_substack_journal_bullet(payload, book)
    text = _nonempty(payload.get("text"))
    if not text:
        return None
    if _is_tweet_book(book):
        text = tweet_highlight_quote(text)
        if not text:
            return None
    note = _nonempty(payload.get("note"))
    raw_title = _nonempty((book or {}).get("title"))
    raw_author = _nonempty((book or {}).get("author"))
    author = _collapse(raw_author) if raw_author else None
    if author and not _wikilink_target(author):
        author = None
    highlight_url = _highlight_permalink(payload)
    quote = _quoted_highlight_text(_collapse(text), highlight_url)

    tweet_target = _tweet_wikilink_target(book)
    resolved_stem = _nonempty(payload.get(_RESOLVED_STEM_KEY))
    if tweet_target:
        stem = tweet_target
    elif resolved_stem and not _is_tweet_book(book):
        stem = resolved_stem
    elif _is_tweet_book(book):
        stem = knowledge_hub_note_stem(
            raw_title,
            readable_title=_payload_readable_title(payload, book),
        )
    else:
        stem = reader_knowledge_hub_note_stem(
            raw_title,
            _reader_author(book or {}) or _reader_author(payload),
            readable_title=_payload_readable_title(payload, book),
        )
    if stem:
        line = f"- [[{stem}]]: {quote}"
    elif author:
        line = f"- {author}: {quote}"
    else:
        line = f"- {quote}"
    if note:
        line += f" — {_collapse(note)}"
    return line


def _strip_tweet_image_embeds(text: object) -> str | None:
    """Remove markdown/HTML/twimg image embeds from tweet highlight text.

    Same rules as the journal buffet strip: no ``![]()``, ``<img>``, or
    bare ``pbs.twimg.com`` / ``pic.twitter.com`` / ``video.twimg.com``.
    Keeps quote text (including t.co links). Returns None if nothing remains.
    """
    if text is None:
        return None
    raw = str(text)
    if not raw.strip():
        return None
    cleaned = _EMPTY_ALT_TWIMG_MEDIA.sub("", raw)
    cleaned = _MARKDOWN_IMAGE.sub("", cleaned)
    cleaned = _HTML_IMG_TAG.sub("", cleaned)
    cleaned = _HTML_IMG_CLOSE.sub("", cleaned)
    cleaned = _TWEET_MEDIA_URL.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or None


def _tweet_quote_for_page(text: object) -> str | None:
    """Tweet quote for the handle page. Prefer the shared helper when present."""
    try:
        from services.obsidian.utils.tweet_highlight_quote import tweet_highlight_quote
    except ImportError:
        return _strip_tweet_image_embeds(text)
    return tweet_highlight_quote(text)


def _format_tweet_page_bullet(payload: dict, book: dict | None = None) -> str | None:
    """Quote line for the handle page: stripped quote + optional (Link), no wikilink.

    Journal keeps ``- [[Tweets from @handle]]: "quote" ([Link](open/id))``.
    The handle page is already that note, so this is ``- "quote" ([Link](open/id))``.
    Tweets only: requires ``_is_tweet_book`` and ``_tweet_handle``.
    Image embeds are stripped (same rule as the journal buffet).
    """
    if not _is_tweet_book(book) or not _tweet_handle(book):
        return None
    if not _tweet_wikilink_target(book):
        return None
    text = _nonempty(payload.get("text"))
    if not text:
        return None
    text = _tweet_quote_for_page(text)
    if not text:
        return None
    note = _nonempty(payload.get("note"))
    highlight_url = _highlight_permalink(payload)
    quote = _quoted_highlight_text(text, highlight_url)
    line = f"- {quote}"
    if note:
        line += f" — {_collapse(note)}"
    return line


def dedup_keys(payload: dict) -> list[str]:
    """Per-highlight identifiers. Do not include book_id (shared across highlights).

    Use the open URL (which embeds the highlight id) rather than the bare id.
    A raw ``"2"`` would false-positive against dates like ``2026-08-22``.
    """
    keys: list[str] = []
    highlight_id = payload.get("id")
    if highlight_id is not None and highlight_id != "":
        keys.append(HIGHLIGHT_OPEN_URL.format(highlight_id=highlight_id))
    url = _nonempty(payload.get("url"))
    if url and url not in keys:
        keys.append(url)
    return keys


def document_dedup_keys(payload: dict) -> list[str]:
    """Per-document identifiers: Reader id and ``read.readwise.io`` permalink."""
    keys: list[str] = []
    doc_id = payload.get("id")
    if doc_id is not None and doc_id != "":
        keys.append(str(doc_id))
        keys.append(READER_DOC_URL.format(document_id=doc_id))
    url = _nonempty(payload.get("url"))
    if url and url not in keys:
        keys.append(url)
    return keys


def _section_bounds(
    lines: list[str],
    header: str = CONTENT_BUFFET_HEADER,
) -> tuple[int | None, int]:
    header_idx = next(
        (i for i, line in enumerate(lines) if line.strip() == header),
        None,
    )
    if header_idx is None:
        return None, -1
    section_end = len(lines)
    for i in range(header_idx + 1, len(lines)):
        if lines[i].startswith(HEADING_PREFIX):
            section_end = i
            break
    return header_idx, section_end


def _planning_index(lines: list[str]) -> int | None:
    for i, line in enumerate(lines):
        if line.strip().startswith(CONTENT_PLANNING_HEADER_PREFIX):
            return i
    return None


def _section_has_dedup_key(
    section_body: list[str],
    keys: list[str] | None,
    *,
    exact_line: bool,
) -> bool:
    if not keys:
        return False
    if exact_line:
        stripped = {line.strip() for line in section_body}
        return any(key.strip() in stripped for key in keys if key)
    section_text = "\n".join(section_body)
    return any(key in section_text for key in keys if key)


def _buffet_bullet_lines(bullet: str) -> list[str]:
    """Split a (possibly nested) buffet block into individual lines."""
    lines = str(bullet).splitlines()
    return lines if lines else [""]


def insert_content_buffet_bullet(
    content: str,
    bullet: str,
    keys: list[str] | None = None,
    *,
    exact_line: bool = False,
) -> tuple[str, str]:
    """Insert ``bullet`` under Content Buffet. Returns (updated_content, action).

    Actions: ``inserted``, ``replaced`` (empty placeholder), ``skipped`` (dedup).

    ``exact_line=True`` matches stripped lines only, so a standalone
    ``- [[Note Title]]`` does not collapse into
    ``- [[Note Title]]: "quote" ([Link](https://readwise.io/open/{id}))``.
    Nested metadata under the standalone line is part of ``bullet`` and is
    inserted with it; dedup keys should still be the first line only.
    """
    lines = content.split("\n")
    header_idx, section_end = _section_bounds(lines)
    bullet_lines = _buffet_bullet_lines(bullet)

    if header_idx is None:
        new_section = [CONTENT_BUFFET_HEADER, *bullet_lines, ""]
        planning_idx = _planning_index(lines)
        if planning_idx is not None:
            updated = lines[:planning_idx] + new_section + lines[planning_idx:]
        else:
            updated = list(lines)
            if updated and updated[-1].strip():
                updated.append("")
            updated.extend(new_section)
        return "\n".join(updated), "inserted"

    section_body = lines[header_idx + 1 : section_end]
    if _section_has_dedup_key(section_body, keys, exact_line=exact_line):
        return content, "skipped"

    nonempty = [line for line in section_body if line.strip()]
    if len(nonempty) == 1 and EMPTY_PLACEHOLDER.match(nonempty[0].strip()):
        replaced = False
        new_body: list[str] = []
        for line in section_body:
            if not replaced and EMPTY_PLACEHOLDER.match(line.strip()):
                new_body.extend(bullet_lines)
                replaced = True
            else:
                new_body.append(line)
        return "\n".join(lines[: header_idx + 1] + new_body + lines[section_end:]), "replaced"

    insert_at = header_idx + 1
    for i, line in enumerate(section_body):
        if line.strip() and not EMPTY_PLACEHOLDER.match(line.strip()):
            insert_at = header_idx + 1 + i + 1
    updated = lines[:insert_at] + bullet_lines + lines[insert_at:]
    return "\n".join(updated), "inserted"


def _frontmatter_body_start(lines: list[str]) -> int:
    """Index of the first body line after closing YAML ``---``."""
    if not lines or lines[0].strip() != "---":
        return 0
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            return index + 1
    return 0


def _is_atx_heading(line: str) -> bool:
    return bool(_ATX_HEADING.match(line))


def _title_heading_index(lines: list[str], body_start: int) -> int | None:
    """First ATX heading in the body (H1 / ``## Title``). That is the title."""
    for index in range(body_start, len(lines)):
        if _is_atx_heading(lines[index]):
            return index
    return None


def _is_highlight_section_line(line: str) -> bool:
    """True for blanks, empty ``-`` placeholders, list bullets, and nests.

    Indented continuations (blockquotes / source links under a Substack
    note bullet) stay in the section so dedup sees the source URL and a
    later insert lands after the whole entry, not between title and quote.
    Unindented scraped body still ends the section.
    """
    stripped = line.strip()
    if not stripped:
        return True
    if EMPTY_PLACEHOLDER.match(stripped):
        return True
    if stripped.startswith("-"):
        return True
    return line[:1] in " \t"


def _highlight_section_end(lines: list[str], header_idx: int) -> int:
    """End of a KH highlight section: next heading or first non-bullet body.

    Stops before scraped article / description / summary so a later bullet
    stays under the heading instead of after that body.
    """
    for index in range(header_idx + 1, len(lines)):
        if _is_atx_heading(lines[index]):
            return index
        if not _is_highlight_section_line(lines[index]):
            return index
    return len(lines)


def _insert_missing_heading(
    lines: list[str],
    header: str,
    bullet_lines: list[str],
    *,
    placement: Literal["after_title", "above_title"] = "after_title",
) -> list[str]:
    """Create ``header`` + first bullet relative to the title, else after YAML.

    ``after_title`` (default) inserts immediately after the first ATX title
    heading. ``above_title`` inserts immediately before that title (after
    YAML) so article highlights sit above the page heading. Notes that
    already have ``header`` are not relocated here.
    """
    body_start = _frontmatter_body_start(lines)
    title_idx = _title_heading_index(lines, body_start)
    block = [header, *bullet_lines, ""]
    if title_idx is None:
        insert_at = body_start
        while insert_at < len(lines) and not lines[insert_at].strip():
            insert_at += 1
        return lines[:body_start] + [""] + block + lines[insert_at:]

    if placement == "above_title":
        prefix = lines[:title_idx]
        if prefix and prefix[-1].strip():
            prefix = prefix + [""]
        return prefix + block + lines[title_idx:]

    after_title = title_idx + 1
    if after_title < len(lines) and not lines[after_title].strip():
        after_title += 1
    return lines[:after_title] + [""] + block + lines[after_title:]


def _insert_heading_bullet(
    content: str,
    header: str,
    bullet: str,
    keys: list[str] | None = None,
    *,
    placement: Literal["after_title", "above_title"] = "after_title",
) -> tuple[str, str]:
    """Insert ``bullet`` under ``header``. Returns (content, action).

    If the heading already exists anywhere, insert into that section
    without moving or duplicating it. If missing, create it relative to
    the first ATX title heading in the body (after YAML): ``after_title``
    (default) or ``above_title``. No title heading falls back to the top
    of the body after YAML. Dedup uses ``_section_has_dedup_key`` on the
    open URL (not the title or stem).
    """
    lines = content.split("\n")
    header_idx, _ignored_end = _section_bounds(lines, header)
    bullet_lines = _buffet_bullet_lines(bullet)

    if header_idx is None:
        updated = _insert_missing_heading(
            lines, header, bullet_lines, placement=placement
        )
        return "\n".join(updated), "inserted"

    section_end = _highlight_section_end(lines, header_idx)
    section_body = lines[header_idx + 1 : section_end]
    if _section_has_dedup_key(section_body, keys, exact_line=False):
        return content, "skipped"

    nonempty = [line for line in section_body if line.strip()]
    if len(nonempty) == 1 and EMPTY_PLACEHOLDER.match(nonempty[0].strip()):
        replaced = False
        new_body: list[str] = []
        for line in section_body:
            if not replaced and EMPTY_PLACEHOLDER.match(line.strip()):
                new_body.extend(bullet_lines)
                replaced = True
            else:
                new_body.append(line)
        return "\n".join(lines[: header_idx + 1] + new_body + lines[section_end:]), "replaced"

    insert_at = header_idx + 1
    for i, line in enumerate(section_body):
        if line.strip() and not EMPTY_PLACEHOLDER.match(line.strip()):
            insert_at = header_idx + 1 + i + 1
    updated = lines[:insert_at] + bullet_lines + lines[insert_at:]
    return "\n".join(updated), "inserted"


def insert_bookmarked_tweets_bullet(
    content: str,
    bullet: str,
    keys: list[str] | None = None,
) -> tuple[str, str]:
    """Insert ``bullet`` under ``### Bookmarked Tweets``. Returns (content, action).

    Sibling of ``insert_content_buffet_bullet``. If the heading is missing,
    create it after the title header. An existing heading is reused in
    place. Dedup uses ``_section_has_dedup_key`` on the open URL (not the
    handle or title).
    """
    return _insert_heading_bullet(content, BOOKMARKED_TWEETS_HEADER, bullet, keys)


def insert_bookmarked_substack_notes_bullet(
    content: str,
    bullet: str,
    keys: list[str] | None = None,
) -> tuple[str, str]:
    """Insert ``bullet`` under ``### Bookmarked Substack Notes``.

    Same placement/dedup rules as ``insert_bookmarked_tweets_bullet``.
    Dedup keys are the Substack source URL and Readwise ids.
    """
    return _insert_heading_bullet(
        content, BOOKMARKED_SUBSTACK_NOTES_HEADER, bullet, keys
    )


def insert_book_highlights_bullet(
    content: str,
    bullet: str,
    keys: list[str] | None = None,
) -> tuple[str, str]:
    """Insert ``bullet`` under ``### Book highlights``. Returns (content, action).

    Sibling of ``insert_bookmarked_tweets_bullet``. Missing heading is
    created after the title header; an existing heading is reused.
    Dedup is the open URL only.
    """
    return _insert_heading_bullet(content, BOOK_HIGHLIGHTS_HEADER, bullet, keys)


def insert_article_highlights_bullet(
    content: str,
    bullet: str,
    keys: list[str] | None = None,
) -> tuple[str, str]:
    """Insert ``bullet`` under ``### Article highlights``. Returns (content, action).

    Sibling of ``insert_book_highlights_bullet``. Missing heading is
    created above the first title heading (after YAML); an existing
    heading is reused in place and is not relocated. Dedup is the open
    URL only. Books, tweets, and transcript highlights stay after-title.
    """
    return _insert_heading_bullet(
        content,
        ARTICLE_HIGHLIGHTS_HEADER,
        bullet,
        keys,
        placement="above_title",
    )


def insert_transcript_highlights_bullet(
    content: str,
    bullet: str,
    keys: list[str] | None = None,
) -> tuple[str, str]:
    """Insert ``bullet`` under ``### Transcript Highlights``.

    Same missing-heading placement as book/tweet highlights: after the
    title header. Article highlights use above-title instead. An existing
    heading is reused without moving it. No title heading falls back to
    after YAML. Dedup is the open URL only.
    """
    return _insert_heading_bullet(content, TRANSCRIPT_HIGHLIGHTS_HEADER, bullet, keys)


def _wikilink_from_note_stem(note_title: str) -> str | None:
    """Sanitize a Knowledge Hub filename stem for ``[[wikilink]]``.

    Keeps the stem as-named (so the link resolves to the KH file) and only
    strips characters that break Obsidian links: ``|``, ``#``, ``^``, ``]]``.
    Does not collapse internal whitespace.
    """
    cleaned = note_title.replace("]]", "")
    cleaned = re.sub(r"[|#^]", "", cleaned).strip()
    return cleaned or None


def standalone_wikilink_bullet(
    note_title: str,
    nested_lines: list[str] | None = None,
) -> tuple[str, list[str]] | None:
    """Standalone buffet line ``- [[stem]]`` with exact-line dedup keys.

    Keys are the first line only. Nested metadata (source/readwise/author)
    is optional and is not used as a dedup key. A later highlight line
    ``- [[stem]]: "quote" ([Link](https://readwise.io/open/{id}))`` must not match.
    """
    target = _wikilink_from_note_stem(note_title)
    if not target:
        return None
    first = f"- [[{target}]]"
    if not nested_lines:
        return first, [first]
    block = [first]
    for line in nested_lines:
        text = str(line).rstrip("\n")
        if text.strip():
            block.append(text)
    return "\n".join(block), [first]


def append_wikilink_to_journal_buffet(
    note_title: str,
    journal_date: str,
    dbx: dropbox.Dropbox | None = None,
    *,
    nested_lines: list[str] | None = None,
) -> dict:
    """Append ``- [[note_title]]`` to that journal day's Content Buffet.

    ``journal_date`` must be the same string written to KH YAML ``Journal``
    (e.g. ``Aug 22, 2026``). Missing journal files are skipped — never created
    and never raised to the caller. Dedup is exact-line on the standalone
    wikilink so highlight quote lines are not treated as the same entry.
    Optional ``nested_lines`` are written under the wikilink on first insert
    only; a same-day skip does not duplicate them.

    The first line is ``- [[Title]]`` or ``- [[Title by Author]]`` with a
    plain stem — never ``Title by [[Author]]``. Do not nest author wikilinks.
    """
    result: dict = {"success": True, "action": None, "error": None, "file_path": None}
    prepared = standalone_wikilink_bullet(note_title, nested_lines=nested_lines)
    if not prepared:
        logger.info("KH journal buffet skipped; empty wikilink target from %r", note_title)
        result["action"] = "ignored"
        return result

    bullet, keys = prepared
    target = _wikilink_from_note_stem(note_title) or note_title

    try:
        if dbx is None:
            dbx = _get_dropbox_client()
        journal_folder = _resolve_journal_folder(dbx)
        file_path = f"{journal_folder}/{journal_date}.md"
        result["file_path"] = file_path
        def apply(content: str) -> tuple[str | None, str]:
            updated, action = insert_content_buffet_bullet(
                content, bullet, keys, exact_line=True
            )
            if action == "skipped" or updated == content:
                return None, action
            return updated, action

        with lock_readwise_target(file_path):
            status, action, _updated = _rev_safe_update_with_retry(
                dbx,
                file_path,
                apply,
                defer={
                    "source": "readwise",
                    "kind": "journal_wikilink",
                    "payload_ref": target,
                    "target": file_path,
                    "payload": {"note_title": note_title, "journal_date": journal_date},
                },
            )
        if status == "missing":
            logger.warning(
                "KH journal buffet skipped; journal not found (will not create): %s",
                file_path,
            )
            result["action"] = "skipped_missing_journal"
            return result
        if status == "deferred":
            result["action"] = "deferred"
            return result
        if status == "error":
            result["action"] = "error"
            result["error"] = f"No Dropbox rev on download for {file_path}"
            return result
        result["action"] = action
        if status == "updated":
            logger.info("KH journal buffet %s path=%s title=%s", action, file_path, target)
        elif action == "skipped":
            logger.info("KH journal buffet skipped (duplicate) path=%s title=%s", file_path, target)
        return result
    except Exception as exc:
        logger.warning("KH journal buffet failed (KH save still succeeds): %s", exc)
        result["action"] = "error"
        result["error"] = str(exc)
        return result


def _resolve_journal_folder(dbx: dropbox.Dropbox) -> str:
    vault_path = os.getenv("DROPBOX_OBSIDIAN_VAULT_PATH")
    if not vault_path:
        raise EnvironmentError("DROPBOX_OBSIDIAN_VAULT_PATH not set")
    daily_folder = _find_folder_by_suffix(dbx, vault_path, "_Daily")
    return _find_folder_by_suffix(dbx, daily_folder, "_Journal")


def _empty_write_summary(selected: int = 0) -> dict:
    return {
        "selected": selected,
        "inserted": 0,
        "replaced": 0,
        "skipped": 0,
        "skipped_missing_journal": 0,
        "files_written": 0,
        "deferred": 0,
        "errors": [],
        "paths": [],
    }


def _resolve_knowledge_hub_folder(dbx: dropbox.Dropbox) -> str:
    """Knowledge Hub folder (``*_Knowledge-Hub``) via the share-link helper."""
    vault_path = os.getenv("DROPBOX_OBSIDIAN_VAULT_PATH")
    if not vault_path:
        raise EnvironmentError("DROPBOX_OBSIDIAN_VAULT_PATH not set")
    from services.obsidian.add_shared_link import _find_knowledge_hub_path

    return _find_knowledge_hub_path(dbx, vault_path)


def _hub_note_filename(stem: str) -> str:
    return _sanitize_note_filename(stem) + ".md"


def _tweet_page_filename(target: str) -> str:
    return _hub_note_filename(target)


def _tweet_people_wikilink(handle: str) -> str:
    """People target ``[[@{handle}]]`` — Readwise casing as-is, including ``@``.

    Do not lowercase, strip ``@``, or run the handle through a sanitizer
    that drops ``@``. ``_tweet_handle`` already returns the token without
    a leading ``@``.
    """
    return f"[[@{handle}]]"


def _people_list(value: object) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return [item for item in value if item is not None and str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


def _people_entry_has_handle(entry: object, handle: str) -> bool:
    """True when ``entry`` is already this handle (case-insensitive).

    ``[[@Handle]]``, ``@Handle``, and ``Handle`` all count as present.
    """
    text = str(entry).strip()
    if text.startswith("[[") and text.endswith("]]"):
        text = text[2:-2].strip()
    if "|" in text:
        text = text.split("|", 1)[0].strip()
    if text.startswith("@"):
        text = text[1:]
    return bool(text) and text.casefold() == handle.casefold()


def _ensure_tweet_page_people(content: str, handle: str) -> str:
    """Add ``[[@{handle}]]`` to YAML People when that handle is missing.

    Does not overwrite other People entries or clear the body. A matching
    ``[[@Handle]]`` / ``@Handle`` / ``Handle`` (case-insensitive) is left
    as-is so we do not duplicate.
    """
    from services.obsidian.add_shared_link import _extract_frontmatter, _rebuild_markdown

    people_link = _tweet_people_wikilink(handle)
    frontmatter, body = _extract_frontmatter(content)
    people = _people_list(frontmatter.get("People"))
    if any(_people_entry_has_handle(item, handle) for item in people):
        return content
    frontmatter["People"] = [*people, people_link]
    return _rebuild_markdown(frontmatter, body)


def _strip_yaml_scalar_quotes(text: str) -> str:
    stripped = text.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in {'"', "'"}:
        return stripped[1:-1].strip()
    return stripped


def _tweets_from_handle_label(label: str | None) -> str | None:
    """Handle from ``Tweets from @{handle}`` (title or filename). Casing kept."""
    text = _nonempty(label)
    if not text:
        return None
    if text.lower().endswith(".md"):
        text = text[:-3].strip()
    match = _TWEETS_FROM_AT_TITLE.match(text)
    if not match:
        return None
    handle = match.group(1).strip()
    handle = handle.lstrip("@").strip()
    return handle or None


def _tweet_x_profile_url(handle: str) -> str:
    """``https://x.com/{handle}`` — handle without ``@``."""
    return f"https://x.com/{handle.lstrip('@')}"


def _tweet_x_profile_yaml_line(handle: str) -> str:
    return f'X Profile: "{_tweet_x_profile_url(handle)}"'


def _handle_from_people_entry(entry: object) -> str | None:
    """Handle from a People / author value using ``_AUTHOR_HANDLE``."""
    text = str(entry).strip()
    if text.startswith("[[") and text.endswith("]]"):
        text = text[2:-2].strip()
        if "|" in text:
            text = text.split("|", 1)[0].strip()
    match = _AUTHOR_HANDLE.search(text)
    if match:
        return match.group(1)
    if text.startswith("@"):
        token = text[1:].strip()
        return token or None
    return None


def _handle_from_tweet_page(
    content: str,
    *,
    path: str | None = None,
    fallback: str | None = None,
) -> str | None:
    """Prefer title/filename casing, then author/URL helpers, then ``fallback``.

    Title ``Tweets from @InternetH0F`` keeps ``InternetH0F`` even when a
    source URL path is lowercased. Uses ``_tweet_handle`` /
    ``_twitter_handle_from_url`` / ``_AUTHOR_HANDLE`` for YAML author and URL.
    """
    from services.obsidian.add_shared_link import _extract_frontmatter

    frontmatter, _body = _extract_frontmatter(content)
    title = frontmatter.get("title")
    if isinstance(title, str):
        handle = _tweets_from_handle_label(_strip_yaml_scalar_quotes(title))
        if handle:
            return handle

    lines = content.split("\n")
    body_start = _frontmatter_body_start(lines)
    if body_start > 0:
        for line in lines[1 : body_start - 1]:
            match = _TITLE_KEY.match(line)
            if not match:
                continue
            raw = _strip_yaml_scalar_quotes(line.split(":", 1)[1])
            handle = _tweets_from_handle_label(raw)
            if handle:
                return handle

    if path:
        handle = _tweets_from_handle_label(path.rsplit("/", 1)[-1])
        if handle:
            return handle

    source_url = None
    for key in ("source_url", "URL", "url"):
        source_url = _http_url(frontmatter.get(key))
        if source_url:
            break
    book = {
        "title": title if isinstance(title, str) else None,
        "author": frontmatter.get("author"),
        "source_url": source_url,
        "category": "tweets",
    }
    handle = _tweet_handle(book) or _twitter_handle_from_url(source_url)
    if handle:
        return handle

    for item in _people_list(frontmatter.get("People")):
        handle = _handle_from_people_entry(item)
        if handle:
            return handle

    if fallback:
        token = fallback.lstrip("@").strip()
        return token or None
    return None


def _yaml_has_x_profile(yaml_lines: list[str]) -> bool:
    return any(_X_PROFILE_KEY.match(line) for line in yaml_lines)


def _is_yaml_block_continuation(line: str) -> bool:
    """True for indented YAML or a top-level list item (``yaml.dump`` style)."""
    if not line.strip():
        return False
    if line[0] in " \t":
        return True
    stripped = line.lstrip()
    return stripped.startswith("-")


def _people_block_insert_index(yaml_lines: list[str]) -> int | None:
    """Index immediately after the People block, or None if People is missing."""
    people_idx = None
    for index, line in enumerate(yaml_lines):
        if _PEOPLE_KEY.match(line):
            people_idx = index
            break
    if people_idx is None:
        return None
    after_colon = yaml_lines[people_idx].split(":", 1)[1].strip()
    if after_colon:
        return people_idx + 1
    index = people_idx + 1
    while index < len(yaml_lines) and _is_yaml_block_continuation(yaml_lines[index]):
        index += 1
    return index


def _title_block_insert_index(yaml_lines: list[str]) -> int:
    """Index after ``title``, else the start of YAML."""
    for index, line in enumerate(yaml_lines):
        if _TITLE_KEY.match(line):
            return index + 1
    return 0


def _ensure_tweet_page_x_profile(content: str, handle: str | None) -> str:
    """Insert ``X Profile`` after People when missing. Other YAML/body stay put.

    Surgical line insert — does not parse-and-dump YAML. Idempotent: an
    existing ``X Profile`` key is left unchanged (no duplicate).
    """
    token = (handle or "").lstrip("@").strip()
    if not token:
        return content
    lines = content.split("\n")
    body_start = _frontmatter_body_start(lines)
    if body_start <= 0:
        return content
    yaml_start = 1
    yaml_end = body_start - 1
    yaml_lines = lines[yaml_start:yaml_end]
    if _yaml_has_x_profile(yaml_lines):
        return content
    insert_at = _people_block_insert_index(yaml_lines)
    if insert_at is None:
        insert_at = _title_block_insert_index(yaml_lines)
    updated_yaml = (
        yaml_lines[:insert_at] + [_tweet_x_profile_yaml_line(token)] + yaml_lines[insert_at:]
    )
    return "\n".join(lines[:yaml_start] + updated_yaml + lines[yaml_end:])


def _new_tweet_page_markdown(title: str, bullet: str, handle: str) -> str:
    """Minimal handle page: YAML title + People + X Profile, H1, first bullet.

    People is a list of wikilinks, same shape share-link uses
    (``People: ["[[@handle]]"]`` / block list of ``[[name]]`` items).
    ``X Profile`` is a quoted ``https://x.com/{handle}`` (no ``@``).
    """
    people_link = _tweet_people_wikilink(handle)
    profile_handle = handle.lstrip("@")
    return (
        f"---\n"
        f'title: "{title}"\n'
        f"People:\n"
        f'  - "{people_link}"\n'
        f"{_tweet_x_profile_yaml_line(profile_handle)}\n"
        f"---\n"
        f"\n"
        f"# {title}\n"
        f"\n"
        f"{BOOKMARKED_TWEETS_HEADER}\n"
        f"{bullet}\n"
    )


def _find_hub_note_by_filename(
    dbx: dropbox.Dropbox,
    hub_path: str,
    filename: str,
) -> str | None:
    """Case-insensitive filename match in the Knowledge Hub folder (non-recursive).

    Share-link lookup is a constructed path; Dropbox path reads are
    case-insensitive. This scan covers an existing file whose displayed
    casing differs. ``entries`` must be a real list so MagicMock clients
    used in journal-only tests do not iterate forever.
    """
    want = filename.casefold()
    result = dbx.files_list_folder(hub_path)
    while True:
        entries = getattr(result, "entries", None)
        if not isinstance(entries, (list, tuple)):
            return None
        for entry in entries:
            name = getattr(entry, "name", None)
            if not isinstance(name, str) or name.casefold() != want:
                continue
            path = getattr(entry, "path_display", None) or getattr(entry, "path_lower", None)
            if path:
                return path
        if getattr(result, "has_more", False) is not True:
            break
        result = dbx.files_list_folder_continue(result.cursor)
    return None


def _download_hub_note(
    dbx: dropbox.Dropbox,
    hub_path: str,
    filename: str,
) -> _DownloadedNote | None:
    """Return an existing Knowledge Hub note (path, content, rev), or None."""
    constructed = f"{hub_path}/{filename}"
    try:
        return _download_text_with_rev(dbx, constructed)
    except FileNotFoundError:
        pass
    except ValueError:
        logger.error(
            "No Dropbox rev on download for %s; skipping KH note write.",
            constructed,
        )
        return None
    alt = _find_hub_note_by_filename(dbx, hub_path, filename)
    if not alt:
        return None
    try:
        return _download_text_with_rev(dbx, alt)
    except FileNotFoundError:
        return None
    except ValueError:
        logger.error(
            "No Dropbox rev on download for %s; skipping KH note write.",
            alt,
        )
        return None


def _download_tweet_page(
    dbx: dropbox.Dropbox,
    hub_path: str,
    filename: str,
) -> _DownloadedNote | None:
    """Return an existing handle page (path, content, rev), or None."""
    return _download_hub_note(dbx, hub_path, filename)


def _strip_tracking_query(url: str) -> str:
    """Drop share/tracking query keys such as ``si=`` / ``is=``. Keep the rest."""
    return strip_tracking_query(url) if _nonempty(url) else ""


def readwise_target_identity(
    payload: dict,
    *,
    book: dict | None = None,
    dropbox_target: str | None = None,
) -> str:
    """Stable lock identity: normalized page URL, else Dropbox target path.

    Highlight webhooks often omit ``source_url`` until the book lookup;
    documents prefer ``source_url`` / YouTube / Reader permalink. Tracking
    query keys are stripped so share links and Reader saves collide.
    """
    url = _identity_url(payload, book=book)
    if url:
        normalized = normalize_knowledge_hub_url(url)
        if normalized:
            return normalized
    target = _nonempty(dropbox_target)
    if target:
        return target
    event = _nonempty(payload.get("event_type")) or "readwise"
    event_id = payload.get("id")
    if event_id is not None and event_id != "":
        return f"event:{event}:{event_id}"
    return f"event:{event}"


def _identity_url(payload: dict, *, book: dict | None = None) -> str | None:
    """Page URL used as the KH lock / debounce identity. Never a highlight open URL."""
    if is_document_event(payload):
        page = document_page_url(payload)
        return _youtube_url_for_document(payload, page) or page

    candidates = [
        _http_url(payload.get("source_url")),
        _http_url((book or {}).get("source_url")) if book else None,
        _youtube_url_for_document(book or {}, _http_url((book or {}).get("source_url")))
        if book
        else None,
        _youtube_url_for_document(payload, _http_url(payload.get("source_url"))),
    ]
    for href in candidates:
        if href and "readwise.io/open/" not in href:
            return href
    if book is None and is_highlight_event(payload):
        resolved = _resolve_highlight_book(payload)
        if resolved:
            return _identity_url(payload, book=resolved)
    return None


def _hub_filename_stem(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    return name[:-3] if name.endswith(".md") else name


def _title_only_hub_stems(*titles: str | None) -> list[str]:
    """Distinct sanitized title-only stems (no `` by Author`` / `` by Channel``)."""
    stems: list[str] = []
    seen: set[str] = set()
    for title in titles:
        stem = knowledge_hub_note_stem(title)
        if not stem:
            continue
        key = stem.casefold()
        if key in seen:
            continue
        seen.add(key)
        stems.append(stem)
    return stems


def _frontmatter_book_id(frontmatter: dict) -> str:
    return str(frontmatter.get("readwise_book_id") or "").strip()


def _yaml_ids_equivalent(want: str, have: str) -> bool:
    return bool(want) and bool(have) and want == have


def _is_numeric_readwise_id(value: str) -> bool:
    """True for a Readwise book id (digits only), not a Reader document id."""
    return bool(value) and value.isdigit()


def _readwise_ids_same_kind(want: str, have: str) -> bool:
    """True when both ids are numeric book ids or both are Reader document ids."""
    if not want or not have:
        return False
    return _is_numeric_readwise_id(want) == _is_numeric_readwise_id(have)


def _twitter_url_path_key(url: str) -> str | None:
    """Host + path identity for an X/Twitter URL. Query and trailing slash ignored."""
    if not _twitter_host(url):
        return None
    path = urlparse(url).path.rstrip("/").lower()
    if not path:
        return None
    return f"x.com{path}"


def _urls_equivalent(want_url: str | None, note_url: str | None) -> bool:
    """True when two KH URLs name the same page (YouTube video id counts)."""
    if not want_url or not note_url:
        return False
    if want_url.rstrip("/") == note_url.rstrip("/"):
        return True
    if _strip_tracking_query(want_url).rstrip("/") == _strip_tracking_query(
        note_url
    ).rstrip("/"):
        return True
    want_twitter = _twitter_url_path_key(want_url)
    have_twitter = _twitter_url_path_key(note_url)
    if want_twitter and have_twitter and want_twitter == have_twitter:
        return True
    want_substack = canonical_substack_note_url(want_url)
    have_substack = canonical_substack_note_url(note_url)
    if want_substack and have_substack and want_substack.casefold() == have_substack.casefold():
        return True
    from services.obsidian.add_youtube_link import _extract_video_id, is_valid_youtube_url

    if is_valid_youtube_url(want_url) and is_valid_youtube_url(note_url):
        want_video = _extract_video_id(want_url)
        have_video = _extract_video_id(note_url)
        return bool(want_video and have_video and want_video == have_video)
    from services.obsidian.add_spotify_episode import (
        extract_spotify_episode_id,
        is_valid_spotify_episode_url,
    )

    if is_valid_spotify_episode_url(want_url) and is_valid_spotify_episode_url(note_url):
        want_episode = extract_spotify_episode_id(want_url)
        have_episode = extract_spotify_episode_id(note_url)
        return bool(want_episode and have_episode and want_episode == have_episode)
    return False


def _note_identity_conflicts(
    content: str,
    *,
    url: str | None = None,
    readwise_id: str | None = None,
    readwise_book_id: str | None = None,
) -> bool:
    """True when YAML names a *different* URL / same-kind readwise id / book id.

    Matching ``readwise_book_id`` or URL is the same document and clears a
    ``readwise_id`` kind mismatch (Reader document id vs numeric book id).
    ``readwise_id`` is compared only when both values are the same kind.
    A note with no identity fields does not conflict (legacy name match).
    """
    from services.obsidian.add_shared_link import _extract_frontmatter

    frontmatter, _body = _extract_frontmatter(content)
    want_id = str(readwise_id).strip() if readwise_id is not None else ""
    have_id = str(frontmatter.get("readwise_id") or "").strip()
    want_book = str(readwise_book_id).strip() if readwise_book_id is not None else ""
    have_book = _frontmatter_book_id(frontmatter)
    if want_book and have_book and want_book == have_book:
        return False
    note_url = _http_url(frontmatter.get("URL") or frontmatter.get("url"))
    want_url = _http_url(url) or _nonempty(url)
    if _urls_equivalent(want_url, note_url):
        return False
    if want_book and have_book and want_book != have_book:
        return True
    if (
        want_id
        and have_id
        and want_id != have_id
        and _readwise_ids_same_kind(want_id, have_id)
    ):
        return True
    if want_url and note_url:
        return True
    return False


def _note_matches_identity(
    content: str,
    *,
    url: str | None = None,
    readwise_id: str | None = None,
    readwise_book_id: str | None = None,
    title_only_stems: list[str] | None = None,
    path: str | None = None,
) -> bool:
    """True when KH YAML ``URL`` / ``readwise_id`` / ``readwise_book_id`` matches.

    YouTube URLs compare by video id (tracking query is ignored). A title-only
    filename match is allowed only when YAML does not name a different video,
    URL, ``readwise_id``, or ``readwise_book_id``. Hits that merely share a
    title word are rejected. Legacy notes without ``readwise_book_id`` match
    by URL.
    """
    from services.obsidian.add_shared_link import _extract_frontmatter

    frontmatter, _body = _extract_frontmatter(content)
    want_id = str(readwise_id).strip() if readwise_id is not None else ""
    have_id = str(frontmatter.get("readwise_id") or "").strip()
    want_book = str(readwise_book_id).strip() if readwise_book_id is not None else ""
    have_book = _frontmatter_book_id(frontmatter)
    if _yaml_ids_equivalent(want_book, have_book):
        return True
    if _yaml_ids_equivalent(want_id, have_id):
        return True
    note_url = _http_url(frontmatter.get("URL") or frontmatter.get("url"))
    want_url = _http_url(url) or _nonempty(url)
    if _urls_equivalent(want_url, note_url):
        return True
    if _note_identity_conflicts(
        content,
        url=url,
        readwise_id=readwise_id,
        readwise_book_id=readwise_book_id,
    ):
        return False
    if path and title_only_stems:
        file_stem = _hub_filename_stem(path)
        if any(file_stem == stem for stem in title_only_stems):
            return True
    return False


# Dropbox search_v2 rejects queries shorter than 3 characters.
_IDENTITY_SEARCH_MIN_LEN = 3
_IDENTITY_SEARCH_MAX_RESULTS = 25


def _identity_search_terms(
    *,
    url: str | None = None,
    readwise_id: str | None = None,
    readwise_book_id: str | None = None,
    title_only_stems: list[str] | None = None,
) -> list[tuple[str, str]]:
    """Distinctive KH search queries: ``(kind, query)``. Never file bodies."""
    terms: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(kind: str, value: object) -> None:
        text = _nonempty(value)
        if not text or len(text) < _IDENTITY_SEARCH_MIN_LEN or text in seen:
            return
        seen.add(text)
        terms.append((kind, text))

    href = _http_url(url) or _nonempty(url)
    if href:
        stripped = _strip_tracking_query(href) or href
        add("url", stripped)
        twitter_key = _twitter_url_path_key(href)
        if twitter_key:
            add("url", twitter_key)
        from services.obsidian.add_youtube_link import _extract_video_id, is_valid_youtube_url

        if is_valid_youtube_url(stripped):
            video_id = _extract_video_id(stripped)
            if video_id:
                add("watch_v", f"watch?v={video_id}")
                add("video_id", video_id)
        from services.obsidian.add_spotify_episode import (
            canonical_spotify_episode_url,
            extract_spotify_episode_id,
            is_valid_spotify_episode_url,
        )

        if is_valid_spotify_episode_url(stripped):
            episode_id = extract_spotify_episode_id(stripped)
            if episode_id:
                add("url", canonical_spotify_episode_url(stripped) or stripped)
                add("episode_id", episode_id)
    add("readwise_book_id", readwise_book_id)
    add("readwise_id", readwise_id)
    for stem in title_only_stems or []:
        add("title", stem)
    return terms


def _try_constructed_hub_note(
    dbx: dropbox.Dropbox,
    hub_path: str,
    filename: str,
) -> tuple[str, str] | None:
    """Download ``hub_path/filename`` only. No folder listing on miss."""
    constructed = f"{hub_path}/{filename}"
    try:
        return constructed, _get_file_content(dbx, constructed)
    except FileNotFoundError:
        return None


def _search_match_md_path(match) -> str | None:
    """Markdown path from a ``files_search_v2`` hit. None if not a usable .md."""
    metadata = getattr(match, "metadata", None)
    if metadata is None:
        return None
    file_meta = None
    getter = getattr(metadata, "get_metadata", None)
    if callable(getter):
        try:
            file_meta = getter()
        except Exception:
            file_meta = None
    if file_meta is None:
        file_meta = getattr(metadata, "metadata", None) or metadata
    path = getattr(file_meta, "path_display", None) or getattr(file_meta, "path_lower", None)
    if not isinstance(path, str) or not path:
        return None
    name = getattr(file_meta, "name", None)
    if not isinstance(name, str) or not name:
        name = path.rsplit("/", 1)[-1]
    if not name.endswith(".md"):
        return None
    return path


def _hub_identity_search_options(hub_path: str):
    return dropbox.files.SearchOptions(
        path=hub_path,
        max_results=_IDENTITY_SEARCH_MAX_RESULTS,
        filename_only=False,
        file_extensions=["md"],
    )


def _search_hub_identity_paths(
    dbx: dropbox.Dropbox,
    hub_path: str,
    terms: list[tuple[str, str]],
) -> list[str]:
    """Unique markdown paths from KH-scoped content search.

    Miss or API error → empty list. Never list-folder or download the hub.
    Logs hit counts only — never file bodies.
    """
    paths: list[str] = []
    seen: set[str] = set()
    options = _hub_identity_search_options(hub_path)
    error_count = 0

    for kind, query in terms:
        query_hits = 0
        try:
            result = dbx.files_search_v2(query, options=options)
            while True:
                matches = getattr(result, "matches", None)
                if not isinstance(matches, (list, tuple)):
                    break
                for match in matches:
                    path = _search_match_md_path(match)
                    if not path:
                        continue
                    key = path.casefold()
                    if key in seen:
                        continue
                    seen.add(key)
                    paths.append(path)
                    query_hits += 1
                if getattr(result, "has_more", False) is not True:
                    break
                cursor = getattr(result, "cursor", None)
                if not cursor:
                    break
                result = dbx.files_search_continue_v2(cursor)
        except Exception as exc:
            error_count += 1
            logger.warning(
                "KH identity search kind=%s failed (%s); treating query as miss",
                kind,
                type(exc).__name__,
            )
            continue
        logger.info("KH identity search kind=%s hits=%s", kind, query_hits)

    logger.info(
        "KH identity search queries=%s unique_hits=%s errors=%s",
        len(terms),
        len(paths),
        error_count,
    )
    return paths


def _constructed_note_if_identity_ok(
    dbx: dropbox.Dropbox,
    hub_path: str,
    filename: str,
    *,
    url: str | None = None,
    readwise_id: str | None = None,
    readwise_book_id: str | None = None,
    title_only_stems: list[str] | None = None,
) -> tuple[str, str] | None:
    """Constructed-path hit, or None when missing or YAML identity conflicts.

    A name-only file whose URL / id differs is never reused. A legacy note
    with no URL / id is still a hit. When the caller supplied identity
    fields, a matching URL / book_id / readwise_id also counts.
    """
    existing = _try_constructed_hub_note(dbx, hub_path, filename)
    if not existing:
        return None
    path, content = existing
    if not (url or readwise_id or readwise_book_id):
        return existing
    if _note_matches_identity(
        content,
        url=url,
        readwise_id=readwise_id,
        readwise_book_id=readwise_book_id,
        title_only_stems=title_only_stems,
        path=path,
    ):
        return existing
    if _note_identity_conflicts(
        content,
        url=url,
        readwise_id=readwise_id,
        readwise_book_id=readwise_book_id,
    ):
        return None
    return existing


def find_hub_note_by_identity(
    dbx: dropbox.Dropbox,
    hub_path: str,
    *,
    stem: str | None = None,
    title: str | None = None,
    titles: list[str] | None = None,
    url: str | None = None,
    readwise_id: str | None = None,
    readwise_book_id: str | None = None,
) -> tuple[str, str] | None:
    """Find a Knowledge Hub note by stem, title-only stem, then identity search.

    Order: exact ``stem`` filename (Title by Author / Channel), then sanitized
    title-only filename (no `` by Author`` / `` by Channel`` suffix), then
    ``files_search_v2`` on stripped URL, ``watch?v=VIDEOID``, video id,
    ``readwise_book_id``, ``readwise_id``, and the title-only string.
    Constructed-path hits whose YAML URL / id belongs to a different
    document are skipped. Downloads only search hits and confirms YAML
    video id / ``readwise_id`` / ``readwise_book_id`` / title-only filename.
    Search miss or error means no existing note — never list-folder +
    download-all. Does not create, rename, or merge files.
    """
    title_only_stems = _title_only_hub_stems(title, *(titles or []))
    if stem:
        existing = _constructed_note_if_identity_ok(
            dbx,
            hub_path,
            _hub_note_filename(stem),
            url=url,
            readwise_id=readwise_id,
            readwise_book_id=readwise_book_id,
            title_only_stems=title_only_stems,
        )
        if existing:
            return existing
    for title_only in title_only_stems:
        if stem and title_only == stem:
            continue
        existing = _constructed_note_if_identity_ok(
            dbx,
            hub_path,
            _hub_note_filename(title_only),
            url=url,
            readwise_id=readwise_id,
            readwise_book_id=readwise_book_id,
            title_only_stems=title_only_stems,
        )
        if existing:
            return existing
    terms = _identity_search_terms(
        url=url,
        readwise_id=readwise_id,
        readwise_book_id=readwise_book_id,
        title_only_stems=title_only_stems,
    )
    if not terms:
        return None

    hits = _search_hub_identity_paths(dbx, hub_path, terms)
    downloaded = 0
    for path in hits:
        try:
            content = _get_file_content(dbx, path)
        except Exception as exc:
            logger.warning(
                "KH identity search download failed name=%s (%s)",
                path.rsplit("/", 1)[-1],
                type(exc).__name__,
            )
            continue
        downloaded += 1
        if _note_matches_identity(
            content,
            url=url,
            readwise_id=readwise_id,
            readwise_book_id=readwise_book_id,
            title_only_stems=title_only_stems,
            path=path,
        ):
            logger.info(
                "KH identity search unique_hits=%s downloaded=%s match=1",
                len(hits),
                downloaded,
            )
            return path, content
    logger.info(
        "KH identity search unique_hits=%s downloaded=%s match=0",
        len(hits),
        downloaded,
    )
    return None


def remember_hub_path_for_book_id(book_id: str | None, path_display: str | None) -> None:
    """Cache ``book_id → path_display`` after a successful KH write."""
    if not book_id or not path_display:
        return
    set_hub_path_for_book_id(str(book_id).strip(), path_display)


def _url_path_slug(url: str | None) -> str | None:
    href = _http_url(url) or _nonempty(url)
    if not href:
        return None
    parsed = urlparse(href)
    segment = (parsed.path or "").rstrip("/").split("/")[-1]
    if not segment:
        return None
    if "." in segment and not segment.startswith("."):
        segment = segment.rsplit(".", 1)[0]
    return knowledge_hub_note_stem(segment)


def _disambiguation_suffixes(
    title: str | None,
    readable_title: str | None,
    url: str | None,
) -> list[str]:
    """Subtitle / ``Part N`` first, then the URL slug, then ``Part 2+``."""
    suffixes: list[str] = []
    seen: set[str] = set()

    def add(value: str | None) -> None:
        text = _nonempty(value)
        if not text:
            return
        key = text.casefold()
        if key in seen:
            return
        seen.add(key)
        suffixes.append(text)

    source = _nonempty(readable_title) or _nonempty(title) or ""
    part = _PART_SUFFIX.search(source)
    if part:
        add(part.group(1).strip())
    for sep in (":", " — ", " – ", " - "):
        if sep in source:
            add(source.rsplit(sep, 1)[-1].strip())
            break
    add(_url_path_slug(url))
    for index in range(2, 10):
        add(f"Part {index}")
    return suffixes


def _disambiguate_hub_stem(
    dbx: dropbox.Dropbox,
    hub_path: str,
    stem: str,
    *,
    title: str | None,
    readable_title: str | None,
    url: str | None,
    readwise_id: str | None,
    readwise_book_id: str | None,
) -> str:
    """Append subtitle / Part N / URL slug when ``stem`` belongs to another doc."""
    for suffix in _disambiguation_suffixes(title, readable_title, url):
        candidate = knowledge_hub_note_stem(f"{stem} {suffix}")
        if not candidate or candidate.casefold() == stem.casefold():
            continue
        existing = _try_constructed_hub_note(
            dbx, hub_path, _hub_note_filename(candidate)
        )
        if existing is None:
            return candidate
        path, content = existing
        if _note_matches_identity(
            content,
            url=url,
            readwise_id=readwise_id,
            readwise_book_id=readwise_book_id,
            path=path,
        ):
            return candidate
        if _note_identity_conflicts(
            content,
            url=url,
            readwise_id=readwise_id,
            readwise_book_id=readwise_book_id,
        ):
            continue
        return candidate
    tail = readwise_book_id or _url_path_slug(url) or "note"
    return knowledge_hub_note_stem(f"{stem} {tail}") or stem


class ResolvedHubNote:
    """KH stem plus existing ``path_display`` when the note already exists."""

    __slots__ = ("stem", "path", "content")

    def __init__(
        self,
        stem: str,
        path: str | None = None,
        content: str | None = None,
    ):
        self.stem = stem
        self.path = path
        self.content = content


def resolve_readwise_hub_note(
    dbx: dropbox.Dropbox,
    hub_path: str,
    *,
    stem: str | None,
    url: str | None = None,
    readwise_id: str | None = None,
    readwise_book_id: str | None = None,
    title: str | None = None,
    readable_title: str | None = None,
    titles: list[str] | None = None,
    pending: dict[str, str] | None = None,
) -> ResolvedHubNote | None:
    """Resolve the KH note for a Readwise document or highlight.

    Order: Redis ``book_id → path_display``, then Dropbox search by
    ``readwise_book_id`` / URL (PR 186), then a name match that does not
    belong to a different document. A colliding stem is disambiguated
    (subtitle / Part N / URL slug) instead of appending to the wrong note.
    """
    if not stem:
        return None
    book_key = str(readwise_book_id).strip() if readwise_book_id else ""
    identity = book_key or (_http_url(url) or _nonempty(url) or "")
    extra_titles = [value for value in (title, readable_title, *(titles or [])) if value]

    if book_key:
        mapped = get_hub_path_for_book_id(book_key)
        if mapped:
            try:
                content = _get_file_content(dbx, mapped)
            except FileNotFoundError:
                content = None
            except Exception:
                logger.warning(
                    "KH Redis book path download failed book_id=%s", book_key
                )
                content = None
            if content and (
                _note_matches_identity(
                    content,
                    url=url,
                    readwise_id=readwise_id,
                    readwise_book_id=book_key,
                    path=mapped,
                )
                or not _note_identity_conflicts(
                    content,
                    url=url,
                    readwise_id=readwise_id,
                    readwise_book_id=book_key,
                )
            ):
                return ResolvedHubNote(
                    _hub_filename_stem(mapped), mapped, content
                )

    search_terms = _identity_search_terms(
        url=url,
        readwise_id=readwise_id,
        readwise_book_id=book_key or None,
    )
    if search_terms:
        for path in _search_hub_identity_paths(dbx, hub_path, search_terms):
            try:
                content = _get_file_content(dbx, path)
            except Exception:
                continue
            if _note_matches_identity(
                content,
                url=url,
                readwise_id=readwise_id,
                readwise_book_id=book_key or None,
                path=path,
            ):
                remember_hub_path_for_book_id(book_key or None, path)
                return ResolvedHubNote(_hub_filename_stem(path), path, content)

    found = find_hub_note_by_identity(
        dbx,
        hub_path,
        stem=stem,
        title=title,
        titles=extra_titles,
        url=url,
        readwise_id=readwise_id,
        readwise_book_id=book_key or None,
    )
    if found:
        path, content = found
        if not _note_identity_conflicts(
            content,
            url=url,
            readwise_id=readwise_id,
            readwise_book_id=book_key or None,
        ):
            remember_hub_path_for_book_id(book_key or None, path)
            return ResolvedHubNote(_hub_filename_stem(path), path, content)

    pending_owner = (pending or {}).get(stem.casefold())
    constructed = _try_constructed_hub_note(dbx, hub_path, _hub_note_filename(stem))
    taken = False
    if constructed and _note_identity_conflicts(
        constructed[1],
        url=url,
        readwise_id=readwise_id,
        readwise_book_id=book_key or None,
    ):
        taken = True
    if pending_owner and identity and pending_owner != identity:
        taken = True
    if taken:
        stem = _disambiguate_hub_stem(
            dbx,
            hub_path,
            stem,
            title=title,
            readable_title=readable_title,
            url=url,
            readwise_id=readwise_id,
            readwise_book_id=book_key or None,
        )
    return ResolvedHubNote(stem)


def _candidate_hub_stem(payload: dict, book: dict | None) -> str | None:
    """Preferred Title-by-Author stem before identity resolve."""
    if _is_tweet_book(book) or is_substack_note_payload(payload, book):
        return None
    title = _nonempty((book or {}).get("title")) or _nonempty(payload.get("title"))
    readable = _payload_readable_title(payload, book)
    if _is_book_highlight(book) or _is_article_highlight(book, payload):
        return reader_knowledge_hub_note_stem(
            title,
            _reader_author(book or {}) or _reader_author(payload),
            readable_title=readable,
        )
    return reader_knowledge_hub_note_stem(
        title,
        _reader_author(book or {}) or _reader_author(payload),
        readable_title=readable,
    )


def _resolved_hub_for_payload(
    dbx: dropbox.Dropbox,
    hub_path: str,
    payload: dict,
    book: dict | None,
    *,
    pending: dict[str, str] | None = None,
) -> ResolvedHubNote | None:
    """Reuse an attached resolve, else look up by book_id / URL."""
    attached_stem = _nonempty(payload.get(_RESOLVED_STEM_KEY))
    attached_path = _nonempty(payload.get(_RESOLVED_PATH_KEY))
    if attached_stem:
        return ResolvedHubNote(attached_stem, attached_path)
    stem = _candidate_hub_stem(payload, book)
    if not stem:
        return None
    return resolve_readwise_hub_note(
        dbx,
        hub_path,
        stem=stem,
        url=_identity_url(payload, book=book),
        readwise_id=(
            _reader_document_id(payload) if is_document_event(payload) else None
        ),
        readwise_book_id=_payload_book_id(payload, book),
        title=_nonempty((book or {}).get("title")) or _nonempty(payload.get("title")),
        readable_title=_payload_readable_title(payload, book),
        pending=pending,
    )


def _mark_x_article_if_existing_hub_note(
    dbx: dropbox.Dropbox,
    hub_path: str,
    payload: dict,
    book: dict | None,
) -> bool:
    """Treat an x.com tweet book as an article when a KH note already matches.

    Existing-note URL identity is the main X Article signal. ``@handle on
    twitter`` authors stay on the tweet path. Returns True when the book
    was reclassified.
    """
    if not book or not _twitter_host(
        book.get("source_url") or payload.get("source_url")
    ):
        return False
    if _author_has_tweet_handle(book.get("author") or payload.get("author")):
        return False
    stem = reader_knowledge_hub_note_stem(
        _nonempty(book.get("title")) or _nonempty(payload.get("title")),
        _reader_author(book) or _reader_author(payload),
        readable_title=_payload_readable_title(payload, book),
    )
    if not stem:
        return False
    resolved = resolve_readwise_hub_note(
        dbx,
        hub_path,
        stem=stem,
        url=_identity_url(payload, book=book),
        readwise_book_id=_payload_book_id(payload, book),
        title=_nonempty(book.get("title")) or _nonempty(payload.get("title")),
        readable_title=_payload_readable_title(payload, book),
    )
    if not resolved or not resolved.path:
        return False
    payload[_X_ARTICLE_KEY] = True
    book[_X_ARTICLE_KEY] = True
    payload[_RESOLVED_STEM_KEY] = resolved.stem
    payload[_RESOLVED_PATH_KEY] = resolved.path
    return True


def _attach_resolved_hub_notes(
    dbx: dropbox.Dropbox,
    hub_path: str,
    payloads: list[dict],
) -> None:
    """Set ``_kh_resolved_stem`` / path so journal wikilinks match the KH note."""
    pending: dict[str, str] = {}
    for payload in payloads:
        if not is_highlight_event(payload):
            continue
        book = _resolve_highlight_book(payload)
        if is_substack_note_payload(payload, book):
            continue
        if _is_tweet_book(book):
            if not _mark_x_article_if_existing_hub_note(dbx, hub_path, payload, book):
                continue
            book = _resolve_highlight_book(payload)
        resolved = _resolved_hub_for_payload(
            dbx, hub_path, payload, book, pending=pending
        )
        if not resolved:
            continue
        payload[_RESOLVED_STEM_KEY] = resolved.stem
        if resolved.path:
            payload[_RESOLVED_PATH_KEY] = resolved.path
        identity = _payload_book_id(payload, book) or (
            _identity_url(payload, book=book) or ""
        )
        if identity:
            pending[resolved.stem.casefold()] = identity


def _append_tweet_page(
    dbx: dropbox.Dropbox,
    payload: dict,
    hub_path: str,
) -> str | None:
    """Create or append one tweet bookmark on the handle's Knowledge Hub note.

    Tweets only — gated on ``_is_tweet_book`` and ``_tweet_handle``. Returns
    the Dropbox action (``created``, ``inserted``, ``replaced``, ``skipped``)
    or None when this highlight is not a tweet with a handle.
    """
    book = _resolve_highlight_book(payload)
    handle = _tweet_handle(book)
    if not _is_tweet_book(book) or not handle:
        return None
    target = _tweet_wikilink_target(book)
    if not target:
        return None
    bullet = _format_tweet_page_bullet(payload, book)
    if not bullet:
        return None
    keys = dedup_keys(payload)
    filename = _tweet_page_filename(target)
    file_path = f"{hub_path}/{filename}"
    with lock_readwise_target(
        readwise_target_identity(payload, book=book, dropbox_target=file_path)
    ):
        existing = _download_tweet_page(dbx, hub_path, filename)
        if existing is None:
            markdown = _new_tweet_page_markdown(target, bullet, handle)
            if not _rev_safe_create(
                dbx,
                file_path,
                markdown,
                defer=_readwise_defer_spec(payload, file_path, "kh_tweet"),
            ):
                return "deferred"
            logger.info("Tweet page created path=%s", file_path)
            return "created"

        def apply(content: str) -> tuple[str | None, str]:
            updated, action = insert_bookmarked_tweets_bullet(content, bullet, keys)
            updated = _ensure_tweet_page_people(updated, handle)
            profile_handle = _handle_from_tweet_page(
                updated, path=existing.path, fallback=handle
            )
            updated = _ensure_tweet_page_x_profile(updated, profile_handle or handle)
            if updated == content:
                return None, action
            return updated, action

        status, action, _updated = _rev_safe_update_with_retry(
            dbx,
            existing.path,
            apply,
            downloaded=existing,
            defer=_readwise_defer_spec(payload, existing.path, "kh_tweet"),
        )
        if status == "deferred":
            return "deferred"
        if status == "updated":
            if action == "skipped":
                logger.info("Tweet page yaml backfill path=%s", existing.path)
            else:
                logger.info("Tweet page %s path=%s", action, existing.path)
        elif action == "skipped":
            logger.info("Tweet page skipped (duplicate) path=%s", existing.path)
        return action


def _append_tweet_pages_after_journal(
    dbx: dropbox.Dropbox,
    payloads: list[dict],
) -> None:
    """Best-effort handle-page writes after a successful highlight journal pass.

    ``readwise.highlight.created`` only (the same ``format_readwise_bullet``
    writer the journal tweet line uses). Gated on ``_is_tweet_book`` and
    ``_tweet_handle`` — articles, books, Reader docs, and other highlights
    stay journal-only (no page create, no ``### Bookmarked Tweets``, no
    append). Not used for Reader ``*_document.created``, share-link,
    YouTube, or Raindrop. Resolves the Knowledge Hub folder only when the
    payload is a tweet with a handle. Failures are logged and never raised
    — the journal write already happened.
    """
    hub_path: str | None = None
    for payload in payloads:
        if not is_highlight_event(payload):
            continue
        book = _resolve_highlight_book(payload)
        if not _is_tweet_book(book) or not _tweet_handle(book):
            continue
        try:
            if hub_path is None:
                hub_path = _resolve_knowledge_hub_folder(dbx)
            _append_tweet_page(dbx, payload, hub_path)
        except Exception:
            logger.exception(
                "Tweet page write failed; journal write kept (highlight %s)",
                payload.get("id"),
            )


def _substack_journal_link(payload: dict, book: dict | None = None) -> str | None:
    """Prefer a Readwise permalink, else the canonical Substack URL."""
    if is_highlight_event(payload):
        return _highlight_permalink(payload) or source_url_from_payload(payload, book)
    return _reader_personal_url(payload) or source_url_from_payload(payload, book)


def _format_substack_journal_bullet(
    payload: dict,
    book: dict | None = None,
) -> str | None:
    """Journal buffet line for a Substack note (document or later highlight)."""
    titles = attach_substack_titles(payload, book)
    if not titles:
        return None
    return format_substack_journal_bullet(
        titles, _substack_journal_link(payload, book)
    )


def _yaml_has_substack_profile(yaml_lines: list[str]) -> bool:
    return any(_SUBSTACK_PROFILE_KEY.match(line) for line in yaml_lines)


def _substack_profile_yaml_line(handle: str) -> str:
    return f'Substack Profile: "{substack_profile_url(handle)}"'


def _people_entry_has_name(entry: object, name: str) -> bool:
    text = str(entry).strip()
    if text.startswith("[[") and text.endswith("]]"):
        text = text[2:-2].strip()
    if "|" in text:
        text = text.split("|", 1)[0].strip()
    return bool(text) and text.casefold() == name.casefold()


def _ensure_substack_page_people(content: str, author: str) -> str:
    """Add ``[[{author}]]`` to YAML People when that name is missing."""
    from services.obsidian.add_shared_link import _extract_frontmatter, _rebuild_markdown

    people_link = f"[[{author}]]"
    frontmatter, body = _extract_frontmatter(content)
    people = _people_list(frontmatter.get("People"))
    if any(_people_entry_has_name(item, author) for item in people):
        return content
    frontmatter["People"] = [*people, people_link]
    return _rebuild_markdown(frontmatter, body)


def _ensure_substack_page_profile(content: str, handle: str | None) -> str:
    """Insert ``Substack Profile`` after People when missing."""
    token = (handle or "").lstrip("@").strip()
    if not token:
        return content
    lines = content.split("\n")
    body_start = _frontmatter_body_start(lines)
    if body_start <= 0:
        return content
    yaml_start = 1
    yaml_end = body_start - 1
    yaml_lines = lines[yaml_start:yaml_end]
    if _yaml_has_substack_profile(yaml_lines):
        return content
    insert_at = _people_block_insert_index(yaml_lines)
    if insert_at is None:
        insert_at = _title_block_insert_index(yaml_lines)
    updated_yaml = (
        yaml_lines[:insert_at]
        + [_substack_profile_yaml_line(token)]
        + yaml_lines[insert_at:]
    )
    return "\n".join(lines[:yaml_start] + updated_yaml + lines[yaml_end:])


def _append_substack_note_page(
    dbx: dropbox.Dropbox,
    payload: dict,
    hub_path: str,
    book: dict | None = None,
) -> str | None:
    """Create or append one Substack note on the author's Knowledge Hub page."""
    titles = attach_substack_titles(payload, book)
    if not titles:
        return None
    source_url = source_url_from_payload(payload, book)
    readwise_url = _substack_journal_link(payload, book)
    entry = format_substack_page_entry(
        titles, source_url=source_url, readwise_url=readwise_url
    )
    keys = substack_dedup_keys(payload, book, source_url=source_url)
    if is_highlight_event(payload):
        highlight_url = _highlight_permalink(payload)
        if highlight_url and highlight_url not in keys:
            keys.append(highlight_url)
    target = substack_note_page_title(titles.author)
    filename = _hub_note_filename(target)
    file_path = f"{hub_path}/{filename}"
    with lock_readwise_target(
        readwise_target_identity(payload, book=book, dropbox_target=file_path)
    ):
        existing = _download_hub_note(dbx, hub_path, filename)
        if existing is None:
            markdown = new_substack_page_markdown(titles, entry)
            if not _rev_safe_create(
                dbx,
                file_path,
                markdown,
                defer=_readwise_defer_spec(payload, file_path, "kh_substack"),
            ):
                return "deferred"
            logger.info("Substack notes page created path=%s", file_path)
            return "created"

        def apply(content: str) -> tuple[str | None, str]:
            updated, action = insert_bookmarked_substack_notes_bullet(
                content, entry, keys
            )
            updated = _ensure_substack_page_people(updated, titles.author)
            updated = _ensure_substack_page_profile(updated, titles.handle)
            if updated == content:
                return None, action
            return updated, action

        status, action, _updated = _rev_safe_update_with_retry(
            dbx,
            existing.path,
            apply,
            downloaded=existing,
            defer=_readwise_defer_spec(payload, existing.path, "kh_substack"),
        )
        if status == "deferred":
            return "deferred"
        if status == "updated":
            logger.info("Substack notes page %s path=%s", action, existing.path)
        elif action == "skipped":
            logger.info(
                "Substack notes page skipped (duplicate) path=%s", existing.path
            )
        return action


def _append_substack_note_pages_after_journal(
    dbx: dropbox.Dropbox,
    payloads: list[dict],
) -> None:
    """Best-effort author-page writes after a successful Substack journal pass.

    Failures are logged and never undo the journal write. Tweets, books,
    and generic articles stay on their own page writers.
    """
    hub_path: str | None = None
    for payload in payloads:
        book = (
            _resolve_highlight_book(payload)
            if is_highlight_event(payload)
            else _book_from_payload(payload)
        )
        if not is_substack_note_payload(payload, book):
            continue
        try:
            if hub_path is None:
                hub_path = _resolve_knowledge_hub_folder(dbx)
            _append_substack_note_page(dbx, payload, hub_path, book)
        except Exception:
            logger.exception(
                "Substack notes page write failed; journal write kept (id=%s)",
                payload.get("id"),
            )


def _write_substack_note_document(
    payload: dict,
    now: datetime | None = None,
) -> dict:
    """Journal + author page for a Reader ``*_document.created`` Substack note.

    Skips ``add_shared_link``. PATCHes the Reader title once. Page writes
    run only after a successful journal pass, matching the tweet flow.
    """
    titles = attach_substack_titles(payload)
    if not titles:
        logger.info("Substack note skipped (no author/title); id=%s", payload.get("id"))
        return {"success": True, "action": "ignored", "error": None, "file_path": None}
    maybe_rename_reader_document(payload, titles)
    if not _format_substack_journal_bullet(payload):
        return {"success": True, "action": "ignored", "error": None, "file_path": None}

    def format_fn(item: dict) -> str | None:
        return _format_substack_journal_bullet(item)

    def keys_fn(item: dict) -> list[str]:
        keys = substack_dedup_keys(item)
        permalink = _reader_personal_url(item)
        if permalink and permalink not in keys:
            keys.append(permalink)
        return keys

    result = _write_buffet_bullet(
        payload,
        now=now,
        write_kwargs={
            "journal_path_fn": get_document_journal_path,
            "format_fn": format_fn,
            "keys_fn": keys_fn,
        },
    )
    if result.get("action") in {
        "inserted",
        "replaced",
        "skipped",
        "updated",
    }:
        try:
            dbx = _get_dropbox_client()
            _append_substack_note_pages_after_journal(dbx, [payload])
        except Exception:
            logger.exception(
                "Substack notes page write failed; journal write kept (id=%s)",
                payload.get("id"),
            )
    return result


def _is_book_highlight(book: dict | None) -> bool:
    """True for Readwise ``category == books`` that are not tweets."""
    if not book or _is_tweet_book(book):
        return False
    category = (_nonempty(book.get("category")) or "").lower()
    return category == "books"


def _book_page_stem(book: dict | None, payload: dict) -> str | None:
    """``Title by Author`` stem (title-only if no author) for a book highlight."""
    if not _is_book_highlight(book):
        return None
    resolved = _nonempty(payload.get(_RESOLVED_STEM_KEY))
    if resolved:
        return resolved
    return reader_knowledge_hub_note_stem(
        _nonempty((book or {}).get("title")),
        _reader_author(book or {}) or _reader_author(payload),
        readable_title=_payload_readable_title(payload, book),
    )


def _distinct_author_names(raw: object) -> list[str]:
    """Distinct author names for YAML author + People. Dedups case-insensitively."""
    text = plain_author_label(raw)
    if not text:
        return []
    names: list[str] = []
    seen: set[str] = set()
    for part in split_author_names(_collapse(text)):
        target = _wikilink_target(part)
        if not target:
            continue
        key = target.casefold()
        if key in seen:
            continue
        seen.add(key)
        names.append(target)
    return names


def _book_author_people(
    book: dict | None, payload: dict
) -> tuple[str | list[str] | None, list[str]]:
    """Wikilinked ``author`` value and People list for distinct book authors."""
    names = _distinct_author_names(
        _reader_author(book or {}) or _reader_author(payload)
    )
    if not names:
        return None, []
    formatted = author_frontmatter_value(", ".join(names))
    return formatted, [f"[[{name}]]" for name in names]


def _book_page_extras(payload: dict, book: dict | None) -> dict:
    """Fill-if-empty YAML extras for a book page. Omits empty fields."""
    extras: dict = {}
    author, _people = _book_author_people(book, payload)
    if author:
        extras["author"] = author
    source_url = _http_url((book or {}).get("source_url") or payload.get("source_url"))
    if source_url:
        extras["URL"] = source_url
    book_id = _payload_book_id(payload, book)
    if book_id:
        extras["readwise_id"] = book_id
        extras["readwise_book_id"] = book_id
    category = _nonempty((book or {}).get("category") or payload.get("category"))
    if category:
        extras["category"] = category
    source = _nonempty((book or {}).get("source") or payload.get("source"))
    if source:
        extras["source"] = source
    return extras


def _format_book_page_bullet(payload: dict, book: dict | None = None) -> str | None:
    """Quote line for the book page: quote + optional (Link), no title wikilink.

    Journal keeps ``- [[Title by Author]]: "quote" ([Link](open/id))``.
    The book page is already that note, so this is ``- "quote" ([Link](open/id))``.
    Books only: requires ``_is_book_highlight``. User notes use the same
    em dash as the journal formatter.
    """
    if not _is_book_highlight(book):
        return None
    if not _book_page_stem(book, payload):
        return None
    text = _nonempty(payload.get("text"))
    if not text:
        return None
    note = _nonempty(payload.get("note"))
    highlight_url = _highlight_permalink(payload)
    quote = _quoted_highlight_text(_collapse(text), highlight_url)
    line = f"- {quote}"
    if note:
        line += f" — {_collapse(note)}"
    return line


def _yaml_value_empty(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    if isinstance(value, (list, dict)) and not value:
        return True
    return False


def _people_entry_has_name(entry: object, name: str) -> bool:
    """True when ``entry`` is already this person (case-insensitive).

    ``[[Alice Smith]]`` and ``Alice Smith`` count as present.
    """
    text = str(entry).strip()
    if text.startswith("[[") and text.endswith("]]"):
        text = text[2:-2].strip()
    if "|" in text:
        text = text.split("|", 1)[0].strip()
    have = _collapse(text)
    want = _collapse(name)
    return bool(have) and have.casefold() == want.casefold()


def _new_book_page_markdown(
    stem: str,
    bullet: str,
    extras: dict,
    people_links: list[str],
) -> str:
    """Minimal book page: YAML metadata, H1, Book highlights, first bullet."""
    lines = ["---", f'title: "{stem}"']
    author = extras.get("author")
    if author:
        lines.append(author_yaml_field(author))
    if people_links:
        lines.append("People:")
        for link in people_links:
            lines.append(f'  - "{link}"')
    for key in ("URL", "readwise_id", "readwise_book_id", "category", "source"):
        value = extras.get(key)
        if value is None or (isinstance(value, str) and not str(value).strip()):
            continue
        lines.append(f"{key}: {value}")
    lines.extend(["---", "", f"# {stem}", "", BOOK_HIGHLIGHTS_HEADER, bullet, ""])
    return "\n".join(lines)


def _ensure_book_page_frontmatter(
    content: str,
    extras: dict,
    people_links: list[str],
) -> str:
    """Fill empty YAML keys and add missing People author wikilinks.

    Does not overwrite People/body/other keys blindly. A plain-text
    ``author`` or comma-joined ``"[[A]], [[B]]"`` string is upgraded to
    the new wikilink form only when it is the same name(s).
    """
    from services.obsidian.add_shared_link import _extract_frontmatter, _rebuild_markdown

    frontmatter, body = _extract_frontmatter(content)
    changed = False
    if extras.get("title") and _yaml_value_empty(frontmatter.get("title")):
        frontmatter["title"] = extras["title"]
        changed = True
    for key, value in extras.items():
        if key == "title":
            continue
        if value is None or (isinstance(value, str) and not str(value).strip()):
            continue
        if isinstance(value, list) and not value:
            continue
        existing = frontmatter.get(key)
        if key == "author":
            if _yaml_value_empty(existing) or is_plain_to_wikilink_author_upgrade(
                existing, value
            ):
                frontmatter[key] = value
                changed = True
            continue
        if _yaml_value_empty(existing):
            frontmatter[key] = value
            changed = True

    if people_links:
        people = _people_list(frontmatter.get("People"))
        added = False
        for link in people_links:
            name = link[2:-2] if link.startswith("[[") and link.endswith("]]") else link
            if any(_people_entry_has_name(item, name) for item in people):
                continue
            people.append(link)
            added = True
        if added:
            frontmatter["People"] = people
            changed = True

    if not changed:
        return content
    return _rebuild_markdown(frontmatter, body)


def _append_book_page(
    dbx: dropbox.Dropbox,
    payload: dict,
    hub_path: str,
) -> str | None:
    """Create or append one book highlight on the ``Title by Author`` note.

    Books only — gated on ``_is_book_highlight``. Returns the Dropbox
    action (``created``, ``inserted``, ``replaced``, ``skipped``) or None
    when this highlight is not a book.
    """
    book = _resolve_highlight_book(payload)
    if not _is_book_highlight(book):
        return None
    resolved = _resolved_hub_for_payload(dbx, hub_path, payload, book)
    stem = (resolved.stem if resolved else None) or _book_page_stem(book, payload)
    if not stem:
        return None
    bullet = _format_book_page_bullet(payload, book)
    if not bullet:
        return None
    keys = dedup_keys(payload)
    extras = _book_page_extras(payload, book)
    extras["title"] = stem
    _author, people_links = _book_author_people(book, payload)
    filename = _hub_note_filename(stem)
    file_path = (resolved.path if resolved else None) or f"{hub_path}/{filename}"
    with lock_readwise_target(
        readwise_target_identity(payload, book=book, dropbox_target=file_path)
    ):
        existing = None
        if resolved and resolved.path:
            try:
                existing = _download_text_with_rev(dbx, resolved.path)
            except FileNotFoundError:
                existing = None
            except ValueError:
                logger.error(
                    "No Dropbox rev on download for %s; skipping KH note write.",
                    resolved.path,
                )
                return None
        if existing is None:
            existing = _download_hub_note(dbx, hub_path, filename)
            if existing is not None and _note_identity_conflicts(
                existing.content,
                url=extras.get("URL"),
                readwise_id=extras.get("readwise_id"),
                readwise_book_id=extras.get("readwise_book_id"),
            ):
                existing = None
                stem = _disambiguate_hub_stem(
                    dbx,
                    hub_path,
                    stem,
                    title=_nonempty((book or {}).get("title")) or _nonempty(payload.get("title")),
                    readable_title=_payload_readable_title(payload, book),
                    url=extras.get("URL"),
                    readwise_id=extras.get("readwise_id"),
                    readwise_book_id=extras.get("readwise_book_id"),
                )
                extras["title"] = stem
                filename = _hub_note_filename(stem)
                file_path = f"{hub_path}/{filename}"
        if existing is None:
            markdown = _new_book_page_markdown(stem, bullet, extras, people_links)
            if not _rev_safe_create(
                dbx,
                file_path,
                markdown,
                defer=_readwise_defer_spec(payload, file_path, "kh_book"),
            ):
                return "deferred"
            logger.info("Book page created path=%s", file_path)
            remember_hub_path_for_book_id(extras.get("readwise_book_id"), file_path)
            return "created"

        def apply(content: str) -> tuple[str | None, str]:
            updated, action = insert_book_highlights_bullet(content, bullet, keys)
            updated = _ensure_book_page_frontmatter(updated, extras, people_links)
            if updated == content:
                return None, action
            return updated, action

        status, action, _updated = _rev_safe_update_with_retry(
            dbx,
            existing.path,
            apply,
            downloaded=existing,
            defer=_readwise_defer_spec(payload, existing.path, "kh_book"),
        )
        if status == "deferred":
            return "deferred"
        if status == "updated":
            if action == "skipped":
                logger.info("Book page metadata backfill path=%s", existing.path)
            else:
                logger.info("Book page %s path=%s", action, existing.path)
        elif action == "skipped":
            logger.info("Book page skipped (duplicate) path=%s", existing.path)
        remember_hub_path_for_book_id(extras.get("readwise_book_id"), existing.path)
        return action


def _append_book_pages_after_journal(
    dbx: dropbox.Dropbox,
    payloads: list[dict],
) -> None:
    """Best-effort book-page writes after a successful highlight journal pass.

    ``readwise.highlight.created`` only (the same ``format_readwise_bullet``
    writer the journal book line uses). Gated on ``_is_book_highlight`` —
    tweets stay on the tweet-page path, articles and Reader documents do
    not get ``### Book highlights``. Not used for Reader
    ``*_document.created``, share-link, YouTube, or Raindrop. Resolves the
    Knowledge Hub folder only when the payload is a book. Failures are
    logged and never raised — the journal write already happened.
    """
    hub_path: str | None = None
    for payload in payloads:
        if not is_highlight_event(payload):
            continue
        book = _resolve_highlight_book(payload)
        if not _is_book_highlight(book):
            continue
        try:
            if hub_path is None:
                hub_path = _resolve_knowledge_hub_folder(dbx)
            _append_book_page(dbx, payload, hub_path)
        except Exception:
            logger.exception(
                "Book page write failed; journal write kept (highlight %s)",
                payload.get("id"),
            )


def _is_youtube_or_video_highlight(
    book: dict | None,
    payload: dict | None = None,
) -> bool:
    """True for YouTube/video parent documents (Transcript Highlights owns these)."""
    data = book or {}
    extra = payload or {}
    category = (
        _nonempty(data.get("category")) or _nonempty(extra.get("category")) or ""
    ).lower()
    if category in _VIDEO_CATEGORIES:
        return True
    source = (
        _nonempty(data.get("source")) or _nonempty(extra.get("source")) or ""
    ).lower()
    if source in _VIDEO_SOURCES:
        return True
    return bool(_youtube_url_for_document(extra or data, None))


def _is_article_highlight(book: dict | None, payload: dict | None = None) -> bool:
    """True for Reader/article highlights that are not tweets, books, or video.

    Readwise ``articles`` / Reader ``article`` and other non-tweet, non-book,
    non-youtube/video parent documents (email, pdfs, …) count. A category
    is required so uncategorized export books stay journal-only.
    YouTube/video highlights are left for ``### Transcript Highlights``.
    Substack notes (``substack.com/@handle/note/c-``) use the Substack
    author page instead of ``### Article highlights``.
    """
    if not book or _is_tweet_book(book) or _is_book_highlight(book):
        return False
    if is_substack_note_payload(payload or {}, book):
        return False
    if _is_youtube_or_video_highlight(book, payload):
        return False
    category = (
        _nonempty(book.get("category")) or _nonempty((payload or {}).get("category")) or ""
    ).lower()
    return bool(category)


def _article_page_stem(book: dict | None, payload: dict) -> str | None:
    """``Title by Author`` stem (title-only if no author) for an article highlight."""
    if not _is_article_highlight(book, payload):
        return None
    resolved = _nonempty(payload.get(_RESOLVED_STEM_KEY))
    if resolved:
        return resolved
    return reader_knowledge_hub_note_stem(
        _nonempty((book or {}).get("title")),
        _reader_author(book or {}) or _reader_author(payload),
        readable_title=_payload_readable_title(payload, book),
    )


def _article_page_extras(payload: dict, book: dict | None) -> dict:
    """Minimal YAML extras: author, URL, and ``readwise_book_id`` only.

    Article notes keep ``readwise_id`` for the Reader document id written
    on document save. Highlight appends must not overwrite it with the
    numeric book id.
    """
    extras: dict = {}
    author, _people = _book_author_people(book, payload)
    if author:
        extras["author"] = author
    source_url = _http_url((book or {}).get("source_url") or payload.get("source_url"))
    if source_url:
        extras["URL"] = source_url
    book_id = _payload_book_id(payload, book)
    if book_id:
        extras["readwise_book_id"] = book_id
    return extras


def _format_article_page_bullet(payload: dict, book: dict | None = None) -> str | None:
    """Quote line for the article page: quote + optional (Link), no title wikilink.

    Journal keeps ``- [[Title by Author]]: "quote" ([Link](open/id))``.
    The article page is already that note, so this is ``- "quote" ([Link](open/id))``.
    Articles only: requires ``_is_article_highlight``. User notes use the same
    em dash as the journal formatter.
    """
    if not _is_article_highlight(book, payload):
        return None
    if not _article_page_stem(book, payload):
        return None
    text = _nonempty(payload.get("text"))
    if not text:
        return None
    note = _nonempty(payload.get("note"))
    highlight_url = _highlight_permalink(payload)
    quote = _quoted_highlight_text(_collapse(text), highlight_url)
    line = f"- {quote}"
    if note:
        line += f" — {_collapse(note)}"
    return line


def _new_article_page_markdown(
    stem: str,
    bullet: str,
    extras: dict,
    people_links: list[str],
) -> str:
    """Minimal article page: YAML, Article highlights, then H1."""
    lines = ["---", f'title: "{stem}"']
    author = extras.get("author")
    if author:
        lines.append(author_yaml_field(author))
    if people_links:
        lines.append("People:")
        for link in people_links:
            lines.append(f'  - "{link}"')
    for key in ("URL", "readwise_id", "readwise_book_id"):
        value = extras.get(key)
        if value is None or (isinstance(value, str) and not str(value).strip()):
            continue
        lines.append(f"{key}: {value}")
    lines.extend(["---", "", ARTICLE_HIGHLIGHTS_HEADER, bullet, "", f"# {stem}", ""])
    return "\n".join(lines)


def _append_article_page(
    dbx: dropbox.Dropbox,
    payload: dict,
    hub_path: str,
) -> str | None:
    """Create or append one article highlight on the ``Title by Author`` note.

    Articles only — gated on ``_is_article_highlight``. Returns the Dropbox
    action (``created``, ``inserted``, ``replaced``, ``skipped``) or None
    when this highlight is not an article. Existing share-link / Reader
    notes are updated in place and never renamed.
    """
    book = _resolve_highlight_book(payload)
    if not _is_article_highlight(book, payload):
        return None
    resolved = _resolved_hub_for_payload(dbx, hub_path, payload, book)
    stem = (resolved.stem if resolved else None) or _article_page_stem(book, payload)
    if not stem:
        return None
    bullet = _format_article_page_bullet(payload, book)
    if not bullet:
        return None
    keys = dedup_keys(payload)
    extras = _article_page_extras(payload, book)
    extras["title"] = stem
    _author, people_links = _book_author_people(book, payload)
    filename = _hub_note_filename(stem)
    file_path = (resolved.path if resolved else None) or f"{hub_path}/{filename}"
    with lock_readwise_target(
        readwise_target_identity(payload, book=book, dropbox_target=file_path)
    ):
        existing = None
        if resolved and resolved.path:
            try:
                existing = _download_text_with_rev(dbx, resolved.path)
            except FileNotFoundError:
                existing = None
            except ValueError:
                logger.error(
                    "No Dropbox rev on download for %s; skipping KH note write.",
                    resolved.path,
                )
                return None
        if existing is None:
            existing = _download_hub_note(dbx, hub_path, filename)
            if existing is not None and _note_identity_conflicts(
                existing.content,
                url=extras.get("URL"),
                readwise_id=extras.get("readwise_id"),
                readwise_book_id=extras.get("readwise_book_id"),
            ):
                existing = None
                stem = _disambiguate_hub_stem(
                    dbx,
                    hub_path,
                    stem,
                    title=_nonempty((book or {}).get("title")) or _nonempty(payload.get("title")),
                    readable_title=_payload_readable_title(payload, book),
                    url=extras.get("URL"),
                    readwise_id=extras.get("readwise_id"),
                    readwise_book_id=extras.get("readwise_book_id"),
                )
                extras["title"] = stem
                filename = _hub_note_filename(stem)
                file_path = f"{hub_path}/{filename}"
        if existing is None:
            markdown = _new_article_page_markdown(stem, bullet, extras, people_links)
            if not _rev_safe_create(
                dbx,
                file_path,
                markdown,
                defer=_readwise_defer_spec(payload, file_path, "kh_article"),
            ):
                return "deferred"
            logger.info("Article page created path=%s", file_path)
            remember_hub_path_for_book_id(extras.get("readwise_book_id"), file_path)
            return "created"

        def apply(content: str) -> tuple[str | None, str]:
            updated, action = insert_article_highlights_bullet(content, bullet, keys)
            fill = {}
            for key in ("URL", "readwise_id", "readwise_book_id"):
                if extras.get(key):
                    fill[key] = extras[key]
            if fill:
                updated = _ensure_book_page_frontmatter(updated, fill, [])
            if updated == content:
                return None, action
            return updated, action

        status, action, _updated = _rev_safe_update_with_retry(
            dbx,
            existing.path,
            apply,
            downloaded=existing,
            defer=_readwise_defer_spec(payload, existing.path, "kh_article"),
        )
        if status == "deferred":
            return "deferred"
        if status == "updated":
            if action == "skipped":
                logger.info("Article page URL backfill path=%s", existing.path)
            else:
                logger.info("Article page %s path=%s", action, existing.path)
        elif action == "skipped":
            logger.info("Article page skipped (duplicate) path=%s", existing.path)
        remember_hub_path_for_book_id(extras.get("readwise_book_id"), existing.path)
        return action


def _append_article_pages_after_journal(
    dbx: dropbox.Dropbox,
    payloads: list[dict],
) -> None:
    """Best-effort article-page writes after a successful highlight journal pass.

    ``readwise.highlight.created`` only (the same ``format_readwise_bullet``
    writer the journal article line uses). Gated on ``_is_article_highlight``
    — tweets stay on the tweet-page path, books stay on ``### Book
    highlights``, and YouTube/video highlights are left for Transcript
    Highlights. Not used for Reader ``*_document.created``, share-link,
    YouTube, or Raindrop. Resolves the Knowledge Hub folder only when the
    payload is an article. Failures are logged and never raised — the
    journal write already happened.
    """
    hub_path: str | None = None
    for payload in payloads:
        if not is_highlight_event(payload):
            continue
        book = _resolve_highlight_book(payload)
        if not _is_article_highlight(book, payload):
            continue
        try:
            if hub_path is None:
                hub_path = _resolve_knowledge_hub_folder(dbx)
            _append_article_page(dbx, payload, hub_path)
        except Exception:
            logger.exception(
                "Article page write failed; journal write kept (highlight %s)",
                payload.get("id"),
            )


def _is_youtube_highlight(book: dict | None, payload: dict | None = None) -> bool:
    """True for Readwise youtube / Reader video highlights (not tweets or books)."""
    if not book or _is_tweet_book(book) or _is_book_highlight(book):
        return False
    return _is_youtube_or_video_highlight(book, payload)


def _youtube_highlight_url(book: dict | None, payload: dict) -> str | None:
    from services.obsidian.add_youtube_link import is_valid_youtube_url

    for href in (
        (book or {}).get("source_url"),
        payload.get("source_url"),
        (book or {}).get("url"),
        payload.get("url"),
    ):
        text = _http_url(href)
        if text and is_valid_youtube_url(text):
            return text
    return None


def _youtube_page_stem(book: dict | None, payload: dict) -> str | None:
    if not _is_youtube_highlight(book, payload):
        return None
    return youtube_knowledge_hub_note_stem(
        _nonempty((book or {}).get("title")) or _nonempty(payload.get("title")),
        _reader_author(book or {}) or _reader_author(payload),
    )


def _format_youtube_page_bullet(payload: dict, book: dict | None = None) -> str | None:
    """Quote line for the YouTube note: ``- "quote" ([Link](open/id))``, no wikilink."""
    if not _is_youtube_highlight(book, payload):
        return None
    if not _youtube_page_stem(book, payload):
        return None
    text = _nonempty(payload.get("text"))
    if not text:
        return None
    note = _nonempty(payload.get("note"))
    highlight_url = _highlight_permalink(payload)
    quote = _quoted_highlight_text(_collapse(text), highlight_url)
    line = f"- {quote}"
    if note:
        line += f" — {_collapse(note)}"
    return line


def _new_youtube_highlight_page_markdown(stem: str, bullet: str, extras: dict) -> str:
    """Minimal YouTube note: YAML, H1, Transcript Highlights, first bullet."""
    lines = ["---", f'title: "{stem}"']
    for key in ("URL", "readwise_id", "readwise_url", "category"):
        value = extras.get(key)
        if value is None or (isinstance(value, str) and not str(value).strip()):
            continue
        lines.append(f"{key}: {value}")
    lines.extend(
        ["Tags:", "  - youtube", "---", "", f"# {stem}", "", TRANSCRIPT_HIGHLIGHTS_HEADER, bullet, ""]
    )
    return "\n".join(lines)


def _append_youtube_page(
    dbx: dropbox.Dropbox,
    payload: dict,
    hub_path: str,
) -> str | None:
    """Append a transcript highlight onto the existing YouTube KH note.

    Lookup is exact stem, title-only stem, then YAML ``URL`` / video id /
    ``readwise_id``. Never creates a second file when one already exists.
    If none exists, creates a minimal note under the shared stem so the
    highlight has a home. Existing paths are not renamed.
    """
    book = _resolve_highlight_book(payload)
    if not _is_youtube_highlight(book, payload):
        return None
    stem = _youtube_page_stem(book, payload)
    bullet = _format_youtube_page_bullet(payload, book)
    if not bullet:
        return None
    keys = dedup_keys(payload)
    youtube_url = _youtube_highlight_url(book, payload)
    readwise_id = _nonempty(payload.get("book_id")) or _reader_document_id(payload)
    page_title = _nonempty((book or {}).get("title")) or _nonempty(payload.get("title"))
    fallback_path = f"{hub_path}/{_hub_note_filename(stem)}" if stem else None
    extras = {}
    if youtube_url:
        extras["URL"] = youtube_url
    if readwise_id:
        extras["readwise_id"] = readwise_id
    category = _nonempty((book or {}).get("category") or payload.get("category"))
    if category:
        extras["category"] = category

    with lock_readwise_target(
        readwise_target_identity(payload, book=book, dropbox_target=fallback_path)
    ):
        existing = find_hub_note_by_identity(
            dbx,
            hub_path,
            stem=stem,
            title=page_title,
            url=youtube_url,
            readwise_id=readwise_id,
        )
        if existing is None:
            if not stem:
                return None
            file_path = fallback_path or f"{hub_path}/{_hub_note_filename(stem)}"
            markdown = _new_youtube_highlight_page_markdown(stem, bullet, extras)
            if not _rev_safe_create(
                dbx,
                file_path,
                markdown,
                defer=_readwise_defer_spec(payload, file_path, "kh_youtube"),
            ):
                return "deferred"
            logger.info("YouTube transcript page created path=%s", file_path)
            return "created"

        file_path, _existing_content = existing

        def apply(content: str) -> tuple[str | None, str]:
            updated, action = insert_transcript_highlights_bullet(content, bullet, keys)
            if extras:
                from services.obsidian.add_shared_link import (
                    _extract_frontmatter,
                    _merge_extra_frontmatter,
                    _rebuild_markdown,
                )

                frontmatter, body = _extract_frontmatter(updated)
                if _merge_extra_frontmatter(frontmatter, extras):
                    updated = _rebuild_markdown(frontmatter, body)
            if updated == content:
                return None, action
            return updated, action

        status, action, _updated = _rev_safe_update_with_retry(
            dbx,
            file_path,
            apply,
            defer=_readwise_defer_spec(payload, file_path, "kh_youtube"),
        )
        if status == "deferred":
            return "deferred"
        if status == "updated":
            logger.info("YouTube transcript page %s path=%s", action, file_path)
        elif action == "skipped":
            logger.info("YouTube transcript page skipped (duplicate) path=%s", file_path)
        return action


def _append_youtube_pages_after_journal(
    dbx: dropbox.Dropbox,
    payloads: list[dict],
) -> None:
    """Best-effort Transcript Highlights writes after a journal highlight pass.

    Tweets, books, and articles stay on their own page writers. Failures
    are logged and never undo the journal write.
    """
    hub_path: str | None = None
    for payload in payloads:
        if not is_highlight_event(payload):
            continue
        book = _resolve_highlight_book(payload)
        if not _is_youtube_highlight(book, payload):
            continue
        try:
            if hub_path is None:
                hub_path = _resolve_knowledge_hub_folder(dbx)
            _append_youtube_page(dbx, payload, hub_path)
        except Exception:
            logger.exception(
                "YouTube transcript page write failed; journal write kept (highlight %s)",
                payload.get("id"),
            )


def write_highlights_by_journal(
    payloads: list[dict],
    now: datetime | None = None,
    raise_errors: bool = False,
    *,
    journal_path_fn=None,
    format_fn=None,
    keys_fn=None,
) -> dict:
    """Write events grouped by journal file (one download/upload per day).

    Defaults are the highlight formatter, highlight journal path, and
    highlight dedup keys. Missing journal files are skipped — never written
    to today. After a successful journal pass, tweet *highlights* also
    create or append the ``Tweets from @handle`` Knowledge Hub page, and
    book *highlights* (``category == books``, not tweets) create or append
    the ``Title by Author`` page under ``### Book highlights``, article
    *highlights* (not tweets, not books, not YouTube/video) create or
    append the same stem under ``### Article highlights``, and YouTube /
    Reader-video highlights append ``### Transcript Highlights`` after
    the title header, when ``format_fn`` is ``format_readwise_bullet``
    (webhook ``readwise.highlight.created`` and the existing highlight
    backfill, which already calls this writer). Substack note highlights
    create or append ``Substack Notes from {author}`` under
    ``### Bookmarked Substack Notes`` instead of the article path.
    Document fallback / other formatters skip those page writes. Page
    failures are logged and never undo the journal write.
    """
    if journal_path_fn is None:
        journal_path_fn = get_highlight_journal_path
    if format_fn is None:
        format_fn = format_readwise_bullet
    if keys_fn is None:
        keys_fn = dedup_keys

    summary = _empty_write_summary(selected=len(payloads))
    if not payloads:
        return summary

    dbx = _get_dropbox_client()
    journal_folder = _resolve_journal_folder(dbx)
    if format_fn is format_readwise_bullet:
        try:
            hub_path = _resolve_knowledge_hub_folder(dbx)
            _attach_resolved_hub_notes(dbx, hub_path, payloads)
        except Exception:
            logger.exception("KH identity resolve failed; journal will use title stems")

    by_path: dict[str, list[dict]] = {}
    for payload in payloads:
        path = journal_path_fn(journal_folder, payload, now=now)
        by_path.setdefault(path, []).append(payload)

    for file_path, group in by_path.items():
        summary["paths"].append(file_path)
        try:
            file_counts = {"inserted": 0, "replaced": 0, "skipped": 0}
            last_action = None
            buffet_payloads: list[dict] = []

            def apply(content: str) -> tuple[str | None, dict]:
                nonlocal last_action
                original = content
                local_counts = {"inserted": 0, "replaced": 0, "skipped": 0}
                local_payloads: list[dict] = []
                local_last = None
                for payload in group:
                    bullet = format_fn(payload)
                    if not bullet:
                        continue
                    content, action = insert_content_buffet_bullet(
                        content, bullet, keys_fn(payload)
                    )
                    local_last = action
                    local_payloads.append(payload)
                    if action in local_counts:
                        local_counts[action] += 1
                last_action = local_last
                buffet_payloads.clear()
                buffet_payloads.extend(local_payloads)
                file_counts.update(local_counts)
                if content == original:
                    return None, local_counts
                return content, local_counts

            kind = (
                "journal_document"
                if format_fn is format_document_bullet
                else "journal_highlight"
            )
            with lock_readwise_target(file_path):
                status, _counts, _updated = _rev_safe_update_with_retry(
                    dbx,
                    file_path,
                    apply,
                    defer=[_readwise_defer_spec(payload, file_path, kind) for payload in group],
                )
            if status == "missing":
                logger.warning(
                    "Readwise buffet skipped; journal not found (will not write today): %s",
                    file_path,
                )
                summary["skipped_missing_journal"] += len(group)
                continue
            if status == "error":
                raise ValueError(f"No Dropbox rev on download for {file_path}")
            if status == "deferred":
                summary["deferred"] += 1
                logger.warning(
                    "Readwise buffet deferred path=%s (rev conflict; no overwrite)",
                    file_path,
                )
            elif status == "updated":
                for key in ("inserted", "replaced", "skipped"):
                    summary[key] += file_counts[key]
                summary["files_written"] += 1
                if len(group) == 1 and last_action:
                    logger.info("Readwise buffet %s path=%s", last_action, file_path)
                else:
                    logger.info(
                        "Readwise buffet wrote path=%s inserted=%s replaced=%s skipped=%s",
                        file_path,
                        file_counts["inserted"],
                        file_counts["replaced"],
                        file_counts["skipped"],
                    )
            else:
                for key in ("inserted", "replaced", "skipped"):
                    summary[key] += file_counts[key]
                if last_action == "skipped":
                    logger.info("Readwise buffet skipped (duplicate) path=%s", file_path)

            if format_fn is format_readwise_bullet:
                _append_tweet_pages_after_journal(dbx, buffet_payloads)
                _append_substack_note_pages_after_journal(dbx, buffet_payloads)
                _append_book_pages_after_journal(dbx, buffet_payloads)
                _append_article_pages_after_journal(dbx, buffet_payloads)
                _append_youtube_pages_after_journal(dbx, buffet_payloads)
        except Exception as exc:
            logger.exception("Readwise buffet failed for %s", file_path)
            if raise_errors:
                raise
            summary["errors"].append(f"{file_path}: {exc}")

    return summary


def _write_buffet_bullet(
    payload: dict,
    now: datetime | None = None,
    *,
    write_kwargs: dict | None = None,
) -> dict:
    result = write_highlights_by_journal(
        [payload], now=now, raise_errors=True, **(write_kwargs or {})
    )
    file_path = result["paths"][0] if result["paths"] else None
    if result["skipped_missing_journal"]:
        action = "skipped_missing_journal"
    elif result.get("deferred"):
        action = "deferred"
    elif result["skipped"]:
        action = "skipped"
    elif result["replaced"]:
        action = "replaced"
    elif result["inserted"]:
        action = "inserted"
    else:
        action = "ignored"
    return {"success": True, "action": action, "error": None, "file_path": file_path}


def _reader_document_excerpt(payload: dict) -> str | None:
    """Optional Raindrop excerpt: payload ``excerpt``, else ``summary``."""
    return _nonempty(payload.get("excerpt")) or _nonempty(payload.get("summary"))


def _mirror_reader_document_to_raindrop(
    payload: dict,
    url: str | None,
    title: str | None,
) -> None:
    """Bookmark a parent Reader document via ``create_bookmark`` (Unsorted).

    Same outbound helper as ``/share/link``. Never raises — missing token
    and duplicate-URL rejections are logged and skipped.
    """
    if not url:
        logger.info("Readwise document Raindrop skip (no http url)")
        return
    try:
        raindrop_result = create_bookmark(url, title, _reader_document_excerpt(payload))
        if raindrop_result["success"]:
            logger.info(
                "Mirrored Reader document to Raindrop.io: %s (id=%s)",
                url[:100],
                raindrop_result["bookmark_id"],
            )
        else:
            logger.error(
                "Failed to mirror Reader document to Raindrop.io: %s - %s",
                url[:100],
                raindrop_result["error"],
            )
    except Exception as exc:
        logger.error(
            "Unexpected error mirroring Reader document to Raindrop.io: %s - %s",
            url[:100],
            exc,
        )


def _append_document_markdown_fallback(payload: dict, now: datetime | None = None) -> dict:
    """Write the legacy Reader URL bullet when KH was skipped for a junk/empty title."""
    bullet = format_document_bullet(payload)
    if not bullet:
        logger.info("Readwise document had no usable title or URL; skipping write")
        return {"success": True, "action": "ignored", "error": None, "file_path": None}
    return _write_buffet_bullet(
        payload,
        now=now,
        write_kwargs={
            "journal_path_fn": get_document_journal_path,
            "format_fn": format_document_bullet,
            "keys_fn": document_dedup_keys,
        },
    )


# Keep the Reader debounce claim after a successful KH write (create,
# update, or same-day skip). Raindrop only runs on ``created``. Release
# on failure / defer so a retry or hourly reconcile can run before the
# 45s TTL.
_READER_SINGLEFLIGHT_KEEP_ACTIONS = frozenset({"created", "updated", "skipped"})


def _append_reader_document_knowledge_hub(
    payload: dict,
    now: datetime | None = None,
) -> dict:
    """Create/update a Knowledge Hub note and buffet wikilink for a parent document.

    After a successful KH create, bookmark the document page URL in
    Raindrop Unsorted. Reused notes (skipped / updated) do not bookmark,
    matching ``/share/youtube``. Raindrop errors never fail the webhook
    or undo the KH write.

    Same normalized URL within 45s is single-flighted: the first event
    writes + Raindrops; later arrivals no-op immediately (they do not
    wait). A Redis lock keyed by that URL (else the KH stem) serializes
    the Dropbox mutate with highlight-page writers for the same note.
    """
    url = document_page_url(payload)
    title = _nonempty(payload.get("title"))
    readable_title = _nonempty(payload.get("readable_title"))
    stem = reader_knowledge_hub_note_stem(
        title, _reader_author(payload), readable_title=readable_title
    )
    journal_date = document_journal_date(payload, now=now)
    youtube_url = _youtube_url_for_document(payload, url)
    extras = reader_document_extra_frontmatter(payload) or None
    identity = readwise_target_identity(payload)
    normalized = normalize_knowledge_hub_url(youtube_url or url or "") or None
    claimed = False
    if normalized:
        if not claim_reader_document_singleflight(normalized):
            logger.info(
                "Readwise document single-flight skip (same URL within %ss): %s",
                READER_SINGLEFLIGHT_TTL_SECONDS,
                normalized[:120],
            )
            return {
                "success": True,
                "action": "skipped_singleflight",
                "error": None,
                "file_path": None,
            }
        claimed = True

    try:
        if is_substack_note_url(url) or is_substack_note_payload(payload):
            result = _write_substack_note_document(payload, now=now)
        else:
            with lock_readwise_target(identity):
                result = _write_reader_document_knowledge_hub(
                    payload,
                    now=now,
                    url=url,
                    title=title,
                    stem=stem,
                    journal_date=journal_date,
                    youtube_url=youtube_url,
                    extras=extras,
                    readable_title=readable_title,
                )
    except Exception:
        if claimed and normalized:
            release_reader_document_singleflight(normalized)
        raise

    if claimed and normalized and result.get("action") not in _READER_SINGLEFLIGHT_KEEP_ACTIONS:
        release_reader_document_singleflight(normalized)
    return result


def _write_reader_document_knowledge_hub(
    payload: dict,
    *,
    now: datetime | None,
    url: str | None,
    title: str | None,
    stem: str | None,
    journal_date: str,
    youtube_url: str | None,
    extras: dict | None,
    readable_title: str | None = None,
) -> dict:
    """KH + journal for one parent Reader document; Raindrop only on create.

    Caller holds the lock.
    """
    if not youtube_url and not stem:
        logger.info(
            "Readwise document KH skipped (empty/junk title); writing markdown fallback"
        )
        return _append_document_markdown_fallback(payload, now=now)

    if not youtube_url and not url:
        logger.info("Readwise document KH skipped (no http url)")
        return {"success": True, "action": "ignored", "error": None, "file_path": None}

    try:
        # YouTube: shared Reader stem (Title by Author). If a note already
        # exists for this stem / title-only stem / URL / readwise_id, extras
        # only — never a second file.
        if youtube_url:
            result = _create_youtube_link(
                youtube_url,
                journal_date=journal_date,
                extra_frontmatter=extras,
                title=title,
                author=_reader_author(payload),
            )
        else:
            result = _create_shared_link(
                url,
                title=stem,
                journal_date=journal_date,
                extra_frontmatter=extras,
                readable_title=readable_title,
            )
    except Exception as exc:
        logger.exception(
            "Knowledge Hub save failed for Reader document %s", payload.get("id")
        )
        return {"success": True, "action": "kh_error", "error": str(exc), "file_path": None}

    if not result.get("success"):
        logger.error(
            "Knowledge Hub save failed for Reader document %s: %s",
            payload.get("id"),
            result.get("error"),
        )
        return {
            "success": True,
            "action": result.get("action") or "kh_error",
            "error": result.get("error"),
            "file_path": result.get("file_path"),
        }

    logger.info(
        "Readwise document KH %s title=%s date=%s",
        result.get("action"),
        title or result.get("title"),
        journal_date,
    )
    if result.get("action") == "created":
        bookmark_title = title or _nonempty(result.get("title"))
        _mirror_reader_document_to_raindrop(
            payload, url=url or youtube_url, title=bookmark_title
        )
    return {
        "success": True,
        "action": result.get("action"),
        "error": None,
        "file_path": result.get("file_path"),
    }


def append_readwise_buffet(payload: dict, now: datetime | None = None) -> dict:
    """Append a Readwise highlight or Reader document to the journal for its date.

    Parent Reader documents create/update a Knowledge Hub note (with Reader
    YAML extras when present) and write a standalone ``- [[Title by Author]]``
    (or ``- [[Title]]`` if no author) to that day's Content Buffet. A
    newly created KH note is also bookmarked in Raindrop Unsorted.
    Concurrent Reader ``*_document.created`` events for the same
    normalized URL within 45s single-flight: later arrivals no-op
    (no second write or Raindrop).
    Dropbox mutates take a Redis lock keyed by that URL (else the target
    path) so the same KH note cannot race itself. Highlights wikilink
    that same KH stem and are not bookmarked. ``readwise.highlight.created``
    tweet highlights also create or append ``Tweets from @handle`` under
    ``### Bookmarked Tweets`` after the journal write. Substack note
    Reader documents and later highlights on the same URL write
    ``Substack Notes from {author}`` (not the generic article scrape).
    Book highlights
    (``category == books``, not tweets) create or append
    ``Title by Author`` under ``### Book highlights``. Article highlights
    (not tweets, not books, not YouTube/video) create or append the same
    stem under ``### Article highlights``. YouTube / Reader
    ``category=video`` highlights append ``### Transcript Highlights`` on
    the same stem note. Reader document events, share-link, YouTube share,
    and Raindrop do not write highlight pages. Child annotation documents
    are ignored.
    """
    if is_highlight_event(payload):
        bullet = format_readwise_bullet(payload)
        if not bullet:
            logger.info("Readwise event had no usable fields; skipping write")
            return {"success": True, "action": "ignored", "error": None, "file_path": None}
        return _write_buffet_bullet(payload, now=now)
    if is_reader_annotation_document(payload):
        logger.info(
            "Readwise document skipped (highlight/note or parent_id set): %s",
            payload.get("event_type", "unknown"),
        )
        return {"success": True, "action": "ignored", "error": None, "file_path": None}
    if is_document_event(payload):
        return _append_reader_document_knowledge_hub(payload, now=now)

    logger.info(
        "Readwise event ignored (not a highlight or document): %s",
        payload.get("event_type", "unknown"),
    )
    return {"success": True, "action": "ignored", "error": None, "file_path": None}
