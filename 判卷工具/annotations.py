"""Optional reviewed-region markers on a source PDF copy; never alter source."""
from pathlib import Path
import pymupdf as pdf
from common import resolve, sha, write_bytes, rel


def annotation_rect(page, bbox):
    x0, y0, x1, y1 = bbox
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
        raise ValueError('invalid normalized visible-page rectangle')
    r = page.rect
    visible = pdf.Rect(r.x0 + x0*r.width, r.y0 + y0*r.height,
                       r.x0 + x1*r.width, r.y0 + y1*r.height)
    return visible * page.derotation_matrix


def annotate(record, layout, target):
    source, target = resolve(record['source']['path']), resolve(target)
    if source == target or sha(source) != record['source']['sha256']:
        raise ValueError('source changed or output would overwrite source')
    regions = {r['region_id']: r for r in record['reading']['regions']}
    labels = {f['finding_id']: f['student_label'] for f in layout['findings']}
    with pdf.open(source) as doc:
        for q in record['questions']:
            for f in q['findings']:
                if f['review_state'] != 'confirmed':
                    continue
                for rid in f['region_ids']:
                    r = regions[rid]
                    if r['validity'] != 'active':
                        raise ValueError('inactive annotation evidence')
                    page = doc[r['page_no']-1]
                    box = page.add_rect_annot(annotation_rect(page, r['bbox_norm']))
                    box.set_colors(stroke=(0.8, 0.1, 0.1))
                    box.set_border(width=0.8)
                    box.set_info(title=labels[f['finding_id']], content='请参见反馈PDF中的对应错误说明。')
                    box.update()
        write_bytes(target, doc.tobytes(garbage=3, deflate=True))
    return {'annotated_pdf': rel(target), 'sha256': sha(target),
            'state': 'optional copy; render/view every page separately before any delivery'}
