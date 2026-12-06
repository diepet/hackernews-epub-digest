"""Generate a deterministic set of articles for the optional browser checks."""

import sys
from pathlib import Path

from hn_digest.config import Config
from hn_digest.fetching import Story
from hn_digest.html_reader import create_html
from hn_digest.publishing import Article

if __name__ == "__main__":
    items = [
        (1, "A faster compiler for small programs", "Programming, Compilers, DevOps"),
        (2, "What a neural network learns", "Machine Learning, AI, Research"),
        (3, "A long read about measuring starlight", "Astronomy, Science, Optics"),
    ]
    articles = []
    for item_id, title, tags in items:
        context = "The article compares the results with a baseline and explains the trade-offs."
        if item_id == 3:
            context = "\n\n".join(f"{i}. {context}" for i in range(1, 41))
        summary = (
            f"Tags: {tags}\n\n"
            "**Central idea**\nA small change to the method brings clearer results.\n\n"
            "**Key messages**\n- **The mechanism:** The method isolates the largest source of error.\n"
            "- **The limits:** The benchmark does not cover every use case.\n\n"
            f"**Context and details**\n{context}"
        )
        articles.append(
            Article(
                Story(item_id, title, f"https://example.org/{item_id}", author="reader"),
                summary,
                "summary",
            )
        )
    articles.append(Article(Story(4, "A video", "https://example.org/video"), "", "unavailable"))
    print(
        create_html(
            articles,
            Path(sys.argv[1]),
            Config(target_language="English", language_code="en"),
            preview=False,
        )
    )
