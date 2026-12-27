"""Check the complete S5 deliverable against independently reviewed native data."""
from __future__ import annotations
import argparse
import csv
import datetime as dt
import hashlib
import json
from pathlib import Path
import re

import s5
from s1_evidence import EvidenceError,sha256


def deliver(evidence:Path)->dict:
    review=json.loads((evidence/'review.json').read_text(encoding='utf-8'))
    output=s5.BUNDLE/'s5/analysis'
    analysis=json.loads((output/'analysis.json').read_text(encoding='utf-8'))
    if review['status']!='passed' or review['evaluation_boots']!=5 or review['evaluation_modes']!=[1,2,4,8,10,11]:
        raise EvidenceError('native S5 review or matrix incomplete')
    if analysis['review_sha256']!=sha256(evidence/'review.json') or analysis['analyzer_sha256']!=sha256(s5.BUNDLE/'scripts/s5_analyze.py'):
        raise EvidenceError('analysis input or implementation changed')
    for name,digest in analysis['outputs_sha256'].items():
        if sha256(output/name)!=digest:raise EvidenceError('analysis output changed: '+name)
    tested=json.loads((evidence/'build/source.json').read_text(encoding='utf-8'))['files']
    current=s5.source_files()
    if set(tested)!=set(current):raise EvidenceError('delivered S5 source set differs')
    for name,data in current.items():
        if hashlib.sha256(data).hexdigest()!=tested[name]:raise EvidenceError('delivered bytes differ from tested source: '+name)
    if sha256(s5.BUNDLE/'patches/s5-feedback.patch')!=review['patch_sha256']:
        raise EvidenceError('delivered raw Git patch changed')
    rows=lambda name:list(csv.DictReader((output/name).open(encoding='utf-8',newline='')))
    phases,sequences,summaries=rows('phases.csv'),rows('sequences.csv'),rows('summary.csv')
    if len(phases)!=215 or len(sequences)!=43 or len(summaries)!=6:
        raise EvidenceError('exported S5 table matrix incomplete')
    evaluated=[r for r in phases if int(r['stage'])==2]
    if len(evaluated)!=150 or sum(int(r['requests']) for r in evaluated)!=495360:
        raise EvidenceError('S5 evaluation work differs from the frozen protocol')
    report=s5.BUNDLE/'s5/report.md';text=report.read_text(encoding='utf-8')
    if 'S5_RESULTS_' in text or '尚未收齐完整原生证据' in text or '已完成并通过验收' not in text:
        raise EvidenceError('S5 report is unfinished')
    links=0
    for name in ('s5/report.md','s5/README.md','s5/progress.md'):
        path=s5.BUNDLE/name
        for target in re.findall(r'\]\(([^)]+)\)',path.read_text(encoding='utf-8')):
            if target.startswith(('https:','http:','#')):continue
            target=target.split('#',1)[0]
            resolved=(path.parent/target).resolve()
            if target and not resolved.exists() and resolved!=(s5.BUNDLE/'s5/delivery.json').resolve():
                raise EvidenceError('broken S5 link: '+target)
            links+=1
    previous=json.loads((s5.BUNDLE/'s4/delivery.json').read_text(encoding='utf-8'))
    if sha256(s5.BUNDLE/'s4/report.md')!=previous['report_sha256'] or sha256(s5.BUNDLE/'s4/analysis/analysis.json')!=previous['analysis_manifest_sha256']:
        raise EvidenceError('S4 accepted report/analysis changed during S5')
    result=dict(status='passed',stage='S5',checked_utc=dt.datetime.now(dt.timezone.utc).isoformat(),
        evidence=evidence.resolve().relative_to(s5.BUNDLE.resolve()).as_posix(),
        independent_review_sha256=sha256(evidence/'review.json'),training_boots=3,evaluation_boots=5,
        evaluation_modes=[1,2,4,8,10,11],evaluation_requests=495360,
        source_files=len(tested),raw_patch_sha256=review['patch_sha256'],
        exported_phase_rows=len(phases),exported_sequence_rows=len(sequences),exported_summary_rows=len(summaries),
        artifact_hashes_verified=len(analysis['outputs_sha256']),local_links_verified=links,
        report_sha256=sha256(report),analysis_manifest_sha256=sha256(output/'analysis.json'),
        preserved_S4=True,note='Native collection, independent replay/reconstruction, exact tested source delivery, analysis and report completed; no S6 implementation.')
    s5.dump(s5.BUNDLE/'s5/delivery.json',result);return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('evidence',type=Path);args=parser.parse_args()
    print(json.dumps(deliver(args.evidence),indent=2))
