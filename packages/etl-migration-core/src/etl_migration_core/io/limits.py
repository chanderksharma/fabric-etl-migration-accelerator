"""Hard limits and stable rejection reasons for untrusted input."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class SkipReason(StrEnum):
    """Stable reason codes for skipped or rejected content."""

    UNSUPPORTED_EXTENSION = "unsupported_extension"
    SYMBOLIC_LINK = "symbolic_link"
    DUPLICATE_CONTENT = "duplicate_content"
    FILE_TOO_LARGE = "file_too_large"
    ARCHIVE_ENTRY_LIMIT = "archive_entry_limit"
    ARCHIVE_SIZE_LIMIT = "archive_size_limit"
    ARCHIVE_RATIO_LIMIT = "archive_ratio_limit"
    ARCHIVE_PATH_TRAVERSAL = "archive_path_traversal"
    INVALID_ARCHIVE = "invalid_archive"
    MISSING_PATH = "missing_path"
    UNSUPPORTED_INPUT = "unsupported_input"
    UNREADABLE_INPUT = "unreadable_input"


@dataclass(frozen=True, slots=True)
class DiscoveryLimits:
    """Hard limits applied at the untrusted input boundary."""

    max_file_bytes: int = 500 * 1024 * 1024
    max_archive_entries: int = 10_000
    max_archive_uncompressed_bytes: int = 2 * 1024 * 1024 * 1024
    max_compression_ratio: float = 100.0
