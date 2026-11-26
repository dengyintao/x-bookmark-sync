"""Export downloaded media into a user-chosen NAS directory, files only.

Only already-downloaded media is copied. Metadata files (meta.json, article
bodies, author information) are never written to the destination.
"""
from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from .config import Config
from .db import Store

KINDS = {'', 'photo', 'video', 'gif', 'hls'}
SUFFIXES = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.mp4'}
# Never allow exports into system locations, even from an authenticated session.
_SYSTEM_DIRS = {
    'etc', 'usr', 'bin', 'sbin', 'lib', 'lib64', 'proc', 'sys', 'dev',
    'boot', 'run', 'root', 'System', 'Applications', 'Library',
}


class ExportError(ValueError):
    """Invalid export request; safe to show to the dashboard user."""


def resolve_destination(value: Any, config: Config) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ExportError('请填写 NAS 上的目标目录')
    raw = Path(value.strip()).expanduser()
    if not raw.is_absolute():
        raise ExportError('目标目录必须是绝对路径，例如 /vol1/导出')
    try:
        destination = raw.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ExportError('目标目录不存在，请先在 NAS 文件管理器中创建它')
    if not destination.is_dir():
        raise ExportError('目标位置不是目录')
    if destination == Path(destination.anchor):
        raise ExportError('不能导出到磁盘根目录')
    if destination.parts[1:2] and destination.parts[1] in _SYSTEM_DIRS:
        raise ExportError('不能导出到系统目录，请选择共享文件夹或普通数据目录')
    for root in (config.data_root, config.media_dir):
        try:
            protected = root.resolve()
            if destination == protected or destination.is_relative_to(protected):
                raise ExportError('目标目录不能是书签数据目录或媒体目录')
        except OSError:
            continue
    if not os.access(destination, os.W_OK):
        raise ExportError('没有写入权限，请检查该目录的归属或共享权限')
    return destination


def _unique_target(destination: Path, name: str) -> Path:
    candidate = destination / name
    if not candidate.exists():
        return candidate
    stem, suffix = Path(name).stem, Path(name).suffix
    for index in range(1, 10000):
        candidate = destination / f'{stem}_{index}{suffix}'
        if not candidate.exists():
            return candidate
    raise ExportError('同名文件过多，无法继续导出')


def export_media(store: Store, config: Config, kind: str, destination: str) -> dict[str, Any]:
    """Copy downloaded media of ``kind`` into ``destination``; return a summary."""
    if kind not in KINDS:
        raise ExportError('无效的媒体类型')
    target_dir = resolve_destination(destination, config)
    media_root = config.media_dir.resolve()
    # HLS bookmarks are stored as mp4 files, so "video" covers both kinds.
    rows = (store.exportable_media('video') + store.exportable_media('hls')
            if kind == 'video' else store.exportable_media(kind))
    rows.sort(key=lambda row: row['id'])
    copied, skipped = 0, 0
    errors: list[str] = []
    for row in rows:
        name = Path(row['local_path'] or '').name
        try:
            source = Path(row['local_path']).resolve(strict=True)
            if (not source.is_relative_to(media_root) or not source.is_file()
                    or source.suffix.lower() not in SUFFIXES or not name):
                skipped += 1
                continue
            target = _unique_target(target_dir, name)
            partial = target_dir / ('.xbm-export-' + uuid.uuid4().hex + '.part')
            try:
                shutil.copyfile(source, partial)
                partial.replace(target)
            finally:
                partial.unlink(missing_ok=True)
            copied += 1
        except (OSError, ValueError) as error:
            skipped += 1
            if len(errors) < 5:
                errors.append(f'{name or row["id"]}: {type(error).__name__}')
    return {
        'ok': True,
        'destination': str(target_dir),
        'total': len(rows),
        'copied': copied,
        'skipped': skipped,
        'errors': errors,
    }
