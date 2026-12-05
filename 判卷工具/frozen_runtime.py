"""Replay exact archived code for an older run without rewriting its hashes.

The loader executes only source bytes whose hashes equal the run's frozen code
map. Logical __file__ paths remain in this workspace, so student data is never
copied into a code archive. This is version selection, not a hash-check bypass.
"""
from pathlib import Path
import hashlib
import importlib.abc
import importlib.util
import json
import os
import subprocess
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[1]


def fingerprint(bindings):
    return hashlib.sha256(json.dumps(bindings, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _resolve(path):
    target = Path(path)
    target = (target if target.is_absolute() else ROOT / target).resolve()
    if not target.is_relative_to(ROOT):
        raise ValueError('runtime path leaves workspace')
    return target


def preserve(bindings, *, root=None):
    """Store immutable code bytes; references and hashes remain workspace-relative."""
    base = Path(root).resolve() if root is not None else ROOT
    key = fingerprint(bindings)
    folder = base / '判卷指南/本机/运行版本'
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / (key + '.zip')
    metadata = folder / (key + '.json')
    content = {}
    for name, expected in bindings.items():
        path = (base / name).resolve()
        if not path.is_relative_to(base) or not name.endswith(('.py', '.json')):
            raise ValueError('invalid runtime code path')
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError('code changed during runtime preservation: ' + name)
        content[name] = data
    if not archive.exists():
        temporary = archive.with_suffix('.zip.tmp-' + str(os.getpid()))
        try:
            with zipfile.ZipFile(temporary, 'x', compression=zipfile.ZIP_DEFLATED) as output:
                for name, data in sorted(content.items()):
                    output.writestr(name, data)
            try:
                os.link(temporary, archive)
            except FileExistsError:
                pass
        finally:
            temporary.unlink(missing_ok=True)
    with zipfile.ZipFile(archive) as stored:
        if set(stored.namelist()) != set(bindings):
            raise ValueError('runtime archive file set changed')
        for name, expected in bindings.items():
            if hashlib.sha256(stored.read(name)).hexdigest() != expected:
                raise ValueError('runtime archive source changed: ' + name)
    value = {'schema_version': '1.0', 'fingerprint': key, 'code_hashes': bindings,
             'archive_path': archive.relative_to(base).as_posix(),
             'archive_sha256': hashlib.sha256(archive.read_bytes()).hexdigest()}
    if metadata.exists():
        if json.loads(metadata.read_text(encoding='utf-8')) != value:
            raise ValueError('immutable runtime metadata changed')
    else:
        temporary = metadata.with_suffix('.json.tmp-' + str(os.getpid()))
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
        try:
            os.link(temporary, metadata)
        except FileExistsError:
            if json.loads(metadata.read_text(encoding='utf-8')) != value:
                raise ValueError('concurrent runtime metadata changed')
        finally:
            temporary.unlink(missing_ok=True)
    return value


def archive_for(bindings, base):
    """Locate and verify an archive against the authoritative frozen map."""
    metadata = base / '判卷指南/本机/运行版本' / (fingerprint(bindings) + '.json')
    if not metadata.is_file():
        raise ValueError('frozen code differs and no exact archived runtime exists; preserve the run, do not re-sign it')
    value = json.loads(metadata.read_text(encoding='utf-8'))
    if value['code_hashes'] != bindings or value['fingerprint'] != fingerprint(bindings):
        raise ValueError('runtime/run code binding mismatch')
    archive = (base / value['archive_path']).resolve()
    if not archive.is_relative_to(base) or hashlib.sha256(archive.read_bytes()).hexdigest() != value['archive_sha256']:
        raise ValueError('runtime archive changed')
    with zipfile.ZipFile(archive) as stored:
        if set(stored.namelist()) != set(bindings):
            raise ValueError('runtime archive membership changed')
        for name, digest in bindings.items():
            if hashlib.sha256(stored.read(name)).hexdigest() != digest:
                raise ValueError('runtime source changed: ' + name)
    return archive


def select_archive(run, *, root=None):
    base = Path(root).resolve() if root is not None else ROOT
    run = Path(run)
    run = (run if run.is_absolute() else base / run).resolve()
    if not run.is_relative_to(base):
        raise ValueError('run leaves workspace')
    bindings = json.loads((run / 'snapshot_manifest.json').read_text(encoding='utf-8'))['code_hashes']
    if all((base / name).is_file() and hashlib.sha256((base / name).read_bytes()).hexdigest() == expected
           for name, expected in bindings.items()):
        return None
    return archive_for(bindings, base)


def verify_for_run(run, items, *, root=None):
    """Validate logical old-code bindings and return stable physical evidence.

    A release may bind its executed code paths. On a later framework version,
    those paths refer to archived bytes, never to freshly edited source files.
    """
    base = Path(root).resolve() if root is not None else ROOT
    run = Path(run)
    run = (run if run.is_absolute() else base / run).resolve()
    if not run.is_relative_to(base):
        raise ValueError('run leaves workspace')
    expected = json.loads((run / 'snapshot_manifest.json').read_text(encoding='utf-8'))['code_hashes']
    logical = {p: h for p, h in items.items() if p in expected}
    physical = {p: h for p, h in items.items() if p not in expected}
    for name, digest in logical.items():
        if expected[name] != digest:
            raise ValueError('release/runtime code binding mismatch: ' + name)
    if logical:
        archive = archive_for(expected, base)
        metadata = archive.with_suffix('.json')
        physical[archive.relative_to(base).as_posix()] = hashlib.sha256(archive.read_bytes()).hexdigest()
        physical[metadata.relative_to(base).as_posix()] = hashlib.sha256(metadata.read_bytes()).hexdigest()
    for name, digest in physical.items():
        path = (base / name).resolve()
        if not path.is_relative_to(base) or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError('dependency changed: ' + name)
    return physical


def run_argument(argv):
    for flag in ('--run', '--job', '--folder'):
        if flag in argv:
            index = argv.index(flag) + 1
            if index >= len(argv):
                return None  # Let argparse report its missing-value error.
            path = _resolve(argv[index])
            return path if flag == '--run' else path.parent.parent.parent if flag == '--job' else path.parent.parent
    return None


def ensure_supported_decisions(run):
    """A legacy interpreter must not silently ignore a newer decision format."""
    from decision_inputs import modern_subject_members, policy_members

    code = json.loads((run / 'snapshot_manifest.json').read_text(encoding='utf-8'))['code_hashes']
    new_inputs = policy_members(run) or any(modern_subject_members(folder) for folder in (run / 'submissions').glob('*'))
    if new_inputs and not {'判卷工具/lifecycle.py', '判卷工具/stewardship.py'} <= set(code):
        raise ValueError('legacy runtime cannot interpret new decision sidecars; preserve them and use an explicit new-protocol run')
    if any((run / 'snapshot' / name).exists() for name in ('inherited-general-policy.json', 'supplement.json')):
        if '判卷工具/supplements.py' not in code:
            raise ValueError('legacy runtime cannot interpret a supplement snapshot')


def maybe_dispatch(argv):
    """Return a child exit code for a legacy run, or None for current code."""
    run = run_argument(argv)
    if run is None or not (run / 'snapshot_manifest.json').is_file():
        return None
    ensure_supported_decisions(run)
    if argv and argv[0] == 'check' and '--include-output' in argv:
        # The new read-only orchestrator invokes exact old check/QA commands
        # separately; its optional flag is not passed to a legacy parser.
        return None
    archive = select_archive(run)
    if archive is None:
        return None
    code = json.loads((run / 'snapshot_manifest.json').read_text(encoding='utf-8'))['code_hashes']
    if argv and '判卷工具/supplements.py' not in code:
        if argv[0] in {'freeze-evidence', 'probe-feedback', 'merge-supplement'} or (argv[0] == 'render' and '--environment' in argv):
            raise ValueError('this operation requires a run initialized with the new protocol')
    print('Using exact archived runtime: ' + archive.stem, file=sys.stderr)
    return subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()),
                           '--execute', str(archive), '--', *argv], cwd=ROOT).returncode


def query(run, action='check'):
    """Read a run through its exact runtime; used by cross-run aggregation."""
    command = [sys.executable, '-B', '-X', 'utf8', str(ROOT / '判卷工具/framework.py'), action, '--run', str(run)]
    result = subprocess.run(command, cwd=ROOT, text=True, encoding='utf-8', stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise ValueError(result.stderr.strip() or result.stdout.strip())
    return json.loads(result.stdout)


class ArchiveLoader(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self, content):
        self.content = content

    def find_spec(self, fullname, path=None, target=None):
        name = '判卷工具/' + fullname.replace('.', '/') + '.py'
        if name in self.content:
            return importlib.util.spec_from_loader(fullname, self)
        return None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        name = '判卷工具/' + module.__name__.replace('.', '/') + '.py'
        module.__file__ = str(ROOT / name)
        exec(compile(self.content[name], module.__file__, 'exec'), module.__dict__)


def execute_archive(archive, argv):
    archive = _resolve(archive)
    run = run_argument(argv)
    if run is None:
        raise ValueError('archive requires a selected frozen run')
    ensure_supported_decisions(run)
    if select_archive(run) != archive:
        raise ValueError('archive must exactly match the selected frozen run')
    expected = json.loads((run / 'snapshot_manifest.json').read_text(encoding='utf-8'))['code_hashes']
    with zipfile.ZipFile(archive) as stored:
        content = {name: stored.read(name) for name in stored.namelist()}
    loader = ArchiveLoader(content)
    sys.meta_path.insert(0, loader)
    # Protocol detection runs against the checkout before the archive loader is installed.
    # Reload its imports from the selected runtime when that runtime provides them.
    for module_name in ('common', 'decision_inputs'):
        if '判卷工具/' + module_name + '.py' in content:
            sys.modules.pop(module_name, None)
    # The archived verifier checks the bytes that this loader actually executes.
    import common
    original_verify = common.verify_binding

    def verify_executed(items):
        ordinary = {}
        for name, digest in items.items():
            if name in expected:
                if expected[name] != digest or hashlib.sha256(content[name]).hexdigest() != digest:
                    raise ValueError('executed runtime code binding changed: ' + name)
            else:
                ordinary[name] = digest
        original_verify(ordinary)

    common.verify_binding = verify_executed
    # Schema v1 remains unchanged in this upgrade; verify even read-only files.
    for name, digest in expected.items():
        if name.startswith('判卷指南/通用/schemas/') and hashlib.sha256((ROOT / name).read_bytes()).hexdigest() != digest:
            raise ValueError('archived runtime requires its original v1 schema: ' + name)
    import framework
    return framework.main(argv)


if __name__ == '__main__':
    try:
        split = sys.argv.index('--')
        raise SystemExit(execute_archive(sys.argv[2], sys.argv[split + 1:]))
    except (ValueError, OSError, KeyError) as exc:
        print(type(exc).__name__ + ': ' + str(exc), file=sys.stderr)
        raise SystemExit(2)
