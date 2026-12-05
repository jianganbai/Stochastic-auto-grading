"""Capture supplemental evidence as immutable, run-local content."""
import hashlib
import re

from common import rel, resolve, write_bytes


_DIGEST = re.compile(r'[0-9a-f]{64}')
_EXTENSION = re.compile(r'\.[a-z0-9]{1,16}')
_SNAPSHOT = re.compile(r'([0-9a-f]{64})(?:\.[a-z0-9]{1,16})?')


def capture(run, path, expected_sha256=None):
    """Return the binding for the bytes read, copying them into this run."""
    run = resolve(run)
    if not run.is_dir():
        raise ValueError('evidence capture requires an existing run directory')
    store = run / 'evidence' / 'sha256'
    if resolve(store) != store:
        raise ValueError('evidence store must be inside this run')
    source = resolve(path)
    if expected_sha256 is not None and (
            not isinstance(expected_sha256, str) or not _DIGEST.fullmatch(expected_sha256)):
        raise ValueError('evidence SHA-256 must be 64 lowercase hexadecimal characters')
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    source_path = rel(source)
    if expected_sha256 is not None and expected_sha256 != digest:
        raise ValueError('evidence SHA-256 mismatch: ' + source_path)
    suffix = source.suffix.lower()
    target = store / (digest + (suffix if _EXTENSION.fullmatch(suffix) else ''))
    if store in source.parents:
        captured_name = _SNAPSHOT.fullmatch(source.name)
        if source.parent != store or not captured_name or captured_name[1] != digest:
            raise ValueError('invalid managed evidence snapshot: ' + source_path)
        target = source
    if resolve(target) != target:
        raise ValueError('managed evidence snapshot must be inside this run')
    write_bytes(target, data, immutable=True)
    return {'path': rel(target), 'sha256': digest, 'source_path': source_path}


def capture_bindings(run, bindings):
    """Normalize caller bindings and retain source paths as descriptive metadata."""
    if not isinstance(bindings, dict):
        raise ValueError('evidence bindings must be a path-to-SHA-256 object')
    frozen, sources = {}, {}
    for path, digest in bindings.items():
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            raise ValueError('evidence SHA-256 must be 64 lowercase hexadecimal characters')
        snapshot = capture(run, path, digest)
        captured, source = snapshot['path'], snapshot['source_path']
        frozen[captured] = snapshot['sha256']
        if source != captured:
            sources[source] = captured
    return frozen, sources
