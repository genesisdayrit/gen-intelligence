"""Dropbox helper for saving shared links to Obsidian Knowledge Hub."""

import json
import logging
import os
import re
from datetime import datetime, timezone

import dropbox
import pytz
import redis
import yaml
from dotenv import load_dotenv
from services.dropbox.client import get_dropbox_client as _get_dropbox_client
from openai import OpenAI

from .add_readwise_buffet import (
    append_wikilink_to_journal_buffet,
    journal_filename,
    reader_knowledge_hub_note_stem,
)
from .utils.dropbox_rev_safe import (
    create_or_defer,
    download_text_with_rev,
    update_with_retry,
)
from .utils.author_yaml import (
    author_frontmatter_value,
    author_yaml_field,
    is_plain_to_wikilink_author_upgrade,
    plain_author_label,
    quote_yaml_scalar,
    usable_author,
)
from .utils.date_helpers import get_effective_date
from .utils.substack_essay import (
    is_placeholder_substack_author,
    join_substack_author_label,
    should_replace_reader_author,
)
from .web_content_extractor import fetch_web_content

load_dotenv()

# Logging
logger = logging.getLogger(__name__)

# Redis configuration
redis_host = os.getenv('REDIS_HOST', 'localhost')
redis_port = int(os.getenv('REDIS_PORT', 6379))
redis_password = os.getenv('REDIS_PASSWORD', None)
redis_client = redis.Redis(host=redis_host, port=redis_port, password=redis_password, decode_responses=True)

# Timezone
timezone_str = os.getenv("SYSTEM_TIMEZONE", "US/Eastern")

ARTICLE_PEOPLE_EXTRACTION_PROMPT = """Given the title, author, and opening text of a web article, identify the author and any primary people or entities mentioned. Return ONLY a JSON array of names.

Include:
- The article author (if identifiable)
- People who are a primary subject of or prominently featured in the article
- Organizations or entities that are a primary focus

Do NOT include:
- People or entities only mentioned in passing
- Generic references (e.g., "researchers", "the company")

IMPORTANT: Always use full names (first and last name) for people. If you cannot determine someone's full name, omit them. The only exception is well-known single-word identifiers, brands, or aliases (e.g., "Banksy", "NASA", "OpenAI").

If there are no clearly identifiable people or entities, return an empty array: []

Examples:
- An article by Paul Graham about startups mentioning Sam Altman: ["Paul Graham", "Sam Altman"]
- A NYT profile of Jensen Huang: ["Jensen Huang"]
- A blog post by an unknown author with no notable people: []

Return ONLY the JSON array, no other text."""

# Max chars of body text to send for people extraction (~10k tokens)
_PEOPLE_EXTRACTION_BODY_LIMIT = 4000


def _extract_people_from_article(
    title: str | None, author: str | None, body_text: str | None
) -> list[str]:
    """Extract author and key people/entities from an article using gpt-4o.

    Returns a list of names, or empty list if none identified or API unavailable.
    """
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        return []

    parts = []
    if title:
        parts.append(f"Title: {title}")
    if author:
        parts.append(f"Author: {author}")
    if body_text:
        truncated = body_text[:_PEOPLE_EXTRACTION_BODY_LIMIT]
        parts.append(f"Article text:\n{truncated}")

    if not parts:
        return []

    try:
        client = OpenAI(api_key=api_key)
        response = client.chat.completions.create(
            model="gpt-4o",
            messages=[
                {"role": "system", "content": ARTICLE_PEOPLE_EXTRACTION_PROMPT},
                {"role": "user", "content": "\n\n".join(parts)},
            ],
            temperature=0.0,
        )
        content = response.choices[0].message.content
        if content:
            names = json.loads(content.strip())
            if isinstance(names, list):
                return [n for n in names if isinstance(n, str) and n.strip()]
        return []
    except Exception as e:
        logger.warning("Article people extraction failed: %s", e)
        return []


def _sanitize_obsidian_link(name: str) -> str:
    """Remove characters that are illegal in Obsidian [[]] links."""
    return re.sub(r'[\[\]|#^\\\\/]', '', name).strip()



def _find_knowledge_hub_path(dbx: dropbox.Dropbox, vault_path: str) -> str:
    """Find folder ending with '_Knowledge-Hub' in the vault."""
    result = dbx.files_list_folder(vault_path)

    while True:
        entries = getattr(result, "entries", None)
        if not isinstance(entries, (list, tuple)):
            break
        for entry in entries:
            if isinstance(entry, dropbox.files.FolderMetadata) and entry.name.endswith("_Knowledge-Hub"):
                return entry.path_lower

        if getattr(result, "has_more", False) is not True:
            break
        result = dbx.files_list_folder_continue(result.cursor)

    raise FileNotFoundError("Could not find '_Knowledge-Hub' folder in Dropbox")


def _sanitize_filename(title: str) -> str:
    """Replace invalid filename characters with underscores."""
    return re.sub(r'[\/:*?"<>|]', '_', title)


def _rewrite_stem_with_authors(
    title: str, old_author: str | None, new_label: str
) -> str:
    """Swap a `` by Substack`` suffix, or append authors onto a title-only stem."""
    if old_author:
        suffix = f" by {old_author}"
        if title.lower().endswith(suffix.lower()):
            base = title[: len(title) - len(suffix)].rstrip()
            return reader_knowledge_hub_note_stem(base, new_label) or title
    return reader_knowledge_hub_note_stem(title, new_label) or title


def _apply_resolved_substack_authors(
    *,
    link_title: str,
    author: str | None,
    extra_frontmatter: dict | None,
    substack_authors: object,
) -> tuple[str, str | None, dict | None]:
    """Use page bylines when Reader author is ``Substack`` or empty.

    Rewrites the Knowledge Hub stem (filename + heading + buffet wikilink)
    and the extra YAML author. Non-Substack extras and real Reader authors
    are left alone. Resolution failure is a no-op.
    """
    names = [n for n in (substack_authors or []) if isinstance(n, str) and n.strip()]
    if not names:
        return link_title, author, extra_frontmatter

    label = join_substack_author_label(names)
    extra_author = extra_frontmatter.get("author") if extra_frontmatter else None

    # Reader documents pass extra_frontmatter (stem is ``Title by Author``).
    # iOS share-link does not — keep its title-only filename.
    if extra_frontmatter is not None and should_replace_reader_author(
        extra_author, resolved=names
    ):
        extras = dict(extra_frontmatter)
        formatted = author_frontmatter_value(label)
        if formatted:
            extras["author"] = formatted
        extra_plain = plain_author_label(extra_author)
        placeholder = extra_plain if is_placeholder_substack_author(extra_plain) else None
        rewritten = _rewrite_stem_with_authors(link_title, placeholder, label)
        logger.info(
            "Replaced Reader Substack author with page byline(s): %s",
            label,
        )
        link_title = rewritten
        extra_frontmatter = extras
        author = label
        return link_title, author, extra_frontmatter

    if is_placeholder_substack_author(author) or not usable_author(author):
        author = label
    return link_title, author, extra_frontmatter


def _file_exists(dbx: dropbox.Dropbox, path: str) -> bool:
    """Check if a file already exists in Dropbox."""
    try:
        dbx.files_get_metadata(path)
        return True
    except dropbox.exceptions.ApiError as e:
        if e.error.is_path() and e.error.get_path().is_not_found():
            return False
        raise


def _get_file_content(dbx: dropbox.Dropbox, path: str) -> str | None:
    """Download and return file content from Dropbox.

    Returns None if file doesn't exist or download fails.
    """
    try:
        _, result = dbx.files_download(path)
        return result.content.decode('utf-8')
    except dropbox.exceptions.ApiError as e:
        if e.error.is_path() and e.error.get_path().is_not_found():
            return None
        raise
    except Exception as e:
        logger.warning("Failed to download file %s: %s", path, e)
        return None


def _extract_frontmatter(content: str) -> tuple[dict, str]:
    """Extract YAML frontmatter and body from markdown content.

    Returns tuple of (frontmatter_dict, body_content).
    If no frontmatter found, returns ({}, original_content).
    """
    # Match --- at start, then YAML content, then ---
    pattern = r'^---\s*\n(.*?)\n---\s*\n(.*)$'
    match = re.match(pattern, content, re.DOTALL)

    if match:
        try:
            frontmatter = yaml.safe_load(match.group(1)) or {}
            body = match.group(2)
            return frontmatter, body
        except yaml.YAMLError as e:
            logger.warning("Failed to parse YAML frontmatter: %s", e)

    return {}, content


def _update_journal_date(frontmatter: dict, today_date: str) -> dict:
    """Add today's date to Journal list if not already present.

    Args:
        frontmatter: The parsed YAML frontmatter
        today_date: Today's date string (e.g., "Jan 19, 2026")

    Returns:
        Updated frontmatter dict
    """
    journal_key = "Journal"
    today_link = f"[[{today_date}]]"

    if journal_key not in frontmatter:
        frontmatter[journal_key] = []

    journal = frontmatter[journal_key]

    # Ensure it's a list
    if not isinstance(journal, list):
        # If it's a single value, convert to list
        journal = [journal] if journal else []
        frontmatter[journal_key] = journal

    # Check if today's date is already in the list
    if today_link not in journal:
        journal.append(today_link)
        logger.info("Added journal date %s to existing file", today_date)

    return frontmatter


def _frontmatter_empty(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    if isinstance(value, (list, dict)) and not value:
        return True
    return False


def _prepare_author_frontmatter_value(value: object) -> str | list[str] | None:
    """Wikilink an author string or list for YAML. None when empty/junk."""
    if value is None or (isinstance(value, str) and not str(value).strip()):
        return None
    if isinstance(value, list) and not value:
        return None
    return author_frontmatter_value(value)


def _should_write_author(existing: object, new: str | list[str]) -> bool:
    """Fill empty author, or upgrade the same author(s) to the new YAML form.

    Accepts a plain-text scalar, the old comma-joined ``"[[A]], [[B]]"``
    string, or the new list of wikilinks.
    """
    if _frontmatter_empty(existing):
        return True
    return is_plain_to_wikilink_author_upgrade(existing, new)


def _merge_extra_frontmatter(frontmatter: dict, extra: dict | None) -> bool:
    """Set extra keys when missing or empty. Does not overwrite People or body.

    ``author`` is a quoted wikilink string (one person) or a list of those
    strings (several). A plain-text or comma-joined ``"[[A]], [[B]]"`` value
    is replaced only when it is the same author(s) as the incoming form.
    """
    if not extra:
        return False
    changed = False
    for key, value in extra.items():
        if value is None or (isinstance(value, str) and not str(value).strip()):
            continue
        if isinstance(value, list) and not value:
            continue
        if key == "author":
            prepared = _prepare_author_frontmatter_value(value)
            if not prepared:
                continue
            if _should_write_author(frontmatter.get(key), prepared):
                frontmatter[key] = prepared
                changed = True
            continue
        if _frontmatter_empty(frontmatter.get(key)):
            frontmatter[key] = value
            changed = True
    return changed


def _extra_frontmatter_yaml(
    extra: dict | None,
    *,
    skip_keys: set[str] | None = None,
) -> str:
    """YAML lines for optional extras. Empty string when omitted (iOS share-link)."""
    if not extra:
        return ""
    skip = skip_keys or set()
    lines: list[str] = []
    for key, value in extra.items():
        if key in skip:
            continue
        if value is None or (isinstance(value, str) and not str(value).strip()):
            continue
        if isinstance(value, list) and not value:
            continue
        if key == "author":
            prepared = _prepare_author_frontmatter_value(value)
            if not prepared:
                continue
            lines.append(author_yaml_field(prepared, key=key))
            continue
        rendered = str(value)
        if "[[" in rendered:
            rendered = quote_yaml_scalar(rendered)
        lines.append(f"{key}: {rendered}")
    if not lines:
        return ""
    return "\n" + "\n".join(lines)


def _rebuild_markdown(frontmatter: dict, body: str) -> str:
    """Rebuild markdown content with updated frontmatter.

    Preserves the exact format expected by Obsidian.
    """
    # Custom YAML dumping to match Obsidian format
    yaml_content = yaml.dump(
        frontmatter,
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
        width=float('inf')
    )

    return f"---\n{yaml_content}---\n\n{body.lstrip()}"


def _generate_title_from_url(url: str) -> str:
    """Generate a title from URL if none provided."""
    # Remove protocol
    title = re.sub(r'^https?://', '', url)
    # Remove trailing slashes
    title = title.rstrip('/')
    # Limit length
    if len(title) > 100:
        title = title[:100]
    return title


def get_predicted_link_path(url: str, title: str | None = None) -> dict:
    """Get the predicted file path for a shared link without creating the file.

    Args:
        url: The URL to save
        title: Optional title for the link. Uses URL if not provided.

    Returns:
        dict with keys:
            - vault_name: str | None
            - file_path: str | None (relative path within vault)
    """
    vault_path = os.getenv('DROPBOX_OBSIDIAN_VAULT_PATH')
    if not vault_path:
        return {"vault_name": None, "file_path": None}

    vault_name = vault_path.rstrip('/').split('/')[-1]
    knowledge_hub_folder = os.getenv('OBSIDIAN_KNOWLEDGE_HUB_FOLDER', '_Knowledge-Hub')
    link_title = title if title else _generate_title_from_url(url)
    try:
        from services.obsidian.add_spotify_episode import (
            canonical_spotify_episode_url,
            is_unusable_share_title,
            is_valid_spotify_episode_url,
        )

        if is_valid_spotify_episode_url(url):
            canonical = canonical_spotify_episode_url(url) or url
            if is_unusable_share_title(title):
                link_title = _generate_title_from_url(canonical)
    except Exception:
        pass
    filename = _sanitize_filename(link_title) + '.md'
    file_path = f"{knowledge_hub_folder}/{filename}"

    return {"vault_name": vault_name, "file_path": file_path}


def check_save_readiness() -> dict:
    """Check whether the service can currently accept and save new links.

    Runs through the same dependencies that an actual save relies on so the
    result can be used as a pre-flight / debugging signal (e.g. from the
    browser extension). Checks run in dependency order and stop probing
    Dropbox once an earlier Dropbox step fails, but every check still reports
    a status so the caller can see exactly what is wrong.

    Returns:
        dict with keys:
            - ready: bool (True only if every check passed)
            - checks: list[dict] each with {name, ok, detail}
    """
    checks: list[dict] = []

    def record(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})

    # 1. Vault path configured
    vault_path = os.getenv("DROPBOX_OBSIDIAN_VAULT_PATH")
    if vault_path:
        record("Vault path configured", True, vault_path)
    else:
        record("Vault path configured", False, "DROPBOX_OBSIDIAN_VAULT_PATH not set")

    # 2. Redis (caches the Dropbox access token)
    try:
        redis_client.ping()
        record("Redis reachable", True, f"{redis_host}:{redis_port}")
    except Exception as e:
        record("Redis reachable", False, str(e))

    # 3. Dropbox credentials present
    dropbox_creds_ok = all(
        os.getenv(k)
        for k in ("DROPBOX_ACCESS_KEY", "DROPBOX_ACCESS_SECRET", "DROPBOX_REFRESH_TOKEN")
    )
    if dropbox_creds_ok:
        record("Dropbox credentials present", True, "ACCESS_KEY, ACCESS_SECRET, REFRESH_TOKEN set")
    else:
        record(
            "Dropbox credentials present",
            False,
            "Missing one of DROPBOX_ACCESS_KEY / DROPBOX_ACCESS_SECRET / DROPBOX_REFRESH_TOKEN",
        )

    # 4. Dropbox connectivity (only if creds present)
    dbx = None
    if dropbox_creds_ok:
        try:
            dbx = _get_dropbox_client()
            account = dbx.users_get_current_account()
            record("Dropbox connection", True, f"Authenticated as {account.email}")
        except Exception as e:
            record("Dropbox connection", False, str(e))
            dbx = None
    else:
        record("Dropbox connection", False, "Skipped - credentials missing")

    # 5. Knowledge Hub folder reachable (needs both vault path and a Dropbox client)
    if dbx and vault_path:
        try:
            hub_path = _find_knowledge_hub_path(dbx, vault_path)
            record("Knowledge Hub folder", True, hub_path)
        except Exception as e:
            record("Knowledge Hub folder", False, str(e))
    else:
        record(
            "Knowledge Hub folder",
            False,
            "Skipped - requires vault path and Dropbox connection",
        )

    ready = all(check["ok"] for check in checks)
    return {"ready": ready, "checks": checks}


def add_shared_link(
    url: str,
    title: str | None = None,
    *,
    journal_date: str | None = None,
    extra_frontmatter: dict | None = None,
    readable_title: str | None = None,
) -> dict:
    """Create a new markdown file for a shared link in Knowledge Hub.

    If the file already exists, appends the journal date if not already present.
    Also backfills missing People and author fields if they are empty.

    Args:
        url: The URL to save
        title: Optional title for the link. Uses extracted or URL-derived title if not provided.
        journal_date: Optional 3am-aware journal date label (e.g. ``Aug 22, 2026``).
            When omitted, uses today in SYSTEM_TIMEZONE.
        extra_frontmatter: Optional YAML keys (e.g. Reader ``readwise_id``).
            Omitted on regular iOS share-link. On create they are written;
            on update they are set only when the existing key is empty.
        readable_title: Optional Readwise ``readable_title`` used to pick
            a stem when ``title`` is truncated and to disambiguate collisions.

    Returns:
        dict with keys:
            - success: bool
            - action: str | None ("created", "updated", "skipped", or "deferred")
            - error: str | None
            - file_path: str | None (relative path within vault)
            - vault_name: str | None (name of the Obsidian vault)
    """
    result = {"success": False, "action": None, "error": None, "file_path": None, "vault_name": None}

    vault_path = os.getenv('DROPBOX_OBSIDIAN_VAULT_PATH')
    if not vault_path:
        result["error"] = "DROPBOX_OBSIDIAN_VAULT_PATH not set"
        return result

    # Extract vault name from path (e.g., "/obsidian/personal" -> "personal")
    vault_name = vault_path.rstrip('/').split('/')[-1]
    result["vault_name"] = vault_name

    try:
        # Fetch web content (title, author, body text)
        web_content = fetch_web_content(url)
        extracted_title = web_content.get("title")
        author = web_content.get("author")
        body_text = web_content.get("body_text")

        dbx = _get_dropbox_client()
        knowledge_hub_path = _find_knowledge_hub_path(dbx, vault_path)

        # Title fallback chain: user-provided -> extracted -> URL-derived
        if title:
            link_title = title
        elif extracted_title:
            link_title = extracted_title
        else:
            link_title = _generate_title_from_url(url)

        link_title, author, extra_frontmatter = _apply_resolved_substack_authors(
            link_title=link_title,
            author=author,
            extra_frontmatter=extra_frontmatter,
            substack_authors=web_content.get("substack_authors"),
        )

        # Sanitize filename. Title-only (never interpolate wikilinked author;
        # a "Title by Author" stem must stay plain text with no ``[[``).
        filename = _sanitize_filename(link_title) + '.md'
        file_path = f"{knowledge_hub_path}/{filename}"
        note_stem = filename.removesuffix(".md")

        if extra_frontmatter:
            from services.obsidian.add_readwise_buffet import (
                remember_hub_path_for_book_id,
                resolve_readwise_hub_note,
            )

            extras_url = extra_frontmatter.get("URL") or url
            extras_id = extra_frontmatter.get("readwise_id")
            extras_book = extra_frontmatter.get("readwise_book_id")
            resolved = resolve_readwise_hub_note(
                dbx,
                knowledge_hub_path,
                stem=note_stem,
                url=str(extras_url) if extras_url else url,
                readwise_id=str(extras_id) if extras_id not in (None, "") else None,
                readwise_book_id=(
                    str(extras_book) if extras_book not in (None, "") else None
                ),
                title=link_title,
                readable_title=readable_title,
            )
            if resolved is not None:
                note_stem = resolved.stem
                if resolved.path:
                    file_path = resolved.path
                else:
                    filename = _sanitize_filename(note_stem) + ".md"
                    file_path = f"{knowledge_hub_path}/{filename}"

        # Calculate relative path within vault for Obsidian URL
        relative_file_path = file_path.replace(vault_path.lower(), '').lstrip('/')
        result["file_path"] = relative_file_path

        # Get timestamps
        system_tz = pytz.timezone(timezone_str)
        now_local = datetime.now(timezone.utc).astimezone(system_tz)
        now_utc = datetime.now(timezone.utc)

        # Format date for Journal link (e.g., "Jan 19, 2026"); 3am-aware
        if journal_date:
            formatted_local_date = str(journal_date).removesuffix(".md").strip()
        else:
            formatted_local_date = journal_filename(get_effective_date(now_local)).removesuffix(".md")

        defer_payload = {
            "url": url,
            "title": title,
            "journal_date": formatted_local_date,
            "extra_frontmatter": extra_frontmatter,
        }

        try:
            note = download_text_with_rev(dbx, file_path)
        except FileNotFoundError:
            note = None

        if note is not None and extra_frontmatter:
            from services.obsidian.add_readwise_buffet import (
                _disambiguate_hub_stem,
                _note_identity_conflicts,
            )

            extras_url = extra_frontmatter.get("URL") or url
            extras_id = extra_frontmatter.get("readwise_id")
            extras_book = extra_frontmatter.get("readwise_book_id")
            if _note_identity_conflicts(
                note.content,
                url=str(extras_url) if extras_url else url,
                readwise_id=str(extras_id) if extras_id not in (None, "") else None,
                readwise_book_id=(
                    str(extras_book) if extras_book not in (None, "") else None
                ),
            ):
                note_stem = _disambiguate_hub_stem(
                    dbx,
                    knowledge_hub_path,
                    note_stem,
                    title=link_title,
                    readable_title=readable_title,
                    url=str(extras_url) if extras_url else url,
                    readwise_id=str(extras_id) if extras_id not in (None, "") else None,
                    readwise_book_id=(
                        str(extras_book) if extras_book not in (None, "") else None
                    ),
                )
                filename = _sanitize_filename(note_stem) + ".md"
                file_path = f"{knowledge_hub_path}/{filename}"
                relative_file_path = file_path.replace(vault_path.lower(), "").lstrip("/")
                result["file_path"] = relative_file_path
                note = None

        if note is not None:
            logger.info("File already exists, checking journal date: %s", file_path)

            def apply_existing(content: str):
                frontmatter, body = _extract_frontmatter(content)
                today_link = f"[[{formatted_local_date}]]"
                existing_journals = frontmatter.get("Journal", [])
                if not isinstance(existing_journals, list):
                    existing_journals = [existing_journals] if existing_journals else []

                if today_link in existing_journals:
                    logger.info("Today's date already linked, skipping: %s", file_path)
                    return None, "skipped"

                frontmatter = _update_journal_date(frontmatter, formatted_local_date)

                existing_people = frontmatter.get("People", [])
                if not isinstance(existing_people, list):
                    existing_people = [existing_people] if existing_people else []

                if not existing_people:
                    people = _extract_people_from_article(extracted_title, author, body_text)
                    if people:
                        frontmatter["People"] = [
                            f"[[{_sanitize_obsidian_link(name)}]]" for name in people
                        ]
                        logger.info("Backfilled People field for existing file: %s", file_path)

                existing_author = frontmatter.get("author", "")
                prepared_author = _prepare_author_frontmatter_value(author)
                if prepared_author and _should_write_author(existing_author, prepared_author):
                    frontmatter["author"] = prepared_author
                    logger.info("Backfilled author field for existing file: %s", file_path)

                if _merge_extra_frontmatter(frontmatter, extra_frontmatter):
                    logger.info("Backfilled extra frontmatter for existing file: %s", file_path)

                frontmatter["modified time"] = now_utc.isoformat()
                return _rebuild_markdown(frontmatter, body), "updated"

            status, action, _updated = update_with_retry(
                dbx,
                file_path,
                apply_existing,
                downloaded=note,
                defer={
                    "source": "share_link",
                    "kind": "kh_update",
                    "payload_ref": url,
                    "target": file_path,
                    "payload": defer_payload,
                },
            )
            if status == "error":
                result["error"] = f"No Dropbox rev on download for {file_path}"
                return result
            if status == "deferred":
                result["success"] = True
                result["action"] = "deferred"
                return result
            if status == "updated":
                logger.info("Updated existing file with new journal date: %s", file_path)
                append_wikilink_to_journal_buffet(note_stem, formatted_local_date, dbx=dbx)
            if extra_frontmatter and extra_frontmatter.get("readwise_book_id"):
                from services.obsidian.add_readwise_buffet import remember_hub_path_for_book_id

                remember_hub_path_for_book_id(
                    extra_frontmatter.get("readwise_book_id"),
                    note.path,
                )
            result["success"] = True
            result["action"] = action or "skipped"
            return result

        # Build body section
        body_section = ""
        if body_text:
            body_section = f"\n{body_text}\n"

        # Build author field (wikilinked when present; empty string if not available)
        author_source = author
        url_value = url
        if extra_frontmatter:
            extra_url = extra_frontmatter.get("URL")
            if extra_url:
                url_value = extra_url
            extra_author = extra_frontmatter.get("author")
            if extra_author:
                author_source = extra_author

        author_field = author_yaml_field(author_source)

        extra_yaml = _extra_frontmatter_yaml(extra_frontmatter, skip_keys={"URL", "author"})

        # Extract people/entities using AI
        people = _extract_people_from_article(link_title, author, body_text)
        if people:
            people_lines = "\n".join(
                f'  - "[[{_sanitize_obsidian_link(name)}]]"' for name in people
            )
            people_yaml = f"\n{people_lines}"
        else:
            people_yaml = ""

        # Generate markdown content with YAML frontmatter
        markdown_content = f"""---
Journal:
  - "[[{formatted_local_date}]]"
created time: {now_utc.isoformat()}
modified time: {now_utc.isoformat()}
key words:
People:{people_yaml}
URL: {url_value}
{author_field}{extra_yaml}
Notes+Ideas:
Experiences:
Tags:
---

## {link_title}
{body_section}
"""

        created = create_or_defer(
            dbx,
            file_path,
            markdown_content,
            defer={
                "source": "share_link",
                "kind": "kh_create",
                "payload_ref": url,
                "target": file_path,
                "payload": defer_payload,
            },
        )
        if not created:
            result["success"] = True
            result["action"] = "deferred"
            return result

        logger.info("Created shared link file: %s", file_path)
        append_wikilink_to_journal_buffet(note_stem, formatted_local_date, dbx=dbx)
        if extra_frontmatter and extra_frontmatter.get("readwise_book_id"):
            from services.obsidian.add_readwise_buffet import remember_hub_path_for_book_id

            remember_hub_path_for_book_id(
                extra_frontmatter.get("readwise_book_id"),
                file_path,
            )
        result["success"] = True
        result["action"] = "created"

    except FileNotFoundError as e:
        result["error"] = str(e)
        logger.error("Knowledge Hub folder not found: %s", e)
    except EnvironmentError as e:
        result["error"] = str(e)
        logger.error("Environment error: %s", e)
    except Exception as e:
        result["error"] = str(e)
        logger.error("Unexpected error saving shared link: %s", e)

    return result
