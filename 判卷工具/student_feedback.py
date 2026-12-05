"""Student-facing PDF presentation. Never changes grading records or scores."""
from decimal import Decimal
from pathlib import Path
import hashlib
import json
import math
import re
import shutil
import subprocess
import tempfile

import pymupdf as pdf
from PIL import Image, ImageChops
from feedback import (ROOT,PREAMBLE,DRAFT,tex,_trusted_math,math_diagnostics,build_plan,
                      verify_plan,check_feedback_scope,VISIBLE_STATES,
                      counting_text,validate_presentation)
from output_tools import _atomic_json,consistency_summary
from text_integrity import validate_new_text

PRESENTATION_VERSION = 'student-v4'

INTERNAL = re.compile(
    r'评分依据|教师裁定|独立复核|按(?:本次)?细则|按(?:初判|复核|记录|裁定)|原文件|'
    r'(?:记录为|记|扣)\s*\d+(?:\.\d+)?\s*单位|本项为建议|改进建议|'
    r'(?<![A-Za-z0-9])(?:case|finding|review|policy)(?:[_#-]\d+|\d{2,})[A-Za-z0-9-]*|'
    r'(?<![A-Za-z])(?:await(?:s|ing)? (?:confirmation|review|approval)|pending (?:confirmation|review|approval)|'
    r'needs? (?:confirmation|human review)|proposed (?:units|deduction))(?![A-Za-z])', re.IGNORECASE)
def read(p):return json.loads(Path(p).read_text(encoding='utf-8'))
def sha(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def validate_wording(plan):
    """Check effective student-facing prose, excluding preserved audit wording."""
    issues = []
    for group, fields in (('questions', ('method',)), ('findings', ('description', 'impact', 'correction'))):
        for key, wording in plan.get(group, {}).items():
            for field in fields:
                path = f'{group}.{key}.{field}'
                value = wording[field]
                validate_new_text(value, label=path)
                internal = DRAFT.search(value) or INTERNAL.search(value)
                if internal:
                    issues.append(f'{path}: internal wording {internal[0]!r}; describe the mathematical fact or final deduction directly')
                for issue in math_diagnostics(value):
                    fix = ('use plain prose or supported symbols, and put reviewed formulas in correct_math'
                           if group == 'findings' else 'use plain prose or supported symbols')
                    issues.append(f'{path}: {issue}; {fix}')
            for field in ('source_math', 'correct_math'):
                if wording.get(field):
                    path = f'{group}.{key}.{field}'
                    validate_new_text(wording[field], label=path)
                    try:
                        _trusted_math(wording[field])
                    except ValueError as exc:
                        issues.append(f'{path}: {exc}; use a supported TeX math fragment')
    if issues:
        raise ValueError('\n'.join(issues))

def source_regions(record,finding):
    regions={r['region_id']:r for r in record['reading']['regions']}
    candidates=[regions[rid] for rid in finding['region_ids']]
    if not candidates:
        if finding['kind']!='missing_question':raise ValueError('error has no screenshot region')
        return []
    if any(r['validity']!='active' for r in candidates):raise ValueError('inactive error screenshot')
    selected=[]
    # A recorded detail and its parent need not both fill the student PDF.
    for r in candidates:
        x0,y0,x1,y1=r['bbox_norm'];area=(x1-x0)*(y1-y0)
        parent=False
        for d in candidates:
            a,b,c,e=d['bbox_norm'];da=(c-a)*(e-b)
            if d is not r and d['page_no']==r['page_no'] and x0<=a and y0<=b and c<=x1 and e<=y1 and area>da*1.3:
                parent=True;break
        if not parent:selected.append(r)
    return selected

def screenshot_options(plan, region_id):
    options={'source':'pdf','minimum_width_px':1400,'padding_norm':[.008]*4,'display_rotation':0}
    presentation=(plan or {}).get('presentation',{})
    validate_presentation(presentation)
    options.update(presentation.get('screenshot',{}))
    options.update(presentation.get('regions',{}).get(region_id,{}))
    return options


def _crop_warnings(page, pixel_box, effective):
    warnings = []
    if effective[2] - effective[0] < .22:
        warnings.append({'code': 'narrow_crop',
                         'guidance': 'Check that the screenshot includes the full expression; widen horizontal padding if needed.'})
    x0, y0, x1, y1 = pixel_box
    width, height = page.size
    edges = []
    if 0 < x0 < width:
        edges.append(('left', (x0-1, y0, x0, y1), (x0, y0, x0+1, y1)))
    if 0 < y0 < height:
        edges.append(('top', (x0, y0-1, x1, y0), (x0, y0, x1, y0+1)))
    if 0 < x1 < width:
        edges.append(('right', (x1-1, y0, x1, y1), (x1, y0, x1+1, y1)))
    if 0 < y1 < height:
        edges.append(('bottom', (x0, y1-1, x1, y1), (x0, y1, x1, y1+1)))
    dark = [255 if level < 100 else 0 for level in range(256)]
    for edge, a, b in edges:
        outside = page.crop(a).convert('L').point(dark)
        inside = page.crop(b).convert('L').point(dark)
        if ImageChops.multiply(outside, inside).tobytes().count(255) >= 2:
            warnings.append({'code': 'possible_cut_ink', 'edge': edge,
                             'guidance': f'Ink crosses the {edge} crop edge on the source page. Check the full expression and extend that side with padding_norm if needed.'})
    return warnings


def render_figure(record,fp,region,options):
    """Render a visible-page region from its source, preserving exact geometry."""
    validate_presentation({'screenshot':options})
    bbox=region['bbox_norm']
    if len(bbox)!=4 or not (0<=bbox[0]<bbox[2]<=1 and 0<=bbox[1]<bbox[3]<=1):
        raise ValueError('invalid normalized screenshot rectangle')
    pad=options['padding_norm'];page_no=region['page_no']
    effective=[max(0,bbox[0]-pad[0]),max(0,bbox[1]-pad[1]),min(1,bbox[2]+pad[2]),min(1,bbox[3]+pad[3])]
    canonical=fp.parent/'pages'/f'page-{page_no:04}.png'
    if not canonical.exists():raise ValueError('canonical page image missing: '+str(canonical))
    with Image.open(canonical) as im:
        w,h=im.size
        pixel_box=[max(0,math.floor(effective[0]*w)),max(0,math.floor(effective[1]*h)),
                   min(w,math.ceil(effective[2]*w)),min(h,math.ceil(effective[3]*h))]
        warnings = _crop_warnings(im, pixel_box, effective)
        if options['source']=='canonical':image=im.crop(pixel_box).convert('RGB')
    info={'region_id':region['region_id'],'page_no':page_no,'bbox_norm':list(bbox),
          'effective_bbox_norm':effective,'pixel_crop':pixel_box,
          'source_page':str(canonical.relative_to(ROOT)).replace('\\','/'),
          'source_page_sha256':sha(canonical),'render_options':dict(options),
          'render_mode':options['source']}
    if options['source']=='pdf':
        source=Path(record['source']['path'])
        source=(source if source.is_absolute() else ROOT/source).resolve()
        if not source.is_relative_to(ROOT.resolve()):raise ValueError('source PDF leaves workspace')
        if sha(source)!=record['source']['sha256']:raise ValueError('source PDF changed before screenshot rendering')
        with pdf.open(source) as doc:
            page=doc[page_no-1];rect=page.rect
            clip=pdf.Rect(rect.x0+effective[0]*rect.width,rect.y0+effective[1]*rect.height,
                          rect.x0+effective[2]*rect.width,rect.y0+effective[3]*rect.height)
            zoom=max(1,options['minimum_width_px']/clip.width)
            if clip.height*zoom>14000:raise ValueError('screenshot region too tall; split into readable regions')
            pix=page.get_pixmap(matrix=pdf.Matrix(zoom,zoom),clip=clip,alpha=False,annots=True)
            image=Image.frombytes('RGB',[pix.width,pix.height],pix.samples)
            info.update(source_pdf=source.relative_to(ROOT).as_posix(),source_pdf_sha256=sha(source),
                        page_rect=list(rect),cropbox=list(page.cropbox),page_rotation=page.rotation,
                        rotation_matrix=list(page.rotation_matrix),derotation_matrix=list(page.derotation_matrix),
                        pdf_clip=list(clip),clip_coordinate_system='rotated-visible-page',render_matrix=list(pdf.Matrix(zoom,zoom)),
                        renderer='pymupdf '+pdf.VersionBind)
    rotation=options['display_rotation']
    if rotation:image=image.rotate(-rotation,expand=True)
    info['image_size_px']=list(image.size)
    info['evidence_warnings'] = [{**warning, 'page_no': page_no, 'region_id': region['region_id'],
                                  'effective_bbox_norm': effective} for warning in warnings]
    return image,info


def make_images(record,fp,out,plan=None):
    figures={};finding_images={};keys={};counters={};evidence=[]
    for question in record['questions']:
        qid=question['question_id']
        for finding in question['findings']:
            if finding['review_state'] not in VISIBLE_STATES:continue
            refs=[]
            for region in source_regions(record,finding):
                page=region['page_no'];bbox=region['bbox_norm'];options=screenshot_options(plan,region['region_id'])
                key=(qid,page,tuple(bbox),json.dumps(options,sort_keys=True))
                if key not in keys:
                    counters[qid]=counters.get(qid,0)+1;label=f'图{qid}-{counters[qid]}'
                    name=f'figure-{qid}-{counters[qid]}.png'
                    image,info=render_figure(record,fp,region,options)
                    image.save(out/name)
                    info.update(label=label,name=name,image_sha256=sha(out/name))
                    keys[key]=label;figures[label]=info;evidence.append(info)
                label=keys[key]
                if label not in refs:refs.append(label)
            finding_images[finding['finding_id']]=refs
    return figures,finding_images,evidence

def zero_explanation(f):
    return counting_text(f)


def feedback_preamble(environment):
    font = (environment or {}).get('latex_cjk_font')
    if font is None:
        return PREAMBLE
    if not isinstance(font, str) or not re.fullmatch(r"[\w .()+,'-]+", font) or not font.strip():
        raise ValueError('latex_cjk_font must be an installed font family name')
    return PREAMBLE.replace('fontset=fandol', 'fontset=none') + '\n' + r'\setCJKmainfont{'+font+'}\n'


def compile_feedback(source, environment):
    """Use exactly the configured engine and detect glyph failures in its log."""
    engine = environment.get('system_tools', {}).get('xelatex')
    executable = shutil.which(engine) if isinstance(engine, str) and engine else None
    if not executable:
        raise ValueError(f'XeLaTeX executable unavailable: {engine!r}; set system_tools.xelatex to a working executable')
    font = environment.get('latex_cjk_font') or 'Fandol'
    try:
        run = subprocess.run([executable, '-no-shell-escape', '-interaction=nonstopmode',
                              '-halt-on-error', '-output-directory', '.', source.name],
                             cwd=source.parent, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f'XeLaTeX failed using {executable!r} with CJK font {font!r}: {exc}') from exc
    stdout = run.stdout.decode('utf-8', errors='replace')
    context = f'XeLaTeX {executable!r}, CJK font {font!r}'
    log_path = source.with_suffix('.log')
    log = log_path.read_text(encoding='utf-8', errors='replace') if log_path.is_file() else ''
    missing = list(dict.fromkeys(match.strip() for match in (stdout + '\n' + log).splitlines()
                                 if 'Missing character:' in match))
    if missing:
        raise ValueError(f'{context}: font has missing glyphs\n' + '\n'.join(missing[:8]) +
                         '\nChoose a verified CJK font, use a supported display glyph, or edit the reviewed formula.')
    if run.returncode:
        raise ValueError(f'{context}: compilation failed\n' + stdout[-3500:])
    return executable


def probe_environment(environment, names=()):
    """Compile and extract representative Chinese/math plus selected names."""
    if isinstance(names, str):
        raise ValueError('probe names must be an iterable of name strings')
    names = tuple(names)
    if any(not isinstance(name, str) or not name.strip() for name in names):
        raise ValueError('probe names must be nonempty strings')
    validate_new_text(names, label='names')
    sample = '中文反馈字体检查'
    content = [feedback_preamble(environment), r'\begin{document}', tex(sample),
               r'\[\Pr(X\ge 0)=\frac{1}{2},\quad\sum_{k=1}^n k\]']
    content += [tex(name) for name in names]
    content.append(r'\end{document}')
    with tempfile.TemporaryDirectory(prefix='grading-font-') as tmp:
        source = Path(tmp) / 'probe.tex'
        source.write_text('\n\n'.join(content), encoding='utf-8')
        engine = compile_feedback(source, environment)
        with pdf.open(source.with_suffix('.pdf')) as document:
            extracted = '\n'.join(page.get_text() for page in document)
    if sample not in extracted or 'Pr' not in extracted:
        raise ValueError('XeLaTeX probe PDF could not extract the Chinese and mathematical test text')
    missing = [str(index) for index, name in enumerate(names) if name not in extracted]
    if missing:
        raise ValueError('XeLaTeX probe PDF could not extract names at zero-based indices: ' + ', '.join(missing))
    return {'xelatex': engine, 'latex_cjk_font': environment.get('latex_cjk_font'), 'names_checked': len(names)}


def make_tex(record,config,plan,figures,finding_images,environment=None):
    unit=Decimal(config['scoring']['unit_value']);layout=[];shown=set();number=0
    preamble=feedback_preamble(environment).replace(r'\setlength{\parskip}{0.4em}',r'\setlength{\parskip}{0.35em}\emergencystretch=3em')
    title=plan.get('feedback_title',config['assignment_id']+'作业反馈')
    draft=plan.get('phase')=='calibration'
    shown_title=title+('（校准草稿）' if draft else '')
    lines=[preamble,r'\fancyhead[L]{\small '+tex(shown_title)+'}',r'\begin{document}',r'{\Large '+tex(shown_title)+'}',
           tex(record['identity']['name'])+'（'+tex(record['identity']['student_id'])+'）',
           '得分：'+tex(record['release']['score'])+'/'+tex(config['scoring']['initial_score'])+
           '；扣分合计：'+tex(str(record['release']['deduction_units']*unit))+'分。']
    if not plan['findings']:
        lines+=['本次检查未发现需指出的问题。',r'\renewcommand{\arraystretch}{1.35}\begin{tabular}{p{0.15\linewidth}p{0.77\linewidth}}',
                r'\textbf{题目} & \textbf{解答要点} \\ \hline']
        for q in record['questions']:
            qid=q['question_id'];lines.append(tex(qid)+' & '+tex(plan['questions'][qid]['method'])+r' \\')
        return '\n\n'.join(lines+[r'\end{tabular}',r'\end{document}']),layout
    clean=[q for q in record['questions'] if not any(f['review_state'] in VISIBLE_STATES for f in q['findings'])]
    if clean:
        lines += [r'\subsection*{解答要点}',r'\renewcommand{\arraystretch}{1.3}\begin{tabular}{p{0.10\linewidth}p{0.82\linewidth}}',
                  r'\textbf{题目} & \textbf{解答要点} \\ \hline']
        for q in clean:
            qid=q['question_id'];lines += [tex(qid)+' & '+tex(plan['questions'][qid]['method'])+r' \\']
        lines += [r'\end{tabular}']
    for q in record['questions']:
        if q in clean:continue
        qid=q['question_id'];lines += [r'\Needspace{7\baselineskip}',r'\subsection*{第'+tex(qid)+'题}',
            '本题扣分：'+tex(str(q['final_units']*unit))+'分。',tex(plan['questions'][qid]['method'])]
        visible=[f for f in q['findings'] if f['review_state'] in VISIBLE_STATES]
        if not visible:lines+=['本题检查未发现需指出的问题。']
        for f in visible:
            number+=1;fid=f['finding_id'];v=plan['findings'][fid];amount=str(f['applied_units']*unit)
            label='错误'+str(number);heading=label+'（'+('不扣分' if f['applied_units']==0 else '扣'+amount+'分')+'）'
            refs=finding_images[fid];new=[r for r in refs if r not in shown];previous=[r for r in refs if r in shown]
            # Reserve room for a heading, screenshot and the first explanation.
            # Long impact/correction paragraphs may continue naturally afterwards.
            lines += [r'\Needspace{18\baselineskip}',r'\begin{samepage}',r'\subsubsection*{'+tex(heading)+'}']
            if f['applied_units']==0:lines += [tex(zero_explanation(f))]
            if new:
                first=new[0];info=figures[first]
                lines += [tex(first)+'：你的作答',r'\begin{center}\includegraphics[width=0.94\linewidth,height=0.35\textheight,keepaspectratio]{'+info['name']+r'}\end{center}']
                shown.add(first)
            elif refs:lines += ['作答见'+tex('、'.join(refs))+'。']
            if len(new)<=1:lines += ['错误说明：'+tex(v['description'])]
            lines += [r'\end{samepage}']
            for ref in new[1:]:
                if len(new)>2:lines += [r'\clearpage']
                info=figures[ref];lines += [r'\begin{samepage}',tex(ref)+'：你的作答',r'\begin{center}\includegraphics[width=0.94\linewidth,height=0.45\textheight,keepaspectratio]{'+info['name']+r'}\end{center}',r'\end{samepage}'];shown.add(ref)
            if len(new)>2:lines += [r'\Needspace{5\baselineskip}']
            if new and previous:lines += ['同时参见'+tex('、'.join(previous))+'。']
            if len(new)>1:lines += ['错误说明：'+tex(v['description'])]
            lines += ['影响：'+tex(v['impact']),'更正：'+tex(v['correction'])]
            math_anchor=None
            if v.get('correct_math'):
                math_anchor='feedback-math-'+hashlib.sha256(fid.encode('utf-8')).hexdigest()[:16]
                lines += [r'\begin{samepage}更正后的表达式：\hypertarget{'+math_anchor+r'}{}\['+_trusted_math(v['correct_math'])+r'\]\end{samepage}']
            layout.append({'question_id':qid,'finding_id':fid,'student_label':label,'heading':heading,
                           'applied_units':f['applied_units'],'figure_labels':refs,'kind':f['kind'],
                           'math_anchor':math_anchor})
    return '\n\n'.join(lines+[r'\end{document}']),layout

def render(job):
    fp=Path(job['final_path']);out=Path(job['output_dir']);rec=read(fp);ov=read(job['overrides_path'])
    assert sha(fp)==job['final_record_sha256'],'grading record changed'
    report=consistency_summary([fp],job['config_path']);assert not report['issues']
    check_feedback_scope(job['scope_path'],rec)
    plan=build_plan(fp,config=job['config_path'],scope=job['scope_path'],overrides=ov)
    plan.update(audience='student',presentation_version=PRESENTATION_VERSION)
    plan['feedback_title']=job.get('feedback_title',rec['assignment_id']+'作业反馈')
    validate_wording(plan)
    validate_new_text(plan['feedback_title'], label='feedback_title')
    validate_new_text(rec['identity'], label='identity')
    _atomic_json(out/'feedback_plan.json',plan)
    figures,refs,evidence=make_images(rec,fp,out,plan)
    environment_path = Path(job['environment_path']).resolve()
    environment_bytes = environment_path.read_bytes()
    env = json.loads(environment_bytes.decode('utf-8-sig'))
    environment_binding = {'path': environment_path.relative_to(ROOT.resolve()).as_posix(),
                           'sha256': hashlib.sha256(environment_bytes).hexdigest()}
    content,layout=make_tex(rec,read(job['config_path']),plan,figures,refs,env)
    (out/'feedback.tex').write_text(content,encoding='utf-8')
    compile_feedback(out/'feedback.tex', env)
    preview=out/'feedback_preview';preview.mkdir(exist_ok=True)
    with pdf.open(out/'feedback.pdf') as doc:
        count=len(doc);text=''.join(page.get_text() for page in doc)
        for n,page in enumerate(doc,1):
            z=1800/max(page.rect.width,page.rect.height);page.get_pixmap(matrix=pdf.Matrix(z,z),alpha=False).save(preview/f'page-{n:04}.png')
        for old in preview.glob('page-*.png'):
            if re.fullmatch(r'page-\d+\.png',old.name) and int(old.stem.split('-')[-1])>count:
                old.unlink()
        for page in doc:
            if any(link.get('uri') or link.get('file') for link in page.get_links()):raise ValueError('external link in student PDF')
    if DRAFT.search(text) or INTERNAL.search(text):raise ValueError('internal wording remains in PDF')
    if plan['phase']=='calibration' and '校准草稿' not in text:raise ValueError('calibration draft marker missing')
    for fid in plan['findings']:
        if fid in text:raise ValueError('internal finding ID leaked to PDF')
    for f in layout:
        if f['kind']!='missing_question' and not f['figure_labels']:raise ValueError('error screenshot absent')
    _atomic_json(out/'feedback_layout.json',{'presentation_version':PRESENTATION_VERSION,
                'render_environment':environment_binding,'findings':layout,'figures':evidence})
    result={'number':job['number'],'sid':job['submission_id'],'name':job['name'],'page_count':count,
            'pdf_sha256':sha(out/'feedback.pdf'),'final_sha256':sha(fp),'plan_sha256':sha(out/'feedback_plan.json'),
            'figure_count':len(figures),'finding_count':len(layout),'score':rec['release']['score'],
            'warnings':[warning for figure in evidence for warning in figure['evidence_warnings']],
            'qa_state':'visual_review_required'}
    _atomic_json(out/'render_result.json',result);return result

def render_bound(final_path,target,config,environment,plan,scope):
    """Keep existing output_tools/build_feedback callers on the student layout."""
    fp=Path(final_path).resolve();target=Path(target).resolve();out=target.parent;out.mkdir(parents=True,exist_ok=True)
    rec=read(fp);verify_plan(plan,fp,scope=scope)
    ov={'questions':{q:{'method':v['method']} for q,v in plan['questions'].items()},'findings':{}}
    if 'presentation' in plan:ov['presentation']=plan['presentation']
    for fid,v in plan['findings'].items():
        ov['findings'][fid]={k:v[k] for k in ['description','impact','correction','source_math','correct_math'] if k in v}
        ov['findings'][fid]['show_source_images']=True
    op=out/'student_display_overrides.json';_atomic_json(op,ov)
    def path_input(value,name):
        if isinstance(value,(str,Path)):return str(value)
        p=out/name;_atomic_json(p,value.assignment if hasattr(value,'assignment') else value);return str(p)
    job={'number':0,'submission_id':rec['submission_id'],'name':rec['identity']['name'],'student_id':rec['identity']['student_id'],
         'final_path':str(fp),'output_dir':str(out),'overrides_path':str(op),'final_record_sha256':sha(fp),
         'config_path':path_input(config,'student-config.json'),'environment_path':path_input(environment,'student-environment.json'),
         'scope_path':path_input(scope,'student-scope.json')}
    metadata=fp.parent.parent.parent/'snapshot/metadata.json'
    job['feedback_title']=read(metadata)['feedback_title'] if metadata.exists() else rec['assignment_id']+'作业反馈'
    render(job)
    if target.name!='feedback.pdf':shutil.copy2(out/'feedback.pdf',target)
    return str(target)

if __name__=='__main__':
    raise SystemExit('Use framework.py render --run ...; this module is a rendering library.')
