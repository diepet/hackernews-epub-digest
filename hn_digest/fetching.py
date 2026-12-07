"""Bounded HTTP downloads, HN metadata, and article extraction."""

import io
import json
import re
import time
from copy import deepcopy
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree

import requests
import structlog
import trafilatura
from bs4 import BeautifulSoup
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from requests.adapters import HTTPAdapter
from trafilatura.settings import DEFAULT_CONFIG
from urllib3.exceptions import InvalidHeader
from urllib3.util.retry import Retry

from hn_digest.config import Config
from hn_digest.logging_config import safe_url

log = structlog.get_logger(__name__)
HN_API = "https://hacker-news.firebaseio.com/v0"
CHALLENGE_TITLES = (
    "just a moment",
    "attention required",
    "access denied",
    "robot or human",
    "verify you are human",
    "security check",
)
MIN_ARTICLE_LENGTH = 200
CONTENT_ENCODED = "{http://purl.org/rss/1.0/modules/content/}encoded"
# Exact article paths with independently published material from the same authors.
PUBLISHER_ALTERNATES = {
    ("hy.tencent.ai", "/research/hymath"): (
        "https://github.com/Tencent-Hunyuan/Hyra-results/tree/main/AI4Science/"
        "Results%20of%20benchmark%20HYM140"
    ),
}
DOCUMENTATION_HEADINGS = re.compile(
    r"^(?:about(?: the .+)?|how (?:it|this|the .+) works|documentation|"
    r"instructions|getting started|user guide)[:?]?$",
    re.I,
)


class FetchError(RuntimeError):
    """A source could not be retrieved or contained no usable text."""

    def __init__(self, message: str, *, code: str = "source_error", **details):
        super().__init__(message)
        self.code = code
        self.details = details


class InterruptedDownload(FetchError):
    """A connection failed after the response headers arrived."""


@dataclass(frozen=True)
class Story:
    id: int
    title: str
    url: str
    author: str = "Unknown"
    text: str = ""
    is_self_post: bool = False

    @property
    def discussion_url(self) -> str:
        return f"https://news.ycombinator.com/item?id={self.id}"


def http_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname)
    except ValueError:
        return False


def google_challenge(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.hostname in {"www.google.com", "google.com"} and parsed.path.startswith("/sorry/")


def describe_response(response: requests.Response) -> dict:
    return {
        "final_url": safe_url(response.url),
        "http_status": response.status_code,
        "content_type": response.headers.get("Content-Type", "").lower() or "not provided",
        "redirects": [
            {"url": safe_url(hop.url), "http_status": hop.status_code} for hop in response.history
        ],
        "retries": sum(
            len(getattr(getattr(hop.raw, "retries", None), "history", ()) or ())
            for hop in [*response.history, response]
        ),
        **(
            {"challenge_detected": True}
            if response.headers.get("cf-mitigated", "").lower() == "challenge"
            else {}
        ),
    }


def stop_challenge_redirect(response: requests.Response, **kwargs) -> None:
    location = response.headers.get("Location")
    if response.is_redirect and location:
        target = urljoin(response.url, location)
        if http_url(target) and google_challenge(target):
            response.close()
            raise requests.HTTPError("Redirected to a Google access challenge", response=response)


class LoggedRetry(Retry):
    """Expose transient network retries without printing request headers or error bodies."""

    def get_backoff_time(self):
        delay = super().get_backoff_time()
        # Give the server time to recover before repeating a failed request.
        return max(1.0, delay) if self.history and self.history[-1].status else delay

    def get_retry_after(self, response):
        value = response.headers.get("Retry-After")
        if value is None:
            return None
        try:
            # Do not shorten the server's requested wait to our maximum and retry too early.
            delay = Retry(retry_after_max=float("inf")).parse_retry_after(value)
        except InvalidHeader:
            log.warning("Ignoring invalid HTTP Retry-After header", stage="Source")
            return None
        if delay > self.retry_after_max:
            raise FetchError(
                f"Source requested an HTTP cooldown longer than {self.retry_after_max:g}s; "
                "skipping instead of retrying early",
                code="http_cooldown",
                http_status=response.status,
                retry_after_seconds=delay,
            )
        return delay

    def increment(self, method=None, url=None, response=None, error=None, **kwargs):
        retry = super().increment(method=method, url=url, response=response, error=error, **kwargs)
        delay = retry.get_retry_after(response) if response is not None else None
        pool = kwargs.get("_pool")
        if pool is not None and url:
            url = urljoin(f"{pool.scheme}://{pool.host}", url)
        stage = "HN" if url and ("/v0/item/" in url or "topstories.json" in url) else "Source"
        log.warning(
            "HTTP request failed temporarily; retrying",
            stage=stage,
            url=safe_url(url or ""),
            retry=len(retry.history),
            reason=f"HTTP {response.status}" if response is not None else type(error).__name__,
            seconds=delay or retry.get_backoff_time(),
        )
        return retry


def make_session(config: Config) -> requests.Session:
    session = requests.Session()
    session.max_redirects = 8
    session.hooks["response"].append(stop_challenge_redirect)
    session.headers.update(
        {
            "User-Agent": "Mozilla/5.0 (compatible; HackerNewsEPUBDigest/0.2)",
            "Accept": "text/html,application/xhtml+xml,application/pdf,text/plain;q=0.9,*/*;q=0.1",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    retry = LoggedRetry(
        total=config.max_retries,
        backoff_factor=1,
        backoff_max=10,
        retry_after_max=30,
        status_forcelist=(408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524),
        allowed_methods=frozenset({"GET"}),
        raise_on_status=False,
    )
    for scheme in ("https://", "http://"):
        session.mount(scheme, HTTPAdapter(max_retries=retry))
    return session


def download(
    session: requests.Session, url: str, config: Config, *, diagnostics: dict | None = None
) -> tuple[bytes, str, str]:
    try:
        return download_attempt(session, url, config, diagnostics)
    except InterruptedDownload as exc:
        if not config.max_retries or exc.details["retries"]:
            raise
        log.info(
            "Restarting interrupted response once",
            stage="Source",
            url=safe_url(url),
            seconds=1,
        )
        time.sleep(1)
        return download_attempt(session, url, config, diagnostics)


def download_attempt(
    session: requests.Session, url: str, config: Config, diagnostics: dict | None
) -> tuple[bytes, str, str]:
    attempt = {"request_url": safe_url(url)}
    if diagnostics is not None:
        diagnostics.setdefault("downloads", []).append(attempt)
    started = time.monotonic()
    try:
        return read_response(session, url, config, attempt, started)
    except requests.RequestException as exc:
        attempt["error"] = type(exc).__name__
        if exc.response is not None:
            attempt.update(describe_response(exc.response))
            if exc.response.is_redirect and exc.response.headers.get("Location"):
                target = urljoin(exc.response.url, exc.response.headers["Location"])
                attempt["redirect_target"] = safe_url(target)
                if http_url(target) and google_challenge(target):
                    attempt["error"] = "access_challenge"
                    raise FetchError(
                        "Publisher redirected to a Google access challenge", code="access_challenge"
                    ) from exc
        raise
    except FetchError as exc:
        attempt["error"] = exc.code
        attempt.update(exc.details)
        raise
    finally:
        attempt["duration_seconds"] = round(time.monotonic() - started, 2)
        if attempt.get("error"):
            log.warning(
                "HTTP download failed",
                stage="HN" if url.startswith(HN_API + "/") else "Source",
                **attempt,
            )


def read_response(
    session: requests.Session, url: str, config: Config, attempt: dict, started: float
) -> tuple[bytes, str, str]:
    if not http_url(url):
        raise FetchError("Unsupported source URL", code="unsupported_url")
    if google_challenge(url):
        raise FetchError("Source URL is a Google access challenge", code="access_challenge")
    with session.get(
        url, timeout=(config.http_timeout, config.http_timeout), stream=True
    ) as response:
        attempt.update(describe_response(response))
        if response.history:
            log.info(
                "HTTP redirects followed",
                stage="Source",
                final_url=attempt["final_url"],
                redirects=attempt["redirects"],
            )
        if attempt.get("challenge_detected") and 200 <= response.status_code < 300:
            raise FetchError("Source returned an access challenge", code="access_challenge")
        if response.status_code == 429:
            raise FetchError(
                "Source returned HTTP 429 (rate limited; HTTP retry budget exhausted)",
                code="rate_limited",
            )
        if response.status_code in {401, 403}:
            raise FetchError(
                f"Source returned HTTP {response.status_code} "
                f"({'authentication required' if response.status_code == 401 else 'access forbidden'})",
                code="authentication_required"
                if response.status_code == 401
                else "access_forbidden",
            )
        response.raise_for_status()
        length = response.headers.get("Content-Length", "")
        if length.isdecimal():
            attempt["content_length_bytes"] = int(length)
        if length.isdecimal() and int(length) > config.max_download_bytes:
            raise FetchError("Source exceeds MAX_DOWNLOAD_BYTES", code="download_size_limit")
        chunks = []
        size = 0
        try:
            for chunk in response.iter_content(chunk_size=65536):
                size += len(chunk)
                attempt["size_bytes"] = size
                if size > config.max_download_bytes:
                    raise FetchError(
                        "Source exceeds MAX_DOWNLOAD_BYTES", code="download_size_limit"
                    )
                if time.monotonic() - started > config.http_timeout * (config.max_retries + 2):
                    raise FetchError("Source exceeded download time limit", code="download_timeout")
                chunks.append(chunk)
        except (
            requests.exceptions.ChunkedEncodingError,
            requests.ConnectionError,
            requests.Timeout,
        ) as exc:
            raise InterruptedDownload(
                "HTTP response body was interrupted",
                code="interrupted_download",
                network_error=type(exc).__name__,
                retries=attempt["retries"],
            ) from exc
        content_type = response.headers.get("Content-Type", "").lower()
        attempt["size_bytes"] = size
        # Item metadata is logged at DEBUG; article downloads are visible at INFO.
        emit = log.debug if url.startswith(HN_API + "/") else log.info
        emit(
            "Download complete",
            stage="Source",
            url=safe_url(response.url),
            http_status=response.status_code,
            content_type=content_type or "not provided",
            size_bytes=size,
            retries=attempt["retries"],
            duration_seconds=round(time.monotonic() - started, 2),
        )
        return b"".join(chunks), content_type, response.url


def get_top_stories(session: requests.Session, config: Config) -> list[Story]:
    started = time.monotonic()
    log.info("Fetching top stories from Hacker News", stage="HN", requested=config.story_limit)
    content, _, _ = download(session, f"{HN_API}/topstories.json", config)
    ids = json.loads(content)
    if not isinstance(ids, list) or not ids:
        raise FetchError("HN returned no top story IDs")
    stories = []
    checked = 0
    log.info("Top story IDs received", stage="HN", available=len(ids))
    # Replace deleted/unavailable entries instead of silently returning fewer stories.
    for story_id in ids[: config.story_limit * 3]:
        checked += 1
        if not isinstance(story_id, int) or isinstance(story_id, bool):
            continue
        try:
            content, _, _ = download(session, f"{HN_API}/item/{story_id}.json", config)
            item = json.loads(content)
            if not isinstance(item, dict) or item.get("deleted") or item.get("dead"):
                continue
            if (
                item.get("type") != "story"
                or not isinstance(item.get("title"), str)
                or not item["title"]
            ):
                continue
            self_post = not item.get("url")
            url = item.get("url") or f"https://news.ycombinator.com/item?id={story_id}"
            text = item.get("text", "")
            text = text if isinstance(text, str) else ""
            if not http_url(url) or (self_post and not text):
                continue
            stories.append(
                Story(
                    story_id,
                    item["title"],
                    url,
                    item.get("by") or "Unknown",
                    text,
                    self_post,
                )
            )
            log.debug(
                "Story metadata retrieved",
                stage="HN",
                story_id=story_id,
                title=item["title"],
                url=safe_url(url),
                author=item.get("by") or "Unknown",
            )
        except (requests.RequestException, ValueError, FetchError) as exc:
            log.warning(
                "HN item unavailable; trying the next item",
                stage="HN",
                story_id=story_id,
                error_type=type(exc).__name__,
            )
        if len(stories) == config.story_limit:
            break
    if not stories:
        raise FetchError("No usable HN stories were returned")
    log.info(
        "HN metadata retrieved",
        stage="HN",
        checked=checked,
        selected=len(stories),
        skipped=checked - len(stories),
        duration_seconds=round(time.monotonic() - started, 2),
    )
    return stories


def extraction_result(diagnostics: dict, method: str, text: str) -> str:
    diagnostics["method"] = method
    log.info(
        "HTML article extracted" if method == "Trafilatura" else "Source text extracted",
        stage="Source",
        method=method,
        characters=len(text.strip()),
    )
    return text


def extract_page_documentation(soup: BeautifulSoup) -> str:
    """Read explanatory prose in a publisher's disclosure panel, including inside an aside."""
    candidates = []
    for panel in soup.select("details"):
        heading = panel.find("summary", recursive=False)
        if not heading or not DOCUMENTATION_HEADINGS.fullmatch(heading.get_text(" ", strip=True)):
            continue
        if any(
            node.has_attr("hidden") or node.get("aria-hidden") == "true"
            for node in [panel, *panel.parents]
        ):
            continue
        paragraphs = [
            node.get_text(" ", strip=True)
            for node in panel.find_all("p")
            if not node.find_parent(["nav", "footer", "form"])
            and not node.has_attr("hidden")
            and not node.find_parent(attrs={"hidden": True})
            and node.get("aria-hidden") != "true"
            and not node.find_parent(attrs={"aria-hidden": "true"})
        ]
        if len(" ".join(paragraphs).split()) >= 40:
            candidates.append("\n\n".join(paragraphs))
    return max(candidates, key=len, default="")


def extract_html(content: bytes | str, url: str, *, diagnostics: dict | None = None) -> str:
    if diagnostics is None:
        diagnostics = {}
    soup = BeautifulSoup(content, "html.parser")
    title = soup.title.get_text(" ", strip=True).lower() if soup.title else ""
    if any(title.startswith(marker) for marker in CHALLENGE_TITLES):
        raise FetchError("Source returned an access challenge", code="access_challenge")
    scripts = len(soup.find_all("script", src=True))
    scripts += len(soup.select("script[type=module]:not([src])"))
    documentation = extract_page_documentation(soup)
    noscript_articles = soup.select("noscript article, noscript [itemprop=articleBody]")
    for fallback in noscript_articles:
        for node in fallback.select(
            "script, style, nav, footer, aside, form, [hidden], [aria-hidden=true]"
        ):
            if node.parent is not None:
                node.decompose()
    noscript_text = max(
        (node.get_text("\n", strip=True) for node in noscript_articles if node.parent is not None),
        key=len,
        default="",
    )
    structured_text = extract_structured_article(soup)
    diagnostics.update(
        external_or_module_scripts=scripts,
        noscript_article_characters=len(noscript_text),
        structured_article_characters=len(structured_text),
        documentation_characters=len(documentation),
    )
    for node in soup.select('[hidden], [aria-hidden="true"]'):
        if node.parent is not None:
            node.decompose()
    for node in soup(
        [
            "script",
            "style",
            "nav",
            "footer",
            "aside",
            "iframe",
            "noscript",
            "input",
            "button",
            "select",
            "textarea",
            "label",
        ]
    ):
        node.decompose()
    # Interactive landing pages can put their only useful explanation inside a form.
    for form in soup("form"):
        form.unwrap()
    # Prefer the GitHub README over repository navigation and file listings.
    readme = soup.select_one("article.markdown-body")
    if readme and len(readme.get_text(" ", strip=True)) >= MIN_ARTICLE_LENGTH:
        text = readme.get_text("\n", strip=True)
        diagnostics["method"] = "GitHub README"
        log.info("Extracting GitHub README", stage="Source", method="GitHub README")
        return text
    cleaned = str(soup)
    extraction_config = deepcopy(DEFAULT_CONFIG)
    extraction_config["DEFAULT"]["MAX_TREE_SIZE"] = "100000"
    try:
        text = trafilatura.extract(
            cleaned,
            url=safe_url(url),
            include_comments=False,
            include_tables=True,
            favor_precision=True,
            config=extraction_config,
        )
    except Exception as exc:
        diagnostics["trafilatura_error"] = type(exc).__name__
        log.warning(
            "Primary HTML extractor failed; trying source fallbacks",
            stage="Source",
            error_type=type(exc).__name__,
        )
        text = None
    diagnostics["trafilatura_characters"] = len((text or "").strip())
    if diagnostics["trafilatura_characters"] >= MIN_ARTICLE_LENGTH:
        return extraction_result(diagnostics, "Trafilatura", text)
    if structured_text:
        return extraction_result(diagnostics, "JSON-LD articleBody", structured_text)
    if len(noscript_text) >= MIN_ARTICLE_LENGTH:
        return extraction_result(diagnostics, "Publisher noscript article", noscript_text)
    for main in soup.find_all(["article", "main"]):
        text = main.get_text("\n", strip=True)
        if len(text) >= MIN_ARTICLE_LENGTH:
            return extraction_result(diagnostics, f"Beautiful Soup {main.name}", text)
    if len(documentation) >= MIN_ARTICLE_LENGTH:
        return extraction_result(diagnostics, "Publisher documentation panel", documentation)
    text = (soup.body or soup).get_text("\n", strip=True)
    diagnostics["visible_body_characters"] = len(text)
    if len(text) >= MIN_ARTICLE_LENGTH:
        return extraction_result(diagnostics, "Beautiful Soup body", text)
    return text


def extract_structured_article(soup: BeautifulSoup) -> str:
    """Recover an actual article body, never a search snippet or social description."""
    candidates = []
    article_types = {"Article", "NewsArticle", "BlogPosting", "TechArticle", "ScholarlyArticle"}
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            pending = [json.loads(script.string or script.get_text())]
        except (ValueError, RecursionError):
            continue
        while pending:
            item = pending.pop()
            if isinstance(item, list):
                pending.extend(item)
            elif isinstance(item, dict):
                types = item.get("@type", [])
                types = [types] if isinstance(types, str) else types
                if (
                    isinstance(types, list)
                    and any(t in article_types for t in types if isinstance(t, str))
                    and item.get("isAccessibleForFree") not in (False, "false")
                    and isinstance(item.get("articleBody"), str)
                ):
                    body = BeautifulSoup(item["articleBody"], "html.parser").get_text(
                        "\n", strip=True
                    )
                    if len(body) >= MIN_ARTICLE_LENGTH:
                        candidates.append(body)
                pending.extend(value for value in item.values() if isinstance(value, (dict, list)))
    return max(candidates, key=len, default="")


def extract_pdf(content: bytes, config: Config) -> str:
    reader = PdfReader(io.BytesIO(content))
    parts = []
    size = 0
    page_count = len(reader.pages)
    for index in range(min(config.pdf_page_limit, page_count)):
        page = reader.pages[index]
        stream = page.get_contents()
        if stream is not None and len(stream.get_data()) > config.max_download_bytes:
            raise FetchError("PDF page content stream is too large", code="pdf_page_size_limit")
        text = page.extract_text() or ""
        parts.append(text)
        size += len(text)
        if size >= config.scrape_char_limit:
            break
    log.info(
        "PDF text extracted",
        stage="Source",
        pages_read=len(parts),
        total_pages=page_count,
        characters=size,
        limited=len(parts) < page_count,
    )
    return "\n\n".join(parts)


def substack_feed_text(
    session: requests.Session, source: str, config: Config, diagnostics: dict
) -> str:
    parsed = urlsplit(source)
    if not re.fullmatch(r"[a-z0-9-]+\.substack\.com", parsed.netloc, re.I) or not re.fullmatch(
        r"/p/[^/]+/?", parsed.path
    ):
        return ""
    feed_url = f"https://{parsed.netloc}/feed"
    diagnostics["feed_result"] = "unavailable"
    log.info("Trying the publisher's public RSS feed", stage="Source", url=safe_url(feed_url))
    try:
        content, _, final_url = download(session, feed_url, config, diagnostics=diagnostics)
        if urlsplit(final_url).hostname != parsed.hostname or urlsplit(final_url).scheme != "https":
            diagnostics["feed_result"] = "unexpected_feed_origin"
            return ""
        xml = content.decode("utf-8-sig")
        if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
            diagnostics["feed_result"] = "unsupported_feed_xml"
            return ""
        root = ElementTree.fromstring(xml)
    except (FetchError, requests.RequestException, UnicodeError, ElementTree.ParseError) as exc:
        diagnostics["feed_result"] = exc.code if isinstance(exc, FetchError) else type(exc).__name__
        return ""
    diagnostics["feed_result"] = "article_not_in_feed"
    for item in root.findall("./channel/item"):
        link = item.findtext("link", "")
        if not http_url(link):
            continue
        entry = urlsplit(link)
        if entry.hostname != parsed.hostname or entry.path.rstrip("/") != parsed.path.rstrip("/"):
            continue
        # A feed description is usually just a teaser. Only use the published article body.
        body = item.findtext(CONTENT_ENCODED, "")
        try:
            text = extract_html(body, source, diagnostics=diagnostics) if body else ""
        except FetchError as exc:
            diagnostics["feed_result"] = exc.code
            return ""
        if len(text.strip()) < MIN_ARTICLE_LENGTH:
            diagnostics["feed_result"] = "no_full_body"
            return ""
        diagnostics["feed_result"] = "matched_article"
        return extraction_result(diagnostics, "Publisher RSS article", text)
    return ""


def publisher_alternate_text(
    session: requests.Session, story: Story, config: Config, diagnostics: dict
) -> str:
    original = urlsplit(story.url)
    alternate = PUBLISHER_ALTERNATES.get((original.hostname, original.path.rstrip("/")))
    if not alternate:
        return ""
    log.info("Trying alternate publisher source", stage="Source", url=safe_url(alternate))
    try:
        content, kind, final_url = download(session, alternate, config, diagnostics=diagnostics)
        expected, final = urlsplit(alternate), urlsplit(final_url)
        if (
            final.scheme != "https"
            or final.hostname != expected.hostname
            or final.path.rstrip("/") != expected.path.rstrip("/")
            or "html" not in kind
        ):
            diagnostics["alternate_result"] = "unexpected_response"
            return ""
        alternate_diagnostics = {}
        text = extract_html(content, final_url, diagnostics=alternate_diagnostics)
        if (
            alternate_diagnostics.get("method") != "GitHub README"
            or len(normalize_source(text)) < MIN_ARTICLE_LENGTH
        ):
            diagnostics["alternate_result"] = "expected_readme_unavailable"
            return ""
    except (FetchError, requests.RequestException) as exc:
        diagnostics["alternate_result"] = (
            exc.code if isinstance(exc, FetchError) else type(exc).__name__
        )
        return ""
    diagnostics.update(
        alternate_result="recovered",
        content_url=alternate,
        source_note="Alternate publisher source",
    )
    return extraction_result(diagnostics, "Alternate publisher README", text)


def article_page_text(
    session: requests.Session, story: Story, config: Config, diagnostics: dict
) -> str:
    parsed = urlsplit(story.url)
    host = (parsed.hostname or "").removeprefix("www.")
    if host in {"youtube.com", "m.youtube.com", "youtu.be"}:
        raise FetchError(
            "Video source requires a transcript; no article text is available",
            code="transcript_required",
        )
    request_url = story.url
    if parsed.scheme == "http" and re.fullmatch(r"[a-z0-9-]+\.blogspot\.com", host):
        request_url = urlunsplit(parsed._replace(scheme="https", netloc=host))
        log.info("Using Blogger's HTTPS URL", stage="Source", url=safe_url(request_url))
    log.info("Downloading article", stage="Source", url=safe_url(request_url))
    try:
        content, content_type, final_url = download(
            session, request_url, config, diagnostics=diagnostics
        )
    except FetchError as exc:
        if exc.code != "access_forbidden":
            raise
        text = substack_feed_text(session, story.url, config, diagnostics)
        if not text:
            raise
        return text
    if content.lstrip().startswith(b"%PDF-") or "application/pdf" in content_type:
        return extraction_result(diagnostics, "PDF", extract_pdf(content, config))
    if "text/plain" in content_type:
        return extraction_result(
            diagnostics, "plain text", content.decode("utf-8", errors="replace")
        )
    if not content_type or "html" in content_type:
        text = extract_html(content, final_url, diagnostics=diagnostics)
        if len(normalize_source(text)) < MIN_ARTICLE_LENGTH:
            return substack_feed_text(session, story.url, config, diagnostics) or text
        return text
    raise FetchError("Unsupported source content type", code="unsupported_content_type")


def normalize_source(text: str) -> str:
    text = re.sub(r"[\t\r ]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def require_readable(text: str, minimum: int, diagnostics: dict) -> str:
    text = normalize_source(text)
    diagnostics.update(readable_characters=len(text), minimum_characters=minimum)
    if len(text) >= minimum:
        return text
    if diagnostics.get("external_or_module_scripts") and len(text) < 40:
        raise FetchError(
            "Page has scripts but no article text in the HTML response",
            code="possible_javascript_shell",
        )
    raise FetchError("Source contains too little readable text", code="insufficient_text")


def fetch_original_article(
    session: requests.Session, story: Story, config: Config, diagnostics: dict
) -> str:
    try:
        text = article_page_text(session, story, config, diagnostics)
        return require_readable(text, MIN_ARTICLE_LENGTH, diagnostics)
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "unknown"
        raise FetchError(f"Source returned HTTP {status}", code=f"http_{status}") from exc
    except (requests.RequestException, ValueError, PdfReadError) as exc:
        raise FetchError(
            f"Source request or parsing failed ({type(exc).__name__})",
            code="network_error" if isinstance(exc, requests.RequestException) else "parse_error",
        ) from exc


def fetch_article_text(
    session: requests.Session, story: Story, config: Config, *, diagnostics: dict | None = None
) -> str:
    if diagnostics is None:
        diagnostics = {}
    if story.is_self_post:
        text = BeautifulSoup(story.text, "html.parser").get_text("\n", strip=True)
        text = require_readable(text, 40, diagnostics)
        extraction_result(diagnostics, "HN self post", text)
    else:
        try:
            text = fetch_original_article(session, story, config, diagnostics)
        except FetchError as failure:
            text = publisher_alternate_text(session, story, config, diagnostics)
            if not text and story.text:
                submitted = normalize_source(
                    BeautifulSoup(story.text, "html.parser").get_text("\n", strip=True)
                )
                if len(submitted) >= MIN_ARTICLE_LENGTH and len(submitted.split()) >= 40:
                    diagnostics.update(
                        content_url=story.discussion_url, source_note="HN submission text"
                    )
                    text = extraction_result(diagnostics, "HN submission text", submitted)
            if not text:
                raise
            diagnostics["original_failure"] = failure.code
            log.info(
                "Recovered story from fallback",
                stage="Source",
                original_failure=failure.code,
                method=diagnostics["method"],
                url=safe_url(diagnostics["content_url"]),
            )
            text = require_readable(text, MIN_ARTICLE_LENGTH, diagnostics)
    kept = text[: config.scrape_char_limit]
    if len(kept) < len(text):
        log.info(
            "Source shortened to SCRAPE_CHAR_LIMIT",
            stage="Source",
            extracted_characters=len(text),
            kept_characters=len(kept),
        )
    return kept
