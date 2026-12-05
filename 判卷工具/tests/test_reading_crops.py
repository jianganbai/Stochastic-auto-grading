"""Synthetic long-page reading evidence and cache regressions."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image
import pymupdf as pdf

import common
import runfiles
import stewardship


class ReadingCropsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.enterContext(patch.object(common, 'ROOT', root))
        self.run = root / 'synthetic-run'
        self.folder = self.run / 'submissions' / 's-one'
        self.job_path = self.folder / 'job.json'
        self.manifest_path = self.folder / 'pages' / 'prepared.json'
        self.source = root / 'synthetic.pdf'
        with pdf.open() as doc:
            doc.new_page(width=600, height=800)
            for rotation in (0, 90):
                page = doc.new_page(width=600, height=2300)
                for y in range(120, 2250, 125):
                    page.insert_text((100, y), f'Synthetic marker {y}')
                    page.draw_rect(pdf.Rect(200, y - 15, 320, y), fill=(0, 0, 0))
                page.add_rect_annot(pdf.Rect(90, 900, 330, 960))
                page.set_cropbox(pdf.Rect(40, 50, 560, 2250))
                page.set_rotation(rotation)
            doc.save(self.source)

        problem = self.run / 'snapshot' / 'problem.txt'
        role = self.run / 'snapshot' / 'roles.md'
        common.write_bytes(problem, b'Synthetic problem only')
        common.write_bytes(role, (
            '## 单份初判\nRead all source pages.\n'
            '## 独立复核（两次交付）\nSeal notes before comparison.\n'
            '## 输出与验看\nCheck output.\n').encode('utf-8'))
        self.job = {
            'submission_id': 's-one',
            'page_count': 3,
            'source': {'path': common.rel(self.source), 'sha256': common.sha(self.source)},
            'output_dir': common.rel(self.folder),
            'role_spec_path': common.rel(role),
            'problem_path': common.rel(problem),
        }
        assignment = {'assignment_id': 'synthetic', 'question_ids': ['A'], 'scoring': {}}
        ctx = SimpleNamespace(assignment=assignment, scope={'allow_grading': True})
        for path, value in {
            'snapshot_manifest.json': {'materials': []},
            'run_scope.json': ctx.scope,
            'snapshot/assignment.json': assignment,
            'snapshot/grading_spec.json': {'requirements': [{'requirement_id': 'A.result', 'question_id': 'A'}],
                                           'deduction_rules': {}},
            'snapshot/metadata.json': {'render_long_edge_px': 1000},
            'submissions/s-one/job.json': self.job,
        }.items():
            common.write_json(self.run / path, value)
        self.enterContext(patch.object(runfiles, 'load_job', return_value=(self.job, self.run, ctx)))
        self.enterContext(patch.object(runfiles, 'load_run', return_value=(self.run, ctx, [self.job])))
        runfiles.prepare(self.job_path)
        self.manifest = common.read(self.manifest_path)

    def test_long_pages_overlap_and_match_visible_pdf_rendering(self):
        crops = self.manifest['source_crops']
        self.assertEqual({crop['page_no'] for crop in crops}, {2, 3})
        with pdf.open(self.source) as doc:
            for page_no, axis in ((2, 1), (3, 0)):
                with self.subTest(page_no=page_no):
                    page = doc[page_no - 1]
                    strips = [crop for crop in crops if crop['page_no'] == page_no]
                    self.assertGreater(len(strips), 1)
                    boxes = [crop['bbox_norm'] for crop in strips]
                    self.assertEqual(boxes[0][axis], 0)
                    self.assertEqual(boxes[-1][axis + 2], 1)
                    for first, second in zip(boxes, boxes[1:]):
                        self.assertLess(first[axis], second[axis])
                        self.assertLess(second[axis], first[axis + 2])
                    for box in boxes:
                        self.assertEqual((box[1 - axis], box[3 - axis]), (0, 1))

                    crop = strips[1]  # Use a nonzero offset on the split axis.
                    x0, y0, x1, y1 = crop['bbox_norm']
                    rect = page.rect
                    clip = pdf.Rect(rect.x0 + x0 * rect.width, rect.y0 + y0 * rect.height,
                                    rect.x0 + x1 * rect.width, rect.y0 + y1 * rect.height)
                    reference = page.get_pixmap(matrix=pdf.Matrix(*crop['render_matrix']),
                                                clip=clip, alpha=False, annots=True)
                    self.assertEqual(crop['pixmap_origin'], [reference.x, reference.y])
                    self.assertEqual([crop['width'], crop['height']], [reference.width, reference.height])
                    image_path = common.resolve(crop['image_path'])
                    with Image.open(image_path) as actual:
                        self.assertEqual(actual.size, (reference.width, reference.height))
                        self.assertEqual(actual.tobytes(), reference.samples)
                    overview = common.read(self.folder / 'pages' / f'page-{page_no:04}.json')
                    self.assertGreater(crop['render_matrix'][0], overview['render_matrix'][0])

        self.assertEqual(runfiles.prepare(self.job_path)['cache'], 'verified')
        for role in ('initial', 'blind_review'):
            with self.subTest(role=role):
                result = stewardship.build_worker_packet(self.job_path, role)
                packet = common.read(common.resolve(result['packet']))
                self.assertEqual(packet['source_pages'], [
                    common.rel(self.folder / 'pages' / f'page-{n:04}.png') for n in range(1, 4)])
                self.assertEqual(packet['source_crops'], crops)
                for crop in crops:
                    digest = common.sha(common.resolve(crop['image_path']))
                    self.assertEqual(crop['image_sha256'], digest)
                    self.assertEqual(packet['bindings'][crop['image_path']], digest)

    def test_manifest_rejects_damaged_crop_and_foreign_path(self):
        crop = self.manifest['source_crops'][0]
        original_path = crop['image_path']
        image = common.resolve(original_path)
        original = image.read_bytes()
        common.write_bytes(image, b'Damaged crop')
        with self.assertRaisesRegex(ValueError, 'dependency changed'):
            runfiles.prepare(self.job_path)
        with self.assertRaisesRegex(ValueError, 'dependency changed'):
            stewardship.build_worker_packet(self.job_path, 'blind_review')
        common.write_bytes(image, original)

        foreign = self.folder / 'reviews' / 'private.png'
        common.write_bytes(foreign, original)
        crop['image_path'] = common.rel(foreign)
        self.manifest['files'][crop['image_path']] = self.manifest['files'].pop(original_path)
        common.write_json(self.manifest_path, self.manifest)
        with self.assertRaisesRegex(ValueError, 'non-source or noncanonical'):
            stewardship.build_worker_packet(self.job_path, 'blind_review')

    def test_sealed_notes_preserve_bound_crops_on_parameter_change(self):
        packet_result = stewardship.build_worker_packet(self.job_path, 'blind_review')
        packet = common.read(common.resolve(packet_result['packet']))
        crop = packet['source_crops'][0]
        notes = self.folder / 'notes.draft.json'
        common.write_json(notes, {
            'author_id': 'synthetic-reader',
            'prior_exposure': False,
            'source_sha256': self.job['source']['sha256'],
            'images_viewed': [*packet['source_pages'], crop['image_path']],
            'issues': [],
            'requirement_checks': [{'requirement_id': 'A.result', 'logic': 'valid',
                                    'completion': 'complete', 'reason': 'Synthetic fixture only.'}],
        })
        result = runfiles.seal_notes(self.job_path, 'reader', notes)
        receipt = common.read(common.resolve(result['receipt']))
        self.assertEqual(receipt['bindings'][crop['image_path']], crop['image_sha256'])

        with patch.object(runfiles, 'READING_CROPS_VERSION', runfiles.READING_CROPS_VERSION + 1):
            with self.assertRaisesRegex(ValueError, 'sealed notes'):
                runfiles.prepare(self.job_path)
        self.assertEqual(common.read(self.manifest_path), self.manifest)
        common.verify_binding(receipt['bindings'])


if __name__ == '__main__':
    unittest.main()
