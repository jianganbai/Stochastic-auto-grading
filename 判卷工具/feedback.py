"""Format final records without making or changing grading decisions.

build_plan accepts a final.json path (exact-byte binding) or mapping (canonical
JSON binding). Display overrides use {questions: {qid: {method: ...}}, findings:
{fid: {description: ..., impact: ..., correction: ...}}}. Draft grading wording
is preserved in original_fields and blocks rendering until explicitly replaced.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import argparse
import hashlib
import json
import re
import unicodedata

import pymupdf as pdf
from records import canonical_sha256
from text_integrity import validate_new_text

ROOT = Path(__file__).resolve().parent.parent
VISIBLE_STATES = {'confirmed', 'not_required'}
SYMBOLS = {
    'α': r'\alpha', 'β': r'\beta', 'γ': r'\gamma', 'δ': r'\delta',
    'ε': r'\varepsilon', 'ϵ': r'\epsilon', 'ζ': r'\zeta', 'η': r'\eta',
    'θ': r'\theta', 'ϑ': r'\vartheta', 'ι': r'\iota', 'κ': r'\kappa',
    'λ': r'\lambda', 'μ': r'\mu', 'ν': r'\nu', 'ξ': r'\xi', 'π': r'\pi',
    'ρ': r'\rho', 'ϱ': r'\varrho', 'σ': r'\sigma', 'ς': r'\varsigma',
    'τ': r'\tau', 'υ': r'\upsilon', 'φ': r'\varphi', 'ϕ': r'\phi',
    'χ': r'\chi', 'ψ': r'\psi', 'ω': r'\omega',
    'Γ': r'\Gamma', 'Δ': r'\Delta', 'Θ': r'\Theta', 'Λ': r'\Lambda',
    'Ξ': r'\Xi', 'Π': r'\Pi', 'Σ': r'\Sigma', 'Υ': r'\Upsilon',
    'Φ': r'\Phi', 'Ψ': r'\Psi', 'Ω': r'\Omega',
    'Α': 'A', 'Β': 'B', 'Ε': 'E', 'Ζ': 'Z', 'Η': 'H', 'Ι': 'I',
    'Κ': 'K', 'Μ': 'M', 'Ν': 'N', 'Ο': 'O', 'Ρ': 'P', 'Τ': 'T',
    'Χ': 'X', 'ο': 'o', 'ϖ': r'\varpi', 'ℏ': r'\hbar',
    '≥': r'\ge', '≤': r'\le', '≠': r'\ne', '∞': r'\infty',
    '∫': r'\int', '∬': r'\iint', '∭': r'\iiint', '∈': r'\in',
    '∉': r'\notin', '∋': r'\ni', '∅': r'\varnothing', '∀': r'\forall',
    '∃': r'\exists', '∄': r'\nexists', '∧': r'\land', '∨': r'\lor',
    '¬': r'\neg', '∩': r'\cap', '∪': r'\cup', '⊂': r'\subset',
    '⊆': r'\subseteq', '⊃': r'\supset', '⊇': r'\supseteq',
    '−': '-', '→': r'\to', '←': r'\leftarrow', '↔': r'\leftrightarrow',
    '⇒': r'\Rightarrow', '⇐': r'\Leftarrow', '⇔': r'\Leftrightarrow',
    '↦': r'\mapsto', '≡': r'\equiv', '≈': r'\approx', '≃': r'\simeq',
    '≅': r'\cong', '×': r'\times', '÷': r'\div', '±': r'\pm',
    '∓': r'\mp', '·': r'\cdot', '⋅': r'\cdot', '∘': r'\circ',
    'ℝ': r'\mathbb{R}', 'ℙ': r'\mathbb{P}', 'ℚ': r'\mathbb{Q}',
    'ℕ': r'\mathbb{N}', 'ℤ': r'\mathbb{Z}', 'ℂ': r'\mathbb{C}',
    'ℰ': r'\mathcal{E}', 'ℱ': r'\mathcal{F}', 'ℒ': r'\mathcal{L}',
    '√': r'\surd', '∑': r'\sum', '∏': r'\prod', '∂': r'\partial',
    '∇': r'\nabla', '∼': r'\sim', '∝': r'\propto', '⊥': r'\perp',
    '′': r'{}^\prime', '″': r'{}^{\prime\prime}',
    '…': r'\ldots', '⋯': r'\cdots', '⋮': r'\vdots', '⋱': r'\ddots',
    'ℓ': r'\ell', '∣': r'\mid', '‖': r'\Vert',
    '⌊': r'\lfloor', '⌋': r'\rfloor', '⌈': r'\lceil', '⌉': r'\rceil',
    '⟨': r'\langle', '⟩': r'\rangle',
    '∖': r'\setminus', '∗': r'\ast', '∎': r'\blacksquare',
    '∠': r'\angle', '∥': r'\parallel', '∤': r'\nmid', '∦': r'\nparallel',
    '⊄': r'\not\subset', '⊈': r'\nsubseteq', '⊉': r'\nsupseteq',
    '⊕': r'\oplus', '⊗': r'\otimes', '⊙': r'\odot', '⊢': r'\vdash', '⊨': r'\vDash',
    '↑': r'\uparrow', '↓': r'\downarrow', '↗': r'\nearrow', '↘': r'\searrow',
}
for _char, _base in zip('⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱ', '0123456789+-=()ni'):
    SYMBOLS[_char] = '{}^{' + _base + '}'
for _char, _base in zip('₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ',
                         '0123456789+-=()aehijklmnoprstuvx'):
    SYMBOLS[_char] = '{}_{' + _base + '}'
ESC = {'\\': r'\textbackslash{}', '{': r'\{', '}': r'\}', '$': r'\$',
       '&': r'\&', '#': r'\#', '%': r'\%', '_': r'\_',
       '^': r'\textasciicircum{}', '~': r'\textasciitilde{}'}
DRAFT = re.compile(r'拟(?:扣|不扣|计分)|候选(?:扣分|单位|结论)|待(?:复核|确认|裁定)|'
                   r'初判(?:建议|拟|结果)|暂定(?:扣|计分)|建议(?:扣|不扣|计分)')


def tex(value):
    """Escape text; mapped Unicode symbols remain individual math glyphs.

    This does not infer expression structure or reinterpret student formulas.
    """
    value = unicodedata.normalize('NFC', str(value)).replace('\r\n', '\n').replace('\r', '\n')
    return ''.join(r'\ensuremath{' + SYMBOLS[c] + '}' if c in SYMBOLS
                   else r'\newline{}' if c == '\n'
                   else ESC.get(c, c) for c in value)


def _read(value):
    if isinstance(value, (str, Path)):
        path = Path(value)
        raw = path.read_bytes()
        return json.loads(raw.decode('utf-8-sig')), hashlib.sha256(raw).hexdigest(), path
    data = deepcopy(dict(value))
    return data, canonical_sha256(data), None


def _config(value):
    if value is None:
        return None
    return value.assignment if hasattr(value, 'assignment') else _read(value)[0]


def _scope(value, record=None):
    if value is None:
        return None
    scope = _read(value)[0]
    if record and scope['assignment_id'] != record['assignment_id']:
        raise ValueError('scope assignment mismatch')
    return scope


def _phase(scope=None, record=None):
    scope = _scope(scope, record)
    phase = scope['phase'] if scope else 'calibration'
    if phase not in {'calibration', 'production'}:
        raise ValueError('this phase does not authorize feedback generation')
    return phase


def check_feedback_scope(scope, record):
    """Validate local-output authorization without reading the source file."""
    scoped = _scope(scope, record)
    _phase(scoped, record)
    if scoped is None:  # Compatibility with old, explicitly called calibration API.
        return
    if not scoped['allow_feedback_generation'] or scoped['maximum_submissions'] == 0:
        raise ValueError('run_scope does not allow feedback generation')
    selection = scoped['selection']
    if selection['kind'] == 'none' or (selection['kind'] == 'allowlist'
            and record['source']['path'].replace('\\', '/') not in
            {p.replace('\\', '/') for p in selection['files']}):
        raise ValueError('source outside feedback run scope')


def _draft_flags(plan):
    flags = []
    for qid, wording in plan['questions'].items():
        if DRAFT.search(wording.get('method', '')):
            flags.append('questions.' + qid + '.method')
    for fid, wording in plan['findings'].items():
        for field in ('description', 'impact', 'correction'):
            if DRAFT.search(wording.get(field, '')):
                flags.append('findings.' + fid + '.' + field)
    return flags


_MATH_MARKUP = re.compile(r'\\(?:[A-Za-z]+|[()\[\]\\])|\$[^$\n]+\$|(?<=[\w)\]}])[_^](?:\{[^}]*\}|[\w+−-])')


def _unmapped_math(value, *, allow_tex=False):
    value = unicodedata.normalize('NFC', str(value))
    return sorted(({'formula-source-markup'} if not allow_tex and _MATH_MARKUP.search(value) else set()) | {c for c in value if c not in SYMBOLS and (
        (0x0370 <= ord(c) <= 0x03ff and unicodedata.category(c).startswith('L'))
        or 0x2200 <= ord(c) <= 0x22ff or 0x27c0 <= ord(c) <= 0x27ff
        or 0x2980 <= ord(c) <= 0x2aff or 0x1d400 <= ord(c) <= 0x1d7ff
        or (ord(c) > 127 and unicodedata.category(c) == 'Sm')
        or 'SUBSCRIPT' in unicodedata.name(c, '') or 'SUPERSCRIPT' in unicodedata.name(c, '')
        or unicodedata.combining(c))})


def math_diagnostics(value, *, allow_tex=False):
    """Explain which literal source token or code point requires an edit."""
    issues = []
    for token in _unmapped_math(value, allow_tex=allow_tex):
        if token == 'formula-source-markup':
            markup = ', '.join(repr(t) for t in dict.fromkeys(_MATH_MARKUP.findall(value)))
            issues.append('raw formula markup ' + markup)
        else:
            issues.append(f'unsupported math glyph {token!r} (U+{ord(token):04X} {unicodedata.name(token, "UNKNOWN")})')
    return issues


def _use_source_images(wording):
    """Keep lengthy handwritten mathematics out of unbreakable prose runs."""
    return bool(wording.get('show_source_images') or any(
        _unmapped_math(q['verbatim']) or len(q['verbatim']) > 90
        for q in wording.get('source_quotes', [])))


def counting_reason_code(finding):
    """A display reason code; never infer a new score or error classification."""
    explicit = finding.get('applied_reason_code')
    allowed = {'same_root', 'question_cap', 'whole_question_missing', 'minor',
               'waived', 'deduction', 'adjusted'}
    if explicit is not None:
        if explicit not in allowed:
            raise ValueError('unknown applied reason code')
    reason = finding.get('applied_reason') or ''
    # This prefix is emitted by the validated scorer, not inferred from a
    # teacher's free-form explanation. Its suffix preserves historical reasons
    # such as a former cap or minor classification, which no longer controls
    # the adjusted charge shown to the student.
    if reason.startswith('bound score adjustment: '):
        return 'adjusted'
    if explicit is not None:
        return explicit
    # Compatibility with immutable v1 records, which contain only a reason text.
    if 'same root cause' in reason:
        return 'same_root'
    if 'whole-question missing' in reason or 'missing-question' in reason:
        return 'whole_question_missing'
    if 'cap' in reason or 'truncated' in reason:
        return 'question_cap'
    if finding.get('kind') == 'minor_note' and finding.get('proposed_units') == 0:
        return 'minor'
    return 'deduction'


def counting_text(finding):
    """Describe already assigned units, never assign any new units."""
    units = finding['applied_units']
    if type(units) is not int or units < 0:
        raise ValueError('finding lacks final applied_units')
    reason = counting_reason_code(finding)
    if units == 0:
        if reason == 'same_root':
            return '与本题另列的同一错误同源，本项不另扣分。'
        if reason == 'question_cap':
            return '本题已达扣分上限，本项不追加扣分。'
        if reason == 'whole_question_missing':
            return '本题已按缺整题计分，本项不重复扣分。'
        if reason == 'minor':
            return '此处是笔误，不影响主体证明，不扣分。'
        if reason in {'waived', 'adjusted'}:
            return '此处保留错误说明，按本次计分调整不扣分。'
        return '此处有错误，但未达到扣分标准，不扣分。'
    if reason == 'question_cap':
        return '本项按本题扣分上限截断后的最终单位计入。'
    if reason == 'whole_question_missing':
        return '按本题缺整题规则计入，不叠加本题其他问题。'
    if reason == 'adjusted':
        return '本项按本次计分调整后的实际扣分计入。'
    return '本项按已确认的最终单位计入。'


def validate_presentation(value, region_ids=None):
    """Validate display-only screenshot settings, independent of grading regions."""
    if not isinstance(value, dict) or set(value) - {'screenshot', 'regions'}:
        raise ValueError('presentation accepts screenshot and regions only')
    settings = [value.get('screenshot', {})]
    regions = value.get('regions', {})
    if not isinstance(regions, dict):
        raise ValueError('presentation regions must be a mapping')
    if region_ids is not None and not set(regions) <= set(region_ids):
        raise ValueError('presentation references an unknown region')
    settings += list(regions.values())
    for options in settings:
        if not isinstance(options, dict) or set(options) - {'source', 'minimum_width_px', 'padding_norm', 'display_rotation'}:
            raise ValueError('unknown screenshot presentation option')
        if options.get('source', 'pdf') not in {'pdf', 'canonical'}:
            raise ValueError('screenshot source must be pdf or canonical')
        width = options.get('minimum_width_px', 1400)
        if type(width) is not int or not 400 <= width <= 4000:
            raise ValueError('screenshot width must be an integer from 400 to 4000')
        if type(options.get('display_rotation', 0)) is not int or options.get('display_rotation', 0) not in (0, 90, 180, 270):
            raise ValueError('display rotation must be 0, 90, 180 or 270')
        padding = options.get('padding_norm', [.008] * 4)
        if not isinstance(padding, (list, tuple)) or len(padding) != 4 or any(
                type(n) not in (int, float) or not 0 <= n <= .2 for n in padding):
            raise ValueError('padding_norm must contain left/top/right/bottom fractions from 0 to .2')
    return value


def _apply_overrides(plan, overrides):
    if not overrides:
        return plan
    validate_new_text(overrides, label='display_overrides')
    if set(overrides) - {'questions', 'findings', 'presentation'}:
        raise ValueError('overrides only accept questions, findings and presentation')
    if 'presentation' in overrides:
        plan['presentation'] = deepcopy(validate_presentation(overrides['presentation']))
    for group, allowed in (
            ('questions', {'method'}),
            ('findings', {'description', 'impact', 'correction', 'source_math',
                          'correct_math', 'show_source_images'})):
        for key, fields in overrides.get(group, {}).items():
            if key not in plan[group] or set(fields) - allowed:
                raise ValueError('unknown display override: ' + group + '.' + key)
            for field, value in fields.items():
                if field == 'show_source_images':
                    if type(value) is not bool:
                        raise ValueError('show_source_images must be boolean')
                elif not isinstance(value, str):
                    raise ValueError('display wording must be text')
            plan[group][key].update(deepcopy(fields))
    return plan


def build_plan(final_record, *, config=None, scope=None, overrides=None):
    """Return feedback_plan data solely from a ready/final-stage record.

    No file is written. Path input binds exact original bytes. Only confirmed or
    not_required findings and certain verbatim readings enter the display plan.
    original_fields is audit data and is never rendered.
    """
    record, sha, path = _read(final_record)
    if record.get('stage') != 'final':
        raise ValueError('feedback plan requires a final-stage record')
    if record['release']['state'] not in {'ready', 'final'}:
        raise ValueError('unresolved record cannot generate student feedback')
    if path:
        run = path.parent.parent.parent
        if scope is None and (run / 'run_scope.json').is_file():
            scope = run / 'run_scope.json'
        if config is None and (run / 'snapshot/assignment.json').is_file():
            config = run / 'snapshot/assignment.json'
    assignment = _config(config)
    if assignment and (assignment['assignment_id'] != record['assignment_id']
                       or assignment['rubric']['sha256'] != record['rubric_sha256']):
        raise ValueError('feedback configuration/record binding mismatch')
    if isinstance(config, (str, Path)) and _read(config)[1] != record['config_sha256']:
        raise ValueError('feedback configuration byte hash differs from final record')
    if hasattr(config, 'config_sha256') and config.config_sha256 != record['config_sha256']:
        raise ValueError('feedback configuration hash differs from final record')
    label = ('细则版本 ' + str(assignment['rubric']['version'])
             + '（配置版本 ' + str(assignment['assignment_version']) + '）'
             if assignment else '本轮已确认的评分细则')
    plan = {'schema_version': '1.1', 'assignment_id': record['assignment_id'],
            'run_id': record['run_id'], 'submission_id': record['submission_id'],
            'final_record_sha256': sha,
            'binding': 'file-sha256' if path else 'canonical-json-sha256',
            'phase': _phase(scope, record), 'policy_label': label,
            'audience': 'student', 'presentation_version': 'student-v2',
            'questions': {}, 'findings': {}, 'editorial_flags': []}
    regions = {r['region_id']: r for r in record['reading']['regions']}
    for question in record['questions']:
        qid = question['question_id']
        plan['questions'][qid] = {'method': question['method_summary'],
                                 'original_fields': {'method_summary': question['method_summary']}}
        for finding in question['findings']:
            if finding['review_state'] not in VISIBLE_STATES:
                continue
            fields = {k: finding[k] for k in ('description', 'impact', 'correction')}
            quotes = [{'region_id': o['region_id'], 'verbatim': o['verbatim']}
                      for o in question.get('observations', [])
                      if o['region_id'] in finding['region_ids'] and not o['uncertain']
                      and regions[o['region_id']]['validity'] == 'active']
            plan['findings'][finding['finding_id']] = {
                **fields, 'original_fields': deepcopy(fields), 'source_quotes': quotes,
                'source_region_ids': list(finding['region_ids']),
                'show_source_images': any(_unmapped_math(q['verbatim']) for q in quotes),
                'counting': counting_text(finding)}
    _apply_overrides(plan, overrides)
    if 'presentation' in plan:
        validate_presentation(plan['presentation'], regions)
    plan['editorial_flags'] = _draft_flags(plan)
    return plan


def verify_plan(plan, final_record, *, scope=None, overrides=None):
    """Check exact binding and display coverage; return an independent copy."""
    record, sha, path = _read(final_record)
    if scope is None and path and (path.parent.parent.parent / 'run_scope.json').is_file():
        scope = path.parent.parent.parent / 'run_scope.json'
    plan = deepcopy(plan)
    if plan.get('final_record_sha256') != sha:
        raise ValueError('stale output plan: final_record_sha256 mismatch')
    for key in ('assignment_id', 'run_id', 'submission_id'):
        if key in plan and plan[key] != record[key]:
            raise ValueError('output plan ' + key + ' mismatch')
    if 'phase' in plan and plan['phase'] != _phase(scope, record):
        raise ValueError('output plan phase differs from run_scope')
    expected_qids = {q['question_id'] for q in record['questions']}
    expected_fids = {f['finding_id'] for q in record['questions'] for f in q['findings']
                     if f['review_state'] in VISIBLE_STATES}
    if set(plan.get('questions', {})) != expected_qids:
        raise ValueError('feedback plan question coverage mismatch')
    if not expected_fids <= set(plan.get('findings', {})):
        raise ValueError('missing confirmed feedback wording')
    # Old calibration plans may contain rejected wording: it is never rendered.
    plan['findings'] = {key: value for key, value in plan['findings'].items()
                        if key in expected_fids}
    regions = {r['region_id']: r for r in record['reading']['regions']}
    for question in record['questions']:
        for finding in question['findings']:
            if finding['finding_id'] not in plan['findings']:
                continue
            wording = plan['findings'][finding['finding_id']]
            if not set(wording.get('source_region_ids', [])) <= set(finding['region_ids']):
                raise ValueError('source screenshot outside finding regions')
            originals = {(o['region_id'], o['verbatim']) for o in question.get('observations', [])
                         if not o['uncertain'] and o['region_id'] in finding['region_ids']
                         and regions[o['region_id']]['validity'] == 'active'}
            if any((q['region_id'], q['verbatim']) not in originals
                   for q in wording.get('source_quotes', [])):
                raise ValueError('display quotation differs from certain recorded verbatim')
    _apply_overrides(plan, overrides)
    if 'presentation' in plan:
        validate_presentation(plan['presentation'], regions)
    plan['editorial_flags'] = _draft_flags(plan)
    return plan


PREAMBLE = r'''\documentclass[UTF8,fontset=fandol,a4paper,11pt]{ctexart}
\usepackage{amsmath,amssymb,geometry,graphicx,xcolor,hyperref,enumitem,fancyhdr,needspace}
\geometry{left=22mm,right=22mm,top=20mm,bottom=20mm}
\setlength{\parindent}{0pt}
\setlength{\parskip}{0.4em}
\hypersetup{colorlinks=true,urlcolor=blue}
\pagestyle{fancy}\fancyhf{}\fancyfoot[C]{\thepage}
\setlength{\headheight}{15pt}
'''


_MATH_ENVS = {'aligned', 'alignedat', 'gathered', 'split', 'cases', 'matrix',
              'pmatrix', 'bmatrix', 'Bmatrix', 'vmatrix', 'Vmatrix', 'smallmatrix', 'array'}
_MATH_COMMAND = re.compile(r'\\([A-Za-z]+|[^\n])')
_MATH_COMMANDS = set(r'''
    frac dfrac tfrac binom dbinom tbinom sqrt cfrac overbrace underbrace
    overset underset stackrel substack sum prod coprod int iint iiint oint limits nolimits
    left right middle big Big bigg Bigg bigl Bigl biggl Biggl bigr Bigr biggr Biggr
    lvert rvert lVert rVert vert backslash ll gg approxeq asymp doteq simeq models propto
    sin cos tan cot arcsin arccos arctan sinh cosh tanh exp log ln lg lim limsup liminf
    sup inf max min det dim ker gcd Pr arg operatorname text mathrm mathsf mathbf
    mathit mathtt mathcal mathbb mathfrak boldsymbol Box triangle square diamondsuit bmod pmod pod mod
    emptyset epsilon varepsilon phi varphi theta vartheta rho varrho sigma varsigma pi varpi
    hat widehat check widecheck dot ddot tilde widetilde bar overline underline vec acute grave breve
    dots ldots cdots vdots ddots dotsb dotsc dotsi dotsm dotso
    quad qquad colon mathrel mathbin mathop mathord vphantom phantom hphantom
    xrightarrow xleftarrow longrightarrow longleftarrow longleftrightarrow
    Longrightarrow Longleftarrow Longleftrightarrow leadsto hookrightarrow hookleftarrow
    preceq succeq prec succ subsetneq supsetneq setminus setsmallminus cap cup bigcap bigcup
    circledast circledcirc circleddash neg not
    displaystyle textstyle scriptstyle scriptscriptstyle begin end
'''.split()) | {match for command in SYMBOLS.values() for match in _MATH_COMMAND.findall(command)}
# Only ordinary TeX math controls plus escapes for literal punctuation.
_MATH_CONTROL_SYMBOLS = set(r'\,;:! {}|%#_$&>')


def _trusted_math(value):
    """Validate one display fragment and map supported Unicode math symbols."""
    value = unicodedata.normalize('NFC', value)
    issues = math_diagnostics(value, allow_tex=True)
    if '^^' in value or re.search(r'[$%#\\]', _MATH_COMMAND.sub('', value)):
        issues.append('use formula contents without math delimiters, TeX comments, or parameter tokens')
    for match in dict.fromkeys(_MATH_COMMAND.findall(value)):
        if match not in _MATH_COMMANDS and match not in _MATH_CONTROL_SYMBOLS:
            issues.append('unsupported math command \\' + match)
    for match in re.finditer(r'\\(?:begin|end)\b(?:\s*\{([^}]+)\})?', value):
        if match[1] not in _MATH_ENVS:
            issues.append('unsupported math environment ' + repr(match[1]))
    if issues:
        raise ValueError('; '.join(issues))
    return ''.join(SYMBOLS[c] + ' ' if c in SYMBOLS else c for c in value)


def _resolve_image(path, final_path=None):
    path = Path(path)
    candidates = [path] if path.is_absolute() else [ROOT / path]
    if not path.is_absolute() and final_path:
        candidates.extend([final_path.parent / path, final_path.parent.parent.parent / path])
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise ValueError('source region image does not exist: ' + str(path))


def feedback_tex(record, config, plan, *, scope=None, image_names=None, preamble=PREAMBLE):
    """Pure formatting helper for synthetic tests without a PDF compiler."""
    assignment = _config(config)
    phase = _phase(scope, record)
    flags = _draft_flags(plan)
    if flags:
        raise ValueError('display overrides required for draft wording: ' + ', '.join(flags))
    unit = Decimal(assignment['scoring']['unit_value'])
    title = config['assignment_id'] + '作业反馈' + ('（校准草稿）' if phase == 'calibration' else '')
    lines = [preamble, r'\fancyhead[L]{\small ' + tex(title) + '}',
             r'\begin{document}', r'{\Large ' + tex(title) + '}']
    if phase == 'calibration':
        lines += [r'\textcolor{red!65!black}{校准试批／草稿：供助教核对，不是正式发布成绩}']
    lines += [tex(record['identity']['name']) + '（' + tex(record['identity']['student_id']) + '）',
              ('校准分数：' if phase == 'calibration' else '本次得分：')
              + tex(record['release']['score']) + '/' + tex(assignment['scoring']['initial_score'])
              + '；已确认扣分：' + tex(str(record['release']['deduction_units'] * unit)) + ' 分。',
              '评分依据：' + tex(plan['policy_label'] if phase == 'calibration' else '本次评分细则及已记录的裁定') + '。同题同根源只扣一次；各题不超过规定扣分上限。']
    regions = {r['region_id']: r for r in record['reading']['regions']}
    image_names = image_names or {}
    if phase == 'production' and not plan['findings']:
        lines += ['本次检查未发现需指出的问题。以下列出主要方法。',
                  r'\renewcommand{\arraystretch}{1.35}\begin{tabular}{p{0.06\linewidth}p{0.86\linewidth}}',
                  r'\textbf{题号} & \textbf{作答方法与核对依据} \\ \hline']
        for question in record['questions']:
            qid=question['question_id'];method=plan['questions'][qid]['method']
            if _unmapped_math(method):raise ValueError(qid+'.method: unmapped math; provide display override')
            lines.append(tex(qid)+' & '+tex(method)+r' \\')
        return '\n\n'.join(lines+[r'\end{tabular}',r'\end{document}'])
    for question in record['questions']:
        qid = question['question_id']
        if _unmapped_math(plan['questions'][qid]['method']):
            raise ValueError(qid + '.method: unmapped math; provide display override')
        lines += [r'\Needspace{8\baselineskip}', r'\subsection*{题目 ' + tex(qid) + '}',
                  '本题最终扣分：' + tex(str(question['final_units'] * unit)) + ' 分。',
                  tex(plan['questions'][qid]['method'])]
        visible = [f for f in question['findings'] if f['review_state'] in VISIBLE_STATES]
        if not visible:
            lines += ['未发现达到本次扣分标准的问题。']
        for finding in visible:
            fid = finding['finding_id']
            wording = plan['findings'][fid]
            for field in ('description', 'impact', 'correction'):
                if _unmapped_math(wording[field]):
                    raise ValueError(fid + '.' + field + ': unmapped math; provide display override')
            pages = sorted({regions[r]['page_no'] for r in finding['region_ids']})
            loc = '原文件第 ' + '、'.join(str(p) for p in pages) + ' 页' if pages else '全卷检查'
            lines += [r'\Needspace{6\baselineskip}', r'\textbf{' + tex(fid) + '}（' + tex(loc) + '）',
                      tex(wording['description']), '影响：' + tex(wording['impact']),
                      '建议：' + tex(wording['correction']),
                      '本项最终实际扣分：' + tex(str(finding['applied_units'] * unit)) + ' 分。'
                      + tex(counting_text(finding))]
            for quote in wording.get('source_quotes', []):
                if not _use_source_images(wording):
                    lines += ['相关原文（逐字记录）：' + tex(quote['verbatim'])]
            for field, label in (('source_math', '相关原式：'), ('correct_math', '改正后：')):
                if wording.get(field):
                    lines += [r'\begin{samepage}' + label + r'\['
                              + _trusted_math(wording[field]) + r'\]\end{samepage}']
            for name in image_names.get(fid, []):
                lines += [r'\Needspace{10\baselineskip}', r'\begin{samepage}',
                          '相关原文截图（按记录的证据图展示）：',
                          r'\begin{center}\includegraphics[width=0.96\linewidth,height=0.55\textheight,keepaspectratio]{'
                          + name + r'}\end{center}', r'\end{samepage}']
    return '\n\n'.join(lines + [r'\end{document}'])


def build_feedback(record, target, config, environment, plan=None, *, scope=None,
                   overrides=None, final_record_path=None):
    """Render one ready/final record; never mutate it or approve output QA.

    Old positional calibration calls remain supported. Exact-byte verification
    uses a record path, final_record_path, or the target sibling final.json.
    """
    data, _, path = _read(record)
    target = Path(target).resolve()
    if target.suffix.lower() != '.pdf':
        raise ValueError('feedback target must be a PDF path')
    if data['release']['state'] not in {'ready', 'final'}:
        raise ValueError('unresolved record cannot generate student feedback')
    source_path = Path(data['source']['path'])
    source_path = source_path if source_path.is_absolute() else ROOT / source_path
    if target == source_path.resolve():
        raise ValueError('feedback output must not overwrite the source submission')
    binding = Path(final_record_path) if final_record_path else path
    if binding is None and (target.parent / 'final.json').is_file():
        binding = target.parent / 'final.json'
    if binding:
        if _read(binding)[0] != data:
            raise ValueError('record differs from final_record_path')
        if scope is None and (binding.parent.parent.parent / 'run_scope.json').is_file():
            scope = binding.parent.parent.parent / 'run_scope.json'
    check_feedback_scope(scope, data)
    if plan is None:
        plan = build_plan(binding or data, config=config, scope=scope, overrides=overrides)
    else:
        plan = verify_plan(plan, binding or data, scope=scope, overrides=overrides)
    if plan.get('audience') == 'student':
        if binding is None:
            raise ValueError('student feedback requires a bound final record path')
        from student_feedback import render_bound
        return render_bound(binding, target, config, environment, plan, scope)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Only already recorded raster evidence is used; no student PDF is opened.
    # Keep the exact referenced image instead of guessing a second crop transform.
    image_names = {}
    regions = {r['region_id']: r for r in data['reading']['regions']}
    for fid, wording in plan['findings'].items():
        if not _use_source_images(wording):
            continue
        source_ids = wording.get('source_region_ids', [])
        if not source_ids:
            raise ValueError(fid + ': source image required but no recorded region')
        for rid in dict.fromkeys(source_ids):
            if rid not in regions or regions[rid]['validity'] != 'active':
                raise ValueError(fid + ': source screenshot lacks active recorded region')
            source = _resolve_image(regions[rid]['image_path'], binding)
            from PIL import Image
            name = f'feedback_evidence_{len(image_names) + 1}_{len(image_names.get(fid, [])) + 1}.png'
            with Image.open(source) as image:
                image.convert('RGB').save(target.parent / name)
            image_names.setdefault(fid, []).append(name)
    environment = _read(environment)[0] if isinstance(environment, (str, Path)) else environment
    from student_feedback import compile_feedback, feedback_preamble
    source_tex = target.with_suffix('.tex')
    source_tex.write_text(feedback_tex(data, config, plan, scope=scope, image_names=image_names,
                                      preamble=feedback_preamble(environment)), encoding='utf-8')
    compile_feedback(source_tex, environment)
    with pdf.open(target) as document:
        preview = target.parent / 'feedback_preview'
        preview.mkdir(exist_ok=True)
        for i, page in enumerate(document):
            zoom = 1800 / max(page.rect.width, page.rect.height)
            page.get_pixmap(matrix=pdf.Matrix(zoom, zoom), alpha=False).save(preview / f'page-{i+1:04}.png')
    return str(target)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--selected-ids', nargs='*')
    args = parser.parse_args()
    from output_tools import render_selected
    for result in render_selected(args.run, args.selected_ids):
        print(json.dumps(result, ensure_ascii=False))
