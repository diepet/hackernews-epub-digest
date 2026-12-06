import base64
import hashlib

import pytest
from bs4 import BeautifulSoup

from hn_digest.config import Config
from hn_digest.fetching import Story
from hn_digest.html_reader import create_html, summary_content, topic_for
from hn_digest.publishing import Article

SUMMARY = """Tags: SviluppoSoftware, DevOps, GitHubActions

**Idea centrale** Un rapporto guida la revisione.

**Messaggi chiave** - **Rischio:** Il sistema ordina i file.
- **Limite:** Il punteggio richiede verifica.

**Contesto e dettagli**
Il rapporto riutilizza le informazioni disponibili."""


def test_reader_contains_all_slides_order_and_summary_structure(tmp_path):
    articles = [
        Article(Story(2, "Unavailable", "https://example.org/blocked"), "", "unavailable"),
        Article(
            Story(1, "First & second", "https://example.org/?a=1&b=2", author="A&B"),
            SUMMARY,
            "summary",
        ),
        Article(Story(3, "Third", "https://example.org/three"), SUMMARY, "summary"),
    ]
    path = create_html(articles, tmp_path, Config(), preview=False)
    assert path.name.startswith("hn-digest-") and path.suffix == ".html"
    document = BeautifulSoup(path.read_text(encoding="utf-8"), "html.parser")
    assert document.html["data-digest"] == path.stem
    assert [slide["data-id"] for slide in document.select("#deck > .slide")] == ["1", "3", "other"]
    article = document.select_one('[data-id="1"]')
    assert article["data-topic"] == "development"
    assert article.h1.text == "First & second"
    assert article.select_one(".byline").text == "Submitted by A&B"
    assert article.select_one(".story-body")["lang"] == "it"
    assert [tag.text for tag in article.select(".tags li")] == [
        "SviluppoSoftware",
        "DevOps",
        "GitHubActions",
    ]
    assert article.select_one(".central h2").text.endswith("Idea centrale")
    assert article.select_one(".context h2").text.endswith("Contesto e dettagli")
    bullets = article.select(".messages li")
    assert [li.strong.text for li in bullets] == ["Rischio:", "Limite:"]
    assert all(li.br for li in bullets)
    assert article.select_one('[data-link="original"]')["href"] == articles[1].story.url
    assert document.select_one("#title-other").text == "Other Articles"
    assert document.select_one(".other-list strong").text == "Unavailable"
    assert len(document.select(".other-list a")) == 2
    assert document.style and not document.select("script[src], link[href], img")
    script = document.script.string.encode()
    digest = base64.b64encode(hashlib.sha256(script).digest()).decode()
    assert f"script-src 'sha256-{digest}'" in document.select_one("meta[http-equiv]")["content"]


def test_reader_treats_titles_links_and_ai_content_as_untrusted(tmp_path):
    story = Story(
        1, '</script><img src=x onerror="bad">', "javascript:alert(1)", author="<b>user</b>"
    )
    article = Article(
        story,
        SUMMARY
        + '\n\n<script>bad()</script>\n\n<a href="data:text/html,test" onclick="bad()">bad</a>'
        "\n\n[Good](https://example.org)\n\n![Image](https://example.org/image.png)",
        "summary",
    )
    document = BeautifulSoup(
        create_html([article], tmp_path, Config(), preview=False).read_text(encoding="utf-8"),
        "html.parser",
    )
    assert document.h1.text == story.title
    assert document.select_one(".byline").text == "Submitted by <b>user</b>"
    assert len(document.find_all("script")) == 1
    assert not document.select("img, [onclick], [onerror], [data-link=original]")
    assert all(
        a["href"].startswith("https://") and a["target"] == "_blank" and "noopener" in a["rel"]
        for a in document.select("a[href]")
    )


@pytest.mark.parametrize(
    ("tags", "topic"),
    [
        (["Machine Learning", "Python"], "ai"),
        (["Physics", "Research"], "science"),
        (["Other"], "general"),
    ],
)
def test_adaptive_topic_is_deterministic(tags, topic):
    assert topic_for(tags) == topic
    assert topic_for(list(reversed(tags))) == topic


def test_nonstandard_summary_remains_readable():
    tags, body = summary_content("**Custom heading**\n\nA paragraph.\n\n- A point.")
    assert not tags
    assert 'class="panel prose"' in body
    assert "<strong>Custom heading</strong>" in body
    assert "<li>A point.</li>" in body


def test_empty_digest_error_and_escaped_preview(tmp_path):
    with pytest.raises(ValueError, match="empty digest"):
        create_html([], tmp_path, Config(), preview=True)
    article = Article(
        Story(1, "Preview", "https://example.org"), "<strong>Excerpt</strong>", "excerpt"
    )
    html = create_html([article], tmp_path, Config(), preview=True).read_text(encoding="utf-8")
    assert "Source preview" in html
    assert "&lt;strong&gt;Excerpt&lt;/strong&gt;" in html
