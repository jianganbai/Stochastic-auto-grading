"""Anonymous presentation/transaction regressions, not visual attestations."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import pymupdf as pdf
from PIL import Image, ImageStat

import common
import feedback
import publication
import stewardship
import student_feedback
import runfiles
from text_integrity import validate_new_text


class PresentationUnitTest(unittest.TestCase):
    def test_new_text_reports_the_damaged_field_without_rewriting(self):
        value = {'questions': [{'method': '概率等于???，因此结论成立。',
                                'impact': '该式含\ufffd。'}],
                 'other': {'a-b': 'cafÃ©'}}
        original = deepcopy(value)
        with self.assertRaises(ValueError) as caught:
            validate_new_text(value, label='initial')
        message = str(caught.exception)
        self.assertIn('initial.questions[0].method: possible shell-encoding loss', message)
        self.assertIn('initial.questions[0].impact: encoding damage (U+FFFD', message)
        self.assertIn('initial.other["a-b"]: probable misdecoded UTF-8', message)
        self.assertEqual(value, original)
        validate_new_text({'method': '问号？集合 {0, 1}？Yes? “对吗???”\n普通文字……\t完成。'})

    def test_feedback_wording_preserves_math_symbols_and_formal_prose(self):
        plan = {'questions': {'A': {'method': '核对候选状态 {0, 1}，利用 λ≥0 和 A∖B。'}},
                'findings': {'f1': {'description': '两种状态均有可能。', 'impact': '影响后续计算。',
                                   'correction': '因此概率为 ℙ。',
                                   'correct_math': r'\Pr(X_1≥0)=\frac{1}{2}',
                                   'original_fields': {'description': '按case003归类'}}}}
        student_feedback.validate_wording(plan)
        self.assertIn(r'\ensuremath{\ge}', feedback.tex(plan['questions']['A']['method']))
        plan['findings']['f1']['impact'] = '待独立复核。'
        plan['findings']['f1']['description'] = '按case003同根一次。'
        plan['findings']['f1']['correction'] = r'应当写成 𝒳_1 和 \frac{1}{2}。'
        plan['findings']['f1']['correct_math'] = r'\href{x}{y}'
        with self.assertRaises(ValueError) as caught:
            student_feedback.validate_wording(plan)
        message = str(caught.exception)
        for token in ('findings.f1.description', 'case003', 'findings.f1.impact',
                      'findings.f1.correction', 'U+1D4B3', '_1', 'correct_math',
                      r'unsupported math command \href'):
            self.assertIn(token, message)

    def test_chosen_engine_and_font_appear_in_glyph_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'probe.tex'
            environment = {'system_tools': {'xelatex': 'chosen-xelatex'}, 'latex_cjk_font': 'Chosen CJK'}
            stdout = 'Missing character: There is no 𠮷 (U+20BB7) in font Chosen CJK!'.encode()
            with patch.object(student_feedback.shutil, 'which', return_value='chosen-xelatex'), \
                    patch.object(student_feedback.subprocess, 'run',
                                 return_value=SimpleNamespace(stdout=stdout, returncode=0)) as run:
                with self.assertRaisesRegex(ValueError, 'U\\+20BB7'):
                    student_feedback.compile_feedback(path, environment)
                self.assertEqual(run.call_args.args[0][0], 'chosen-xelatex')
            self.assertIn(r'\setCJKmainfont{Chosen CJK}', student_feedback.feedback_preamble(environment))
            with self.assertRaisesRegex(ValueError, 'executable unavailable'):
                student_feedback.probe_environment({'system_tools': {'xelatex': 'missing-for-synthetic-test'}}, ['合成'])

    def test_zero_same_root_does_not_imply_another_positive_deduction(self):
        finding={'kind':'minor_note','proposed_units':0,'applied_units':0,
                 'applied_reason':'same root cause; maximum counted once'}
        for text in (feedback.counting_text(finding),student_feedback.zero_explanation(finding)):
            self.assertIn('不另扣分',text)
            self.assertNotIn('已计分',text)
            self.assertNotIn('已计入',text)
        finding['applied_reason_code']='minor'
        self.assertIn('笔误',student_feedback.zero_explanation(finding))

    def test_bound_adjustment_overrides_a_preserved_cap_reason(self):
        finding={'kind':'mathematical_error','proposed_units':1,'applied_units':0,
                 'applied_reason':'bound score adjustment: waiver-1; waive the question; question cap reached or truncated'}
        self.assertEqual(feedback.counting_reason_code(finding),'adjusted')
        text=student_feedback.zero_explanation(finding)
        self.assertIn('计分调整不扣分',text)
        self.assertNotIn('上限',text)

    def test_bound_adjustment_overrides_an_original_zero_unit_minor(self):
        finding={'kind':'minor_note','proposed_units':0,'applied_units':1,
                 'applied_reason':'bound score adjustment: increase-1; explicit unit adjustment; confirmed deduction'}
        self.assertEqual(feedback.counting_reason_code(finding),'adjusted')
        self.assertIn('计分调整后的实际扣分',feedback.counting_text(finding))
        self.assertNotIn('笔误',feedback.counting_text(finding))
        finding['applied_reason_code']='minor'
        self.assertEqual(feedback.counting_reason_code(finding),'adjusted')

    def test_free_form_adjustment_words_do_not_create_adjusted_status(self):
        finding={'kind':'mathematical_error','proposed_units':1,'applied_units':0,
                 'applied_reason':'a reviewer mentions a possible waiver or adjustment'}
        self.assertEqual(feedback.counting_reason_code(finding),'deduction')
        finding.update(kind='minor_note',proposed_units=0)
        self.assertEqual(feedback.counting_reason_code(finding),'minor')

    def test_presentation_options_are_bounded_and_region_scoped(self):
        valid={'screenshot':{'minimum_width_px':1600,'padding_norm':[.01,.02,.03,.04]},
               'regions':{'r1':{'display_rotation':90}}}
        feedback.validate_presentation(valid,['r1'])
        for invalid in ({'screenshot':{'padding_norm':[-.1,0,0,0]}},
                        {'screenshot':{'minimum_width_px':100000}},
                        {'regions':{'unknown':{}}},
                        {'screenshot':{'display_rotation':True}},
                        {'screenshot':{'display_rotation':90.0}},
                        {'screenshot':{'display_rotation':45}}):
            with self.subTest(invalid=invalid),self.assertRaises(ValueError):
                feedback.validate_presentation(invalid,['r1'])

    def make_source(self,root,rotation=0,long=False):
        source=root/'source.pdf'
        with pdf.open() as doc:
            page=doc.new_page(width=600,height=6000 if long else 800)
            page.draw_rect(pdf.Rect(0,0,300,page.rect.height),color=None,fill=(1,0,0))
            page.draw_rect(pdf.Rect(300,0,600,page.rect.height),color=None,fill=(0,0,1))
            if not long:page.set_cropbox(pdf.Rect(40,50,560,750))
            page.set_rotation(rotation)
            doc.save(source)
        folder=root/'submission';(folder/'pages').mkdir(parents=True)
        with pdf.open(source) as doc:
            page=doc[0];zoom=1000/max(page.rect.width,page.rect.height)
            page.get_pixmap(matrix=pdf.Matrix(zoom,zoom),alpha=False).save(folder/'pages/page-0001.png')
        record={'source':{'path':'source.pdf','sha256':common.sha(source)}}
        region={'region_id':'r1','page_no':1,'bbox_norm':[.1,.15,.8,.25]}
        return source,folder,record,region

    def test_long_page_crop_renders_source_details_at_requested_width(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            _,folder,record,region=self.make_source(root,long=True)
            settings=student_feedback.screenshot_options({},'r1')
            with patch.object(student_feedback,'ROOT',root):
                image,info=student_feedback.render_figure(record,folder/'final.json',region,settings)
                canonical,_=student_feedback.render_figure(record,folder/'final.json',region,{**settings,'source':'canonical'})
            self.assertGreaterEqual(image.width,1400)
            self.assertLess(canonical.width,200)
            self.assertEqual(info['source_pdf_sha256'],record['source']['sha256'])
            self.assertEqual(info['clip_coordinate_system'],'rotated-visible-page')

    def test_narrow_cut_crop_warning_does_not_change_legal_geometry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _, folder, record, region = self.make_source(root)
            region['bbox_norm'] = [.4, .15, .55, .25]
            settings = {'source': 'canonical', 'padding_norm': [0, 0, 0, 0],
                        'minimum_width_px': 1400, 'display_rotation': 90}
            plan = {'presentation': {'regions': {'r1': settings}}}
            with patch.object(student_feedback, 'ROOT', root):
                image, info = student_feedback.render_figure(record, folder / 'final.json', region,
                                                            student_feedback.screenshot_options(plan, 'r1'))
            warnings = info['evidence_warnings']
            self.assertIn('narrow_crop', {item['code'] for item in warnings})
            self.assertIn('right', {item.get('edge') for item in warnings})
            self.assertTrue(all(item['region_id'] == 'r1' and item['page_no'] == 1 for item in warnings))
            self.assertEqual(info['effective_bbox_norm'], region['bbox_norm'])
            x0, y0, x1, y1 = info['pixel_crop']
            self.assertEqual(image.size, (y1-y0, x1-x0))

    def test_rotated_nonzero_cropbox_uses_visible_page_coordinates(self):
        for rotation in (0,90,180,270):
            with self.subTest(rotation=rotation),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp).resolve()
                _,folder,record,region=self.make_source(root,rotation)
                settings=student_feedback.screenshot_options({},'r1')
                with patch.object(student_feedback,'ROOT',root):
                    image,info=student_feedback.render_figure(record,folder/'final.json',region,settings)
                    canonical,_=student_feedback.render_figure(record,folder/'final.json',region,{**settings,'source':'canonical'})
                # The two raster sizes differ, but the same visible colored area
                # must be selected even when the original page has a crop offset.
                a=ImageStat.Stat(image).mean;b=ImageStat.Stat(canonical).mean
                self.assertTrue(all(abs(x-y)<4 for x,y in zip(a,b)),(a,b))
                with patch.object(student_feedback,'ROOT',root):
                    displayed,rotated=student_feedback.render_figure(record,folder/'final.json',region,{**settings,'display_rotation':90})
                self.assertEqual(displayed.size,(image.height,image.width))
                self.assertEqual(rotated['page_rotation'],rotation)

    def test_changed_source_pdf_is_not_used_for_a_new_crop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            source,folder,record,region=self.make_source(root)
            source.write_bytes(source.read_bytes()+b'\n% changed source\n')
            with patch.object(student_feedback,'ROOT',root),self.assertRaisesRegex(ValueError,'source PDF changed'):
                student_feedback.render_figure(record,folder/'final.json',region,student_feedback.screenshot_options({},'r1'))

    def test_body_matching_excludes_repeated_header_and_page_number(self):
        with pdf.open() as doc:
            for body in ('证明前半','证明后半'):
                page=doc.new_page()
                page.insert_text((40,22),'页眉文字',fontname='china-s')
                page.insert_text((40,100),body,fontname='china-s')
                page.insert_text((40,page.rect.height-20),'页脚文字',fontname='china-s')
            body=''.join(publication.page_body_text(page) for page in doc)
            self.assertNotIn('页眉',body);self.assertNotIn('页脚',body)
            self.assertIn('证明前半\n证明后半',body)

    def math_document(self,with_formula):
        doc=pdf.open();page=doc.new_page()
        page.insert_text((40,100),'更正后的表达式',fontname='china-s')
        if with_formula:page.insert_text((250,125),'x = 1',fontsize=12)
        page.insert_text((40,160),'下一题说明',fontname='china-s')
        xref=doc.get_new_xref()
        doc.update_object(xref,'<< /Dests << /Names [(math-block) ['+str(page.xref)+' 0 R /XYZ 150 '+str(page.rect.height-100)+' 0]] >> >>')
        doc.xref_set_key(doc.pdf_catalog(),'Names',str(xref)+' 0 R')
        return doc

    def test_formula_anchor_requires_visible_formula_content(self):
        with self.math_document(True) as doc:
            self.assertTrue(publication.visible_math_at_anchor(doc,'math-block'))
            self.assertFalse(publication.visible_math_at_anchor(doc,'missing-anchor'))
        with self.math_document(False) as doc:
            self.assertFalse(publication.visible_math_at_anchor(doc,'math-block'))

    def output_fixture(self,root):
        source,source_folder,record,region=self.make_source(root)
        folder=root/'run/submissions/s1';folder.mkdir(parents=True)
        (folder/'pages').mkdir()
        (folder/'pages/page-0001.png').write_bytes((source_folder/'pages/page-0001.png').read_bytes())
        settings=student_feedback.screenshot_options({},'r1')
        with patch.object(student_feedback,'ROOT',root):
            image,info=student_feedback.render_figure(record,folder/'final.json',region,settings)
        image.save(folder/'figure.png')
        info.update(name='figure.png',label='图2-1',image_sha256=common.sha(folder/'figure.png'))
        finding={'finding_id':'problem-1','region_ids':['r1'],'review_state':'confirmed','applied_units':0,'kind':'minor_note'}
        record.update(assignment_id='presentation-test',run_id='run',submission_id='s1',stage='final',
                      identity={'name':'合成示例','student_id':'SYNTHETIC'},release={'score':'10.0'},
                      reading={'regions':[region]},questions=[{'question_id':'2','findings':[finding],'observations':[]}])
        common.write_json(folder/'final.json',record)
        common.write_json(folder/'final_dependencies.json',{})
        common.write_json(root/'run/run_scope.json',{'assignment_id':'presentation-test','phase':'production'})
        fields={'description':'这里存在局部记号错误','impact':'不影响已经完成的证明','correction':'这里应当补上绝对值号'}
        plan={'final_record_sha256':common.sha(folder/'final.json'),'assignment_id':'presentation-test',
              'run_id':'run','submission_id':'s1','phase':'production','questions':{'2':{}},
              'findings':{'problem-1':{**fields,'source_region_ids':['r1'],'source_quotes':[]}}}
        common.write_json(folder/'feedback_plan.json',plan)
        common.write_json(folder/'feedback_layout.json',{'presentation_version':'student-v3','figures':[info],
                          'findings':[{'finding_id':'problem-1','heading':'错误1（不扣分）','kind':'minor_note',
                                       'applied_units':0,'figure_labels':['图2-1'],'math_anchor':None}]})
        with pdf.open() as doc:
            page=doc.new_page()
            page.insert_text((40,70),'合成示例',fontname='china-s')
            page.insert_text((40,90),'SYNTHETIC 10.0')
            page.insert_text((40,120),'错误1（不扣分）',fontname='china-s')
            page.insert_text((40,145),'图2-1',fontname='china-s')
            page.insert_image(pdf.Rect(60,180,535,330),filename=folder/'figure.png',keep_proportion=True)
            for y,value in zip((360,390,420),fields.values()):page.insert_text((40,y),value,fontname='china-s')
            doc.save(folder/'feedback.pdf')
        (folder/'feedback_preview').mkdir()
        with pdf.open(folder/'feedback.pdf') as doc:
            page=doc[0];zoom=1800/max(page.rect.width,page.rect.height)
            page.get_pixmap(matrix=pdf.Matrix(zoom,zoom),alpha=False).save(folder/'feedback_preview/page-0001.png')
        return folder,record

    def test_qa_checks_source_crop_geometry_and_pixels(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve();folder,record=self.output_fixture(root)
            with patch.object(common,'ROOT',root),patch.object(publication,'ROOT',root), \
                 patch.object(student_feedback,'ROOT',root), \
                 patch.object(publication,'validate_current_final',return_value=(record,SimpleNamespace(phase='production'))):
                self.assertEqual(publication.inspect_output(folder)['issues'],[])
                layout=common.read(folder/'feedback_layout.json')
                layout['figures'][0]['pdf_clip'][2]+=1
                common.write_json(folder/'feedback_layout.json',layout)
                issues=publication.inspect_output(folder)['issues']
                self.assertIn('figure source geometry differs from rendering',issues)

    def test_qa_old_layout_has_advisories_without_new_geometry_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            folder, record = self.output_fixture(root)
            layout = common.read(folder / 'feedback_layout.json')
            layout['figures'][0].pop('evidence_warnings')
            common.write_json(folder / 'feedback_layout.json', layout)
            with patch.object(common, 'ROOT', root), patch.object(publication, 'ROOT', root), \
                    patch.object(student_feedback, 'ROOT', root), \
                    patch.object(publication, 'validate_current_final',
                                 return_value=(record, SimpleNamespace(phase='production'))):
                result = publication.inspect_output(folder)
            self.assertEqual(result['issues'], [])
            self.assertTrue(any(item['figure'] == '图2-1' for item in result['warnings']))

    def test_qa_requires_and_binds_the_actual_profile_for_new_layouts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            folder, record = self.output_fixture(root)
            layout_path = folder / 'feedback_layout.json'
            layout = common.read(layout_path)
            layout['presentation_version'] = student_feedback.PRESENTATION_VERSION
            profile = root / 'selected-profile.json'
            common.write_json(profile, {'latex_cjk_font': 'Synthetic CJK'})
            with patch.object(common, 'ROOT', root), patch.object(publication, 'ROOT', root), \
                    patch.object(student_feedback, 'ROOT', root), \
                    patch.object(publication, 'validate_current_final',
                                 return_value=(record, SimpleNamespace(phase='production'))):
                common.write_json(layout_path, layout)
                result = publication.inspect_output(folder)
                self.assertIn('feedback render environment binding missing', result['issues'])
                layout['render_environment'] = {'path': common.rel(profile), 'sha256': common.sha(profile)}
                common.write_json(layout_path, layout)
                result = publication.inspect_output(folder)
                self.assertEqual(result['issues'], [])
                self.assertEqual(result['bindings'][common.rel(profile)], common.sha(profile))
                common.write_json(profile, {'latex_cjk_font': 'Changed CJK'})
                self.assertIn('feedback render environment changed', publication.inspect_output(folder)['issues'])

    def test_body_content_removal_still_fails_after_header_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve();folder,record=self.output_fixture(root)
            plan=common.read(folder/'feedback_plan.json')
            plan['findings']['problem-1']['impact']='已经删除但应当出现的影响说明'
            common.write_json(folder/'feedback_plan.json',plan)
            with patch.object(common,'ROOT',root),patch.object(publication,'ROOT',root), \
                 patch.object(student_feedback,'ROOT',root), \
                 patch.object(publication,'validate_current_final',return_value=(record,SimpleNamespace(phase='production'))):
                self.assertIn('feedback body missing: problem-1.impact',publication.inspect_output(folder)['issues'])


class PublicationSessionTest(unittest.TestCase):
    def setUp(self):
        # Reuse the existing anonymous workflow builder without inheriting and
        # re-running all of its tests in this class.
        from tests.test_workflow import WorkflowTest
        self.workflow=WorkflowTest(methodName='runTest')
        self.workflow.setUp()
        self.addCleanup(self.workflow.doCleanups)
        self.workflow.closed_run()

    def test_public_context_and_sample_are_reused_within_one_call(self):
        with patch.object(publication,'load_run',wraps=runfiles.load_run) as loader, \
             patch.object(publication,'require_selection',wraps=runfiles.require_selection) as selection:
            session=publication.ValidationSession(self.workflow.run)
            for folder in self.workflow.folders:
                publication.validate_current_final(folder/'final.json',session=session)
                publication.validate_current_final(folder/'final.json',session=session)
            session.verify()
            self.assertEqual(loader.call_count,1)
            self.assertEqual(selection.call_count,1)

    def test_explicit_render_environment_uses_captured_bytes_and_reports_warnings(self):
        folder = self.workflow.folders[0]
        origin = self.workflow.root / 'local-feedback-environment.json'
        common.write_json(origin, {'latex_cjk_font': 'Synthetic CJK'})
        source_sha = common.sha(origin)
        frozen = self.workflow.run / 'snapshot/environment.json'
        frozen_sha = common.sha(frozen)

        def fake_render(final, *, environment, overrides):
            common.write_json(origin, {'latex_cjk_font': 'Later local edit'})
            self.assertEqual(common.sha(environment), source_sha)
            self.assertEqual(environment.parent, self.workflow.run / 'evidence/sha256')
            common.write_json(folder / 'feedback_layout.json', {
                'render_environment': {'path': common.rel(environment), 'sha256': source_sha},
                'figures': [{'label': '图2-1', 'evidence_warnings': [{'code': 'narrow_crop'}]}]})
            return {'submission_id': folder.name, 'status': 'rendered'}

        with patch.object(publication, 'render_one', side_effect=fake_render):
            result, = publication.render_run(self.workflow.run, [folder.name], environment=origin)
        self.assertEqual(result['environment']['sha256'], source_sha)
        self.assertEqual(result['warnings'], [{'code': 'narrow_crop', 'figure': '图2-1'}])
        self.assertEqual(common.sha(frozen), frozen_sha)

    def test_feedback_probe_uses_selected_confirmed_names_and_exact_profile(self):
        folder = self.workflow.folders[0]
        name = common.read(folder / 'final.json')['identity']['name']
        profile = self.workflow.root / 'probe-environment.json'
        config = {'system_tools': {'xelatex': 'synthetic-engine'}, 'latex_cjk_font': 'Synthetic CJK'}
        common.write_json(profile, config)
        with patch.object(student_feedback, 'probe_environment', return_value={'names_checked': 1}) as probe:
            result = publication.probe_feedback(self.workflow.run, [folder.name], environment=profile)
        probe.assert_called_once_with(config, [name])
        self.assertEqual(result['checked_submissions'], [folder.name])
        self.assertEqual(result['unconfirmed_submissions'], [])
        self.assertEqual(result['environment']['sha256'], common.sha(profile))

    def test_dependency_changes_after_cached_validation_are_rejected(self):
        session=publication.ValidationSession(self.workflow.run)
        folder=self.workflow.folders[0]
        publication.validate_current_final(folder/'final.json',session=session)
        path=folder/'initial.json';path.write_bytes(path.read_bytes()+b'\n')
        with self.assertRaisesRegex(ValueError,'dependency changed'):
            session.verify()

    def test_source_pdf_changes_after_cached_validation_are_rejected(self):
        session=publication.ValidationSession(self.workflow.run)
        folder=self.workflow.folders[0]
        publication.validate_current_final(folder/'final.json',session=session)
        source=common.resolve(common.read(folder/'job.json')['source']['path'])
        source.write_bytes(source.read_bytes()+b'\n% source changed\n')
        with self.assertRaisesRegex(ValueError,'dependency changed'):
            session.verify()

    def test_existing_policy_case_changes_after_context_capture_are_rejected(self):
        opened = stewardship.open_policy_case(self.workflow.run, {
            'case_id': 'example', 'author_id': 'synthetic', 'question_ids': ['2'],
            'affected_submission_ids': [self.workflow.folders[0].name],
            'context': 'Synthetic prerequisite', 'question': 'Is the explanation sufficient?',
            'options': ['Sufficient', 'Insufficient'], 'evidence_paths': []})
        path = common.resolve(opened['path'])
        session = publication.ValidationSession(self.workflow.run)
        path.write_bytes(path.read_bytes() + b'\n')
        with self.assertRaisesRegex(ValueError, 'dependency changed'):
            session.verify()

    def test_policy_drafts_do_not_change_validation_membership(self):
        session = publication.ValidationSession(self.workflow.run)
        path = self.workflow.run / 'policy_cases' / 'draft.json'
        common.write_json(path, {'draft': True})
        session.verify()

    def test_new_lifecycle_input_after_validation_is_rejected(self):
        session=publication.ValidationSession(self.workflow.run)
        folder=self.workflow.folders[0]
        publication.validate_current_final(folder/'final.json',session=session)
        added=folder/'lifecycle/events/new.event.json'
        added.parent.mkdir(parents=True);added.write_text('{}',encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'input set changed'):
            session.verify()

    def test_new_nested_catalog_registration_is_also_rejected(self):
        session=publication.ValidationSession(self.workflow.run)
        folder=self.workflow.folders[0]
        publication.validate_current_final(folder/'final.json',session=session)
        added=folder/'lifecycle/adjustments/catalog/new.json'
        added.parent.mkdir(parents=True);added.write_text('{}',encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'input set changed'):
            session.verify()


if __name__=='__main__':
    unittest.main(verbosity=2)
