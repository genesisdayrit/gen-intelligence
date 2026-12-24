"""Resolve real people authors for Substack *essays* saved via Readwise Reader.

Reader often sets ``author: "Substack"`` (the publisher) for ``/p/`` posts,
including custom domains. Knowledge Hub already fetches the article HTML in
``fetch_web_content``; this module reads that page (no extra HTTP) and pulls
Person names from JSON-LD or Substack ``publishedBylines``, dropping the
publication itself.
"""

from __future__ import annotations

import json
import logging
import re
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_JSON_LD_SCRIPT = re.compile(
    r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.I | re.S,
)
_PRELOADS_JSON_SCRIPT = re.compile(
    r'<script[^>]*id=["\']preloads-json["\'][^>]*>(.*?)</script>',
    re.I | re.S,
)
_WINDOW_PRELOADS = re.compile(
    r"window\._preloads\s*=\s*JSON\.parse\(\"((?:\\.|[^\"\\])*)\"\)",
)
_PUB_LEADING_THE = re.compile(r"^(the)\s+", re.I)
_PUB_TRAILING_KIND = re.compile(
    r"\s+(newsletter|blog|publication|substack)\s*$",
    re.I,
)
_ARTICLE_LD_TYPES = frozenset({"newsarticle", "article", "blogposting"})
_SUBSTACK_HTML_MARKERS = (
    "substackcdn.com",
    "cdn.substack.com",
    'id="preloads-json"',
    "id='preloads-json'",
    "window._preloads",
)


def _collapse(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _nonempty(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, list):
        return None
    text = str(value).strip()
    return text or None


def is_placeholder_substack_author(raw: object) -> bool:
    """True when the Reader/page author is the publisher name ``Substack``."""
    from services.obsidian.utils.author_yaml import plain_author_label

    text = plain_author_label(raw)
    return bool(text) and text.casefold() == "substack"


def is_substack_host(url: object) -> bool:
    """True for ``substack.com`` and ``*.substack.com`` (www stripped)."""
    text = _nonempty(url)
    if not text:
        return False
    host = (urlparse(text).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host == "substack.com" or host.endswith(".substack.com")


def html_looks_like_substack(html: object) -> bool:
    """Custom domains still load substackcdn assets or the Substack preloads."""
    text = _nonempty(html)
    if not text:
        return False
    return any(marker in text for marker in _SUBSTACK_HTML_MARKERS)


def is_substack_page(url: object = None, html: object = None) -> bool:
    return is_substack_host(url) or html_looks_like_substack(html)


def join_substack_author_label(names: list[str]) -> str:
    """Comma-join names for ``Title by Author`` stems and YAML splitting."""
    return ", ".join(name for name in names if name)


def _unique_names(names: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        text = _collapse(name)
        if not text:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def _publication_keys(names: list[str]) -> set[str]:
    keys = {"substack"}
    for name in names:
        text = _collapse(name)
        if not text:
            continue
        keys.add(text.casefold())
        stripped = _PUB_LEADING_THE.sub("", text)
        stripped = _PUB_TRAILING_KIND.sub("", stripped)
        stripped = _collapse(stripped)
        if stripped:
            keys.add(stripped.casefold())
    return keys


def _is_publication_byline(name: str, publication_keys: set[str]) -> bool:
    return _collapse(name).casefold() in publication_keys


def _ld_types(node: object) -> set[str]:
    if not isinstance(node, dict):
        return set()
    raw = node.get("@type")
    if raw is None:
        return set()
    values = raw if isinstance(raw, list) else [raw]
    return {str(item).casefold() for item in values if item}


def _person_name(node: object) -> str | None:
    if isinstance(node, str):
        return _collapse(node) or None
    if not isinstance(node, dict):
        return None
    types = _ld_types(node)
    if "organization" in types and "person" not in types:
        return None
    name = node.get("name")
    if isinstance(name, str):
        return _collapse(name) or None
    return None


def _names_from_author_field(raw: object) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        names: list[str] = []
        for item in raw:
            names.extend(_names_from_author_field(item))
        return names
    name = _person_name(raw)
    return [name] if name else []


def _publisher_name(node: object) -> str | None:
    if isinstance(node, str):
        return _collapse(node) or None
    if isinstance(node, dict):
        name = node.get("name")
        if isinstance(name, str):
            return _collapse(name) or None
    return None


def _walk_ld_blocks(block: object):
    if isinstance(block, list):
        for item in block:
            yield from _walk_ld_blocks(item)
        return
    if not isinstance(block, dict):
        return
    yield block
    graph = block.get("@graph")
    if graph is not None:
        yield from _walk_ld_blocks(graph)


def _parse_json_blob(raw: str) -> object | None:
    text = raw.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _json_ld_authors_and_pubs(html: str) -> tuple[list[str], list[str]]:
    authors: list[str] = []
    pubs: list[str] = []
    for match in _JSON_LD_SCRIPT.finditer(html):
        parsed = _parse_json_blob(match.group(1))
        if parsed is None:
            continue
        for block in _walk_ld_blocks(parsed):
            if _ld_types(block) & _ARTICLE_LD_TYPES:
                authors.extend(_names_from_author_field(block.get("author")))
                pub = _publisher_name(block.get("publisher"))
                if pub:
                    pubs.append(pub)
    return authors, pubs


def _unescape_js_json_string(raw: str) -> str | None:
    try:
        return json.loads(f'"{raw}"')
    except json.JSONDecodeError:
        return None


def _preloads_object(html: str) -> dict | None:
    match = _PRELOADS_JSON_SCRIPT.search(html)
    if match:
        parsed = _parse_json_blob(match.group(1))
        if isinstance(parsed, dict):
            return parsed
    match = _WINDOW_PRELOADS.search(html)
    if not match:
        return None
    unescaped = _unescape_js_json_string(match.group(1))
    if not unescaped:
        return None
    parsed = _parse_json_blob(unescaped)
    return parsed if isinstance(parsed, dict) else None


def _byline_names_and_pubs(html: str) -> tuple[list[str], list[str]]:
    data = _preloads_object(html)
    if not data:
        return [], []
    authors: list[str] = []
    pubs: list[str] = []
    pub = data.get("pub")
    pub_name = _publisher_name(pub) if isinstance(pub, dict) else None
    if pub_name:
        pubs.append(pub_name)
    post = data.get("post")
    bylines = post.get("publishedBylines") if isinstance(post, dict) else None
    if not isinstance(bylines, list):
        return authors, pubs
    for byline in bylines:
        if not isinstance(byline, dict):
            continue
        name = _person_name(byline)
        if name:
            authors.append(name)
        users = byline.get("publicationUsers")
        if not isinstance(users, list):
            continue
        for user in users:
            if not isinstance(user, dict):
                continue
            publication = user.get("publication")
            pub_name = _publisher_name(publication) if isinstance(publication, dict) else None
            if pub_name:
                pubs.append(pub_name)
    return authors, pubs


def _filter_people(names: list[str], publication_keys: set[str]) -> list[str]:
    return [
        name
        for name in _unique_names(names)
        if not _is_publication_byline(name, publication_keys)
    ]


def extract_substack_essay_authors(html: object, url: object = None) -> list[str]:
    """Person names from JSON-LD, else Substack ``publishedBylines``.

    Publication-name bylines (``Sublime``, ``The Sublime Newsletter``,
    ``Substack``) are dropped. Empty when the page is not Substack-like or
    structured data is missing — callers keep their existing author.
    """
    text = html if isinstance(html, str) else _nonempty(html)
    if not text or not is_substack_page(url, text):
        return []
    ld_authors, ld_pubs = _json_ld_authors_and_pubs(text)
    byline_authors, byline_pubs = _byline_names_and_pubs(text)
    publication_keys = _publication_keys([*ld_pubs, *byline_pubs])
    people = _filter_people(ld_authors, publication_keys)
    if people:
        return people
    return _filter_people(byline_authors, publication_keys)


def should_replace_reader_author(
    reader_author: object, *, resolved: list[str]
) -> bool:
    """Replace Reader author when it is ``Substack`` or empty, and we have people."""
    if not resolved:
        return False
    if is_placeholder_substack_author(reader_author):
        return True
    from services.obsidian.utils.author_yaml import plain_author_label

    return not plain_author_label(reader_author)
