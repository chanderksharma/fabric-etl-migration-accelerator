"""Untrusted-input safety primitives shared by intake and source adapters.

This package sits below both ``etl_migration_core.intake`` and
``etl_migration_core.sources`` and imports neither, so adapters can enforce the same
archive and size limits as discovery without an import cycle.
"""

from etl_migration_core.io.archive import (
    InputRejectedError,
    hash_directory,
    hash_idmc_directory,
    is_link,
    validate_archive_entries,
    validate_member_path,
)
from etl_migration_core.io.limits import DiscoveryLimits, SkipReason

__all__ = [
    "DiscoveryLimits",
    "InputRejectedError",
    "SkipReason",
    "hash_directory",
    "hash_idmc_directory",
    "is_link",
    "validate_archive_entries",
    "validate_member_path",
]
