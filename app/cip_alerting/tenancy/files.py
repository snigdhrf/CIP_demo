"""Uploaded files (logos, CIP data workbooks) under a per-tenant prefix.

Layout under ``FILES_ROOT`` (a Docker volume, default /files)::

    tenants/t_<code>/branding/<slot>-<random>.<ext>    logos
    tenants/t_<code>/data/                             CIP_Log*.xlsx, CIP Reference Limits.xlsx,
                                                       Water Consumption.xlsx, site.json, object_aliases.json

Every path is built from a tenant schema name plus a checked relative name, and resolved paths must stay inside
that tenant's folder, so one tenant's code path can never open another tenant's files. While an HTTP request is
being served for a tenant (``db.request_tenant``), only that tenant's folder can be opened.
"""
from __future__ import annotations

import os
import re
import secrets
import shutil
import time
from pathlib import Path

from .db import SCHEMA, IsolationError, request_tenant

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


class FileStore:
    def __init__(self, root: str | os.PathLike | None = None):
        self.root = Path(root or os.environ.get('FILES_ROOT', '/files')).resolve()

    def wait_ready(self, timeout: float = 60.0) -> None:
        """Block until the file store is mounted and writable."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                (self.root / 'tenants').mkdir(parents=True, exist_ok=True)
                probe = self.root / f'.probe-{secrets.token_hex(4)}'
                probe.write_bytes(b'ok')
                probe.unlink()
                return
            except OSError as exc:
                if time.monotonic() > deadline:
                    raise RuntimeError(f'File store {self.root} is not writable: {exc}') from exc
                time.sleep(1)

    def tenant_root(self, schema: str) -> Path:
        if not SCHEMA.match(schema or ''):
            raise IsolationError(f'Not a tenant schema: {schema!r}')
        current = request_tenant.get()
        if current is not None and current != schema:
            raise IsolationError(f'Request for {current} tried to open files of {schema}')
        return self.root / 'tenants' / schema

    def path(self, schema: str, relative: str) -> Path:
        """Absolute path of ``relative`` (folder/name) inside the tenant's prefix; anything else is refused."""
        parts = relative.split('/')
        if len(parts) != 2 or parts[0] not in ('branding', 'data') or not SAFE_NAME.match(parts[1]) or '..' in parts[1]:
            raise IsolationError(f'Invalid file name {relative!r}')
        folder = (self.tenant_root(schema) / parts[0]).resolve()
        target = (folder / parts[1]).resolve()
        if target.parent != folder:   # also catches a symlink planted inside the folder
            raise IsolationError(f'Invalid file name {relative!r}')
        return target

    def data_dir(self, schema: str) -> Path:
        folder = self.tenant_root(schema) / 'data'
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def write(self, schema: str, relative: str, data: bytes) -> Path:
        target = self.path(schema, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f'.{target.name}.{secrets.token_hex(4)}.tmp')
        tmp.write_bytes(data)
        os.replace(tmp, target)
        return target

    def read(self, schema: str, relative: str) -> bytes | None:
        target = self.path(schema, relative)
        return target.read_bytes() if target.is_file() else None

    def exists(self, schema: str, relative: str) -> bool:
        return self.path(schema, relative).is_file()

    def delete(self, schema: str, relative: str) -> None:
        target = self.path(schema, relative)
        if target.is_file():
            target.unlink()

    def save_logo(self, schema: str, slot: str, data: bytes) -> str:
        """Store a logo upload; returns its relative name for the tenant's branding record."""
        if len(data) > MAX_LOGO_BYTES:
            raise ValueError(f'Logo too large (limit {MAX_LOGO_BYTES // 1024 // 1024} MB)')
        ext = sniff_image(data)
        if ext is None:
            raise ValueError('Logo must be a PNG, JPEG, WebP, ICO or SVG image (SVG without scripts)')
        relative = f'branding/{slot}-{secrets.token_hex(6)}.{ext}'
        self.write(schema, relative, data)
        return relative

    def list_data(self, schema: str) -> list[dict]:
        folder = self.tenant_root(schema) / 'data'
        if not folder.is_dir():
            return []
        return [{'name': p.name, 'bytes': p.stat().st_size, 'modified': int(p.stat().st_mtime)}
                for p in sorted(folder.iterdir()) if p.is_file() and not p.name.startswith('.')]

    def save_data(self, schema: str, name: str, data: bytes) -> None:
        if not DATA_FILES.match(name or ''):
            raise ValueError('Data file must be CIP_Log*.xlsx, "CIP Reference Limits.xlsx", '
                             '"Water Consumption.xlsx", site.json or object_aliases.json')
        if len(data) > MAX_DATA_BYTES:
            raise ValueError(f'File too large (limit {MAX_DATA_BYTES // 1024 // 1024} MB)')
        if name.endswith('.xlsx') and not data.startswith(b'PK'):
            raise ValueError('Not an .xlsx workbook')
        self.write(schema, f'data/{name}', data)

    def remove_tenant(self, schema: str) -> None:
        folder = self.tenant_root(schema)
        if folder.exists():
            shutil.rmtree(folder)

    def copy_in(self, schema: str, relative: str, source: Path) -> None:
        self.write(schema, relative, Path(source).read_bytes())
