import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock

import pytest
import requests
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from urllib3.response import HTTPResponse

from hn_digest import fetching
from hn_digest.config import Config
from hn_digest.fetching import FetchError, Story

ARTICLE = (
    "A database engine reduces latency by batching disk writes and preserving transactions. " * 12
)


def test_extraction_discards_navigation_and_preserves_article():
    html = f"""<html><head><title>Database design</title></head><body>
    <nav>MENU JUNK</nav><aside>ADVERTISEMENT JUNK</aside>
    <article><h1>A new database</h1><p>{ARTICLE}</p><p>{ARTICLE}</p></article>
    <footer>FOOTER JUNK</footer><script>SCRIPT JUNK</script></body></html>"""
    text = fetching.extract_html(html, "https://example.org/article")
    assert "batching disk writes" in text
    assert "JUNK" not in text


def test_github_readme_selected_over_file_list():
    html = f'<body><div>File list</div><article class="markdown-body"><h1>README</h1><pre>{ARTICLE}</pre></article></body>'
    text = fetching.extract_html(html, "https://github.com/example/repo")
    assert "README" in text
    assert "File list" not in text


def test_access_challenge_is_not_an_article():
    with pytest.raises(FetchError, match="access challenge"):
        fetching.extract_html(
            f"<title>Just a moment...</title><p>{ARTICLE}</p>", "https://example.org"
        )


def test_ask_hn_uses_post_text_without_fetching(monkeypatch):
    download = MagicMock(side_effect=AssertionError("Network must not be used"))
    monkeypatch.setattr(fetching, "download", download)
    story = Story(
        1,
        "Ask HN",
        "https://news.ycombinator.com/item?id=1",
        text=f"<p>{ARTICLE}</p>",
        is_self_post=True,
    )
    assert fetching.fetch_article_text(MagicMock(), story, Config()).startswith("A database")
    download.assert_not_called()


def test_binary_content_not_sent_to_llm(monkeypatch):
    monkeypatch.setattr(
        fetching,
        "download",
        lambda *args, **kwargs: (b"binary", "image/png", "https://example.org"),
    )
    with pytest.raises(FetchError, match="content type"):
        fetching.fetch_article_text(MagicMock(), Story(1, "Image", "https://example.org"), Config())


def test_plain_text_truncated(monkeypatch):
    monkeypatch.setattr(
        fetching,
        "download",
        lambda *args, **kwargs: (ARTICLE.encode(), "text/plain", "https://example.org"),
    )
    text = fetching.fetch_article_text(
        MagicMock(), Story(1, "Text", "https://example.org"), Config(scrape_char_limit=300)
    )
    assert len(text) == 300


def pdf_bytes():
    writer = PdfWriter()
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    for text in (ARTICLE, "SECOND PAGE CONTENT " * 20):
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 50 750 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_pdf_is_extracted_with_page_limit(monkeypatch):
    monkeypatch.setattr(
        fetching,
        "download",
        lambda *args, **kwargs: (
            pdf_bytes(),
            "application/octet-stream",
            "https://example.org/paper",
        ),
    )
    text = fetching.fetch_article_text(
        MagicMock(), Story(1, "Paper", "https://example.org/paper"), Config(pdf_page_limit=1)
    )
    assert "database engine" in text
    assert "SECOND PAGE" not in text


def test_invalid_pdf_preserves_parser_diagnostics(monkeypatch):
    monkeypatch.setattr(
        fetching,
        "download",
        lambda *args, **kwargs: (
            b"%PDF-1.0\nCorrupt payload",
            "application/pdf",
            "https://example.org",
        ),
    )
    with pytest.raises(FetchError, match="PdfReadError|PdfStreamError") as error:
        fetching.fetch_article_text(MagicMock(), Story(1, "Paper", "https://example.org"), Config())
    assert error.value.code == "parse_error"


def test_top_stories_replace_deleted_items_and_include_self_posts(monkeypatch):
    items = {
        "topstories.json": [1, 2, 3, 4],
        "1.json": {"deleted": True},
        "2.json": {"type": "story", "title": "Ask HN", "text": ARTICLE},
        "3.json": {"type": "story", "title": "Article", "url": "https://example.org"},
    }
    monkeypatch.setattr(
        fetching,
        "download",
        lambda session, url, config: (
            json.dumps(items[url.rsplit("/", 1)[-1]]).encode(),
            "application/json",
            url,
        ),
    )
    stories = fetching.get_top_stories(MagicMock(), Config(story_limit=2))
    assert [story.id for story in stories] == [2, 3]
    assert stories[0].is_self_post
    assert stories[0].discussion_url.endswith("id=2")


def test_empty_hn_response_fails(monkeypatch):
    monkeypatch.setattr(
        fetching, "download", lambda *args: (b"[]", "application/json", "https://example.org")
    )
    with pytest.raises(FetchError, match="no top story IDs"):
        fetching.get_top_stories(MagicMock(), Config())


def test_stream_size_limit_and_response_cleanup():
    response = MagicMock()
    response.headers = {}
    response.iter_content.return_value = [b"123", b"456"]
    session = MagicMock()
    session.get.return_value.__enter__.return_value = response
    with pytest.raises(FetchError, match="MAX_DOWNLOAD_BYTES"):
        fetching.download(session, "https://example.org", Config(max_download_bytes=5))
    session.get.return_value.__exit__.assert_called_once()
    assert "verify" not in session.get.call_args.kwargs


def test_http_error_propagates():
    session = MagicMock()
    session.get.return_value.__enter__.return_value.raise_for_status.side_effect = (
        requests.HTTPError("503")
    )
    with pytest.raises(requests.HTTPError):
        fetching.download(session, "https://example.org", Config())


def test_http_retries_are_bounded_and_only_apply_to_get():
    with fetching.make_session(Config(max_retries=2)) as session:
        retry = session.get_adapter("https://").max_retries
        assert retry.total == 2
        assert retry.allowed_methods == {"GET"}
        assert retry.retry_after_max == 30
        assert not retry.raise_on_status
        assert 403 not in retry.status_forcelist


def test_form_explanations_survive_and_empty_main_does_not_hide_them(monkeypatch):
    monkeypatch.setattr(fetching.trafilatura, "extract", lambda *args, **kwargs: None)
    html = f"""<body><form><label>SEARCH CONTROL</label><input value="PRIVATE INPUT">
    <div><p>{ARTICLE}</p></div><button>SUBMIT CONTROL</button></form>
    <main hidden><p>HIDDEN TEMPLATE</p></main><main></main></body>"""
    text = fetching.extract_html(html, "https://example.org/interactive")
    assert "batching disk writes" in text
    assert "CONTROL" not in text
    assert "PRIVATE INPUT" not in text
    assert "HIDDEN TEMPLATE" not in text


def test_primary_extractor_failure_falls_back_to_readable_article(monkeypatch):
    monkeypatch.setattr(
        fetching.trafilatura, "extract", MagicMock(side_effect=ValueError("parser failure"))
    )
    assert ARTICLE.strip() in fetching.extract_html(
        f"<article><p>{ARTICLE}</p></article>", "https://example.org"
    )


def test_structured_article_body_is_recovered_without_using_social_descriptions(monkeypatch):
    monkeypatch.setattr(fetching.trafilatura, "extract", lambda *args, **kwargs: None)
    data = {"@graph": [{"@type": "NewsArticle", "articleBody": ARTICLE}]}
    html = (
        '<meta property="og:description" content="TEASER ONLY">'
        '<script type="application/ld+json">invalid json</script>'
        f'<script type="application/ld+json">{json.dumps(data)}</script><body></body>'
    )
    assert fetching.extract_html(html, "https://example.org") == ARTICLE.strip()


def test_static_article_inside_noscript_is_recovered_without_script_execution():
    html = (
        '<script src="/bundle.js"></script><div id="root"></div>'
        f"<noscript><main><article><p>{ARTICLE}</p>"
        "<aside>ADVERTISEMENT</aside><p hidden>HIDDEN</p></article></main></noscript>"
    )
    diagnostics = {}
    text = fetching.extract_html(html, "https://example.org", diagnostics=diagnostics)
    assert text == ARTICLE.strip()
    assert diagnostics["method"] == "Publisher noscript article"
    assert diagnostics["noscript_article_characters"] == len(text)


def test_script_shell_failure_records_extraction_diagnostics(monkeypatch):
    monkeypatch.setattr(
        fetching,
        "download",
        lambda *args, **kwargs: (
            b'<script src="/bundle.js"></script><div id="root"></div>',
            "text/html",
            "https://example.org",
        ),
    )
    diagnostics = {}
    with pytest.raises(FetchError, match="no article text") as error:
        fetching.fetch_article_text(
            MagicMock(), Story(1, "Shell", "https://example.org"), Config(), diagnostics=diagnostics
        )
    assert error.value.code == "possible_javascript_shell"
    assert diagnostics["readable_characters"] == 0
    assert diagnostics["external_or_module_scripts"] == 1


def test_extraction_recovers_documentation_from_interactive_page_sidebar():
    html = (
        '<script src="/app.js"></script><main><canvas></canvas><aside>'
        f"<details><summary>About the simulation</summary><p>{ARTICLE}</p>"
        "<p hidden>HIDDEN</p><nav><p>MENU</p></nav></details>"
        f"<details><summary>Privacy notice</summary><p>{ARTICLE * 2} TRACKING</p></details>"
        "</aside></main>"
    )
    diagnostics = {}
    text = fetching.extract_html(html, "https://example.org", diagnostics=diagnostics)
    assert text == ARTICLE.strip()
    assert diagnostics["method"] == "Publisher documentation panel"


@pytest.mark.parametrize("original_status", [200, 567])
def test_tencent_alternate_requires_the_publisher_readme(monkeypatch, original_status):
    source = "https://hy.tencent.ai/research/hymath?langVersion=en"
    fallback = fetching.PUBLISHER_ALTERNATES[("hy.tencent.ai", "/research/hymath")]
    response = requests.Response()
    response.status_code = 567
    response.url = source
    original = (
        requests.HTTPError("opaque upstream text", response=response)
        if original_status == 567
        else (b'<script src="/app.js"></script>', "text/html", source)
    )
    download = MagicMock(
        side_effect=[
            original,
            (
                f'<article class="markdown-body"><p>{ARTICLE}</p></article>'.encode(),
                "text/html",
                fallback,
            ),
        ]
    )
    monkeypatch.setattr(fetching, "download", download)
    diagnostics = {}
    assert (
        fetching.fetch_article_text(
            MagicMock(), Story(1, "HYM140", source), Config(), diagnostics=diagnostics
        )
        == ARTICLE.strip()
    )
    assert diagnostics["content_url"] == fallback
    assert diagnostics["original_failure"] == (
        "http_567" if original_status == 567 else "possible_javascript_shell"
    )
    assert [call.args[1] for call in download.call_args_list] == [source, fallback]


def test_tencent_alternate_does_not_replace_original_with_github_navigation(monkeypatch):
    url = "https://hy.tencent.ai/research/hymath"
    fallback = fetching.PUBLISHER_ALTERNATES[("hy.tencent.ai", "/research/hymath")]
    monkeypatch.setattr(
        fetching,
        "download",
        MagicMock(
            side_effect=[
                FetchError("Timeout", code="download_timeout"),
                (f"<body>{ARTICLE}</body>".encode(), "text/html", fallback),
            ]
        ),
    )
    diagnostics = {}
    with pytest.raises(FetchError, match="Timeout"):
        fetching.fetch_article_text(
            MagicMock(), Story(1, "HYM140", url), Config(), diagnostics=diagnostics
        )
    assert diagnostics["alternate_result"] == "expected_readme_unavailable"


@pytest.mark.parametrize("text", [ARTICLE, "A one-line teaser."])
def test_linked_story_uses_only_substantial_submission_text(monkeypatch, text):
    download = MagicMock(side_effect=FetchError("HTTP 403", code="access_forbidden"))
    monkeypatch.setattr(fetching, "download", download)
    story = Story(42, "Demo", "https://example.org/demo", text=f"<p>{text}</p>")
    diagnostics = {}
    if text == ARTICLE:
        assert (
            fetching.fetch_article_text(MagicMock(), story, Config(), diagnostics=diagnostics)
            == ARTICLE.strip()
        )
        assert diagnostics["content_url"] == story.discussion_url
        assert diagnostics["original_failure"] == "access_forbidden"
    else:
        with pytest.raises(FetchError, match="HTTP 403"):
            fetching.fetch_article_text(MagicMock(), story, Config(), diagnostics=diagnostics)
    download.assert_called_once()


@pytest.mark.parametrize(("max_retries", "previous_retries"), [(0, 0), (1, 0), (2, 1)])
def test_interrupted_download_restarts_only_once_with_retry_budget(
    monkeypatch, max_retries, previous_retries
):
    def broken_body(*args, **kwargs):
        yield b"partial body"
        raise requests.exceptions.ChunkedEncodingError("upstream detail")

    url = "https://example.org/article"
    responses = []
    for chunks in (broken_body(), [ARTICLE.encode()]):
        response = MagicMock(url=url, status_code=200, history=[])
        response.headers = {"Content-Type": "text/plain"}
        response.raw.retries.history = [None] * previous_retries
        response.iter_content.return_value = chunks
        response.__enter__.return_value = response
        responses.append(response)
    session = MagicMock()
    session.get.side_effect = responses
    diagnostics = {}
    monkeypatch.setattr(fetching.time, "sleep", MagicMock())
    if max_retries and not previous_retries:
        assert (
            fetching.download(
                session, url, Config(max_retries=max_retries), diagnostics=diagnostics
            )[0]
            == ARTICLE.encode()
        )
        assert len(diagnostics["downloads"]) == 2
    else:
        with pytest.raises(FetchError, match="body was interrupted"):
            fetching.download(
                session, url, Config(max_retries=max_retries), diagnostics=diagnostics
            )
        assert len(diagnostics["downloads"]) == 1
    first = diagnostics["downloads"][0]
    assert first["error"] == "interrupted_download"
    assert first["size_bytes"] == len(b"partial body")
    assert "upstream detail" not in json.dumps(diagnostics)


def test_legacy_blogger_link_uses_publisher_https_url(monkeypatch):
    url = "https://publisher.blogspot.com/2026/12/post.html?m=1"
    download = MagicMock(return_value=(ARTICLE.encode(), "text/plain", url))
    monkeypatch.setattr(fetching, "download", download)
    story = Story(1, "Blogger", url.replace("https:", "http:"))
    assert fetching.fetch_article_text(MagicMock(), story, Config()) == ARTICLE.strip()
    assert download.call_args.args[1] == url


@pytest.mark.parametrize(
    ("path", "include_body"), [("post", True), ("different", True), ("post", False)]
)
def test_substack_fallback_requires_the_same_post_and_an_article_body(
    monkeypatch, path, include_body
):
    source = "https://publication.substack.com/p/post"
    feed_url = "https://publication.substack.com/feed"
    body = f"<content:encoded><![CDATA[<article><p>{ARTICLE}</p></article>]]></content:encoded>"
    feed = (
        '<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><item>'
        f"<link>https://publication.substack.com/p/{path}</link><description>{ARTICLE}</description>"
        f"{body if include_body else ''}</item></channel></rss>"
    )
    download = MagicMock(
        side_effect=[
            FetchError("Source returned HTTP 403", code="access_forbidden"),
            (feed.encode(), "application/rss+xml", feed_url),
        ]
    )
    monkeypatch.setattr(fetching, "download", download)
    diagnostics = {}
    if path == "post" and include_body:
        text = fetching.fetch_article_text(
            MagicMock(), Story(1, "Post", source), Config(), diagnostics=diagnostics
        )
        assert text == ARTICLE.strip()
        assert diagnostics["method"] == "Publisher RSS article"
        assert diagnostics["feed_result"] == "matched_article"
    else:
        with pytest.raises(FetchError, match="HTTP 403"):
            fetching.fetch_article_text(
                MagicMock(), Story(1, "Post", source), Config(), diagnostics=diagnostics
            )
        assert diagnostics["feed_result"] == (
            "no_full_body" if path == "post" else "article_not_in_feed"
        )
    assert [call.args[1] for call in download.call_args_list] == [source, feed_url]


def test_google_challenge_redirect_is_not_followed_and_query_values_are_redacted():
    response = requests.Response()
    response.status_code = 302
    response.url = "https://publisher.example/article"
    response.headers["Location"] = "https://www.google.com/sorry/index?q=PRIVATE-CHALLENGE"
    response._content = b""
    response._content_consumed = True
    session = MagicMock()
    with fetching.make_session(Config()) as configured:
        hook = configured.hooks["response"][0]
        session.get.side_effect = lambda *args, **kwargs: hook(response)
        diagnostics = {}
        with pytest.raises(FetchError, match="Google access challenge") as error:
            fetching.fetch_article_text(
                session, Story(1, "Post", response.url), Config(), diagnostics=diagnostics
            )
    assert error.value.code == "access_challenge"
    session.get.assert_called_once()
    attempt = diagnostics["downloads"][0]
    assert attempt["http_status"] == 302
    assert attempt["final_url"] == response.url
    assert "/sorry/index" in attempt["redirect_target"]
    assert "PRIVATE-CHALLENGE" not in json.dumps(diagnostics)


def test_paid_structured_content_is_not_used_as_a_fallback(monkeypatch):
    monkeypatch.setattr(fetching.trafilatura, "extract", lambda *args, **kwargs: None)
    data = {"@type": "NewsArticle", "articleBody": ARTICLE, "isAccessibleForFree": False}
    html = f'<script type="application/ld+json">{json.dumps(data)}</script><body>TEASER</body>'
    assert fetching.extract_html(html, "https://example.org") == "TEASER"


@pytest.mark.parametrize("url", ["https://www.youtube.com/watch?v=123", "https://youtu.be/123"])
def test_video_pages_are_explicitly_unavailable_without_a_transcript(monkeypatch, url):
    download = MagicMock()
    monkeypatch.setattr(fetching, "download", download)
    with pytest.raises(FetchError, match="requires a transcript"):
        fetching.fetch_article_text(MagicMock(), Story(1, "Video", url), Config())
    download.assert_not_called()


def test_exhausted_http_rate_limit_keeps_status_in_failure_reason():
    response = MagicMock(status_code=429)
    session = MagicMock()
    session.get.return_value.__enter__.return_value = response
    with pytest.raises(FetchError, match="HTTP 429.*retry budget exhausted"):
        fetching.fetch_article_text(session, Story(1, "Title", "https://example.org"), Config())


def test_http_rate_limit_waits_before_first_retry():
    retry = fetching.LoggedRetry(total=2, backoff_factor=1)
    first = retry.increment(method="GET", url="/article", response=HTTPResponse(status=429))
    second = first.increment(method="GET", url="/article", response=HTTPResponse(status=429))
    assert first.get_backoff_time() == 1
    assert second.get_backoff_time() == 2


def test_invalid_http_retry_hint_uses_backoff_and_excessive_wait_is_not_shortened():
    retry = fetching.LoggedRetry(total=2, retry_after_max=30)
    assert retry.get_retry_after(HTTPResponse(headers={"Retry-After": "invalid"})) is None
    with pytest.raises(FetchError, match="skipping instead of retrying early"):
        retry.get_retry_after(HTTPResponse(headers={"Retry-After": "3600"}))


@pytest.mark.parametrize("final_status", [200, 429])
def test_http_adapter_retries_rate_limits_and_preserves_the_final_response(
    monkeypatch, final_status
):
    sleep = MagicMock()
    monkeypatch.setattr("urllib3.util.retry.time.sleep", sleep)
    statuses = [429, 429, final_status]

    class Handler(BaseHTTPRequestHandler):
        count = 0

        def do_GET(self):
            status = statuses[self.count]
            type(self).count += 1
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(ARTICLE)))
            self.end_headers()
            self.wfile.write(ARTICLE.encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/article"
        try:
            with fetching.make_session(Config(max_retries=2)) as session:
                session.trust_env = False
                if final_status == 200:
                    assert fetching.fetch_article_text(session, Story(1, "Title", url), Config())
                else:
                    with pytest.raises(FetchError, match="HTTP 429.*retry budget exhausted"):
                        fetching.fetch_article_text(session, Story(1, "Title", url), Config())
        finally:
            server.shutdown()
            thread.join(timeout=2)
    assert Handler.count == 3
    assert [call.args[0] for call in sleep.call_args_list] == [1, 2]
