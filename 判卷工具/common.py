"""Workspace-relative paths and atomic data I/O; no grading decisions."""
from pathlib import Path
from datetime import datetime, timezone
import csv
import hashlib
import io
import json
import os
import uuid

ROOT = Path(__file__).resolve().parents[1]


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def resolve(path):
    p = Path(path)
    p = (p if p.is_absolute() else ROOT / p).resolve()
    if p != ROOT and ROOT not in p.parents:
        raise ValueError('path leaves this workspace: ' + str(path))
    return p


def rel(path):
    return resolve(path).relative_to(ROOT).as_posix()


def safe_id(value):
    import re
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}', value) or value in {'.', '..'}:
        raise ValueError('ID must be a simple ASCII filename: ' + str(value))
    return value


def write_bytes(path, data, *, immutable=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if immutable and path.exists():
        if path.read_bytes() != data:
            raise ValueError('immutable file already exists: ' + str(path))
        return
    temp = path.with_name('.' + path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temp.open('xb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if immutable:
            # Same-directory hard link installs complete bytes without overwriting
            # a concurrently accepted record (NTFS/POSIX support this operation).
            try:
                os.link(temp, path)
            except FileExistsError:
                if path.read_bytes() != data:
                    raise ValueError('concurrent immutable write: ' + str(path))
        else:
            os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def write_json(path, data, *, immutable=False):
    payload = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    json.loads(payload)
    write_bytes(path, payload, immutable=immutable)


def write_csv(path, rows, fields):
    stream = io.StringIO(newline='')
    writer = csv.DictWriter(stream, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)
    write_bytes(path, stream.getvalue().encode('utf-8-sig'))


def archive(path):
    path = Path(path)
    if path.is_file():
        target = path.parent / 'history' / (path.name + '.' + sha(path))
        write_bytes(target, path.read_bytes(), immutable=True)


def binding(paths):
    return {rel(p): sha(p) for p in paths}


def verify_binding(items):
    for path, expected in items.items():
        if sha(resolve(path)) != expected:
            raise ValueError('dependency changed: ' + path)
