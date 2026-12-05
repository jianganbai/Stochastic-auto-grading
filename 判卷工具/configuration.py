"""Generic assignment freezing and environment discovery. Never grade PDFs."""
from copy import deepcopy
from pathlib import Path
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import sys
import uuid

import records
import quality
from common import ROOT, read, sha, rel, resolve, safe_id, verify_binding, write_json, write_bytes, now


def discover_environment():
    def version(name):
        try:
            return importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            return None
    return {'schema_version': '1.0', 'python_executable': sys.executable,
            'python_version': sys.version, 'operating_system': platform.system(),
            'packages': {p: version(p) for p in ('pymupdf', 'Pillow')},
            'system_tools': {'xelatex': shutil.which('xelatex')},
            'latex_cjk_font': None, 'render_default_long_edge_px': 2600,
            'model': 'unknown', 'reasoning': 'unknown', 'recorded_at': now()}


def doctor(environment=None, *, write_profile=None):
    env = read(resolve(environment)) if environment else discover_environment()
    checks = {'python': sys.executable}
    missing = []
    for package in ('pymupdf', 'Pillow'):
        try:
            checks[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            checks[package] = None
            missing.append(package)
    tex = env.get('system_tools', {}).get('xelatex')
    checks['xelatex_found'] = bool(tex and Path(tex).is_file())
    checks['pdf_render_probe'] = False
    try:
        import pymupdf as pdf
        with pdf.open() as doc:
            p = doc.new_page()
            p.insert_text((30, 30), 'PDF render probe')
            pix = p.get_pixmap(alpha=False)
            checks['pdf_render_probe'] = pix.width > 0 and pix.height > 0
    except (ImportError, OSError) as exc:
        if 'pymupdf' not in missing:
            missing.append('pymupdf')
        checks['pdf_render_error'] = type(exc).__name__ + ': ' + str(exc)
    result = {'checks': checks, 'environment': env,
              'font_and_formula_visual_check': 'required before first batch; not certified by this probe',
              'required_python_ok': sys.version_info >= (3, 11) and not missing,
              'missing_packages': missing,
              'install_command': [sys.executable, '-m', 'pip', 'install', '-r', 'requirements.txt'] if missing else None,
              'encoding': {'stdout': sys.stdout.encoding, 'filesystem': sys.getfilesystemencoding(),
                           'guidance': 'Read UTF-8 files explicitly; shell stdin encoding must be verified separately.'},
              'feedback_tool_available': checks['xelatex_found'] and not missing and checks['pdf_render_probe']}
    if write_profile:
        write_json(resolve(write_profile), env)
    return result


def effective(spec, profile=None):
    """Resolve the explicitly selected course profile and question overrides."""
    profile = deepcopy(profile or {})
    scoring = deepcopy(profile.get('scoring', {}))
    scoring.update(spec.get('scoring', {}))
    qids = spec.get('question_ids', [])
    if not qids or len(set(qids)) != len(qids) or any(not isinstance(q, str) or not q for q in qids):
        raise ValueError('explicit unique question_ids required')
    overrides = spec.get('question_overrides', {})
    if not set(overrides) <= set(qids):
        raise ValueError('override for an unknown question')
    # These are course/assignment inputs, never inherited from a previous run.
    for field in ('initial_score', 'floor_score', 'unit_value', 'substantive_issue_units',
                  'minor_issue_units', 'partial_missing_units', 'cascade_policy'):
        if scoring.get(field) is None:
            raise ValueError('missing substantive scoring policy: ' + field)
    question_rules, deduction_rules = {}, {}
    for qid in qids:
        ov = overrides.get(qid, {})
        if set(ov) - {'max_units', 'missing_units', 'deduction_rules'}:
            raise ValueError('unsupported question override fields: ' + qid)
        cap = ov.get('max_units', scoring.get('max_units'))
        missing = ov.get('missing_units', scoring.get('missing_units'))
        if type(cap) is not int or type(missing) is not int or not 0 <= missing <= cap:
            raise ValueError(qid + ': explicit integer max_units/missing_units required')
        question_rules[qid] = {'max_units': cap, 'missing_units': missing}
        rules = {
            'substantive': {'units': scoring['substantive_issue_units'], 'when': '独立实质错误；依本题细则判断'},
            'minor': {'units': scoring['minor_issue_units'], 'when': '真实但不影响求解逻辑的笔误；必须标出'},
            'partial_missing': {'units': scoring['partial_missing_units'], 'when': '遗漏独立必答部分，依本题完成要求判断'},
            'missing': {'units': missing, 'when': '全文件检查后确认整题无保留作答'}}
        rules.update(deepcopy(ov.get('deduction_rules', {})))
        deduction_rules[qid] = rules
    fields = ('initial_score', 'floor_score', 'unit_value', 'substantive_issue_units',
              'minor_issue_units', 'partial_missing_units', 'cascade_policy')
    resolved_scoring = {k: scoring[k] for k in fields}
    resolved_scoring.update(model='deduction_units', question_rules=question_rules)
    review = deepcopy(profile.get('review_policy', {}))
    review.update(spec.get('review_policy', {}))
    for flag in ('all_deductions', 'all_missing', 'all_score_relevant_uncertainty'):
        if review.get(flag) is not True:
            raise ValueError('this framework requires ' + flag + '=true')
    grading = {'schema_version': '1.0', 'requirements': deepcopy(spec.get('requirements', [])),
               'deduction_rules': deduction_rules, 'course_profile_id': profile.get('profile_id'),
               'rule_precedence': 'current explicit ruling > question override > assignment policy > selected course profile'}
    return resolved_scoring, review, grading


def initialize(spec_path, scope_path, environment_path, run_path, *, supplement=None):
    import pymupdf as pdf
    spec_path, scope_path, environment_path, run = map(resolve, (spec_path, scope_path, environment_path, run_path))
    spec, scope, env = read(spec_path), read(scope_path), read(environment_path)
    aid = safe_id(spec['assignment_id'])
    safe_id(run.name)
    if run.exists():
        raise ValueError('run already exists; use check/resume, never reinitialize')
    if not run.is_relative_to(ROOT / '批阅运行' / aid):
        raise ValueError('run must be inside 批阅运行/<assignment_id>/')
    records.validate_schema(scope, ROOT / '判卷指南/通用/schemas/run_scope.schema.json')
    if scope['assignment_id'] != aid:
        raise ValueError('scope assignment mismatch')
    if scope['phase'] == 'production' and scope['calibration_gate'] == 'required':
        raise ValueError('explicitly requested calibration gate remains unsatisfied')
    profile_path = resolve(spec['course_profile']) if spec.get('course_profile') else None
    profile = read(profile_path) if profile_path else None
    scoring, review, grading = effective(spec, profile)
    for key in ('assignment_title', 'rubric_version'):
        quality.text(spec.get(key), key)
    input_dir = resolve(spec['input_dir'])
    if input_dir == ROOT or input_dir in run.parents or run.is_relative_to(input_dir):
        raise ValueError('input/output directory overlap')
    if scope['selection']['kind'] == 'all_in_input_dir':
        sources = sorted(input_dir.rglob('*.pdf'))
    elif scope['selection']['kind'] == 'allowlist':
        sources = [resolve(p) for p in scope['selection']['files']]
    else:
        sources = []
    if any(not p.is_file() or not p.is_relative_to(input_dir) for p in sources):
        raise ValueError('selected input missing or outside input_dir')
    if len(set(sources)) != len(sources):
        raise ValueError('duplicate source paths')
    maximum = scope['maximum_submissions']
    if maximum is not None and len(sources) > maximum:
        raise ValueError('selection exceeds scope maximum')
    if scope['allow_grading'] and not sources:
        raise ValueError('grading authorized but no selected submissions')
    scope = deepcopy(scope)
    scope['selection'] = {'kind': 'allowlist', 'files': [rel(p) for p in sources]}
    material_paths = [resolve(spec['problem_source']), resolve(spec['rubric'])]
    material_paths += [resolve(p) for p in spec.get('materials', [])]
    material_paths = list(dict.fromkeys(material_paths))
    if any(not p.is_file() for p in material_paths):
        raise ValueError('problem/rubric/answer attachment missing')
    run.parent.mkdir(parents=True, exist_ok=True)
    stage = run.with_name('.' + run.name + '.init-' + uuid.uuid4().hex)
    stage.mkdir()
    # An interrupted staging directory is left intact for diagnosis; never delete inputs.
    snapshot = stage / 'snapshot'
    snapshot.mkdir()
    material_map, inputs = {}, []
    for n, src in enumerate(material_paths):
        leaf = f'{n:03d}-' + src.name
        dest = snapshot / 'materials' / leaf
        write_bytes(dest, src.read_bytes(), immutable=True)
        logical = run / 'snapshot/materials' / leaf
        material_map[src] = logical
        inputs.append({'original_path': rel(src), 'snapshot_path': rel(logical),
                       'sha256': sha(dest), 'bytes': dest.stat().st_size})
    problem, rubric = resolve(spec['problem_source']), resolve(spec['rubric'])
    material_digests = {item['snapshot_path']: item['sha256'] for item in inputs}
    config = {'schema_version': '1.0', 'assignment_id': aid,
              'assignment_version': spec.get('assignment_version', '1.0'), 'path_base': 'workspace_root',
              'input_dir': rel(input_dir), 'problem_source': {'path': rel(material_map[problem]),
                  'sha256': material_digests[rel(material_map[problem])]},
              'rubric': {'path': rel(material_map[rubric]), 'version': spec['rubric_version'],
                  'sha256': material_digests[rel(material_map[rubric])]},
              'host_profile': rel(run / 'snapshot/environment.json'), 'question_ids': spec['question_ids'],
              'scoring': scoring, 'review_policy': review,
              'calibration': {'maximum_submissions': len(sources), 'candidate_files': [], 'suggested_files': [],
                              'mixed_layout_file': None, 'unverified_branches': []},
              'outputs': {'run_root': rel(run.parent), 'feedback_pdf': True, 'annotated_pdf': 'optional',
                          'language': 'zh-CN', 'summary_encoding': 'utf-8-sig'},
              'calibration_edges': [], 'notes': ['Resolved from explicit assignment and selected course profile.']}
    records.load_config(config, scope=scope)
    quality.validate_spec(grading, config)
    write_json(snapshot / 'assignment.json', config, immutable=True)
    write_json(snapshot / 'grading_spec.json', grading, immutable=True)
    write_json(snapshot / 'environment.json', env, immutable=True)
    write_json(snapshot / 'request.json', spec, immutable=True)
    write_json(snapshot / 'metadata.json', {'assignment_title': spec['assignment_title'],
               'feedback_title': spec.get('feedback_title', spec['assignment_title'] + '反馈'),
               'phase': scope['phase'], 'render_long_edge_px': env.get('render_default_long_edge_px', 2600)}, immutable=True)
    if profile:
        write_json(snapshot / 'course_profile.json', profile, immutable=True)
    intake_hashes = None
    if supplement is not None:
        from supplements import freeze_intake
        intake_hashes = freeze_intake(run, snapshot, scope, config, grading, supplement)
    instructions = ROOT / '判卷指南/通用'
    for src in instructions.glob('*.md'):
        write_bytes(snapshot / 'instructions' / src.name, src.read_bytes(), immutable=True)
    write_json(stage / 'run_scope.json', scope, immutable=True)
    code_hashes = {rel(p): sha(p) for p in (ROOT / '判卷工具').rglob('*.py')}
    code_hashes.update({rel(p): sha(p) for p in (ROOT / '判卷指南/通用/schemas').glob('*.json')})
    from frozen_runtime import preserve
    write_json(snapshot / 'runtime_archive.json', preserve(code_hashes, root=ROOT), immutable=True)
    write_json(snapshot / 'runtime.json', {'recorded_at': now(), 'model': env.get('model', 'unknown'),
               'reasoning': env.get('reasoning', 'unknown'), 'python': sys.version,
               'packages': {p: importlib.metadata.version(p) for p in ('pymupdf', 'Pillow')},
               'code_hashes': code_hashes}, immutable=True)
    entries = []
    for n, source in enumerate(sources, 1):
        digest = sha(source)
        if intake_hashes is not None and digest != intake_hashes[rel(source)]:
            raise ValueError('supplement source changed during initialization')
        sid = 's-' + hashlib.sha256((rel(source) + '\n' + digest).encode('utf-8')).hexdigest()[:16]
        directory = run / 'submissions' / sid
        target = stage / 'submissions' / sid
        count, error = 0, None
        try:
            with pdf.open(source) as doc:
                if doc.needs_pass:
                    raise ValueError('password protected PDF')
                count = len(doc)
                if count < 1:
                    raise ValueError('zero-page PDF')
        except Exception as exc:
            error = type(exc).__name__ + ': ' + str(exc)
        job = {'schema_version': '1.0', 'assignment_id': aid, 'run_id': run.name, 'submission_id': sid,
               'workspace_root': '.', 'source': {'path': rel(source), 'sha256': digest},
               'config_path': rel(run / 'snapshot/assignment.json'), 'config_sha256': sha(snapshot / 'assignment.json'),
               'rubric_path': config['rubric']['path'], 'rubric_sha256': config['rubric']['sha256'],
               'problem_path': config['problem_source']['path'], 'scope_path': rel(run / 'run_scope.json'),
               'grading_spec_path': rel(run / 'snapshot/grading_spec.json'),
               'output_dir': rel(directory), 'page_count': count, 'queue_index': n,
               'technical_error': error, 'role_spec_path': rel(run / 'snapshot/instructions/Agent提示词.md')}
        write_json(target / 'job.json', job, immutable=True)
        write_json(target / 'source.json', job['source'], immutable=True)
        entries.append({'submission_id': sid, 'source_path': rel(source), 'source_sha256': digest,
                        'output_dir': rel(directory), 'page_count': count, 'queue_index': n, 'technical_error': error})
    write_bytes(stage / 'manifest.jsonl', ''.join(json.dumps(e, ensure_ascii=False) + '\n' for e in entries).encode('utf-8'))
    frozen = {rel(run / p.relative_to(stage)): sha(p) for p in snapshot.rglob('*') if p.is_file()}
    frozen[rel(run / 'run_scope.json')] = sha(stage / 'run_scope.json')
    frozen[rel(run / 'manifest.jsonl')] = sha(stage / 'manifest.jsonl')
    for p in (stage / 'submissions').glob('*/*.json') if (stage / 'submissions').exists() else []:
        frozen[rel(run / p.relative_to(stage))] = sha(p)
    write_json(stage / 'snapshot_manifest.json', {'schema_version': '1.0', 'materials': inputs,
               'frozen_files': frozen, 'code_hashes': code_hashes}, immutable=True)
    if intake_hashes is not None:
        verify_binding(intake_hashes)
    os.replace(stage, run)
    return {'run': rel(run), 'submissions': len(entries), 'technical_errors': sum(bool(e['technical_error']) for e in entries),
            'state': 'initialized; no student answers graded'}
