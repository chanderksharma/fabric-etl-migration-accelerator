"""Compatibility shim: upload staging moved to :mod:`accelerator.intake.uploads`."""

from accelerator.intake.uploads import MAX_BROWSER_UPLOAD_BYTES as MAX_BROWSER_UPLOAD_BYTES
from accelerator.intake.uploads import MAX_UPLOAD_FILES as MAX_UPLOAD_FILES
from accelerator.intake.uploads import BoundedUploadRequest as BoundedUploadRequest
from accelerator.intake.uploads import BoundedUploadRoute as BoundedUploadRoute
from accelerator.intake.uploads import safe_upload_path as safe_upload_path
from accelerator.intake.uploads import stage_uploads as stage_uploads
