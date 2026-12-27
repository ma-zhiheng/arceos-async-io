"""Unified entry for verification, fresh native checks and historical replay."""
from __future__ import annotations
import argparse
import csv
import datetime as dt
import importlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

BUNDLE = Path(__file__).resolve().parent
sys.path.insert(0, str(BUNDLE / 'scripts'))


def numeric_equal(left, right):
    if left.suffix == '.json':
        return json.loads(left.read_text(encoding='utf-8')) == json.loads(right.read_text(encoding='utf-8'))
    if left.suffix == '.csv':
        with left.open(encoding='utf-8', newline='') as a, right.open(encoding='utf-8', newline='') as b:
            return list(csv.reader(a)) == list(csv.reader(b))
    raise ValueError('not a numeric export: ' + str(left))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('verify', 'smoke', 'watch', 'full', '_stage', 'review', 'plots', 'demo'))
    parser.add_argument('stage', nargs='?', choices=('s1', 's2', 's3', 's4', 's5'))
    parser.add_argument('--wsl-user', default='root')
    parser.add_argument('--evidence', type=Path)
    args = parser.parse_args()
    if args.action in ('smoke', 'watch'):
        import s6
        sys.argv = [str(BUNDLE / 'scripts/s6.py'), 'watch' if args.action == 'watch' else 'run', '--wsl-user', args.wsl_user]
        return s6.main()
    if args.action == 'verify':
        from s6_delivery import verify
        print(json.dumps(verify(BUNDLE), ensure_ascii=False, indent=2))
        return 0
    if args.action == 'review':
        if args.stage not in ('s2', 's3', 's4', 's5') or not args.evidence:
            parser.error('review requires s2--s5 and --evidence pointing to a new replay')
        from s6_bootstrap import review_replay
        result = review_replay(args.stage, args.evidence)
        print(json.dumps({k: v for k, v in result.items() if k != 'runs'}, indent=2))
        return 0
    if args.action in ('full', '_stage'):
        if not args.stage:
            parser.error('full requires a stage, for example full s5')
        if os.name == 'nt':
            path = Path(__file__).resolve()
            linux = '/mnt/' + path.drive[0].lower() + path.as_posix()[2:]
            command = 'if [ -f "$HOME/.cargo/env" ]; then . "$HOME/.cargo/env"; fi; exec ' + shlex.join(['python3', linux, '_stage', args.stage])
            return subprocess.run(['wsl.exe', '-d', 'Debian', '--user', args.wsl_user, '--exec', 'bash', '-lc', command], check=False).returncode
        module = importlib.import_module(args.stage)
        import s1
        import s6
        stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
        directory = BUNDLE / 'results/replay' / stamp
        directory.mkdir(parents=True)
        def replay_event(command, cwd, code, elapsed):
            event = dict(type='ai_command_result', tool='codex-' + args.stage + '-runner',
                cwd=str(BUNDLE.parent), command=shlex.join(command), exit_code=code,
                duration_ms=round(elapsed * 1000),
                reason=args.stage.upper() + ' full replay; actual cwd: ' + str(cwd))
            with (directory / 'process-events.jsonl').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(event, ensure_ascii=False) + '\n')
            adapter = BUNDLE.parent / '.ai/course-tools/.course-monitor/ai-ingest.py'
            if adapter.is_file():
                subprocess.run([sys.executable, str(adapter)], cwd=BUNDLE.parent,
                    input=json.dumps(event, ensure_ascii=False).encode(),
                    stdout=subprocess.DEVNULL, check=True)
        s1.course_event = module.course_event = replay_event
        # Preserve the historical files; record any new local checkpoint identity.
        from s6_bootstrap import configure
        from s6_audit import save
        module.PROTOCOL = json.loads((BUNDLE / args.stage / 'protocol.json').read_text(encoding='utf-8'))
        mapping = configure(module, args.stage, directory)
        s1.PROTOCOL = module.PROTOCOL
        stage_root = BUNDLE / 'results' / args.stage
        before = set(stage_root.glob('*'))
        sys.argv = [str(BUNDLE / 'scripts' / (args.stage + '.py')), 'run']
        code = module.main()
        for evidence in set(stage_root.glob('*')) - before:
            if evidence.is_dir():
                save(evidence / 'portable-replay.json', mapping)
        return code
    if args.action == 'plots':
        from s6_audit import STAGES
        from s1_evidence import sha256, EvidenceError
        stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
        output = BUNDLE / 'results/plot-replay' / stamp
        outcome = {}
        for stage in ('s4', 's5'):
            module = importlib.import_module(stage + '_analyze')
            target = output / stage
            manifest = module.analyze(BUNDLE / 'results' / stage / STAGES[stage], target)
            data = [n for n in manifest['outputs_sha256'] if n.endswith(('.csv', '.json'))]
            comparisons = {n: numeric_equal(target / n, BUNDLE / stage / 'analysis' / n) for n in data}
            byte_equal = {n: sha256(target / n) == sha256(BUNDLE / stage / 'analysis' / n) for n in data}
            if not all(comparisons.values()):
                raise EvidenceError('regenerated numeric exports differ: ' + str(comparisons))
            outcome[stage] = dict(numeric_exports=comparisons, byte_identical=byte_equal, figures=manifest['figures'])
        output.mkdir(parents=True, exist_ok=True)
        (output / 'validation.json').write_text(json.dumps(outcome, indent=2) + '\n', encoding='utf-8')
        print(json.dumps(dict(status='passed', output=str(output), stages=outcome), indent=2))
        return 0
    if args.action == 'demo':
        print((BUNDLE / 'DEMO.md').read_text(encoding='utf-8'))
        return 0


if __name__ == '__main__':
    raise SystemExit(main())
