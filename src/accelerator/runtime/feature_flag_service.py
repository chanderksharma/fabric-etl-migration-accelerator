"""Administrator-controlled global feature flags."""

from __future__ import annotations

from accelerator.runtime.audit import AuditLog
from accelerator.runtime.features import FeatureFlags
from accelerator.runtime.repository import RunRepository


class FeatureFlagService:
    """Persist feature states; unset rows fall back to the code defaults."""

    def __init__(self, repository: RunRepository, audit: AuditLog) -> None:
        self._repository = repository
        self._audit = audit

    def feature_flags(self) -> FeatureFlags:
        """Return global feature states with code defaults for unset rows."""
        values = FeatureFlags().model_dump()
        for key, enabled in self._repository.feature_flag_values().items():
            if key in values:
                values[key] = enabled
        return FeatureFlags.model_validate(values)

    def update_feature_flags(self, flags: FeatureFlags) -> FeatureFlags:
        """Persist the complete global feature configuration."""
        values = flags.model_dump()
        self._repository.save_feature_flags(values)
        self._audit.record("feature_flags.update", details=values)
        return flags
