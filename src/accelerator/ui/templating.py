"""Jinja2 environment shared by every workbench page."""

from __future__ import annotations

import hashlib
from pathlib import Path

from fastapi.templating import Jinja2Templates

from accelerator.ui.viewmodels import implementation_route_display, wave_display

UI_ROOT = Path(__file__).resolve().parent
TEMPLATES_DIR = UI_ROOT / "templates"
STATIC_DIR = UI_ROOT / "static"


def _compute_asset_version() -> str:
    digest = hashlib.sha256()
    for name in ("app.css", "app.js"):
        asset_path = STATIC_DIR / name
        if asset_path.is_file():
            digest.update(asset_path.read_bytes())
    return digest.hexdigest()[:10]


_ASSET_VERSION = _compute_asset_version()
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["asset_version"] = _ASSET_VERSION
templates.env.filters["wave_label"] = wave_display
templates.env.filters["implementation_route"] = implementation_route_display
