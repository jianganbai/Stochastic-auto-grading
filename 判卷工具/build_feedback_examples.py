"""Build synthetic presentation samples only; no Agent assignment trial.

These presentation-data objects intentionally have no actual-reading or review
claims and are not acceptable stages of a grading run. Low-level renderer only.
"""
from copy import deepcopy
from pathlib import Path
import hashlib
import json
import shutil
import subprocess
import pymupdf as pdf
from common import ROOT, rel, sha, write_json, write_bytes
from student_feedback import render
from annotations import annotate

BASE = ROOT / '判卷指南/案例/反馈'
PREAMBLE = r'''\documentclass[UTF8,fontset=fandol,a4paper,12pt]{ctexart}
\usepackage{amsmath,amssymb,geometry}
\geometry{margin=24mm}\setlength{\parindent}{0pt}\setlength{\parskip}{1em}
\begin{document}
\begin{center}\Large 合成作答排版材料\end{center}
\textbf{本文件专为反馈样式演示编写，不是真实学生原卷。}
'''


def source(folder, bodies, exe):
    content = PREAMBLE + '\n\\newpage\n'.join(bodies) + '\n\\end{document}\n'
    write_bytes(folder / 'source.tex', content.encode('utf-8'))
    proc = subprocess.run([exe, '-no-shell-escape', '-interaction=nonstopmode', '-halt-on-error', 'source.tex'],
                          cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if proc.returncode:
        raise RuntimeError(proc.stdout.decode('utf-8', errors='replace')[-2000:])
    pages = folder / 'pages'; pages.mkdir(exist_ok=True)
    with pdf.open(folder / 'source.pdf') as doc:
        for n, page in enumerate(doc, 1):
            zoom = 2600 / max(page.rect.width, page.rect.height)
            write_bytes(pages / f'page-{n:04}.png', page.get_pixmap(matrix=pdf.Matrix(zoom, zoom), alpha=False).tobytes('png'))
    return len(bodies)


def make_case(number, name, bodies, issues, method, exe):
    folder = BASE / name; folder.mkdir(parents=True, exist_ok=True)
    count = source(folder, bodies, exe)
    config = json.loads((ROOT / '判卷工具/tests/fixtures/assignment.json').read_text(encoding='utf-8-sig'))
    config['assignment_id'] = 'synthetic-feedback-example'
    config['question_ids'] = ['A']
    config['scoring']['question_rules'] = {'A': {'max_units': 3, 'missing_units': 3}}
    write_json(folder / 'config.json', config)
    scope = {'schema_version': '1.0', 'assignment_id': config['assignment_id'], 'phase': 'production',
             'authorization_note': 'Synthetic presentation generation only; not authorization for any student grading.',
             'selection': {'kind': 'allowlist', 'files': [rel(folder / 'source.pdf')]}, 'maximum_submissions': 1,
             'allow_grading': True, 'allow_feedback_generation': True, 'calibration_gate': 'not_requested', 'teacher_gate_note': None}
    write_json(folder / 'scope.json', scope)
    with pdf.open(folder / 'source.pdf') as doc:
        boxes = []
        for n, page in enumerate(doc, 1):
            blocks = [b for b in page.get_text('blocks') if b[1] / page.rect.height > (.18 if n == 1 else .06)]
            boxes.append([.105, max(0, min(b[1] for b in blocks) / page.rect.height - .012),
                          .895, min(1, max(b[3] for b in blocks) / page.rect.height + .012)])
    regions = [{'region_id': 'p' + str(n), 'page_no': n, 'bbox_norm': boxes[n-1],
                'validity': 'active', 'role': 'solution', 'reading_order': n, 'replaces': [],
                'image_path': rel(folder / 'pages' / f'page-{n:04}.png'), 'note': 'Synthetic source region; presentation data only.'}
               for n in range(1, count+1)]
    findings, overrides = [], {}
    used, total = set(), 0
    for n, issue in enumerate(issues, 1):
        root, units, description, impact, correction, formula = issue
        actual = min(units, 3-total) if root not in used else 0
        reason = 'same root cause; maximum counted once' if root in used else 'question cap reached or truncated' if actual < units else 'confirmed deduction' if units else 'zero-unit note; no deduction'
        used.add(root); total += actual
        fid = 'EXAMPLE-F-' + str(n)
        findings.append({'finding_id': fid, 'root_cause_id': root, 'kind': 'minor_note' if units == 0 else 'mathematical_error',
                         'region_ids': [r['region_id'] for r in regions], 'description': description, 'impact': impact,
                         'correction': correction, 'proposed_units': units, 'applied_units': actual,
                         'applied_reason': reason, 'review_state': 'confirmed', 'review_record_path': 'SYNTHETIC_PRESENTATION_ONLY'})
        overrides[fid] = {'description': description, 'impact': impact, 'correction': correction,
                          'correct_math': formula, 'show_source_images': True}
    record = {'schema_version': '1.0', 'assignment_id': config['assignment_id'], 'run_id': 'PRESENTATION_ONLY',
              'submission_id': 'EXAMPLE-' + str(number), 'stage': 'final',
              'source': {'path': rel(folder / 'source.pdf'), 'sha256': sha(folder / 'source.pdf')},
              'config_sha256': sha(folder / 'config.json'), 'rubric_sha256': config['rubric']['sha256'],
              'agent_id': 'SYNTHETIC_LAYOUT_FIXTURE', 'identity': {'student_id': f'EXAMPLE-{number:02}', 'name': '合成示例' + str(number), 'status': 'confirmed'},
              'reading': {'page_count': count, 'pages_viewed': [], 'images_viewed': [], 'regions': regions},
              'questions': [{'question_id': 'A', 'answer_state': 'present', 'reading_state': 'clear',
                             'region_ids': [r['region_id'] for r in regions], 'coverage_checked_pages': [],
                             'method_summary': method, 'observations': [], 'findings': findings, 'uncertainties': [],
                             'question_review_state': 'passed', 'final_units': total}],
              'release': {'state': 'ready', 'score': str(10 - total/2), 'deduction_units': total,
                          'review_records': [], 'feedback_pdf': None, 'annotated_pdf': None}}
    write_json(folder / 'presentation-data.json', record)
    write_json(folder / 'display-overrides.json', {'questions': {'A': {'method': method}}, 'findings': overrides})
    write_json(folder / 'environment.example.json', {'system_tools': {'xelatex': exe}, 'latex_cjk_font': None})
    job = {'number': number, 'submission_id': record['submission_id'], 'name': record['identity']['name'],
           'final_path': str(folder / 'presentation-data.json'), 'final_record_sha256': sha(folder / 'presentation-data.json'),
           'output_dir': str(folder), 'overrides_path': str(folder / 'display-overrides.json'),
           'config_path': str(folder / 'config.json'), 'scope_path': str(folder / 'scope.json'),
           'environment_path': str(folder / 'environment.example.json'), 'feedback_title': '学生反馈排版示例（合成）'}
    result = render(job)
    # The executable is host-local and must not be distributed with the samples.
    write_json(folder / 'environment.example.json', {'system_tools': {'xelatex': 'xelatex'}, 'latex_cjk_font': None,
               'note': 'Presentation example; use your local verified environment when regenerating.'})
    if number == 2:
        layout = json.loads((folder / 'feedback_layout.json').read_text(encoding='utf-8-sig'))
        annotate(record, layout, folder / 'annotated.pdf')
        with pdf.open(folder / 'annotated.pdf') as doc:
            for n, page in enumerate(doc, 1):
                z = 1800/max(page.rect.width, page.rect.height)
                write_bytes(folder / f'annotated-preview-{n:04}.png', page.get_pixmap(matrix=pdf.Matrix(z,z), alpha=False, annots=True).tobytes('png'))
    return {'example': name, 'feedback_pages': result['page_count'], 'source_pages': count,
            'feedback_sha256': sha(folder / 'feedback.pdf'), 'scope': 'presentation only; no assignment trial'}


def main():
    exe = shutil.which('xelatex')
    if not exe:
        raise SystemExit('Install XeLaTeX/ctex before generating presentation examples.')
    cases = [
        (1, '01-无问题', [r'\section*{题A}计算 $1+2$。\par 作答：$1+2=3$。'], [], '直接计算得到正确结果。'),
        (2, '02-扣分与零扣分', [r'\section*{题A}计算与记号核对。\par 作答一：$1+2=4$。\par 作答二：已知 $r=-1$，先写 $|r|=1$，末行写成 $r=1$。'],
         [('sum',1,'把一加二的结果写成四。','该独立计算结果错误。','一加二应等于三。',r'1+2=3'),
          ('typo',0,'末行漏写了绝对值符号。','前面已正确给出模值，这处笔误不改变计算逻辑。','末行补上绝对值符号。',r'|r|=1')],
         '分别完成数值计算与模值说明，数值结果错误，模值末行有记号笔误。'),
        (3, '03-因果与上限', [r'\section*{题A}分别计算下列量。\par 应取 $c=3$，作答却取 $c=4$，随后直接代入得到 $2c=8$。\par 另三个独立计算写成：$2+2=5$、$3+3=7$、$4+4=9$。'],
         [('c',1,'起始中间量写成四。','该中间量错误并影响随后代入。','中间量应取三。',r'c=3'),
          ('c',1,'直接沿用错误中间量得到八。','这是前一错误的直接后果。','代入正确中间量后，结果为六。',r'2c=6'),
          ('u2',1,'二加二写成五。','这一计算独立出错。','应改为四。',r'2+2=4'),
          ('u3',1,'三加三写成七。','这一计算独立出错。','应改为六。',r'3+3=6'),
          ('u4',1,'四加四写成九。','这一计算独立出错。','应改为八。',r'4+4=8')],
         '中间量错误直接传入一处计算，另有三个独立计算错误。'),
        (4, '04-跨页公式', [r'\section*{题A}证明周期函数的长时间均值等于一周期平均。\par 作答：设周期为 $L$，总体均值为\[m=\frac1L\int_0^L S(u)\,du.\]\par 下面继续计算长时间均值。',
            r'\section*{题A续写}作答：\[\lim_{T\to\infty}\int_0^T S(t)\,dt=m.\]\par 由周期性，因此得到所求结论。'],
         [('average',1,'时间平均表达式漏掉了归一化因子。','未除以观察时长的积分通常不能收敛到周期平均。','在积分前补上观察时长的倒数，再按整周期与余段取极限。',r'\lim_{T\to\infty}\frac{1}{T}\int_0^T S(t)\,dt=\frac1L\int_0^L S(u)\,du')],
         '总体均值写成周期积分，但跨页的时间平均缺少归一化。')]
    reports = [make_case(*case, exe) for case in cases]
    write_json(BASE / 'samples.json', {'examples': reports, 'actual_student_data': False,
               'assignment_trials_executed': False, 'visual_check': 'required; see presentation-check.json after inspection'})
    print(json.dumps(reports, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
