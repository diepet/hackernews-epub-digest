import json
import smtplib
import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hn_digest import pipeline
from hn_digest.cli import main
from hn_digest.config import Config
from hn_digest.fetching import FetchError, Story


@pytest.fixture
def sources(monkeypatch):
    stories = [Story(i, f"Story {i}", f"https://example.org/{i}") for i in (1, 2)]
    monkeypatch.setattr(pipeline, "get_top_stories", lambda *args: stories)
    monkeypatch.setattr(
        pipeline, "fetch_article_text", lambda *args, **kwargs: "Readable source content. " * 30
    )
    return stories


def read_report(path):
    return json.loads((path / "run-report.json").read_text())


@pytest.mark.parametrize(
    ("value", "expected"), [(None, "html"), ("  ", "html"), ("html", "html"), (" EPUB ", "epub")]
)
def test_preview_builds_selected_format_without_ai_or_email(
    monkeypatch, tmp_path, sources, value, expected
):
    if value is None:
        monkeypatch.delenv("OUTPUT_FORMAT", raising=False)
    else:
        monkeypatch.setenv("OUTPUT_FORMAT", value)
    ai = MagicMock(side_effect=AssertionError("AI must not be called"))
    email = MagicMock(side_effect=AssertionError("Email must not be sent"))
    monkeypatch.setattr(pipeline, "summarize_article", ai)
    monkeypatch.setattr(pipeline, "send_email", email)
    assert main(["--no-llm", "--output-dir", str(tmp_path)]) == 0
    report = read_report(tmp_path)
    assert report["extracted"] == 2
    assert report["summarized"] == 0
    assert not report["email_sent"]
    assert report["output_format"] == expected
    path = tmp_path / report["output_file"]
    assert path.suffix == f".{expected}"
    assert path.read_bytes().startswith(b"<!doctype html>" if expected == "html" else b"PK")
    ai.assert_not_called()
    email.assert_not_called()


@pytest.mark.parametrize("output_format", ["html", "epub"])
def test_all_sources_fail_with_report_and_no_email(monkeypatch, tmp_path, sources, output_format):
    monkeypatch.setattr(
        pipeline, "fetch_article_text", MagicMock(side_effect=FetchError("blocked"))
    )
    email = MagicMock()
    monkeypatch.setattr(pipeline, "send_email", email)
    with pytest.raises(RuntimeError, match="No usable stories"):
        pipeline.run_digest(
            Config(output_format=output_format), tmp_path, dry_run=False, no_llm=True
        )
    assert read_report(tmp_path)["status"] == "failed"
    assert len(read_report(tmp_path)["errors"]) == 2
    if output_format == "html":
        assert "Other Articles" in next(tmp_path.glob("*.html")).read_text()
    else:
        assert not list(tmp_path.glob("*.epub"))
    email.assert_not_called()


def test_single_blocked_site_keeps_digest_useful(monkeypatch, tmp_path, sources):
    monkeypatch.setattr(
        pipeline,
        "fetch_article_text",
        MagicMock(
            side_effect=[FetchError("HTTP 403", code="access_forbidden"), "Source text" * 30]
        ),
    )
    assert pipeline.run_digest(Config(), tmp_path, dry_run=True, no_llm=True) == 0
    report = read_report(tmp_path)
    assert report["status"] == "partial"
    assert report["source_failures"] == {"access_forbidden": 1}
    assert report["stories"][0]["discussion_url"].endswith("id=1")
    assert report["stories"][0]["source_seconds"] >= 0


@pytest.mark.parametrize("output_format", ["html", "epub"])
def test_recovered_text_is_attributed_in_summary_and_digest(
    monkeypatch, tmp_path, sources, output_format
):
    used = "https://example.org/publisher-readme"

    def recover(session, story, config, *, diagnostics):
        diagnostics.update(
            original_failure="http_567",
            content_url=used,
            source_note="Alternate publisher source",
        )
        return "Text from the alternate source."

    summary = MagicMock(return_value="A summary.")
    monkeypatch.setattr(pipeline, "fetch_article_text", recover)
    monkeypatch.setattr(pipeline, "summarize_article", summary)
    config = Config(output_format=output_format)
    assert pipeline.run_digest(config, tmp_path, dry_run=True, no_llm=False) == 0
    report = read_report(tmp_path)
    assert report["source_recoveries"] == 2
    assert all(call.args[2] == used for call in summary.call_args_list)
    path = tmp_path / report["output_file"]
    if output_format == "epub":
        with zipfile.ZipFile(path) as archive:
            rendered = archive.read("EPUB/story_0.xhtml").decode("utf-8")
    else:
        rendered = path.read_text(encoding="utf-8")
    assert f'href="{used}"' in rendered
    assert f'href="{sources[0].url}"' in rendered
    assert "Alternate publisher source" in rendered


def test_delivery_failure_is_failure_and_digest_is_retained(monkeypatch, tmp_path, sources):
    monkeypatch.setattr(pipeline, "summarize_article", lambda *args: "A useful summary.")
    monkeypatch.setattr(
        pipeline, "send_email", MagicMock(side_effect=smtplib.SMTPException("secret detail"))
    )
    with pytest.raises(smtplib.SMTPException):
        pipeline.run_digest(Config(llm_model="test"), tmp_path, dry_run=False, no_llm=False)
    report = read_report(tmp_path)
    assert not report["email_sent"]
    assert report["status"] == "failed"
    assert (tmp_path / report["output_file"]).exists()
    assert "secret detail" not in json.dumps(report)


def test_partial_ai_failure_delivers_but_returns_failure(monkeypatch, tmp_path, sources):
    monkeypatch.setattr(
        pipeline,
        "summarize_article",
        MagicMock(side_effect=[pipeline.SummaryError("quota"), "Summary"]),
    )
    email = MagicMock()
    monkeypatch.setattr(pipeline, "send_email", email)
    assert pipeline.run_digest(Config(llm_model="test"), tmp_path, dry_run=False, no_llm=False) == 1
    report = read_report(tmp_path)
    assert report["status"] == "partial"
    assert report["email_sent"]
    email.assert_called_once()


def test_oversized_summary_is_flagged_without_extra_model_requests(monkeypatch, tmp_path, sources):
    ai = MagicMock(return_value="Tags: One, Two, Three\n\n**Central idea**\n" + "Evidence " * 270)
    monkeypatch.setattr(pipeline, "summarize_article", ai)
    assert pipeline.run_digest(Config(), tmp_path, dry_run=True, no_llm=False) == 0
    report = read_report(tmp_path)
    assert ai.call_count == 2
    assert report["quality_warnings"] == 2
    assert report["stories"][0]["summary_body_words"] == 270
    assert "250-word maximum" in report["stories"][0]["quality_warnings"][0]


def test_large_expansion_of_a_brief_source_is_flagged(monkeypatch, tmp_path, sources):
    monkeypatch.setattr(
        pipeline, "fetch_article_text", lambda *args, **kwargs: "Brief source. " * 10
    )
    monkeypatch.setattr(pipeline, "summarize_article", lambda *args: "Detail " * 130)
    assert pipeline.run_digest(Config(), tmp_path, dry_run=True, no_llm=False) == 0
    report = read_report(tmp_path)
    assert report["quality_warnings"] == 2
    assert "short-source range" in report["stories"][0]["quality_warnings"][0]


def test_custom_prompts_do_not_receive_default_length_warnings(monkeypatch, tmp_path, sources):
    monkeypatch.setattr(pipeline, "summarize_article", lambda *args: "Detail " * 400)
    config = Config(llm_system_prompt="Write an extended technical report.")
    assert pipeline.run_digest(config, tmp_path, dry_run=True, no_llm=False) == 0
    report = read_report(tmp_path)
    assert report["quality_warnings"] == 0
    assert "summary_body_words" not in report["stories"][0]


def test_bad_model_stops_after_first_attempt(monkeypatch, tmp_path, sources):
    ai = MagicMock(side_effect=pipeline.ModelError("Check model"))
    monkeypatch.setattr(pipeline, "summarize_article", ai)
    with pytest.raises(pipeline.ModelError):
        pipeline.run_digest(Config(llm_model="test"), tmp_path, dry_run=True, no_llm=False)
    ai.assert_called_once()
    assert read_report(tmp_path)["failure_type"] == "ModelError"


@pytest.mark.parametrize(("output_format", "fail_first"), [("html", True), ("epub", False)])
def test_billing_failure_keeps_scraping_and_saves_digest_without_email(
    monkeypatch, tmp_path, sources, output_format, fail_first
):
    sources.append(Story(3, "Last story", "https://example.org/3"))
    failure = pipeline.ProviderAccountError(
        "Provider returned HTTP 402 (Payment Required).",
        code="payment_required",
        http_status=402,
    )
    ai = MagicMock(side_effect=[failure] if fail_first else ["Completed summary.", failure])
    email = MagicMock()
    monkeypatch.setattr(pipeline, "summarize_article", ai)
    monkeypatch.setattr(pipeline, "send_email", email)
    with pytest.raises(pipeline.ProviderAccountError):
        pipeline.run_digest(
            Config(output_format=output_format), tmp_path, dry_run=False, no_llm=False
        )
    assert ai.call_count == (1 if fail_first else 2)
    email.assert_not_called()
    report = read_report(tmp_path)
    assert report["status"] == "failed"
    assert report["failure_stage"] == "summary"
    assert report["provider_failure"]["http_status"] == 402
    assert report["extracted"] == 3
    assert report["summarized"] == (0 if fail_first else 1)
    assert report["fallback_excerpts"] == (3 if fail_first else 2)
    assert report["stories"][-1]["status"] == "fallback_excerpt"
    path = tmp_path / report["output_file"]
    if output_format == "epub":
        with zipfile.ZipFile(path) as book:
            assert b"Completed summary." in book.read("EPUB/story_0.xhtml")
            assert b"Source excerpt (AI unavailable)" in book.read("EPUB/story_2.xhtml")
    else:
        assert "Source excerpt · AI unavailable" in path.read_text(encoding="utf-8")


def test_cli_failure_returns_nonzero(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_MODEL", "test")
    monkeypatch.setattr("hn_digest.cli.run_digest", MagicMock(side_effect=RuntimeError("failure")))
    assert main(["--dry-run", "--output-dir", str(tmp_path)]) == 1


def test_cli_rejects_unknown_output_format_before_processing(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("OUTPUT_FORMAT", "pdf")
    pipeline_run = MagicMock()
    monkeypatch.setattr("hn_digest.cli.run_digest", pipeline_run)
    assert main(["--no-llm", "--output-dir", str(tmp_path)]) == 1
    assert "OUTPUT_FORMAT must be one of: html, epub" in capsys.readouterr().out
    pipeline_run.assert_not_called()


def test_cli_reports_actionable_rate_configuration_error(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("LLM_MODEL", "test")
    monkeypatch.setattr(
        "hn_digest.cli.run_digest",
        MagicMock(
            side_effect=pipeline.ModelError(
                "LLM_TPM_LIMIT is too small: increase it or lower LLM_MAX_OUTPUT_TOKENS"
            )
        ),
    )
    assert main(["--dry-run", "--output-dir", str(tmp_path)]) == 1
    assert "LLM_TPM_LIMIT is too small" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("text", "finish", "valid"),
    [("Summary", "stop", True), ("", "stop", False), ("Cut off", "length", False)],
)
def test_ai_response_validation_and_timeouts(monkeypatch, text, finish, valid):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    import litellm

    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason=finish)]
    )
    completion = MagicMock(return_value=response)
    monkeypatch.setattr(litellm, "completion", completion)
    monkeypatch.setattr(litellm, "token_counter", MagicMock(return_value=1000))
    if valid:
        assert (
            pipeline.summarize_article(
                "Source", "Title", "https://example.org", Config(llm_model="test", max_retries=0)
            )
            == text
        )
    else:
        with pytest.raises(pipeline.SummaryError):
            pipeline.summarize_article(
                "Source", "Title", "https://example.org", Config(llm_model="test", max_retries=0)
            )
    assert completion.call_args.kwargs["timeout"] == 90
    assert completion.call_args.kwargs["num_retries"] == 0
    assert completion.call_args.kwargs["max_retries"] == 0
