"""Compatibility re-exports; the implementation lives in ``etl_migration_core.io.archive``."""

from etl_migration_core.io.archive import (
    InputRejectedError,
    hash_directory,
    hash_idmc_directory,
    is_link,
    validate_archive_entries,
    validate_member_path,
)

__all__ = [
    "InputRejectedError",
    "hash_directory",
    "hash_idmc_directory",
    "is_link",
    "validate_archive_entries",
    "validate_member_path",
]
