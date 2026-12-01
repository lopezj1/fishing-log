"""
Calls Claude with structured outputs to turn a trip message into a ParsedTrip.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import anthropic

from .context import DEFAULT_TZ, ParseContext, build_context
from .prompt import build_request
from .schema import ParsedTrip

MODEL = os.environ.get("FISHING_LOG_PARSER_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("FISHING_LOG_PARSER_EFFORT", "high")
MAX_TOKENS = 16000
# On a safety-classifier refusal the API re-runs the request on a fallback model
# chosen by refusal category, within the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ParserError(RuntimeError):
    """The model did not return a usable parse."""


class ParserRefusal(ParserError):
    pass


def make_client() -> anthropic.Anthropic:
    # Resolves ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN / `ant auth login` profile.
    return anthropic.Anthropic()


def request_kwargs(text: str, ctx: ParseContext, model: str = MODEL, effort: str = EFFORT) -> dict:
    return {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "output_config": {"effort": effort},
        "output_format": ParsedTrip,
        "betas": [FALLBACK_BETA],
        "fallbacks": "default",
        **build_request(text, ctx),
    }


def parse_with_context(
    text: str,
    ctx: ParseContext,
    client: anthropic.Anthropic | None = None,
    model: str = MODEL,
    effort: str = EFFORT,
) -> ParsedTrip:
    if not text or not text.strip():
        raise ParserError("empty message")
    client = client or make_client()
    try:
        response = client.beta.messages.parse(**request_kwargs(text, ctx, model, effort))
    except TypeError as e:  # raised by the SDK when no credentials resolve
        if "authentication" in str(e):
            raise ParserError(
                "no Anthropic credentials: set ANTHROPIC_API_KEY or run `ant auth login`"
            ) from e
        raise

    if response.stop_reason == "refusal":
        details = getattr(response, "stop_details", None)
        category = getattr(details, "category", None)
        raise ParserRefusal(f"model declined to parse the message (category={category})")
    if response.stop_reason == "max_tokens":
        raise ParserError("response truncated at max_tokens")
    parsed = response.parsed_output
    if parsed is None:
        raise ParserError(f"no structured output (stop_reason={response.stop_reason})")
    return parsed


def parse_message(
    text: str,
    sent_at: datetime | str | None = None,
    tz: str = DEFAULT_TZ,
    previous_message: str | None = None,
    client: anthropic.Anthropic | None = None,
    spots_file: Path | None = None,
    glossary_file: Path | None = None,
    model: str = MODEL,
    effort: str = EFFORT,
) -> ParsedTrip:
    """Parse one free-text trip message. `sent_at` defaults to now in `tz`."""
    ctx = build_context(
        sent_at=sent_at,
        tz=tz,
        previous_message=previous_message,
        spots_file=spots_file,
        glossary_file=glossary_file,
    )
    return parse_with_context(text, ctx, client=client, model=model, effort=effort)
