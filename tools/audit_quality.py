import argparse
import json
from pathlib import Path

from client import Client, ROOT
from evaluate import PLAN, health, now, save, scenario


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', choices=('baseline', 'candidate'), required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--cases', type=Path)
    args = parser.parse_args()
    client = Client()
    info = health(client, args.config)
    official = args.cases is None
    path = args.cases or ROOT / 'data/cases_eval.jsonl'
    cases = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    if official:
        selected = set(PLAN['eval_cases'])
        cases = [case for case in cases if case['case_id'] not in selected]
    kind = 'additional-course' if official else path.stem
    filename = f'{kind}-{args.config}.json'
    if (args.output_dir / filename).exists():
        raise FileExistsError(args.output_dir / filename)
    result = {
        'kind': kind,
        'revision': info['revision'],
        'index': info['index'],
        'started_utc': now(),
        'planned_cases': [case['case_id'] for case in cases],
        'cases': [],
    }
    for case in cases:
        result['cases'].append(scenario(client, case))
        save(args.output_dir, filename, result)
    result['finished_utc'] = now()
    save(args.output_dir, filename, result)


if __name__ == '__main__':
    main()
