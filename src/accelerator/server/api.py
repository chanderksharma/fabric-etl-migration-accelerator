"""FastAPI entry point (``uvicorn accelerator.server.api:app``).

The application is assembled in :mod:`accelerator.server.app`; route groups live in
:mod:`accelerator.server.routes`. This module keeps the historical import path.
"""

from accelerator.server.app import (
    API_DOCS_CONTENT_SECURITY_POLICY as API_DOCS_CONTENT_SECURITY_POLICY,
)
from accelerator.server.app import CONTENT_SECURITY_POLICY as CONTENT_SECURITY_POLICY
from accelerator.server.app import DESKTOP_TOKEN_COOKIE as DESKTOP_TOKEN_COOKIE
from accelerator.server.app import WEB_ROOT as WEB_ROOT
from accelerator.server.app import app as app
from accelerator.server.app import lifespan as lifespan
from accelerator.server.app import resolve_web_root as resolve_web_root
from accelerator.server.dependencies import plugin_host as plugin_host
from accelerator.server.dependencies import run_service as run_service
from accelerator.server.dependencies import target_registry as target_registry
from accelerator.server.routes.intake import application as application
