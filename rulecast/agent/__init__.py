"""Message preparation for the rule interpretation workflow."""

from .intake import Attachment, InputIssue, PreparedMessage, prepare_message
from .file_reader import (
    EvidenceChunk, ExtractionIssue, ReadMessage, ReaderLimits, SourceReference,
    read_attachments,
)
from .briefing import Briefing, BriefingError, build_briefing

__all__ = [
    "Attachment", "InputIssue", "PreparedMessage", "prepare_message",
    "EvidenceChunk", "ExtractionIssue", "ReadMessage", "ReaderLimits",
    "SourceReference", "read_attachments",
    "Briefing", "BriefingError", "build_briefing",
]
