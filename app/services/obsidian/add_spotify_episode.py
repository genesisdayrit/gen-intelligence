"""Dropbox helper for saving Spotify episode links to Obsidian Knowledge Hub."""

from __future__ import annotations

import html
import logging
import os
import re
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx
import pytz

from services.spotify.saved_tracks import spotify_request

from .add_readwise_buffet import (
    append_wikilink_to_journal_buffet,
    find_hub_note_by_identity,
    journal_filename,
)
from .add_shared_link import (
    _extract_frontmatter,
    _file_exists,
    _find_knowledge_hub_path,
    _frontmatter_empty,
    _get_dropbox_client,
    _merge_extra_frontmatter,
    _rebuild_markdown,
    _sanitize_filename,
    _update_journal_date,
)
from .utils.author_yaml import author_frontmatter_value, quote_yaml_scalar
from .utils.date_helpers import get_effective_date
from .utils.dropbox_rev_safe import create_or_defer, update_with_retry

logger = logging.getLogger(__name__)

SPOTIFY_EPISODE_API_URL = "https://api.spotify.com/v1/episodes/{episode_id}"
SPOTIFY_OEMBED_URL = "https://open.spotify.com/oembed"
SPOTIFY_CANONICAL_EPISODE_URL = "https://open.spotify.com/episode/{episode_id}"

# Spotify IDs are 22-character base62.
_EPISODE_ID_RE = re.compile(r"^[A-Za-z0-9]{22}$")
_SPOTIFY_URI_RE = re.compile(r"^spotify:episode:([A-Za-z0-9]{22})$", re.I)
_EPISODE_PATH_RE = re.compile(
    r"^(?:/intl-[a-z]{2}(?:-[a-z]{2})?)?/episode/([A-Za-z0-9]{22})$",
    re.I,
)
_GENERIC_SPOTIFY_TITLES = frozenset({"spotify"})

# Block/break tags become newlines so each <p> is its own paragraph.
_HTML_BR = re.compile(r"(?i)<br\s*/?>")
_HTML_BLOCK_CLOSE = re.compile(r"(?i)</(?:p|div|li|h[1-6]|blockquote|tr|section|article)>")
_HTML_BLOCK_OPEN = re.compile(r"(?i)<(?:p|div|li|h[1-6]|blockquote|tr|section|article)\b[^>]*>")
_HTML_TAG = re.compile(r"<[^>]+>")

# MM:SS, H:MM:SS, or HH:MM:SS, with optional " - " / " — " / " – " / ": " separator.
_CHAPTER_LINE_RE = re.compile(
    r"""
    ^
    (?P<ts>(?:\d{1,2}:)?\d{1,2}:\d{2})
    (?:
        \s+[-—–]\s+
        | \s*:\s+
        | \s+
    )
    (?P<title>\S.*)
    $
    """,
    re.VERBOSE,
)


def _sanitize_obsidian_link(name: str) -> str:
    """Remove characters that are illegal in Obsidian [[]] links."""
    return re.sub(r"[\[\]|#^\\\\/]", "", name).strip()


def extract_spotify_episode_id(url: str | None) -> str | None:
    """Return the 22-character episode id, or None if this is not an episode URL."""
    text = (url or "").strip()
    if not text:
        return None
    uri_match = _SPOTIFY_URI_RE.match(text)
    if uri_match:
        return uri_match.group(1)
    parsed = urlparse(text)
    host = (parsed.netloc or "").split(":")[0].lower()
    if host not in {"open.spotify.com"}:
        return None
    path = (parsed.path or "").rstrip("/")
    path_match = _EPISODE_PATH_RE.fullmatch(path)
    if not path_match:
        return None
    episode_id = path_match.group(1)
    if not _EPISODE_ID_RE.fullmatch(episode_id):
        return None
    return episode_id


def is_valid_spotify_episode_url(url: str | None) -> bool:
    """True when ``url`` is a Spotify episode HTTP URL or ``spotify:episode:`` URI."""
    return extract_spotify_episode_id(url) is not None


def canonical_spotify_episode_url(url: str | None) -> str | None:
    """``https://open.spotify.com/episode/{id}`` with no tracking params."""
    episode_id = extract_spotify_episode_id(url)
    if not episode_id:
        return None
    return SPOTIFY_CANONICAL_EPISODE_URL.format(episode_id=episode_id)


def is_unusable_share_title(title: str | None) -> bool:
    """True when the share-sheet title should not become the note filename.

    iOS Spotify share sends the episode URL itself as ``title``. Generic
    ``Spotify`` labels and ``spotify:`` URIs are equally useless.
    """
    text = (title or "").strip()
    if not text:
        return True
    if text.casefold() in _GENERIC_SPOTIFY_TITLES:
        return True
    if is_valid_spotify_episode_url(text):
        return True
    lowered = text.casefold()
    if "open.spotify.com" in lowered:
        return True
    if lowered.startswith("spotify:"):
        return True
    return False


def _usable_share_title(title: str | None) -> str | None:
    text = (title or "").strip()
    if not text or is_unusable_share_title(text):
        return None
    return text


def html_description_to_paragraphs(html_description: str | None) -> list[str]:
    """Turn Spotify ``html_description`` into clean text paragraphs.

    Unescapes HTML entities (``&#34;``, ``&#39;``, ``&#64;``, …), converts
    block/break tags to newlines, and strips remaining tags. Empty
    ``<p><br /></p>`` spacers are dropped.
    """
    raw = (html_description or "").strip()
    if not raw:
        return []
    text = _HTML_BR.sub("\n", raw)
    text = _HTML_BLOCK_CLOSE.sub("\n", text)
    text = _HTML_BLOCK_OPEN.sub("\n", text)
    text = _HTML_TAG.sub("", text)
    text = html.unescape(text).replace("\xa0", " ")
    paragraphs: list[str] = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = re.sub(r"[ \t]+", " ", line).strip()
        if stripped:
            paragraphs.append(stripped)
    return paragraphs


def parse_chapter_line(line: str) -> tuple[str, str] | None:
    """Return ``(timestamp, title)`` when ``line`` is a timestamped chapter."""
    text = (line or "").strip()
    if not text:
        return None
    match = _CHAPTER_LINE_RE.match(text)
    if not match:
        return None
    title = match.group("title").strip()
    if not title:
        return None
    return match.group("ts"), title


def split_description_and_chapters(
    paragraphs: list[str],
) -> tuple[list[str], list[tuple[str, str]]]:
    """Pull timestamped chapter lines out of description paragraphs.

    A ``## Chapters`` section is only warranted when at least two chapter
    lines are present; otherwise the lines stay in the description.
    """
    chapters: list[tuple[str, str]] = []
    description: list[str] = []
    for paragraph in paragraphs:
        parsed = parse_chapter_line(paragraph)
        if parsed:
            chapters.append(parsed)
        else:
            description.append(paragraph)
    if len(chapters) < 2:
        return paragraphs, []
    return description, chapters


def parse_episode_description(
    html_description: str | None,
    plain_description: str | None = None,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Prefer ``html_description``; fall back to plain ``description`` text."""
    paragraphs = html_description_to_paragraphs(html_description)
    if not paragraphs and (plain_description or "").strip():
        paragraphs = [plain_description.strip()]
    return split_description_and_chapters(paragraphs)


def format_duration_ms(duration_ms: object) -> str | None:
    """Format millisecond duration as ``M:SS`` or ``H:MM:SS``."""
    try:
        total_ms = int(duration_ms)
    except (TypeError, ValueError):
        return None
    if total_ms < 0:
        return None
    total_seconds = total_ms // 1000
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def episode_creator_names(show_name: str | None, publisher: str | None) -> list[str]:
    """Show name then publisher, skipping blanks and identical duplicates."""
    names: list[str] = []
    show = (show_name or "").strip()
    pub = (publisher or "").strip()
    if show:
        names.append(show)
    if pub and pub.casefold() != show.casefold():
        names.append(pub)
    return names


def episode_author_value(
    show_name: str | None, publisher: str | None
) -> str | list[str] | None:
    """Wikilinked YAML ``author`` value for show + publisher.

    Built per-name so a show title like ``The Fractal Podcast`` is not
    comma-joined with the publisher and then refused as a person-name split.
    """
    links: list[str] = []
    seen: set[str] = set()
    for name in episode_creator_names(show_name, publisher):
        formatted = author_frontmatter_value(name)
        pieces: list[str]
        if isinstance(formatted, list):
            pieces = formatted
        elif formatted:
            pieces = [formatted]
        else:
            target = _sanitize_obsidian_link(name)
            pieces = [f"[[{target}]]"] if target else []
        for piece in pieces:
            key = piece.casefold()
            if key in seen:
                continue
            seen.add(key)
            links.append(piece)
    if not links:
        return None
    if len(links) == 1:
        return links[0]
    return links


def _author_yaml_field(value: str | list[str] | None) -> str:
    """Hand-built ``author:`` YAML. Does not re-split show names."""
    if not value:
        return "author: "
    if isinstance(value, list):
        items = "\n".join(f"  - {quote_yaml_scalar(item)}" for item in value)
        return f"author:\n{items}"
    if "[[" in value:
        return f"author: {quote_yaml_scalar(value)}"
    return f"author: {value}"


def _episode_extra_yaml(
    *,
    release_date: str | None,
    duration: str | None,
    duration_ms: int | None,
) -> str:
    lines: list[str] = []
    if release_date:
        lines.append(f"release_date: {release_date}")
    if duration:
        lines.append(f"duration: {quote_yaml_scalar(duration)}")
    if duration_ms is not None:
        lines.append(f"duration_ms: {duration_ms}")
    if not lines:
        return ""
    return "\n" + "\n".join(lines)


def render_episode_body(
    title: str,
    description_paragraphs: list[str],
    chapters: list[tuple[str, str]],
) -> str:
    """Markdown body: heading, description paragraphs, optional chapters."""
    parts = [f"## {title}", ""]
    if description_paragraphs:
        parts.append("\n\n".join(description_paragraphs))
        parts.append("")
    if len(chapters) >= 2:
        parts.append("## Chapters")
        parts.append("")
        for timestamp, chapter_title in chapters:
            parts.append(f"- {timestamp} {chapter_title}")
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def _empty_metadata(canonical_url: str) -> dict:
    return {
        "name": None,
        "show_name": None,
        "publisher": None,
        "canonical_url": canonical_url,
        "release_date": None,
        "duration_ms": None,
        "html_description": None,
        "description": None,
        "source": None,
    }


def _metadata_from_web_api(payload: dict, canonical_url: str) -> dict:
    show = payload.get("show") if isinstance(payload.get("show"), dict) else {}
    duration_ms = payload.get("duration_ms")
    try:
        duration_ms = int(duration_ms) if duration_ms is not None else None
    except (TypeError, ValueError):
        duration_ms = None
    external = payload.get("external_urls") if isinstance(payload.get("external_urls"), dict) else {}
    api_url = (external.get("spotify") or "").strip()
    return {
        "name": (payload.get("name") or "").strip() or None,
        "show_name": (show.get("name") or "").strip() or None,
        "publisher": (show.get("publisher") or "").strip() or None,
        "canonical_url": canonical_spotify_episode_url(api_url) or canonical_url,
        "release_date": (payload.get("release_date") or "").strip() or None,
        "duration_ms": duration_ms,
        "html_description": payload.get("html_description") or None,
        "description": (payload.get("description") or "").strip() or None,
        "source": "web_api",
    }


def _fetch_oembed_title(canonical_url: str) -> str | None:
    try:
        with httpx.Client(timeout=10.0) as client:
            response = client.get(
                SPOTIFY_OEMBED_URL,
                params={"url": canonical_url},
            )
        if response.status_code != 200:
            logger.warning(
                "Spotify oEmbed returned HTTP %s for %s",
                response.status_code,
                canonical_url,
            )
            return None
        data = response.json()
        title = data.get("title") if isinstance(data, dict) else None
        if isinstance(title, str) and title.strip():
            return title.strip()
    except Exception as exc:
        logger.warning("Spotify oEmbed failed for %s: %s", canonical_url, exc)
    return None


def fetch_spotify_episode_metadata(episode_id: str) -> dict:
    """Web API first (show + publisher); oEmbed title-only fallback.

    Never raises. Missing credentials / non-200 / network errors leave
    fields empty so the caller can fall back to ``add_shared_link``.
    """
    canonical_url = SPOTIFY_CANONICAL_EPISODE_URL.format(episode_id=episode_id)
    metadata = _empty_metadata(canonical_url)
    try:
        response = spotify_request(
            "GET",
            SPOTIFY_EPISODE_API_URL.format(episode_id=episode_id),
            params={"market": "US"},
        )
        if response.status_code == 200:
            payload = response.json()
            if isinstance(payload, dict) and (payload.get("name") or payload.get("id")):
                return _metadata_from_web_api(payload, canonical_url)
            logger.warning("Spotify episode API returned unexpected JSON for %s", episode_id)
        else:
            logger.warning(
                "Spotify episode API returned HTTP %s for %s",
                response.status_code,
                episode_id,
            )
    except Exception as exc:
        logger.warning("Spotify episode API failed for %s: %s", episode_id, exc)

    oembed_title = _fetch_oembed_title(canonical_url)
    if oembed_title:
        metadata["name"] = oembed_title
        metadata["source"] = "oembed"
    return metadata


def resolve_episode_title(metadata: dict, share_title: str | None = None) -> str | None:
    """Prefer API/oEmbed ``name``; ignore iOS share-sheet URL titles."""
    name = (metadata.get("name") or "").strip()
    if name:
        return name
    return _usable_share_title(share_title)


def add_spotify_episode_link(
    url: str,
    title: str | None = None,
    *,
    journal_date: str | None = None,
) -> dict:
    """Create or update a Knowledge Hub note for a Spotify episode.

    Filename and heading come from the episode ``name`` (never the iOS
    share-sheet URL). Existing notes are reused by stem / canonical URL
    and are not renamed or body-clobbered.

    Returns keys: success, action, error, title, description, stem,
    file_path, canonical_url, fallback.
    """
    result = {
        "success": False,
        "action": None,
        "error": None,
        "title": None,
        "description": None,
        "stem": None,
        "file_path": None,
        "canonical_url": None,
        "fallback": False,
    }

    episode_id = extract_spotify_episode_id(url)
    if not episode_id:
        result["error"] = "Not a Spotify episode URL"
        result["fallback"] = True
        return result

    canonical_url = SPOTIFY_CANONICAL_EPISODE_URL.format(episode_id=episode_id)
    result["canonical_url"] = canonical_url

    metadata = fetch_spotify_episode_metadata(episode_id)
    result["canonical_url"] = metadata.get("canonical_url") or canonical_url
    canonical_url = result["canonical_url"]

    episode_title = resolve_episode_title(metadata, title)
    result["title"] = episode_title

    description_paragraphs, chapters = parse_episode_description(
        metadata.get("html_description"),
        metadata.get("description"),
    )
    cleaned_description = "\n\n".join(description_paragraphs) or None
    result["description"] = cleaned_description

    if not episode_title:
        result["error"] = "Spotify episode metadata unavailable"
        result["fallback"] = True
        return result

    vault_path = os.getenv("DROPBOX_OBSIDIAN_VAULT_PATH")
    if not vault_path:
        result["error"] = "DROPBOX_OBSIDIAN_VAULT_PATH not set"
        return result

    timezone_str = os.getenv("SYSTEM_TIMEZONE", "US/Eastern")
    author_value = episode_author_value(
        metadata.get("show_name"), metadata.get("publisher")
    )
    duration = format_duration_ms(metadata.get("duration_ms"))
    duration_ms = metadata.get("duration_ms")
    release_date = metadata.get("release_date")

    try:
        dbx = _get_dropbox_client()
        knowledge_hub_path = _find_knowledge_hub_path(dbx, vault_path)

        note_stem = _sanitize_filename(episode_title)
        filename = note_stem + ".md"
        file_path = f"{knowledge_hub_path}/{filename}"

        found = find_hub_note_by_identity(
            dbx,
            knowledge_hub_path,
            stem=note_stem,
            title=episode_title,
            url=canonical_url,
        )
        existing_content = None
        if found:
            file_path, existing_content = found
            note_stem = file_path.rsplit("/", 1)[-1].removesuffix(".md")
            logger.info("Spotify KH note reused; keeping existing stem %s", note_stem)

        system_tz = pytz.timezone(timezone_str)
        now_local = datetime.now(timezone.utc).astimezone(system_tz)
        now_utc = datetime.now(timezone.utc)
        if journal_date:
            formatted_local_date = str(journal_date).removesuffix(".md").strip()
        else:
            formatted_local_date = journal_filename(
                get_effective_date(now_local)
            ).removesuffix(".md")

        result["stem"] = note_stem
        result["file_path"] = file_path

        defer_payload = {
            "url": url,
            "title": title,
            "journal_date": formatted_local_date,
        }

        extra_frontmatter: dict = {}
        if release_date:
            extra_frontmatter["release_date"] = release_date
        if duration:
            extra_frontmatter["duration"] = duration
        if duration_ms is not None:
            extra_frontmatter["duration_ms"] = duration_ms

        if existing_content is not None or _file_exists(dbx, file_path):
            logger.info("File already exists, checking journal date: %s", file_path)

            def apply_existing(content: str):
                frontmatter, body = _extract_frontmatter(content)
                today_link = f"[[{formatted_local_date}]]"
                existing_journals = frontmatter.get("Journal", [])
                if not isinstance(existing_journals, list):
                    existing_journals = [existing_journals] if existing_journals else []

                already_linked = today_link in existing_journals
                if already_linked:
                    extras_changed = False
                    if _frontmatter_empty(frontmatter.get("author")) and author_value:
                        frontmatter["author"] = author_value
                        extras_changed = True
                    existing_url = frontmatter.get("URL") or frontmatter.get("url")
                    if _frontmatter_empty(existing_url):
                        frontmatter["URL"] = canonical_url
                        extras_changed = True
                    if _merge_extra_frontmatter(frontmatter, extra_frontmatter):
                        extras_changed = True
                    if extras_changed:
                        frontmatter["modified time"] = now_utc.isoformat()
                        return _rebuild_markdown(frontmatter, body), "skipped"
                    logger.info("Today's date already linked, skipping: %s", file_path)
                    return None, "skipped"

                frontmatter = _update_journal_date(frontmatter, formatted_local_date)
                if _frontmatter_empty(frontmatter.get("author")) and author_value:
                    frontmatter["author"] = author_value
                existing_url = frontmatter.get("URL") or frontmatter.get("url")
                if _frontmatter_empty(existing_url):
                    frontmatter["URL"] = canonical_url
                _merge_extra_frontmatter(frontmatter, extra_frontmatter)
                frontmatter["modified time"] = now_utc.isoformat()
                return _rebuild_markdown(frontmatter, body), "updated"

            status, action, _updated = update_with_retry(
                dbx,
                file_path,
                apply_existing,
                defer={
                    "source": "spotify",
                    "kind": "kh_update",
                    "payload_ref": canonical_url,
                    "target": file_path,
                    "payload": defer_payload,
                },
            )
            if status == "missing":
                logger.warning("Could not download existing file, skipping: %s", file_path)
                result["success"] = True
                result["action"] = "skipped"
                return result
            if status == "error":
                result["error"] = f"No Dropbox rev on download for {file_path}"
                return result
            if status == "deferred":
                result["success"] = True
                result["action"] = "deferred"
                return result
            if status == "updated" and action == "updated":
                logger.info("Updated existing Spotify episode file: %s", file_path)
                append_wikilink_to_journal_buffet(
                    note_stem, formatted_local_date, dbx=dbx
                )
            result["success"] = True
            result["action"] = action or "skipped"
            return result

        author_field = _author_yaml_field(author_value)
        extra_yaml = _episode_extra_yaml(
            release_date=release_date,
            duration=duration,
            duration_ms=duration_ms,
        )
        body = render_episode_body(episode_title, description_paragraphs, chapters)

        markdown_content = f"""---
Journal:
  - "[[{formatted_local_date}]]"
created time: {now_utc.isoformat()}
modified time: {now_utc.isoformat()}
key words:
People:
URL: {canonical_url}
{author_field}{extra_yaml}
Notes+Ideas:
Experiences:
Tags:
  - spotify
---

{body}"""

        created = create_or_defer(
            dbx,
            file_path,
            markdown_content,
            defer={
                "source": "spotify",
                "kind": "kh_create",
                "payload_ref": canonical_url,
                "target": file_path,
                "payload": defer_payload,
            },
        )
        if not created:
            result["success"] = True
            result["action"] = "deferred"
            return result

        logger.info("Created Spotify episode file: %s", file_path)
        append_wikilink_to_journal_buffet(note_stem, formatted_local_date, dbx=dbx)
        result["success"] = True
        result["action"] = "created"

    except FileNotFoundError as exc:
        result["error"] = str(exc)
        logger.error("Knowledge Hub folder not found: %s", exc)
    except EnvironmentError as exc:
        result["error"] = str(exc)
        logger.error("Environment error: %s", exc)
    except Exception as exc:
        result["error"] = str(exc)
        logger.error("Unexpected error saving Spotify episode: %s", exc)

    return result
