"""Substack essay author resolution from JSON-LD / publishedBylines."""

import json
import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("TG_WEBHOOK_SECRET", "test-secret")
os.environ.setdefault("LINK_SHARE_API_KEY", "test-link-api-key")
os.environ.setdefault("MANUS_API_KEY", "test-manus-key")
os.environ.setdefault("READWISE_WEBHOOK_SECRET", "test-readwise-secret")

from services.obsidian.utils.substack_essay import (  # noqa: E402
    extract_substack_essay_authors,
    html_looks_like_substack,
    is_placeholder_substack_author,
    is_substack_host,
    is_substack_page,
    join_substack_author_label,
    should_replace_reader_author,
)
from services.obsidian.web_content_extractor import fetch_web_content  # noqa: E402


def _substack_html(
    *,
    authors: list[str],
    publisher: str,
    bylines: list[str] | None = None,
    include_cdn: bool = True,
    include_json_ld: bool = True,
    include_preloads: bool = True,
) -> str:
    parts = ["<!doctype html><html><head>"]
    if include_json_ld:
        ld = {
            "@context": "https://schema.org",
            "@type": "NewsArticle",
            "author": [{"@type": "Person", "name": name} for name in authors],
            "publisher": {"@type": "Organization", "name": publisher},
        }
        parts.append(
            f'<script type="application/ld+json">{json.dumps(ld)}</script>'
        )
        parts.append(
            '<script type="application/ld+json">'
            '{"@type":"BreadcrumbList","itemListElement":[]}'
            "</script>"
        )
    if include_preloads:
        preloads = {
            "pub": {"name": publisher},
            "post": {
                "publishedBylines": [
                    {"name": name} for name in (bylines if bylines is not None else authors)
                ]
            },
        }
        parts.append(
            f'<script type="application/json" id="preloads-json">'
            f"{json.dumps(preloads)}</script>"
        )
    parts.append("</head><body>")
    if include_cdn:
        parts.append('<img src="https://substackcdn.com/image/fetch/cover.jpg">')
    parts.append("<article>hello</article></body></html>")
    return "".join(parts)


def test_placeholder_substack_author_any_case_and_wikilink():
    assert is_placeholder_substack_author("Substack")
    assert is_placeholder_substack_author("substack")
    assert is_placeholder_substack_author("SUBSTACK")
    assert is_placeholder_substack_author("[[Substack]]")
    assert not is_placeholder_substack_author("Michelle Varghese")
    assert not is_placeholder_substack_author("")
    assert not is_placeholder_substack_author(None)


def test_substack_host_detects_publication_subdomain_not_custom_domain():
    assert is_substack_host("https://yehudismilchtein.substack.com/p/familiar-strangers")
    assert is_substack_host("https://www.substack.com/@someone")
    assert not is_substack_host("https://www.varghoose.com/p/the-great-raw-chicken-debate")
    assert not is_substack_host("https://www.theverge.com/black-friday")


def test_custom_domain_detected_via_substackcdn_marker():
    html = _substack_html(authors=["Michelle Varghese"], publisher="Varghoose")
    assert html_looks_like_substack(html)
    assert is_substack_page("https://www.varghoose.com/p/the-great-raw-chicken-debate", html)
    assert not html_looks_like_substack("<html><body>no markers</body></html>")
    assert not is_substack_page("https://www.varghoose.com/p/post", "<html></html>")


def test_extract_substack_domain_json_ld_author():
    html = _substack_html(
        authors=["Yehudis Milchtein"],
        publisher="Strangers with Benefits",
    )
    url = "https://yehudismilchtein.substack.com/p/familiar-strangers"
    assert extract_substack_essay_authors(html, url=url) == ["Yehudis Milchtein"]


def test_extract_custom_domain_via_page_markers():
    html = _substack_html(
        authors=["Michelle Varghese"],
        publisher="Michelle Elisabeth Varghese",
    )
    url = "https://www.varghoose.com/p/the-great-raw-chicken-debate"
    assert "substack" not in url.lower().split("/")[2]
    assert extract_substack_essay_authors(html, url=url) == ["Michelle Varghese"]


def test_extract_multi_author_json_ld():
    html = _substack_html(
        authors=["Aditya Agarwal", "Gopal Raman"],
        publisher="South Park Commons",
    )
    url = "https://blog.southparkcommons.com/p/dimensions-of-excellence-at-spc"
    assert extract_substack_essay_authors(html, url=url) == [
        "Aditya Agarwal",
        "Gopal Raman",
    ]
    assert join_substack_author_label(
        extract_substack_essay_authors(html, url=url)
    ) == "Aditya Agarwal, Gopal Raman"


def test_drops_publication_name_byline():
    html = _substack_html(
        authors=["Sublime", "Sari Azout"],
        publisher="The Sublime Newsletter",
        bylines=["Sublime", "Sari Azout"],
    )
    url = "https://sublimeinternet.substack.com/p/the-art-of-asking-questions"
    assert extract_substack_essay_authors(html, url=url) == ["Sari Azout"]


def test_json_ld_preferred_over_bylines_when_people_remain():
    html = _substack_html(
        authors=["Yehudis Milchtein"],
        publisher="Strangers with Benefits",
        bylines=["Someone Else"],
    )
    assert extract_substack_essay_authors(
        html, url="https://yehudismilchtein.substack.com/p/familiar-strangers"
    ) == ["Yehudis Milchtein"]


def test_falls_back_to_bylines_when_json_ld_is_only_publication():
    html = _substack_html(
        authors=["Sublime"],
        publisher="The Sublime Newsletter",
        bylines=["Sari Azout", "Sublime"],
    )
    assert extract_substack_essay_authors(
        html, url="https://sublimeinternet.substack.com/p/post"
    ) == ["Sari Azout"]


def test_bylines_used_when_json_ld_missing():
    html = _substack_html(
        authors=["Michelle Varghese"],
        publisher="Michelle Elisabeth Varghese",
        include_json_ld=False,
    )
    assert extract_substack_essay_authors(
        html, url="https://www.varghoose.com/p/post"
    ) == ["Michelle Varghese"]


def test_non_substack_html_is_not_parsed():
    html = """<!doctype html><html><head>
    <script type="application/ld+json">
    {"@type":"NewsArticle","author":{"@type":"Person","name":"Casey Newton"},
     "publisher":{"@type":"Organization","name":"The Verge"}}
    </script></head><body>hi</body></html>"""
    assert extract_substack_essay_authors(
        html, url="https://www.theverge.com/black-friday"
    ) == []


def test_organization_json_ld_author_skipped():
    html = """<!doctype html><html><head>
    <script type="application/ld+json">
    {"@type":"NewsArticle",
     "author":{"@type":"Organization","name":"South Park Commons"},
     "publisher":{"@type":"Organization","name":"South Park Commons"}}
    </script>
    <script type="application/json" id="preloads-json">
    {"pub":{"name":"South Park Commons"},"post":{"publishedBylines":[]}}
    </script>
    </head><body><img src="https://substackcdn.com/x.jpg"></body></html>"""
    assert extract_substack_essay_authors(
        html, url="https://blog.southparkcommons.com/p/post"
    ) == []


def test_should_replace_reader_author_only_when_substack_or_empty():
    names = ["Michelle Varghese"]
    assert should_replace_reader_author("Substack", resolved=names)
    assert should_replace_reader_author("[[Substack]]", resolved=names)
    assert should_replace_reader_author(None, resolved=names)
    assert should_replace_reader_author("", resolved=names)
    assert not should_replace_reader_author("Casey Newton", resolved=names)
    assert not should_replace_reader_author("Substack", resolved=[])


def test_fetch_web_content_returns_substack_authors_without_extra_logic_in_caller():
    html = _substack_html(
        authors=["Yehudis Milchtein"],
        publisher="Strangers with Benefits",
    )
    response = MagicMock()
    response.status_code = 200
    response.text = html
    metadata = MagicMock()
    metadata.title = "Familiar Strangers"
    metadata.author = "Substack"
    metadata.date = "2026-12-10"

    with patch("services.obsidian.web_content_extractor.httpx.Client") as mock_client, \
         patch("services.obsidian.web_content_extractor.trafilatura.extract", return_value="body"), \
         patch(
             "services.obsidian.web_content_extractor.trafilatura.extract_metadata",
             return_value=metadata,
         ):
        mock_client.return_value.__enter__.return_value.get.return_value = response
        result = fetch_web_content(
            "https://yehudismilchtein.substack.com/p/familiar-strangers"
        )

    assert result["substack_authors"] == ["Yehudis Milchtein"]
    assert result["author"] == "Yehudis Milchtein"


def test_fetch_web_content_skips_substack_parse_on_ordinary_pages():
    html = "<html><body>not substack</body></html>"
    response = MagicMock()
    response.status_code = 200
    response.text = html
    metadata = MagicMock()
    metadata.title = "Our Black Friday sale ends soon"
    metadata.author = "The Verge"
    metadata.date = None

    with patch("services.obsidian.web_content_extractor.httpx.Client") as mock_client, \
         patch("services.obsidian.web_content_extractor.trafilatura.extract", return_value="body"), \
         patch(
             "services.obsidian.web_content_extractor.trafilatura.extract_metadata",
             return_value=metadata,
         ):
        mock_client.return_value.__enter__.return_value.get.return_value = response
        result = fetch_web_content("https://www.theverge.com/black-friday")

    assert result["substack_authors"] is None
    assert result["author"] == "The Verge"
