"""Call OpenAI and validate the draft structure before business resolution."""

from dataclasses import dataclass
import json
import math
import os
from time import perf_counter

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from openai import (
    APIConnectionError, APIError, APIStatusError, APITimeoutError,
    AuthenticationError, OpenAI, PermissionDeniedError, RateLimitError,
)

from .briefing import Briefing


@dataclass(frozen=True)
class ModelIssue:
    """An interpretation service issue, distinct from a planner clarification."""

    code: str
    message: str
    field: str | None = None


@dataclass(frozen=True)
class Interpretation:
    draft: dict | None
    issue: ModelIssue | None
    model: str
    elapsed_seconds: float
    usage: dict | None
    response_id: str | None
    conversation_revision: int | None

    @property
    def ok(self) -> bool:
        return self.draft is not None and self.issue is None


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON property.")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("Nonfinite JSON number.")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Nonfinite JSON number.")
    return number


def _parse_response(response, validator) -> tuple[dict | None, ModelIssue | None]:
    if response.status != "completed":
        return None, ModelIssue("incomplete_response", "The model did not complete its response.")
    if not isinstance(response.output, list):
        return None, ModelIssue("unexpected_output", "The model response has no output list.")
    for item in response.output:
        if item.type == "message":
            if item.status != "completed":
                return None, ModelIssue("incomplete_response", "The model message was incomplete.")
            if not isinstance(item.content, list):
                return None, ModelIssue("unexpected_output", "The model message has no content list.")
            if any(content.type == "refusal" for content in item.content):
                return None, ModelIssue("model_refusal", "The model refused the interpretation request.")
        elif item.type != "reasoning":
            return None, ModelIssue("unexpected_output", "The model returned an unexpected output type.")
    try:
        draft = json.loads(
            response.output_text, object_pairs_hook=_unique_keys,
            parse_constant=_reject_constant, parse_float=_finite_float,
        )
    except (ValueError, TypeError, RecursionError):
        return None, ModelIssue("invalid_json", "The model returned unreadable or ambiguous JSON.")
    try:
        validator.validate(draft)
    except ValidationError as error:
        field = "$" + "".join(f"[{part}]" if isinstance(part, int) else f".{part}"
                              for part in error.absolute_path)
        return None, ModelIssue(
            "schema_mismatch", "The model draft does not match the agreed JSON Schema.", field,
        )
    except RecursionError:
        return None, ModelIssue("schema_mismatch", "The model draft is too deeply nested to validate.")
    return draft, None


def interpret(
    briefing: Briefing, *, model: str | None = None, client: OpenAI | None = None,
    timeout_seconds: float = 60.0, max_retries: int = 1, max_output_tokens: int = 8192,
) -> Interpretation:
    """Use the same schema and parser for real and injected Responses clients.

    The application passes successful drafts to the Resolver with the briefing's
    source IDs and current active rules. It must recheck the conversation revision
    before using a result and handle service issues separately from domain replies.
    """
    started = perf_counter()
    selected_model = model if model is not None else os.environ.get("OPENAI_MODEL", "")
    response = None
    owned_client = None

    def result(draft=None, issue=None):
        usage = None
        response_id = None
        if response is not None:
            response_id = getattr(response, "id", None)
            if response.usage is not None:
                usage = {
                    "input_tokens": response.usage.input_tokens,
                    "output_tokens": response.usage.output_tokens,
                    "total_tokens": response.usage.total_tokens,
                }
        return Interpretation(
            draft, issue, selected_model, perf_counter() - started, usage, response_id,
            briefing.conversation_revision,
        )

    if not isinstance(selected_model, str) or not selected_model.strip():
        return result(issue=ModelIssue("configuration_error", "Set OPENAI_MODEL or supply a model name."))
    if (
        isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 120
        or type(max_retries) is not int or not 0 <= max_retries <= 1
        or type(max_output_tokens) is not int or max_output_tokens <= 0
    ):
        return result(issue=ModelIssue("configuration_error", "Invalid model request limits."))
    try:
        Draft202012Validator.check_schema(briefing.schema)
        validator = Draft202012Validator(briefing.schema)
    except SchemaError:
        return result(issue=ModelIssue("invalid_schema", "The configured JSON Schema is invalid."))
    try:
        if client is None:
            key = os.environ.get("OPENAI_API_KEY", "")
            if not key.strip():
                return result(issue=ModelIssue("configuration_error", "Set OPENAI_API_KEY in the environment."))
            owned_client = OpenAI(api_key=key, timeout=timeout_seconds, max_retries=max_retries)
            client = owned_client
        request = briefing.to_request(selected_model)
        response = client.with_options(max_retries=max_retries).responses.create(
            **request, max_output_tokens=max_output_tokens,
            timeout=timeout_seconds,
        )
        draft, issue = _parse_response(response, validator)
        return result(draft, issue)
    except APITimeoutError:
        return result(issue=ModelIssue("api_timeout", "The model request timed out."))
    except AuthenticationError:
        return result(issue=ModelIssue("authentication_error", "The API credentials were rejected."))
    except PermissionDeniedError:
        return result(issue=ModelIssue("access_denied", "The API key does not have the requested access."))
    except RateLimitError:
        return result(issue=ModelIssue("rate_limit", "The API rate or usage limit was reached."))
    except APIConnectionError:
        return result(issue=ModelIssue("connection_error", "The model service could not be reached."))
    except APIStatusError as error:
        code = "service_error" if error.status_code >= 500 else "request_rejected"
        return result(issue=ModelIssue(code, "The model service rejected or failed the request."))
    except APIError:
        return result(issue=ModelIssue("api_error", "The model service returned an unexpected API error."))
    finally:
        if owned_client is not None:
            owned_client.close()
