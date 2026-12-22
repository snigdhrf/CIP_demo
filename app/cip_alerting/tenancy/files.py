"""Upload checks shared by the data store (datastore.py): accepted data file names, image sniffing, size limits.

Tenant data and logos live in PostgreSQL (datastore.py). The file store of earlier versions kept them under
``FILES_ROOT`` (default /files) as ``tenants/t_<code>/{branding,data}/``; ``legacy_folder`` finds that folder so
its contents can be imported once on start (platform_server.py).
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from .db import SCHEMA, IsolationError

SAFE_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,120}$')
DATA_FILES = re.compile(r'^(CIP_Log[A-Za-z0-9 _.\-]*\.xlsx|CIP Reference Limits\.xlsx|Water Consumption\.xlsx|'
                        r'site\.json|object_aliases\.json)$')
IMAGE_TYPES = {'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'webp': 'image/webp',
               'svg': 'image/svg+xml', 'ico': 'image/x-icon'}
MAX_LOGO_BYTES = 2 * 1024 * 1024
MAX_DATA_BYTES = 25 * 1024 * 1024


def sniff_image(data: bytes) -> str | None:
    """File extension of an uploaded logo from its content, or None if it is not an accepted image."""
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data[:3] == b'\xff\xd8\xff':
        return 'jpg'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    if data[:4] == b'\x00\x00\x01\x00':
        return 'ico'
    head = data[:2048].lstrip().lower()
    if head.startswith(b'<svg') or (head.startswith(b'<?xml') and b'<svg' in head):
        if re.search(rb'<script|on[a-z]+\s*=|javascript:|<foreignobject', data, re.I):
            return None   # active content in an SVG is refused outright
        return 'svg'
    return None


def legacy_folder(schema: str, sub: str) -> Path | None:
    """The tenant's folder in the old file store (``FILES_ROOT``/tenants/<schema>/<sub>), if it exists."""
    if not SCHEMA.match(schema or '') or sub not in ('branding', 'data'):
        raise IsolationError(f'Invalid legacy folder {schema!r}/{sub!r}')
    root = Path(os.environ.get('FILES_ROOT', '/files'))
    folder = root / 'tenants' / schema / sub
    return folder if folder.is_dir() and not folder.is_symlink() else None
