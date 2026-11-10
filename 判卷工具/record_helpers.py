"""Expand explicit reader observations into the existing schema, without grading."""
from pathlib import Path
import json,hashlib,os
import records
ROOT=Path(__file__).resolve().parent.parent

def load_job(path):
    path=Path(path);path=path if path.is_absolute() else ROOT/path
    job=json.loads(path.read_text(encoding='utf-8'))
    for key,pathkey in [('config_sha256','config_path'),('rubric_sha256','rubric_path')]:
        if hashlib.sha256((ROOT/job[pathkey]).read_bytes()).hexdigest()!=job[key]:raise ValueError('job hash mismatch')
    if hashlib.sha256((ROOT/job['source']['path']).read_bytes()).hexdigest()!=job['source']['sha256']:raise ValueError('source changed')
    return job

def finding(fid,root,kind,region_ids,description,impact,correction,units):
    return dict(finding_id=fid,root_cause_id=root,kind=kind,region_ids=region_ids,
        description=description,impact=impact,correction=correction,proposed_units=units,
        applied_units=None,applied_reason=None,review_state='unreviewed',review_record_path=None)

def region(rid,page,bbox,image,validity,*,note='',role='solution',order=0,replaces=None):
    return dict(region_id=rid,page_no=page,bbox_norm=bbox,image_path=image,validity=validity,
        note=note,role=role,reading_order=order,replaces=replaces or [])

def question(qid,region_ids,method,observations,coverage,*,answer_state='present',reading_state='clear',findings=None,uncertainties=None):
    """observations: explicit (region_id, verbatim) pairs or full observation dicts."""
    obs=[x if isinstance(x,dict) else dict(region_id=x[0],verbatim=x[1],uncertain=False,alternatives=[]) for x in observations]
    return dict(question_id=str(qid),answer_state=answer_state,reading_state=reading_state,
        region_ids=region_ids,coverage_checked_pages=coverage,method_summary=method,observations=obs,
        findings=findings or [],uncertainties=uncertainties or [],question_review_state='pending',final_units=None)

def save_initial(job,agent_id,*,identity,pages_viewed,images_viewed,regions,questions,target=None):
    """Build a validated draft; accept-initial alone installs the formal stage."""
    if isinstance(job,(str,Path)):job=load_job(job)
    record=dict(schema_version='1.0',assignment_id=job['assignment_id'],run_id=job['run_id'],
        submission_id=job['submission_id'],stage='initial',source=job['source'],
        config_sha256=job['config_sha256'],rubric_sha256=job['rubric_sha256'],agent_id=agent_id,identity=identity,
        reading=dict(page_count=job['page_count'],pages_viewed=pages_viewed,images_viewed=images_viewed,regions=regions),
        questions=questions,release=dict(state='pending',score=None,deduction_units=None,review_records=[],feedback_pdf=None,annotated_pdf=None))
    ctx=records.load_config(ROOT/job['config_path'],scope=ROOT/job['scope_path'],agent_id=agent_id)
    records.validate_record(record,ctx)
    folder=ROOT/job['output_dir']
    out=Path(target) if target is not None else folder/'initial.draft.json'
    if not out.is_absolute():
        out=folder/out if out.parent==Path('.') else ROOT/out
    out=out.resolve()
    if not out.is_relative_to(folder.resolve()) or out.name=='initial.json':
        raise ValueError('save_initial writes submission-local drafts only; use accept-initial for the formal stage')
    if out.exists():raise ValueError('draft already exists; use a new draft filename')
    tmp=out.with_suffix('.json.tmp');tmp.write_text(json.dumps(record,ensure_ascii=False,indent=2),encoding='utf-8');os.replace(tmp,out)
    return out
