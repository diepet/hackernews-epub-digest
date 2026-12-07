"""Model-aware input estimates and bounded provider-independent retries."""

import math
import os
import random
import time

import structlog

from hn_digest.config import Config
from hn_digest.throttling import (
    RateLimiter,
    ThrottleError,
    permanent_quota_error,
    retry_delay,
)

log = structlog.get_logger(__name__)


class SummaryError(RuntimeError):
    """A transient or content-specific generation failure."""


class ModelError(RuntimeError):
    """A provider/model configuration failure that should stop the run."""


class ProviderAccountError(ModelError):
    """Billing or quota prevents further summaries for this run."""

    def __init__(self, message: str, *, code: str, http_status: int):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


class EmptyResponseError(SummaryError):
    """An empty or malformed provider reply that can succeed on a later attempt."""


def article_messages(text: str, title: str, url: str, config: Config) -> list[dict[str, str]]:
    # Replace only the documented placeholder; leave JSON/code braces in custom prompts intact.
    system_prompt = config.llm_system_prompt.replace("{target_language}", config.target_language)
    return [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": (
                f"Title: {title}\nSource: {url}\nTarget language: {config.target_language}\n"
                f"<article>\n{text}\n</article>"
            ),
        },
    ]


def estimate_tokens(messages: list[dict[str, str]], config: Config) -> int:
    from litellm import token_counter

    try:
        tokens = token_counter(model=config.llm_model, messages=messages)
        if not isinstance(tokens, int) or tokens <= 0:
            raise ValueError("Invalid token estimate")
    except Exception:
        # Counting must not prevent generation for custom model/deployment names.
        # UTF-8 byte length is deliberately conservative for ordinary text tokenizers.
        log.warning("Model tokenizer unavailable; estimating from UTF-8 bytes", stage="LLM")
        tokens = sum(len(message["content"].encode("utf-8")) + 16 for message in messages)
    return math.ceil(tokens * 1.15)


def prepare_request(
    text: str, title: str, url: str, config: Config
) -> tuple[list[dict[str, str]], int]:
    messages = article_messages(text, title, url, config)
    if not config.llm_tpm_limit:
        return messages, 0
    reserved = estimate_tokens(messages, config) + config.llm_max_output_tokens
    if reserved <= config.llm_tpm_limit:
        return messages, reserved
    # Waiting cannot fix a single request larger than the entire minute budget.
    # Find a source excerpt that fits, including prompt overhead and output allowance.
    low, high = 0, len(text)
    best = None
    while low <= high:
        middle = (low + high) // 2
        candidate = article_messages(text[:middle], title, url, config)
        tokens = estimate_tokens(candidate, config) + config.llm_max_output_tokens
        if tokens <= config.llm_tpm_limit:
            best = candidate, tokens, middle
            low = middle + 1
        else:
            high = middle - 1
    if best is None or best[2] < min(200, len(text)):
        raise ModelError("LLM_TPM_LIMIT is too small: increase it or lower LLM_MAX_OUTPUT_TOKENS")
    log.info(
        "Trimmed source to fit LLM_TPM_LIMIT",
        stage="LLM",
        original_characters=len(text),
        sent_characters=best[2],
        reserved_tokens=best[1],
    )
    return best[0], best[1]


def usage_counts(response) -> dict[str, int | None]:
    """Keep actual provider counts distinct from the local budget reservation."""
    usage = getattr(response, "usage", None)

    def value(obj, key):
        return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)

    details = value(usage, "completion_tokens_details")
    counts = {
        "prompt_tokens": value(usage, "prompt_tokens"),
        "completion_tokens": value(usage, "completion_tokens"),
        "thinking_tokens": value(details, "reasoning_tokens"),
        "reported_tokens": value(usage, "total_tokens"),
    }
    return {
        key: number
        if isinstance(number, int) and not isinstance(number, bool) and number >= 0
        else None
        for key, number in counts.items()
    }


def summarize_article(
    text: str, title: str, url: str, config: Config, limiter: RateLimiter | None = None
) -> str:
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    import litellm
    from litellm import (
        APIConnectionError,
        AuthenticationError,
        BadRequestError,
        InternalServerError,
        NotFoundError,
        PaymentRequiredError,
        PermissionDeniedError,
        RateLimitError,
        ServiceUnavailableError,
        Timeout,
        completion,
    )

    litellm.suppress_debug_info = True
    limiter = limiter or RateLimiter(config)
    messages, reserved = prepare_request(text, title, url, config)
    for attempt in range(config.max_retries + 1):
        try:
            reservation = limiter.acquire(reserved)
            log.info(
                "Sending summary request",
                stage="LLM",
                model=config.llm_model,
                attempt=f"{attempt + 1}/{config.max_retries + 1}",
                reserved_tokens=reserved if reserved else "not tracked (TPM limit disabled)",
                max_output_tokens=config.llm_max_output_tokens,
            )
            request_started = time.monotonic()
            response = completion(
                model=config.llm_model,
                messages=messages,
                timeout=config.llm_timeout,
                num_retries=0,
                max_retries=0,
                max_tokens=config.llm_max_output_tokens,
            )
            counts = usage_counts(response)
            limiter.record_usage(
                reservation,
                counts["reported_tokens"],
                **{key: value for key, value in counts.items() if key != "reported_tokens"},
            )
            choices = getattr(response, "choices", None)
            choice = choices[0] if choices else None
            finish_reason = getattr(choice, "finish_reason", None)
            result = getattr(getattr(choice, "message", None), "content", None)
            status = (
                finish_reason
                if isinstance(finish_reason, str)
                and finish_reason
                in {"stop", "length", "content_filter", "tool_calls", "function_call"}
                else "missing"
                if finish_reason is None
                else "other"
            )
            log.info(
                "Provider response received",
                stage="LLM",
                duration_seconds=round(time.monotonic() - request_started, 2),
                finish_reason=status,
                choices=len(choices) if choices else 0,
                response_characters=len(result.strip()) if isinstance(result, str) else 0,
                **{key: value for key, value in counts.items() if value is not None},
                usage_status="reported"
                if counts["reported_tokens"] is not None
                else "token usage not reported by provider",
            )
            if not choices:
                raise EmptyResponseError("Provider returned no summary choices")
            if finish_reason == "length":
                raise SummaryError(
                    "Summary reached LLM_MAX_OUTPUT_TOKENS; increase the output allowance"
                )
            if finish_reason not in {"stop", None}:
                raise SummaryError("Provider returned an incomplete or blocked summary")
            if not isinstance(result, str) or not result.strip():
                raise EmptyResponseError("Provider returned an empty summary")
            if finish_reason is None:
                raise EmptyResponseError("Provider returned a summary without a completion status")
            return result.strip()
        except PaymentRequiredError as exc:
            action = (
                "Check the billing status, usage tier, and Prepay balance of the "
                "Google AI Studio project that owns GEMINI_API_KEY"
                if config.llm_model.startswith("gemini/")
                else "Check the billing status, usage tier, and available credits for the API project"
            )
            raise ProviderAccountError(
                f"Provider returned HTTP 402 (Payment Required). {action}.",
                code="payment_required",
                http_status=402,
            ) from exc
        except (AuthenticationError, BadRequestError, NotFoundError, PermissionDeniedError) as exc:
            log.error(
                "Provider rejected the request",
                stage="LLM",
                model=config.llm_model,
                error_type=type(exc).__name__,
                http_status=getattr(exc, "status_code", None),
                attempt=attempt + 1,
            )
            raise ModelError("Check LLM_MODEL, the provider API key, and model access") from exc
        except RateLimitError as exc:
            limiter.rate_limits_seen += 1
            if permanent_quota_error(exc):
                raise ProviderAccountError(
                    "Provider daily quota or billing budget exhausted. Check the API project's usage and billing.",
                    code="quota_or_billing_exhausted",
                    http_status=429,
                ) from exc
            delay = retry_delay(exc, attempt)
            try:
                limiter.defer(delay)
            except ThrottleError as wait_error:
                raise ModelError(str(wait_error)) from exc
            if attempt == config.max_retries:
                raise SummaryError("Provider rate limit persisted after bounded retries") from exc
            log.warning(
                "Provider rate limit; retrying after cooldown",
                stage="Throttle",
                seconds=round(delay, 2),
                retry=attempt + 1,
            )
        except (
            APIConnectionError,
            InternalServerError,
            ServiceUnavailableError,
            Timeout,
            EmptyResponseError,
        ) as exc:
            if attempt == config.max_retries:
                if isinstance(exc, EmptyResponseError):
                    raise SummaryError(f"{exc} after bounded retries") from exc
                raise SummaryError(f"LLM request failed ({type(exc).__name__})") from exc
            delay = 2**attempt + random.uniform(0, 1)
            limiter.defer(delay)
            log.warning(
                "Empty or malformed LLM response; retrying"
                if isinstance(exc, EmptyResponseError)
                else "Transient LLM failure; retrying",
                stage="LLM",
                error_type=type(exc).__name__,
                retry=attempt + 1,
                seconds=round(delay, 2),
            )
        except ThrottleError as exc:
            raise ModelError(str(exc)) from exc
        except SummaryError:
            raise
        except Exception as exc:
            raise SummaryError(f"LLM request failed ({type(exc).__name__})") from exc
    raise AssertionError("Unreachable retry state")
