"""Prepare the official message envelope for subsequent interpretation."""

from copy import deepcopy
from dataclasses import dataclass


@dataclass(frozen=True)
class Attachment:
    """Original attachment metadata; decoding belongs to the file reader."""

    name: str
    content_base64: str


@dataclass(frozen=True)
class PreparedMessage:
    """Accepted input and a detached snapshot of caller-owned context."""

    text: str
    files: tuple[Attachment, ...]
    context: dict[str, object]


@dataclass(frozen=True)
class InputIssue:
    """An input problem for the caller to handle before interpretation."""

    code: str
    field: str
    message: str


def prepare_message(
    payload: object,
    *,
    context: dict[str, object] | None = None,
) -> PreparedMessage | InputIssue:
    """Validate a decoded message body and preserve its original content.

    Missing text and files default to an empty string and list, respectively,
    matching the skeleton's message handling. The caller supplies conversation
    context separately from the request body. Context fields remain opaque here
    until the briefing builder defines what it needs.
    """
    if not isinstance(payload, dict):
        return InputIssue("invalid_body", "$", "The message body must be an object.")

    text = payload.get("text", "")
    if not isinstance(text, str):
        return InputIssue("invalid_text", "text", "The message text must be a string.")

    files = payload.get("files", [])
    if not isinstance(files, list):
        return InputIssue("invalid_files", "files", "Attachments must be a list.")

    attachments = []
    for index, item in enumerate(files):
        field = f"files[{index}]"
        if not isinstance(item, dict):
            return InputIssue("invalid_attachment", field, "Each attachment must be an object.")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            return InputIssue(
                "invalid_attachment_name",
                f"{field}.name",
                "Each attachment must have a nonempty name.",
            )
        content = item.get("content_base64")
        if not isinstance(content, str) or not content.strip():
            return InputIssue(
                "invalid_attachment_content",
                f"{field}.content_base64",
                f"Attachment {name} must have nonempty base64 content.",
            )
        attachments.append(Attachment(name=name, content_base64=content))

    if not text.strip() and not attachments:
        return InputIssue(
            "empty_message",
            "$",
            "Provide message text or an attachment with content.",
        )
    if context is not None and not isinstance(context, dict):
        return InputIssue("invalid_context", "context", "Conversation context must be an object.")

    return PreparedMessage(
        text=text,
        files=tuple(attachments),
        context=deepcopy(context) if context is not None else {},
    )
