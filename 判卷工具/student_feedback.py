"""Student-facing PDF presentation. Never changes grading records or scores."""
from pathlib import Path
from decimal import Decimal
import argparse,hashlib,json,math,re,subprocess
import shutil
import pymupdf as pdf
from PIL import Image
from feedback import (ROOT,PREAMBLE,tex,_trusted_math,_unmapped_math,build_plan,
                      verify_plan,check_feedback_scope,VISIBLE_STATES)
from output_tools import _atomic_json,consistency_summary

INTERNAL=re.compile(r'评分依据|教师|初判|复核|裁定|候选|校准|本轮|细则|已确认|全卷|本卷|原文件|原卷|核对|覆盖|续页|续写|记录为|记\d+单位|\d+单位|建议|第[ 0-9一二三四五六七八九十、—–-]+页')
def read(p):return json.loads(Path(p).read_text(encoding='utf-8'))
def sha(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()

def validate_wording(ov):
    issues=[]
    for group,fields in [('questions',['method']),('findings',['description','impact','correction'])]:
        for key,value in ov[group].items():
            for field in fields:
                s=value[field]
                if INTERNAL.search(s):issues.append(group+'.'+key+'.'+field+': internal wording')
                if _unmapped_math(s):issues.append(group+'.'+key+'.'+field+': unmapped math')
    if issues:raise ValueError('; '.join(issues))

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

def make_images(record,fp,out):
    figures={};finding_images={};keys={};counters={};evidence=[]
    for question in record['questions']:
        qid=question['question_id']
        for finding in question['findings']:
            if finding['review_state'] not in VISIBLE_STATES:continue
            refs=[]
            for region in source_regions(record,finding):
                page=region['page_no'];bbox=region['bbox_norm'];key=(qid,page,tuple(bbox))
                if key not in keys:
                    counters[qid]=counters.get(qid,0)+1;label=f'图{qid}-{counters[qid]}'
                    name=f'figure-{qid}-{counters[qid]}.png';src=fp.parent/'pages'/f'page-{page:04}.png'
                    if not src.exists():raise ValueError('canonical page image missing: '+str(src))
                    with Image.open(src) as im:
                        w,h=im.size;pad=.008
                        box=(max(0,math.floor((bbox[0]-pad)*w)),max(0,math.floor((bbox[1]-pad)*h)),
                             min(w,math.ceil((bbox[2]+pad)*w)),min(h,math.ceil((bbox[3]+pad)*h)))
                        im.crop(box).convert('RGB').save(out/name)
                    info={'label':label,'name':name,'region_id':region['region_id'],'page_no':page,
                          'bbox_norm':bbox,'pixel_crop':list(box),'source_page':str(src.relative_to(ROOT)).replace('\\','/'),
                          'source_page_sha256':sha(src),'image_sha256':sha(out/name)}
                    keys[key]=label;figures[label]=info;evidence.append(info)
                label=keys[key]
                if label not in refs:refs.append(label)
            finding_images[finding['finding_id']]=refs
    return figures,finding_images,evidence

def zero_explanation(f):
    reason=f.get('applied_reason') or ''
    if 'same root cause' in reason:return '此处有错误，与本题已计分的错误同源，不重复扣分。'
    if 'cap' in reason:return '此处有错误，本题扣分已达上限，不再追加扣分。'
    if 'whole-question missing' in reason:return '本题已按未作答扣分，不再重复扣分。'
    return '此处有错误，但未达到扣分标准，不扣分。'

def make_tex(record,config,plan,figures,finding_images,environment=None):
    unit=Decimal(config['scoring']['unit_value']);layout=[];shown=set();number=0
    preamble=PREAMBLE.replace(r'\setlength{\parskip}{0.4em}',r'\setlength{\parskip}{0.35em}\emergencystretch=3em')
    font=(environment or {}).get('latex_cjk_font')
    if font:
        preamble += '\n' + r'\setCJKmainfont{'+tex(font)+'}\n'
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
    for q in record['questions']:
        qid=q['question_id'];lines += [r'\Needspace{7\baselineskip}',r'\subsection*{第'+tex(qid)+'题}',
            '本题扣分：'+tex(str(q['final_units']*unit))+'分。',tex(plan['questions'][qid]['method'])]
        visible=[f for f in q['findings'] if f['review_state'] in VISIBLE_STATES]
        if not visible:lines+=['本题检查未发现需指出的问题。']
        for f in visible:
            number+=1;fid=f['finding_id'];v=plan['findings'][fid];amount=str(f['applied_units']*unit)
            label='错误'+str(number);heading=label+'（'+('不扣分' if f['applied_units']==0 else '扣'+amount+'分')+'）'
            refs=finding_images[fid];new=[r for r in refs if r not in shown];previous=[r for r in refs if r in shown]
            lines += [r'\Needspace{10\baselineskip}',r'\begin{samepage}',r'\subsubsection*{'+tex(heading)+'}']
            if f['applied_units']==0:lines += [tex(zero_explanation(f))]
            if new:
                first=new[0];info=figures[first]
                lines += [tex(first)+'：你的作答',r'\begin{center}\includegraphics[width=0.94\linewidth,height=0.45\textheight,keepaspectratio]{'+info['name']+r'}\end{center}']
                shown.add(first)
            elif refs:lines += ['作答见'+tex('、'.join(refs))+'。']
            lines += [r'\end{samepage}']
            for ref in new[1:]:
                if len(new)>2:lines += [r'\clearpage']
                info=figures[ref];lines += [r'\begin{samepage}',tex(ref)+'：你的作答',r'\begin{center}\includegraphics[width=0.94\linewidth,height=0.45\textheight,keepaspectratio]{'+info['name']+r'}\end{center}',r'\end{samepage}'];shown.add(ref)
            if len(new)>2:lines += [r'\Needspace{5\baselineskip}']
            if new and previous:lines += ['同时参见'+tex('、'.join(previous))+'。']
            lines += ['错误说明：'+tex(v['description']),'影响：'+tex(v['impact']),'更正：'+tex(v['correction'])]
            if v.get('correct_math'):lines += [r'\begin{samepage}更正后的表达式：\['+_trusted_math(v['correct_math'])+r'\]\end{samepage}']
            layout.append({'question_id':qid,'finding_id':fid,'student_label':label,'heading':heading,
                           'applied_units':f['applied_units'],'figure_labels':refs,'kind':f['kind']})
    return '\n\n'.join(lines+[r'\end{document}']),layout

def render(job):
    fp=Path(job['final_path']);out=Path(job['output_dir']);rec=read(fp);ov=read(job['overrides_path'])
    assert sha(fp)==job['final_record_sha256'],'grading record changed'
    validate_wording(ov)
    report=consistency_summary([fp],job['config_path']);assert not report['issues']
    check_feedback_scope(job['scope_path'],rec)
    plan=build_plan(fp,config=job['config_path'],scope=job['scope_path'],overrides=ov)
    plan.update(audience='student',presentation_version='student-v2')
    plan['feedback_title']=job.get('feedback_title',rec['assignment_id']+'作业反馈')
    _atomic_json(out/'feedback_plan.json',plan)
    figures,refs,evidence=make_images(rec,fp,out)
    env=read(job['environment_path'])
    content,layout=make_tex(rec,read(job['config_path']),plan,figures,refs,env)
    (out/'feedback.tex').write_text(content,encoding='utf-8')
    r=subprocess.run([env['system_tools']['xelatex'],'-no-shell-escape','-interaction=nonstopmode','-halt-on-error','-output-directory','.','feedback.tex'],cwd=out,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
    if r.returncode:raise RuntimeError(r.stdout.decode('utf-8',errors='replace')[-3500:])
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
    if re.search(r'评分依据|教师|裁定|复核|初判|原文件|按记录|改进建议|本项为建议',text):raise ValueError('internal wording remains in PDF')
    if plan['phase']=='calibration' and '校准草稿' not in text:raise ValueError('calibration draft marker missing')
    for fid in plan['findings']:
        if fid in text:raise ValueError('internal finding ID leaked to PDF')
    for f in layout:
        if f['kind']!='missing_question' and not f['figure_labels']:raise ValueError('error screenshot absent')
    _atomic_json(out/'feedback_layout.json',{'presentation_version':'student-v2','findings':layout,'figures':evidence})
    result={'number':job['number'],'sid':job['submission_id'],'name':job['name'],'page_count':count,
            'pdf_sha256':sha(out/'feedback.pdf'),'final_sha256':sha(fp),'plan_sha256':sha(out/'feedback_plan.json'),
            'figure_count':len(figures),'finding_count':len(layout),'score':rec['release']['score'],'qa_state':'visual_review_required'}
    _atomic_json(out/'render_result.json',result);return result

def render_bound(final_path,target,config,environment,plan,scope):
    """Keep existing output_tools/build_feedback callers on the student layout."""
    fp=Path(final_path).resolve();target=Path(target).resolve();out=target.parent;out.mkdir(parents=True,exist_ok=True)
    rec=read(fp);verify_plan(plan,fp,scope=scope)
    ov={'questions':{q:{'method':v['method']} for q,v in plan['questions'].items()},'findings':{}}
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
