"""Render processed articles into an offline HTML reader."""

import base64
import datetime as dt
import hashlib
import re
import time
import unicodedata
from html import escape
from pathlib import Path
from string import Template

import structlog
from bs4 import BeautifulSoup, Tag

from hn_digest.config import Config
from hn_digest.fetching import Story, http_url
from hn_digest.publishing import Article, digest_identifier, render_markdown, source_attribution

log = structlog.get_logger(__name__)
ASSETS = Path(__file__).with_name("reader")
# Each matching tag contributes one point. Order breaks ties.
TOPICS = {
    "security": r"secur|sicurezz|privac|cryptograph|crittograf|vulnerab|exploit|malware|authentic",
    "ai": r"intelligenza artificiale|artificial intelligence|machine learning|deep learning|"
    r"apprendimento automatico|neural|neurali|\b(?:ai|ia|llms?|gpt|gemini|claude)\b",
    "hardware": r"hardware|engineer|ingegner|chip|semiconductor|semicondutt|robot|\b(?:cpu|gpu)\b",
    "science": r"scien|research|ricerca|physics|fisica|biolog|matemat|mathemat|astronom|medicin",
    "business": r"startup|business|financ|finanz|econom|impres|entrepren|capital|mercat",
    "development": r"programm|development|svilupp|software|devops|github|"
    r"compiler|compilator|database|python|javascript|typescript|rust|linux|open source",
    "culture": r"societ|societa|cultur|politic|educa|storia|history|media|civic",
}


def topic_for(tags: list[str]) -> str:
    normalized = [
        "".join(
            c
            for c in unicodedata.normalize("NFKD", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", tag))
            if not unicodedata.combining(c)
        ).casefold()
        for tag in tags
    ]
    scores = {
        topic: sum(bool(re.search(pattern, tag)) for tag in normalized)
        for topic, pattern in TOPICS.items()
    }
    best = max(scores, key=scores.__getitem__)
    return best if scores[best] else "general"


def safe_http_link(url: str) -> bool:
    return http_url(url) and not re.search(r"[\\\x00-\x1f\x7f]", url)


def external_links(story: Story) -> str:
    links = []
    for kind, label, url in (
        ("original", "Original source", story.url),
        ("discussion", "HN discussion", story.discussion_url),
    ):
        if safe_http_link(url):
            links.append(
                f'<a data-link="{kind}" href="{escape(url, quote=True)}" target="_blank" '
                f'rel="noopener noreferrer">{label}</a>'
            )
    return '<div class="source-links" lang="en">' + "".join(links) + "</div>"


def summary_content(text: str) -> tuple[list[str], str]:
    tags = []
    lines = text.lstrip().split("\n", 1)
    match = re.fullmatch(r"[ \t]*(?:\*\*Tags:\*\*|Tags:)[ \t]*(.+)", lines[0].rstrip("\r"))
    if match:
        plain = BeautifulSoup(render_markdown(match[1]), "html.parser").get_text(" ", strip=True)
        tags = [tag.strip() for tag in plain.split(",") if tag.strip()]
        text = lines[1] if len(lines) > 1 else ""
    soup = BeautifulSoup(render_markdown(text), "html.parser")
    for link in soup.find_all("a"):
        url = link.get("href", "")
        if not safe_http_link(url):
            link.unwrap()
        else:
            link["target"] = "_blank"
            link["rel"] = "noopener noreferrer"
    blocks = [node for node in soup.contents if isinstance(node, Tag) or str(node).strip()]
    headings = [
        i
        for i, block in enumerate(blocks)
        if isinstance(block, Tag)
        and (
            block.name in {"h2", "h3", "h4"}
            or (
                block.name == "p"
                and block.strong
                and block.get_text(strip=True).rstrip(":")
                == block.strong.get_text(strip=True).rstrip(":")
            )
        )
    ]
    # The prompt specifies an ordered structure with translated labels. If custom or malformed
    # output doesn't follow it, show the full Markdown flow so no text is lost or mislabeled.
    if len(headings) == 3 and headings[0] == 0:
        a, b, c = headings
        if (
            b > a + 1
            and c > b + 1
            and len(blocks) > c + 1
            and any(
                isinstance(block, Tag) and block.name in {"ul", "ol"} for block in blocks[b + 1 : c]
            )
        ):
            panels = []
            for name, icon, start, end in (
                ("central", "◎", a, b),
                ("messages", "≡", b, c),
                ("context", "¶", c, len(blocks)),
            ):
                heading = escape(blocks[start].get_text(" ", strip=True))
                body = "".join(
                    str(block) if isinstance(block, Tag) else escape(str(block))
                    for block in blocks[start + 1 : end]
                )
                panels.append(
                    f'<section class="panel {name}"><h2><span aria-hidden="true">{icon}</span>'
                    f"{heading}</h2>{body}</section>"
                )
            return tags, (
                f'<div class="columns"><div class="takeaways">{panels[0]}{panels[1]}</div>'
                f"{panels[2]}</div>"
            )
    return tags, f'<div class="panel prose">{soup}</div>'


def article_slide(article: Article, language: str) -> str:
    story = article.story
    if article.status == "summary":
        tags, content = summary_content(article.text)
        lang = f' lang="{escape(language, quote=True)}"'
    else:
        tags, lang = [], ""
        excerpts = "".join(f"<p>{escape(p)}</p>" for p in article.text.split("\n\n"))
        label = (
            "Source excerpt · AI unavailable"
            if article.status == "fallback_excerpt"
            else "Source excerpt"
        )
        content = f'<div class="panel prose"><h2>{label}</h2>{excerpts}</div>'
    chips = "".join(f"<li>{escape(tag)}</li>" for tag in tags)
    return (
        f'<article class="slide" data-id="{int(story.id)}" data-topic="{topic_for(tags)}" '
        f'aria-labelledby="title-{int(story.id)}">'
        '<div class="sheet"><header class="story-header">'
        f'<h1 id="title-{int(story.id)}" tabindex="-1">{escape(story.title)}</h1>'
        f'<div class="story-meta">{external_links(story)}'
        f'<span class="byline">Submitted by {escape(story.author)}</span></div>'
        f"{source_attribution(article)}"
        '<div class="story-actions reader-only">'
        '<button type="button" data-action="bookmark" aria-pressed="false">Bookmark</button>'
        '<button type="button" data-action="share">Share</button></div>'
        "</header>"
        f'<div class="story-body"{lang}>'
        + (f'<ul class="tags" aria-label="Tags">{chips}</ul>' if chips else "")
        + f"{content}</div></div></article>"
    )


def other_slide(articles: list[Article]) -> str:
    items = "".join(
        f"<li><strong>{escape(a.story.title)}</strong>{external_links(a.story)}</li>"
        for a in articles
    )
    return (
        '<section class="slide" data-id="other" data-topic="general" aria-labelledby="title-other">'
        '<div class="sheet"><header class="story-header">'
        '<h1 id="title-other" tabindex="-1">Other Articles</h1>'
        "</header>"
        f'<ul class="panel other-list">{items}</ul></div></section>'
    )


def create_html(
    articles: list[Article], output_dir: Path, config: Config, *, preview: bool
) -> Path:
    if not articles:
        raise ValueError("Cannot create an empty digest")
    started = time.monotonic()
    now = dt.datetime.now(dt.UTC)
    identifier = digest_identifier(now)
    available = [a for a in articles if a.status != "unavailable"]
    unavailable = [a for a in articles if a.status == "unavailable"]
    log.info(
        "Building HTML reader", stage="HTML", stories=len(articles), unavailable=len(unavailable)
    )
    slides = [article_slide(article, config.language_code) for article in available]
    if unavailable:
        slides.append(other_slide(unavailable))
    script = (ASSETS / "reader.js").read_text(encoding="utf-8")
    script_hash = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode("ascii")
    template = Template((ASSETS / "index.html").read_text(encoding="utf-8"))
    edition_note = ""
    if preview:
        edition_note = '<span class="edition-note">Source preview</span>'
    elif any(a.status == "fallback_excerpt" for a in articles):
        edition_note = '<span class="edition-note">AI unavailable · includes source excerpts</span>'
    document = template.substitute(
        digest_id=identifier,
        date=now.date().isoformat(),
        styles=(ASSETS / "reader.css").read_text(encoding="utf-8"),
        script=script,
        script_hash=script_hash,
        preview=edition_note,
        slides="\n".join(slides),
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"{identifier}.html"
    path.write_text(document, encoding="utf-8")
    log.info(
        "HTML reader saved",
        stage="HTML",
        path=str(path),
        stories=len(articles),
        size_bytes=path.stat().st_size,
        duration_seconds=round(time.monotonic() - started, 2),
    )
    return path
