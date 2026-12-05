"""Static checks and synthetic contract/workflow regressions, not assignment trials."""
from pathlib import Path
import argparse
import ast
import contextlib
import hashlib
import io
import json
import os
import re
import sys
import unittest
from urllib.parse import unquote
from common import ROOT, write_json


def static_checks():
    issues = []
    excluded = {'tmp', '.git', '__pycache__', '作业', '题目及答案', '批阅运行', 'output',
                '.venv', 'venv', '.agents', '.codex', '.aws', 'node_modules', '.pytest_cache', '运行版本'}
    files = []
    for directory, dirs, names in os.walk(ROOT, followlinks=False):
        dirs[:] = [name for name in dirs if name not in excluded]
        for name in names:
            path = Path(directory) / name
            if name.endswith('.local.json') or path.parent == ROOT / '判卷指南/本机' and name.startswith('environment'):
                continue
            files.append(path)
    for p in files:
        try:
            if p.suffix == '.py':
                ast.parse(p.read_text(encoding='utf-8-sig'), filename=p.relative_to(ROOT).as_posix())
            if p.suffix == '.json':
                json.loads(p.read_text(encoding='utf-8-sig'))
            if p.suffix == '.md':
                for target in re.findall(r'!?\[[^\]]*\]\(([^)]+)\)', p.read_text(encoding='utf-8-sig')):
                    target = target.strip('<>').split('#', 1)[0]
                    if not target or '://' in target or target.startswith('mailto:'):
                        continue
                    resolved = (p.parent / unquote(target)).resolve()
                    if ROOT != resolved and ROOT not in resolved.parents:
                        issues.append(p.relative_to(ROOT).as_posix() + ': link leaves package: ' + target)
                    elif not resolved.exists():
                        issues.append(p.relative_to(ROOT).as_posix() + ': missing link: ' + target)
            if p.suffix in {'.py', '.md', '.json', '.txt', '.yml', '.yaml', '.tex'}:
                text = p.read_text(encoding='utf-8-sig')
                if re.search(r'[A-Za-z]:[/\\]+(?:Users|清华)[/\\]+', text):
                    issues.append(p.relative_to(ROOT).as_posix() + ': personal absolute path')
        except (ValueError, SyntaxError, UnicodeError) as exc:
            issues.append(p.relative_to(ROOT).as_posix() + ': ' + type(exc).__name__ + ': ' + str(exc))
    return {'files_checked': len(files), 'issues': issues}


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--write-report', action='store_true')
    args = p.parse_args()
    static = static_checks()
    stream = io.StringIO()
    suite = unittest.defaultTestLoader.discover(str(ROOT / '判卷工具'), pattern='test_*.py')
    result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
    text = stream.getvalue().replace(str(ROOT), '<workspace>')
    print(text)
    report = {'scope': 'static/package checks and synthetic contract/workflow regressions only',
              'assignment_trials_executed': False, 'student_data_used': False,
              'synthetic_workflow_scope': {
                  'included': 'initialization, evidence snapshots, stage acceptance, sampling, finalization, export, feedback QA, supplementary delivery and interruption recovery',
                  'publication_visual_prerequisites': 'simulated in transaction tests; no real visual QA attestation',
                  'mathematical_accuracy_certified': False},
              'static': static, 'tests_run': result.testsRun, 'failures': len(result.failures),
              'errors': len(result.errors), 'skipped': len(result.skipped),
              'passed': result.wasSuccessful() and not static['issues'],
              'not_certified': ['full assignment execution', 'cross-machine installation', 'mathematical grading accuracy'],
              'code_sha256': {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                              for p in (ROOT / '判卷工具').rglob('*.py')}}
    print(json.dumps({k: v for k, v in report.items() if k != 'code_sha256'}, ensure_ascii=False, indent=2))
    if args.write_report:
        write_json(ROOT / '校验报告.json', report)
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
