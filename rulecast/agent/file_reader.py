"""Extract attachment evidence without interpreting or activating policies."""

import base64
import binascii
import codecs
import csv
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from io import BytesIO, StringIO
from pathlib import PureWindowsPath
import re

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .intake import PreparedMessage


@dataclass(frozen=True)
class SourceReference:
    """One-based attachment position and a location within its decoded content."""

    attachment_index: int
    name: str
    location: str


@dataclass(frozen=True)
class EvidenceChunk:
    source: SourceReference
    text: str
    role: str = "document"
    fields: dict[str, str] | None = None


@dataclass(frozen=True)
class ExtractionIssue:
    source: SourceReference
    code: str
    message: str


@dataclass(frozen=True)
class ReadMessage:
    """Original planner input together with extracted evidence and failures."""

    prepared: PreparedMessage
    chunks: tuple[EvidenceChunk, ...]
    issues: tuple[ExtractionIssue, ...]


@dataclass(frozen=True)
class ReaderLimits:
    """Local configurable limits; exceeding one always produces an issue."""

    max_file_bytes: int = 10 * 1024 * 1024
    max_text_characters: int = 1_000_000
    max_pdf_pages: int = 200

    def __post_init__(self):
        if min(self.max_file_bytes, self.max_text_characters, self.max_pdf_pages) <= 0:
            raise ValueError("Reader limits must be positive.")


class _ExtractionError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _decode_text(data: bytes) -> str:
    # Check UTF-32 before UTF-16 because their little-endian BOMs overlap.
    for markers, encoding in (
        ((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE), "utf-32"),
        ((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE), "utf-16"),
    ):
        if data.startswith(markers):
            return data.decode(encoding)
    return data.decode("utf-8-sig")


def _text_chunks(text: str, index: int, name: str) -> list[EvidenceChunk]:
    return [
        EvidenceChunk(SourceReference(index, name, f"line:{number}"), line)
        for number, line in enumerate(text.splitlines(), start=1)
        if line.strip()
    ]


def _csv_chunks(text: str, index: int, name: str) -> list[EvidenceChunk]:
    # The official fixture is comma-separated; also support common export formats.
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(StringIO(text, newline=""), dialect=dialect, strict=True)
    headers = next(reader, [])
    if not headers or any(not header.strip() for header in headers):
        raise _ExtractionError("invalid_csv_headers", "CSV headers must be nonempty.")
    if len(set(headers)) != len(headers):
        raise _ExtractionError("invalid_csv_headers", "CSV headers must be unique.")

    chunks = []
    for row_number, values in enumerate(reader, start=2):
        if not values:
            continue
        if len(values) != len(headers):
            raise _ExtractionError(
                "invalid_csv_row",
                f"CSV record {row_number} has {len(values)} values for {len(headers)} headers.",
            )
        fields = dict(zip(headers, values))
        chunks.append(EvidenceChunk(
            SourceReference(index, name, f"record:{row_number}/end-line:{reader.line_num}"),
            "\n".join(f"{key}: {value}" for key, value in fields.items()),
            fields=fields,
        ))
    return chunks


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden_depth = 0
        self.quote_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden_depth += 1
        if tag == "blockquote":
            self.quote_depth += 1
        if tag in ("p", "div", "br", "li", "tr", "blockquote"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden_depth = max(0, self.hidden_depth - 1)
        if tag == "blockquote":
            self.quote_depth = max(0, self.quote_depth - 1)
        if tag in ("p", "div", "li", "tr", "blockquote"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden_depth:
            if self.quote_depth:
                data = "\n" + "\n".join("> " + line for line in data.splitlines())
            self.parts.append(data)


_QUOTED_BOUNDARY = re.compile(
    r"^\s*(?:-{2,}\s*(?:Original Message|Forwarded message)\s*-{2,}|On .+wrote:)\s*$",
    re.IGNORECASE,
)


def _email_chunks(
    data: bytes, index: int, name: str,
) -> tuple[list[EvidenceChunk], list[ExtractionIssue]]:
    message = BytesParser(policy=policy.default).parsebytes(data)
    body = message.get_body(preferencelist=("plain", "html"))
    if body is None:
        raise _ExtractionError("unreadable_email", "Email has no supported text body.")
    text = body.get_content(errors="strict")
    if message.defects or body.defects:
        raise _ExtractionError("malformed_email", "Email contains malformed MIME content.")
    if body.get_content_type() == "text/html":
        parser = _HTMLText()
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)

    headers = "\n".join(
        f"{key}: {message[key]}" for key in ("From", "To", "Date", "Subject") if message[key]
    )
    chunks = []
    if headers:
        chunks.append(EvidenceChunk(
            SourceReference(index, name, "headers"), headers, role="current",
        ))
    message_number = 1
    in_history = False
    for number, line in enumerate(text.splitlines(), start=1):
        if _QUOTED_BOUNDARY.match(line):
            message_number += 1
            in_history = True
        if line.strip():
            role = "quoted" if in_history or line.lstrip().startswith(">") else "current"
            chunks.append(EvidenceChunk(
                SourceReference(index, name, f"message:{message_number}/body-line:{number}"),
                line,
                role=role,
            ))
    # Embedded files cannot be silently mistaken for extracted body evidence.
    issues = []
    for number, embedded in enumerate(message.iter_attachments(), start=1):
        issues.append(ExtractionIssue(
            SourceReference(index, name, f"embedded-attachment:{number}"),
            "email_attachments",
            f"Provide embedded attachment {embedded.get_filename() or number} as a separate input file.",
        ))
    if not text.strip():
        raise _ExtractionError("empty_email", "Email body contains no readable text.")
    return chunks, issues


def _pdf_chunks(
    data: bytes, index: int, name: str, limits: ReaderLimits,
) -> tuple[list[EvidenceChunk], list[ExtractionIssue]]:
    reader = PdfReader(BytesIO(data))
    if reader.is_encrypted:
        raise _ExtractionError("encrypted_pdf", "PDF is encrypted; provide an accessible copy.")
    if len(reader.pages) > limits.max_pdf_pages:
        raise _ExtractionError("page_limit", "PDF exceeds the configured page limit.")
    chunks, issues = [], []
    character_count = 0
    for number, page in enumerate(reader.pages, start=1):
        source = SourceReference(index, name, f"page:{number}")
        try:
            text = page.extract_text() or ""
        except (PyPdfError, ValueError, TypeError, KeyError) as error:
            issues.append(ExtractionIssue(source, "unreadable_page", str(error)))
            continue
        if text.strip():
            character_count += len(text)
            if character_count > limits.max_text_characters:
                raise _ExtractionError("text_limit", "Extracted text exceeds the configured limit.")
            chunks.append(EvidenceChunk(source, text))
        else:
            issues.append(ExtractionIssue(
                source, "no_page_text",
                "Page has no extractable text; it may require OCR.",
            ))
    return chunks, issues


def read_attachments(
    prepared: PreparedMessage, *, limits: ReaderLimits = ReaderLimits(),
) -> ReadMessage:
    """Read each attachment independently and retain every extraction issue.

    Locations refer to decoded content; CSV records include their physical ending
    line. Email history roles are based on visible quote markers. Issues must be
    presented to later stages alongside any readable evidence.
    """
    chunks, issues = [], []
    for index, attachment in enumerate(prepared.files, start=1):
        source = SourceReference(index, attachment.name, "file")
        try:
            extension = PureWindowsPath(attachment.name).suffix.lower()
            if extension not in (".txt", ".eml", ".csv", ".pdf"):
                raise _ExtractionError("unsupported_type", f"Unsupported file type: {extension}")
            encoded = re.sub(r"[\t\n\r ]", "", attachment.content_base64)
            if len(encoded) > 4 * ((limits.max_file_bytes + 2) // 3):
                raise _ExtractionError("size_limit", "Attachment exceeds the configured byte limit.")
            data = base64.b64decode(encoded.encode("ascii"), validate=True)
            if len(data) > limits.max_file_bytes:
                raise _ExtractionError("size_limit", "Attachment exceeds the configured byte limit.")
            if not data:
                raise _ExtractionError("empty_file", "Attachment has no decoded content.")

            file_issues = []
            if extension == ".pdf":
                evidence, file_issues = _pdf_chunks(data, index, attachment.name, limits)
            elif extension == ".eml":
                evidence, file_issues = _email_chunks(data, index, attachment.name)
            elif extension == ".csv":
                evidence = _csv_chunks(_decode_text(data), index, attachment.name)
            else:
                evidence = _text_chunks(_decode_text(data), index, attachment.name)
            if sum(len(chunk.text) for chunk in evidence) > limits.max_text_characters:
                raise _ExtractionError("text_limit", "Extracted text exceeds the configured limit.")
            if not evidence and not file_issues:
                raise _ExtractionError("empty_file", "Attachment has no readable content.")
            chunks.extend(evidence)
            issues.extend(file_issues)
        except _ExtractionError as error:
            issues.append(ExtractionIssue(source, error.code, str(error)))
        except (binascii.Error, UnicodeEncodeError) as error:
            issues.append(ExtractionIssue(source, "invalid_base64", str(error)))
        except UnicodeDecodeError as error:
            issues.append(ExtractionIssue(source, "invalid_encoding", str(error)))
        except (PyPdfError, csv.Error, LookupError, ValueError, TypeError) as error:
            issues.append(ExtractionIssue(source, "unreadable_file", str(error)))
    return ReadMessage(prepared, tuple(chunks), tuple(issues))
