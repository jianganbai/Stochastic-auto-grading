"""Required assessment sidecars: completion, atomic issues, causal evidence.

These gates check declared evidence and complete accounting, not mathematics or
whether a model actually received images. Core record schemas remain unchanged.
"""
from collections import defaultdict
from pathlib import Path
import records
from common import read, sha, rel, resolve, verify_binding


def need(value, message):
    if not value:
        raise records.ValidationError(message)


def text(value, label):
    need(isinstance(value, str) and bool(value.strip()), label + ' must be nonempty')


def validate_spec(spec, assignment):
    need(spec.get('schema_version') == '1.0', 'grading spec version')
    qids = set(assignment['question_ids'])
    reqs = spec.get('requirements', [])
    need(bool(reqs), 'explicit per-part completion requirements are required')
    ids = set()
    for r in reqs:
        rid = r.get('requirement_id')
        text(rid, 'requirement_id')
        need(rid not in ids, 'duplicate requirement_id')
        ids.add(rid)
        need(r.get('question_id') in qids, 'requirement question mismatch')
        text(r.get('required_output'), 'required_output')
        text(r.get('completion_criteria'), 'completion_criteria')
        need(isinstance(r.get('allowed_equivalents'), list), 'allowed_equivalents must be explicit, possibly []')
    need({r['question_id'] for r in reqs} == qids, 'requirements do not cover every question')
    need(set(spec.get('deduction_rules', {})) == qids, 'deduction rules coverage mismatch')
    for qid, rules in spec['deduction_rules'].items():
        need(bool(rules), 'deduction rules missing')
        for key, rule in rules.items():
            text(key, 'rule_id')
            text(rule.get('when'), 'rule trigger')
            need(type(rule.get('units')) is int and rule['units'] >= 0, 'invalid rule units')
    return spec


def registry(initial, reviews=()):
    out = {}
    for q in initial['questions']:
        for f in q['findings']:
            need(f['finding_id'] not in out, 'duplicate finding')
            out[f['finding_id']] = (q['question_id'], f)
    for review in reviews:
        for f in review.get('additional_findings', []):
            need(f['finding_id'] not in out, 'duplicate additional finding')
            out[f['finding_id']] = (f['question_id'], f)
    return out


def validate_causality(findings, links):
    groups = defaultdict(set)
    for fid, (qid, f) in findings.items():
        groups[(qid, f['root_cause_id'])].add(fid)
    edges = defaultdict(list)
    indegree = defaultdict(int)
    seen = set()
    for link in links:
        a, b = link.get('upstream'), link.get('downstream')
        need(a in findings and b in findings and a != b, 'unknown or self causal dependency')
        need((a, b) not in seen, 'duplicate causal link')
        seen.add((a, b))
        qa, fa = findings[a]
        qb, fb = findings[b]
        need(qa == qb and fa['root_cause_id'] == fb['root_cause_id'], 'causal link must explain the same question/root')
        for field in ('used_expression', 'reason', 'correction_check'):
            text(link.get(field), 'causal ' + field)
        need(bool(link.get('region_ids')), 'causal link needs the actual downstream use location')
        need(set(link['region_ids']) <= set(fb['region_ids']), 'causal evidence outside downstream finding')
        edges[a].append(b)
        indegree[b] += 1
    for group in groups.values():
        if len(group) == 1:
            continue
        roots = [fid for fid in group if indegree[fid] == 0]
        need(len(roots) == 1, 'same root needs a connected explicit dependency chain, not merely a similar error label')
        visited, active = set(), set()
        def walk(fid):
            need(fid not in active, 'causal cycle')
            if fid in visited:
                return
            active.add(fid)
            for downstream in edges[fid]:
                walk(downstream)
            active.remove(fid)
            visited.add(fid)
        walk(roots[0])
        need(visited == group, 'disconnected causal group')


def bind_audit(draft, subject_path, initial_path, spec_path, *, kind, receipt=None):
    from copy import deepcopy
    data = deepcopy(draft)
    initial = read(initial_path)
    data.update(schema_version='1.0', kind=kind, subject_sha256=sha(subject_path),
                initial_record_sha256=sha(initial_path), grading_spec_sha256=sha(spec_path),
                source_sha256=initial['source']['sha256'])
    images = initial['reading']['images_viewed'] if kind == 'initial' else read(subject_path)['images_viewed']
    data['evidence_sha256'] = {str(p).replace('\\', '/'): sha(resolve(p)) for p in images}
    data['notes_receipt_sha256'] = sha(receipt) if receipt else None
    return data


def validate_audit(audit, subject_path, initial_path, spec_path, assignment, *, all_reviews=(), receipt_path=None):
    audit = read(audit) if isinstance(audit, (str, Path)) else audit
    initial, subject, spec = read(initial_path), read(subject_path), read(spec_path)
    validate_spec(spec, assignment)
    kind = 'review' if 'review_id' in subject else 'initial'
    actor = subject['reviewer_agent_id'] if kind == 'review' else initial['agent_id']
    for key, expected in {'schema_version': '1.0', 'kind': kind, 'author_id': actor,
                          'subject_sha256': sha(subject_path), 'initial_record_sha256': sha(initial_path),
                          'grading_spec_sha256': sha(spec_path), 'source_sha256': initial['source']['sha256']}.items():
        need(audit.get(key) == expected, 'audit binding mismatch: ' + key)
    verify_binding(audit.get('evidence_sha256', {}))
    images = initial['reading']['images_viewed'] if kind == 'initial' else subject['images_viewed']
    need(set(audit.get('evidence_sha256', {})) == {p.replace('\\', '/') for p in images}, 'all actually viewed image declarations need hashes')
    qids = set(assignment['question_ids']) if kind == 'initial' else set(subject['questions_reviewed'])
    reqs = {r['requirement_id']: r for r in spec['requirements'] if r['question_id'] in qids}
    checks = audit.get('requirement_checks', [])
    need(len(checks) == len(reqs) and {c.get('requirement_id') for c in checks} == set(reqs), 'per-part completion check coverage mismatch')
    regions = {r['region_id']: r for r in initial['reading']['regions']}
    findings = registry(initial, all_reviews)
    issues = audit.get('issues', [])
    issue_map, finding_map = {}, {}
    for issue in issues:
        iid, rid = issue.get('issue_id'), issue.get('requirement_id')
        text(iid, 'issue_id')
        need(iid not in issue_map, 'duplicate observed issue')
        need(rid in reqs, 'issue outside reviewed requirements')
        disposition = issue.get('disposition')
        need(disposition in {'error', 'rejected', 'uncertain'}, 'issue disposition required')
        text(issue.get('reason'), 'issue reason')
        fid = issue.get('finding_id')
        if disposition == 'error':
            need(fid in findings, 'observed error has no formal finding, including zero-unit errors')
        if disposition == 'uncertain':
            qid = reqs[rid]['question_id']
            if kind == 'initial':
                q = next(q for q in initial['questions'] if q['question_id'] == qid)
                need(any(u['uncertainty_id'] == issue.get('uncertainty_id') and u['score_relevant'] and not u['resolved']
                         for u in q['uncertainties']), 'uncertain issue must bind a score-relevant unresolved uncertainty')
            else:
                need(any(c['question_id'] == qid and c['decision'] == 'needs_human' for c in subject['question_checks']),
                     'uncertain review issue must leave the question needs_human')
        if fid is not None:
            need(fid in findings and findings[fid][0] == reqs[rid]['question_id'], 'issue finding/question mismatch')
            need(fid not in finding_map, 'one finding cannot bundle independent requirement occurrences')
            finding_map[fid] = rid
            rule_id = issue.get('rule_id')
            rules = spec['deduction_rules'][reqs[rid]['question_id']]
            need(rule_id in rules, 'finding has no applicable explicit rule')
            need(findings[fid][1]['proposed_units'] == rules[rule_id]['units'], 'proposed units disagree with the selected question rule')
        issue_map[iid] = issue
    required_findings = {fid for fid, (qid, _) in findings.items() if qid in qids}
    need(required_findings <= set(finding_map), 'formal findings missing from observation accounting')
    mapped = set()
    for c in checks:
        rid = c['requirement_id']
        need(c.get('logic') in {'valid', 'invalid', 'uncertain'}, 'logic check required')
        need(c.get('completion') in {'complete', 'incomplete', 'uncertain'}, 'completion check required')
        text(c.get('reason'), 'requirement evidence/reason')
        need(set(c.get('region_ids', [])) <= set(regions), 'unknown completion evidence region')
        for region_id in c.get('region_ids', []):
            q = next(q for q in initial['questions'] if q['question_id'] == reqs[rid]['question_id'])
            need(region_id in q['region_ids'], 'completion evidence outside question')
        iids = c.get('issue_ids', [])
        def matches(iid):
            if iid not in issue_map:
                return False
            issue = issue_map[iid]
            fid = issue.get('finding_id')
            return issue['requirement_id'] == rid or (fid in findings and findings[fid][1]['kind'] == 'missing_question'
                and findings[fid][0] == reqs[rid]['question_id'])
        need(all(matches(i) for i in iids), 'requirement issue mapping mismatch')
        mapped.update(iids)
        if c['logic'] != 'valid' or c['completion'] != 'complete':
            need(bool(iids), 'invalid/incomplete/uncertain work needs an accounted issue')
            need(any(issue_map[i]['disposition'] in {'error', 'uncertain'} for i in iids),
                 'invalid/incomplete/uncertain work cannot be cleared by rejected issues alone')
    need(mapped == set(issue_map), 'observed issues not linked to completion checks')
    # A reviewer may explicitly reject a historical occurrence or its proposed
    # grouping. Requiring that rejected vertex's old chain would prevent the
    # correction itself from being accepted. Keep full issue accounting above;
    # validate only the graph this assessment actually supports.
    excluded = {fid for fid, rid in finding_map.items()
                if any(i.get('finding_id') == fid and i['disposition'] != 'error' for i in issues)}
    if kind == 'review':
        excluded.update(d['finding_id'] for d in subject['finding_decisions'] if d['decision'] != 'confirmed')
    selected_findings = {fid: value for fid, value in findings.items() if value[0] in qids and fid not in excluded}
    links = audit.get('causal_links', [])
    need(all(link.get('upstream') in findings and link.get('downstream') in findings for link in links),
         'unknown causal dependency')
    validate_causality(selected_findings, [link for link in links
        if link['upstream'] in selected_findings and link['downstream'] in selected_findings])
    if kind == 'review':
        need(receipt_path is not None, 'review requires a sealed independent-notes receipt')
        receipt = read(receipt_path)
        need(audit['notes_receipt_sha256'] == sha(receipt_path), 'notes receipt changed')
        verify_binding(receipt['bindings'])
        notes_path = resolve(receipt['notes_path'])
        need(receipt['bindings'].get(rel(notes_path)) == sha(notes_path), 'receipt must bind the sealed notes')
        need(receipt['bindings'].get(rel(spec_path)) == sha(spec_path), 'notes grading spec binding mismatch')
        notes = read(notes_path)
        need(notes['author_id'] == actor and actor != initial['agent_id'], 'notes/reviewer independence mismatch')
        need(notes.get('prior_exposure') is False, 'exposed notes cannot count as a blind review; use another reviewer')
        supplemental = receipt.get('supplemental')
        if supplemental is not None:
            need(isinstance(supplemental, dict) and set(supplemental) == {
                'original_receipt_path', 'original_receipt_sha256', 'prior_exposure'}, 'invalid supplemental receipt')
            need(supplemental['prior_exposure'] is True, 'supplemental reuse must disclose subsequent exposure')
            original = resolve(supplemental['original_receipt_path'])
            need(receipt['bindings'].get(rel(original)) == sha(original) == supplemental['original_receipt_sha256'],
                 'supplemental source receipt binding mismatch')
            original_receipt = read(original)
            need('supplemental' not in original_receipt, 'supplemental receipt cannot masquerade as fresh sealed notes')
            need(original_receipt['notes_path'] == receipt['notes_path'] and original_receipt['author_id'] == actor,
                 'supplemental receipt must reuse the same original observations and author')
            verify_binding(original_receipt['bindings'])
        need(notes.get('source_sha256') == initial['source']['sha256'], 'notes source binding mismatch')
        note_qids = set(notes.get('questions_reviewed') or assignment['question_ids'])
        need(qids <= note_qids <= set(assignment['question_ids']), 'sealed notes do not cover the review question scope')
        note_reqs = {r['requirement_id'] for r in spec['requirements'] if r['question_id'] in note_qids}
        note_checks = notes.get('requirement_checks', [])
        need(len(note_checks) == len(note_reqs) and {c.get('requirement_id') for c in note_checks} == note_reqs,
             'sealed notes do not cover the review completion requirements')
        all_note_issues = {i['issue_id']: i for i in notes.get('issues', [])}
        need(len(all_note_issues) == len(notes.get('issues', [])), 'duplicate sealed note issue')
        need(all(i.get('requirement_id') in note_reqs for i in all_note_issues.values()), 'sealed issue outside notes scope')
        note_issues = {iid: i for iid, i in all_note_issues.items() if i['requirement_id'] in reqs}
        accounted = [i['note_issue_id'] for i in issues if i.get('note_issue_id') is not None]
        need(len(accounted) == len(set(accounted)) and set(accounted) == set(note_issues),
             'independent notes contain issues not explicitly accepted, rejected or left uncertain')
        for issue in issues:
            if issue.get('note_issue_id') is not None:
                need(note_issues[issue['note_issue_id']]['requirement_id'] == issue['requirement_id'],
                     'independent note issue cannot move to another requirement')
        decisions = {d['finding_id']: d['decision'] for d in subject['finding_decisions']}
        own = {f['finding_id'] for f in subject.get('additional_findings', [])}
        previously_addressed = set()
        if supplemental is not None:
            previously_addressed = {d['finding_id'] for r in all_reviews
                if r['review_id'] != subject['review_id'] for d in r['finding_decisions']}
        need(required_findings - own - previously_addressed <= set(decisions),
             'review must explicitly decide zero-unit findings too')
        if supplemental is not None:
            covered = {i.get('finding_id') for i in issues if i.get('note_issue_id') is not None}
            need(set(decisions) | own <= covered,
                 'supplemental facts must have been specifically observed in the original sealed notes')
    return audit
